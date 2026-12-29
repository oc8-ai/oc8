from __future__ import annotations

import uuid
from typing import Any

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from oc8.batches.context import BATCH_KEY
from oc8.collab.flow_context import FLOW_STAGE_KEY
from oc8.constants import ACME_TENANT_ID
from oc8.data_rights.touched import PRIVATE_WORDS
from oc8.runtime.repository import RunRepository
from oc8.runtime.states import InvalidTransition, RunState
from tests.conftest import AppSessionFactory

pytestmark = pytest.mark.asyncio


async def test_create_and_get(app_session: AppSessionFactory) -> None:
    tenant = uuid.UUID(str(ACME_TENANT_ID))
    agent_id = uuid.uuid4()
    async with app_session(tenant) as s:
        repo = RunRepository(s)
        run = await repo.create(tenant_id=tenant, agent_id=agent_id, context={"task": "x"})
        assert run.state == RunState.QUEUED.value
        fetched = await repo.get(run.id)
        assert fetched is not None and fetched.id == run.id


async def test_transition_validates(app_session: AppSessionFactory) -> None:
    tenant = uuid.UUID(str(ACME_TENANT_ID))
    async with app_session(tenant) as s:
        repo = RunRepository(s)
        run = await repo.create(tenant_id=tenant, agent_id=uuid.uuid4(), context={})
        await repo.transition(run, RunState.RUNNING)
        assert run.state == RunState.RUNNING.value
        await repo.transition(run, RunState.DONE)
        with pytest.raises(InvalidTransition):
            await repo.transition(run, RunState.RUNNING)


async def test_a_second_closer_in_another_transaction_does_not_close_it_again(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two processes may now legitimately decide the same run is over at the
    same moment, and only one of them may act.

    Since 2026-08-02 the reconciler's sweep and the queue's reclaim share one
    window (LEASE_LOST_AFTER_MS is ABANDONED_AFTER), so on a dead worker both
    fire within a beat of each other -- where the old five-minute reclaim always
    won by construction. The terminal->terminal guard below this could not see
    that: it compared `run.state` as THIS session read it, which is stale the
    moment another transaction commits, and the UPDATE carried no state
    predicate. Both closers passed the guard and both committed, so the run was
    counted failed twice, its claims released twice, its task closed twice, and
    whichever error message landed second erased the other.

    The claim release is what this asserts on, because it is the one with a real
    cost: a released claim is a record another agent may take, and releasing it
    twice releases the SECOND holder's claim.
    """
    released: list[uuid.UUID] = []

    async def _count(db: AsyncSession, *, tenant_id: uuid.UUID, run_id: uuid.UUID) -> int:
        released.append(run_id)
        return 0

    monkeypatch.setattr("oc8.agent.claims.release_run_claims", _count)

    tenant = uuid.uuid4()
    async with app_session(tenant) as s:
        run = await RunRepository(s).create(
            tenant_id=tenant, agent_id=uuid.uuid4(), context={"task": "x"}
        )
        await RunRepository(s).transition(run, RunState.RUNNING)
        run_id = run.id

    async with app_session(tenant) as slow:
        # The loser reads the run BEFORE the winner acts -- the whole point is
        # that its copy goes stale under it, which is what two workers a
        # network apart always look like.
        stale = await RunRepository(slow).get(run_id)
        assert stale is not None and stale.state == RunState.RUNNING.value

        async with app_session(tenant) as winner:
            fresh = await RunRepository(winner).get(run_id)
            assert fresh is not None
            await RunRepository(winner).transition(fresh, RunState.FAILED)
        # The winner has committed by here.

        await RunRepository(slow).transition(stale, RunState.FAILED)

    assert released == [run_id], "the run was closed twice"


async def test_a_cancelled_paused_run_keeps_no_viewed_images(
    app_session: AppSessionFactory,
) -> None:
    """A leg that paused kept its viewed images for the resume; a run that
    ends instead never resumes, so they go with the ending -- in the row, not
    only in this session's copy, and the ORM does not write them back."""
    from oc8.models.run import AgentRun

    tenant = uuid.UUID(str(ACME_TENANT_ID))
    image = {"path": "/workspace/s.png", "content_type": "image/png", "data_b64": "iVBO"}
    async with app_session(tenant) as s:
        repo = RunRepository(s)
        run = await repo.create(
            tenant_id=tenant,
            agent_id=uuid.uuid4(),
            context={"task": "x", "carried_images": [image], "pending_images": [image]},
        )
        await repo.transition(run, RunState.RUNNING)
        await repo.transition(run, RunState.WAITING_FOR_APPROVAL)
        # Cancelled while it waits: a paused run is abandoned as failed.
        await repo.transition(run, RunState.FAILED)
        assert "carried_images" not in run.context and "pending_images" not in run.context
        await s.flush()
        run_id = run.id
    async with app_session(tenant) as s:
        stored = await s.get(AgentRun, run_id)
        assert stored is not None
        # Its agent does not exist, so nobody knows whose words it was told.
        assert stored.context == {
            "task": "x",
            "data_areas": [PRIVATE_WORDS],
            "says_knowledge": True,
        }


async def test_a_failed_runs_state_goes_only_once_its_end_is_committed(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Telling people of the failure releases a savepoint, which is not the
    commit: rolled back after it, the run may still resume from its state."""
    deleted: list[uuid.UUID] = []
    monkeypatch.setattr(
        "oc8.runtime.run_state.delete_run_state_soon",
        lambda _tenant_id, run_id: deleted.append(run_id),
    )
    tenant = uuid.uuid4()
    for commits in (False, True):
        async with app_session(tenant) as s:
            repo = RunRepository(s)
            run = await repo.create(tenant_id=tenant, agent_id=uuid.uuid4(), context={})
            await repo.transition(run, RunState.RUNNING)
            await repo.transition(run, RunState.FAILED)
            assert deleted == []
            if not commits:
                await s.rollback()
            await s.commit()
            assert deleted == ([run.id] if commits else [])


@pytest.mark.parametrize("target", ["batch", "flow"])
async def test_a_runs_end_is_recorded_once_it_is_committed(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch, target: str
) -> None:
    """A savepoint's release is not the commit: recorded that early, the run
    has not ended yet for the recording's own session."""
    recorded: list[uuid.UUID] = []

    def record(*, tenant_id: uuid.UUID, run_id: uuid.UUID) -> None:
        recorded.append(run_id)

    monkeypatch.setattr("oc8.batches.driver.schedule_record", record)
    monkeypatch.setattr("oc8.collab.flow_agent_stage.schedule_record", record)
    context: dict[str, dict[str, Any]] = {
        "batch": {
            BATCH_KEY: {
                "batch_id": str(uuid.uuid4()),
                "row_id": str(uuid.uuid4()),
                "row_index": 0,
                "label": "Row 1",
                "result_columns": [],
            }
        },
        "flow": {FLOW_STAGE_KEY: {"flow_run_id": str(uuid.uuid4()), "stage_id": "rate"}},
    }
    tenant = uuid.uuid4()
    for commits in (True, False):
        recorded.clear()
        async with app_session(tenant) as s:
            repo = RunRepository(s)
            run = await repo.create(
                tenant_id=tenant, agent_id=uuid.uuid4(), context=dict(context[target])
            )
            await repo.transition(run, RunState.RUNNING)
            async with s.begin_nested():  # as `reconcile.close_force_stopped_runs`
                await repo.transition(run, RunState.DONE)
            assert recorded == []
            if not commits:
                await s.rollback()
            await s.commit()
            assert recorded == ([run.id] if commits else [])
            await s.execute(text("SELECT 1"))
            await s.commit()
            assert recorded == ([run.id] if commits else [])

"""A batch row's run in the run lifecycle: it runs the batch's frozen version,
a trial (rehearsal) row acts as the batch's creator and is never graded, a
real row notifies nobody when it fails and stays off the activity feed, and
the approvals and questions it raises say which row they come from."""

from __future__ import annotations

import uuid
from typing import Any

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m
from oc8.agent.rehearsal import is_rehearsal, withholds_personal_accounts
from oc8.agents.versioning import publish_version, resolve_version
from oc8.api.v1._serializers import clarification_to_dto
from oc8.approvals.service import raise_approval
from oc8.batches.context import BATCH_KEY, RESULT_KEY, batch_context
from oc8.realtime.emit import note_focus, record_activity
from oc8.runtime.executor import _act_as_rehearsing_member, execute_run
from oc8.runtime.intake import enqueue_run
from oc8.runtime.repository import RunRepository
from oc8.runtime.states import RunState
from oc8.workspace.queue import open_clarifications
from tests.conftest import AppSessionFactory
from tests.factories import _make_agent
from tests.runtime.test_rehearsal_lifecycle import _get, _member, _Runtime
from tests.runtime.test_turn_locks import _message
from tests.workspace.test_queue import _actor

pytestmark = pytest.mark.asyncio


class _Queue:
    async def enqueue(self, **_k: Any) -> None:
        return None


async def _batch(
    db: AsyncSession, agent: m.Agent, *, created_by: uuid.UUID, version_id: uuid.UUID | None
) -> m.AgentBatch:
    batch = m.AgentBatch(
        tenant_id=agent.tenant_id,
        agent_id=agent.id,
        created_by=created_by,
        name="Leads Q1",
        instruction="Rate {{Company}}",
        columns=["Company"],
        result_columns=[{"name": "Score", "description": "1 to 5", "type": "number"}],
        token_cap=100_000,
        agent_version_id=version_id,
        source_key="k",
        source_filename="leads.csv",
        source_content_type="text/csv",
    )
    db.add(batch)
    await db.flush()
    return batch


async def _row(
    db: AsyncSession, batch: m.AgentBatch, *, rehearsal: bool, row_index: int = 36
) -> m.AgentBatchRow:
    row = m.AgentBatchRow(
        tenant_id=batch.tenant_id,
        batch_id=batch.id,
        row_index=row_index,
        rehearsal=rehearsal,
        input={"Company": "Acme"},
    )
    db.add(row)
    await db.flush()
    return row


async def _batch_run(
    db: AsyncSession,
    agent: m.Agent,
    batch: m.AgentBatch,
    row: m.AgentBatchRow,
    *,
    state: str = RunState.QUEUED.value,
    rehearsal_row_id: uuid.UUID | None = None,
) -> m.AgentRun:
    """A run for `row`: a trial row's rehearsal (naming `rehearsal_row_id`, by
    default the row itself) when the row is a rehearsal row, else a real
    batch run."""
    context = batch_context(batch=batch, row=row)
    if row.rehearsal:
        context = {"rehearsal": {"batch_row_id": str(rehearsal_row_id or row.id)}, **context}
    run = m.AgentRun(
        tenant_id=agent.tenant_id,
        agent_id=agent.id,
        source="rehearsal" if row.rehearsal else "batch",
        state=state,
        context=context,
        agent_version_id=batch.agent_version_id,
    )
    db.add(run)
    await db.flush()
    return run


# -- intake --------------------------------------------------------------------


async def test_intake_strips_batch_keys_from_other_sources(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("oc8.runtime.intake.get_run_queue", lambda: _Queue())
    agent = await _make_agent(app_session)
    async with app_session(agent.tenant_id) as db:
        run, _ = await enqueue_run(
            db,
            tenant_id=agent.tenant_id,
            agent_id=agent.id,
            context={"batch": {"label": "x"}, "batch_result": {"Score": 5}, "task": "x"},
            source="webhook",
        )
    assert BATCH_KEY not in run.context
    assert RESULT_KEY not in run.context
    assert run.context["task"] == "x"


async def test_batch_row_runs_the_frozen_version(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("oc8.runtime.intake.get_run_queue", lambda: _Queue())
    agent = await _make_agent(app_session, mission="V1")
    async with app_session(agent.tenant_id) as db:
        row = await db.get(m.Agent, agent.id)
        assert row is not None
        v1 = row.current_version_id
        assert v1 is not None
        row.mission = "V2"
        await db.flush()
        v2 = await publish_version(db, row, origin="system")
        assert row.current_version_id == v2.id
    async with app_session(agent.tenant_id) as db:
        run, _ = await enqueue_run(
            db,
            tenant_id=agent.tenant_id,
            agent_id=agent.id,
            context={"task": "x"},
            source="batch",
            agent_version_id=v1,
        )
    assert run.agent_version_id == v1


# -- rehearsal rows ----------------------------------------------------------------


async def test_a_batch_rehearsal_is_a_rehearsal_and_lends_the_creators_accounts(
    app_session: AppSessionFactory,
) -> None:
    agent = await _make_agent(app_session, mission="FROZEN")
    tenant = agent.tenant_id
    async with app_session(tenant) as db:
        live = await db.get(m.Agent, agent.id)
        assert live is not None
        member = await _member(db, tenant)
        batch = await _batch(db, live, created_by=member.id, version_id=live.current_version_id)
        row = await _row(db, batch, rehearsal=True, row_index=0)
        run = await _batch_run(db, live, batch, row)
        assert is_rehearsal(run)
        assert await withholds_personal_accounts(db, run) is False
        # A batch rehearsal runs the batch's frozen version, not the draft.
        live.mission = "DRAFT"
        await db.flush()
        assert (await resolve_version(db, run, live))["mission"] == "FROZEN"
        assert await _act_as_rehearsing_member(db, run, live) is None
        assert run.context["on_behalf_of"] == str(member.id)
        assert run.context["originating_operator"] == member.subject

        # Another agent's batch: no accounts lent, and the run cannot go on.
        other = m.Agent(tenant_id=tenant, department_id=live.department_id, name="Ida")
        db.add(other)
        await db.flush()
        foreign_batch = await _batch(db, other, created_by=member.id, version_id=None)
        foreign_row = await _row(db, foreign_batch, rehearsal=True, row_index=0)
        forged = await _batch_run(db, live, batch, row, rehearsal_row_id=foreign_row.id)
        assert is_rehearsal(forged)
        assert await withholds_personal_accounts(db, forged) is True
        assert await _act_as_rehearsing_member(db, forged, live) == "rehearsal batch not found"
        # A row that does not exist at all withholds too.
        missing = await _batch_run(db, live, batch, row, rehearsal_row_id=uuid.uuid4())
        assert await withholds_personal_accounts(db, missing) is True
        forged_id = forged.id

    runtime = _Runtime()
    runtime.release.set()
    await execute_run(_message(forged_id, tenant), runtime=runtime)
    assert runtime.thinking.is_set() is False
    async with app_session(tenant) as db:
        failed = await db.get(m.AgentRun, forged_id)
        assert failed is not None
        assert failed.state == RunState.FAILED.value
        assert failed.context["error"] == "rehearsal batch not found"
        assert "on_behalf_of" not in failed.context


async def test_a_batch_rehearsal_never_acts_as_a_removed_creator(
    app_session: AppSessionFactory,
) -> None:
    """A soft-deleted member is no longer a member: no trial row acts as them."""
    agent = await _make_agent(app_session)
    async with app_session(agent.tenant_id) as db:
        live = await db.get(m.Agent, agent.id)
        assert live is not None
        member = await _member(db, agent.tenant_id)
        batch = await _batch(db, live, created_by=member.id, version_id=live.current_version_id)
        row = await _row(db, batch, rehearsal=True, row_index=0)
        run = await _batch_run(db, live, batch, row)
        member.deleted_at = func.now()
        await db.flush()
        await db.refresh(member)
        refused = await _act_as_rehearsing_member(db, run, live)
        assert refused == "rehearsal batch has no member to run as"
        assert "on_behalf_of" not in run.context


async def test_a_batch_rehearsal_is_never_graded(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    from oc8.agent_tests import suites

    asked: list[Any] = []

    async def judge(*a: Any, **_k: Any) -> Any:
        asked.append(a)
        raise AssertionError("the judge must not be asked")

    monkeypatch.setattr("oc8.agent_tests.judge.grade", judge)
    scheduled: list[uuid.UUID] = []
    monkeypatch.setattr(
        "oc8.agent_tests.suites.schedule_grading",
        lambda *, tenant_id, run_id: scheduled.append(run_id),
    )
    agent = await _make_agent(app_session)
    tenant = agent.tenant_id
    async with app_session(tenant) as db:
        member = await _member(db, tenant)
        batch = await _batch(db, agent, created_by=member.id, version_id=agent.current_version_id)
        row = await _row(db, batch, rehearsal=True, row_index=0)
        run = await _batch_run(db, agent, batch, row)
        run_id = run.id

    runtime = _Runtime()
    runtime.release.set()
    await execute_run(_message(run_id, tenant), runtime=runtime)
    assert scheduled == []
    async with app_session(tenant) as db:
        ended = await db.get(m.AgentRun, run_id)
        assert ended is not None and ended.state == RunState.DONE.value
        await suites.grade_finished(db, run_id)
        count = await db.execute(select(func.count(m.AgentTestResult.id)))
        assert count.scalar_one() == 0
    assert asked == []


# -- real rows ---------------------------------------------------------------------


async def test_a_failed_batch_run_sends_no_run_failed_notification(
    app_session: AppSessionFactory,
) -> None:
    agent = await _make_agent(app_session)
    tenant = agent.tenant_id
    async with app_session(tenant) as db:
        member = await _member(db, tenant)
        batch = await _batch(db, agent, created_by=member.id, version_id=agent.current_version_id)
        row = await _row(db, batch, rehearsal=False)
        run = await _batch_run(db, agent, batch, row, state=RunState.RUNNING.value)
        run.context = {**run.context, "on_behalf_of": str(member.id)}
        await db.flush()
        await RunRepository(db).transition(run, RunState.FAILED)
    async with app_session(tenant) as db:
        told = await db.execute(
            select(func.count(m.MemberNotification.id)).where(
                m.MemberNotification.kind == "run.failed"
            )
        )
        assert told.scalar_one() == 0


async def test_batch_runs_stay_off_the_feed_but_in_history(
    app_session: AppSessionFactory,
) -> None:
    agent = await _make_agent(app_session, status="idle")
    tenant = agent.tenant_id
    async with app_session(tenant) as db:
        member = await _member(db, tenant)
        batch = await _batch(db, agent, created_by=member.id, version_id=agent.current_version_id)
        row = await _row(db, batch, rehearsal=False)
        run = await _batch_run(db, agent, batch, row)
        run_id = run.id

    async def log(db: AsyncSession, kw: dict[str, Any], _seen: dict[str, Any]) -> None:
        # What a run's control tools and focus line write to the feed.
        a = kw["agent"]
        await record_activity(
            db, tenant_id=a.tenant_id, agent_id=a.id, status="info", message="Recalls: x"
        )
        await note_focus(db, tenant_id=a.tenant_id, agent_id=a.id, task_id=None, focus="Reads x")

    runtime = _Runtime(during=log)
    runtime.release.set()
    await execute_run(_message(run_id, tenant), runtime=runtime)
    async with app_session(tenant) as db:
        done = await db.get(m.AgentRun, run_id)
        assert done is not None and done.state == RunState.DONE.value
        feed = await db.execute(select(func.count(m.ActivityEvent.id)))
        assert feed.scalar_one() == 0
    history = await _get(tenant, f"/agents/{agent.id}/runs")
    assert history["totalCount"] == 1


async def test_approval_and_question_carry_the_row_label(
    app_session: AppSessionFactory,
) -> None:
    agent = await _make_agent(app_session)
    tenant = agent.tenant_id
    async with app_session(tenant) as db:
        member = await _member(db, tenant)
        batch = await _batch(db, agent, created_by=member.id, version_id=agent.current_version_id)
        row = await _row(db, batch, rehearsal=False)
        run = await _batch_run(db, agent, batch, row, state=RunState.WAITING_FOR_INPUT.value)
        approval = await raise_approval(
            db,
            tenant_id=tenant,
            agent_id=agent.id,
            action_type="tool_send",
            title="Send mail",
            payload={"run_id": str(run.id)},
        )
        assert approval.title == "Batch 'Leads Q1', row 37: Send mail"
        # Any other approval keeps its title.
        plain = await raise_approval(
            db, tenant_id=tenant, agent_id=agent.id, action_type="tool_send", title="Send mail"
        )
        assert plain.title == "Send mail"

        db.add(
            m.Clarification(
                tenant_id=tenant, run_id=run.id, agent_id=agent.id, question="Which?", status="open"
            )
        )
        await db.flush()
        rows = await open_clarifications(db, actor=await _actor(db, tenant, "boss", "org_admin"))
    (dto,) = [clarification_to_dto(r) for r in rows]
    assert dto.context_label == "Batch 'Leads Q1', row 37"

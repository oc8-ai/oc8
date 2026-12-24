"""The batch driver: rows run one after another, each recorded as its run
ends; a row that needs a person is set aside while the next one runs; pause,
resume, cancel, retry and the token cap; housekeeping catches up on a missed
run ending and fails a row whose run vanished. Runs are driven to their end
directly in the database, as `tests/agent_tests/test_suites.py` does."""

from __future__ import annotations

import asyncio
import datetime as dt
import uuid
from typing import Any

import pytest
from sqlalchemy import event, func, select, text, update

from oc8 import models as m
from oc8.agents.versioning import publish_version
from oc8.api.v1.agent_batches import _withheld_rows
from oc8.batches import driver
from oc8.batches.context import RESULT_KEY
from oc8.batches.driver import (
    BatchStateError,
    BatchUnavailable,
    VersionChanged,
    pause,
    record_run,
    rehearse,
    resume,
    retry_failed,
    start,
    sweep_batches,
)
from oc8.runtime.cancellation import record_operator_cancel
from oc8.runtime.states import RunState
from tests.conftest import AppSessionFactory
from tests.factories import _make_agent

# Starting a row puts its run on the queue (Redis).
pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("redis_url")]


async def _setup(
    app_session: AppSessionFactory, rows: int, *, token_cap: int = 1_000_000
) -> tuple[m.Agent, uuid.UUID, uuid.UUID]:
    """An idle published agent, its batch's creator and a batch of `rows`."""
    agent = await _make_agent(app_session, status="idle")
    async with app_session(agent.tenant_id) as db:
        member = m.OrgMember(tenant_id=agent.tenant_id, subject="anna", subject_uuid=uuid.uuid4())
        db.add(member)
        await db.flush()
        batch = m.AgentBatch(
            tenant_id=agent.tenant_id,
            agent_id=agent.id,
            created_by=member.id,
            name="Leads Q1",
            instruction="Rate {{Company}}",
            columns=["Company"],
            result_columns=[{"name": "Score", "description": "1 to 5", "type": "number"}],
            token_cap=token_cap,
            source_key="k",
            source_filename="leads.csv",
            source_content_type="text/csv",
            row_count=rows,
        )
        db.add(batch)
        await db.flush()
        for i in range(rows):
            db.add(
                m.AgentBatchRow(
                    tenant_id=agent.tenant_id,
                    batch_id=batch.id,
                    row_index=i,
                    input={"Company": f"Company {i}"},
                )
            )
        await db.flush()
        return agent, member.id, batch.id


async def _start(app_session: AppSessionFactory, agent: m.Agent, batch_id: uuid.UUID) -> None:
    async with app_session(agent.tenant_id) as db:
        batch = await db.get(m.AgentBatch, batch_id)
        live = await db.get(m.Agent, agent.id)
        assert batch is not None and live is not None
        await start(db, batch=batch, agent=live)


async def _runs(
    app_session: AppSessionFactory, tenant: uuid.UUID, source: str = "batch"
) -> list[m.AgentRun]:
    async with app_session(tenant) as db:
        return list(
            (
                await db.execute(
                    select(m.AgentRun)
                    .where(m.AgentRun.source == source)
                    .order_by(m.AgentRun.created_at, m.AgentRun.id)
                )
            )
            .scalars()
            .all()
        )


async def _rows(
    app_session: AppSessionFactory, tenant: uuid.UUID, batch_id: uuid.UUID, *, rehearsal: bool
) -> list[m.AgentBatchRow]:
    async with app_session(tenant) as db:
        return list(
            (
                await db.execute(
                    select(m.AgentBatchRow)
                    .where(
                        m.AgentBatchRow.batch_id == batch_id,
                        m.AgentBatchRow.rehearsal.is_(rehearsal),
                    )
                    .order_by(m.AgentBatchRow.row_index)
                )
            )
            .scalars()
            .all()
        )


async def _batch(app_session: AppSessionFactory, tenant: uuid.UUID, batch_id: uuid.UUID) -> Any:
    async with app_session(tenant) as db:
        return await db.get(m.AgentBatch, batch_id)


async def _end(
    app_session: AppSessionFactory,
    run: m.AgentRun,
    *,
    state: RunState = RunState.DONE,
    result: dict[str, Any] | None = None,
    output: str = "Rated.",
    tokens: int = 10,
    extra: dict[str, Any] | None = None,
    record: bool = True,
) -> None:
    """Move `run` to `state` in the database, then record it as the hook
    would."""
    async with app_session(run.tenant_id) as db:
        current = await db.get(m.AgentRun, run.id)
        assert current is not None
        context = {
            **(current.context or {}),
            "output": output,
            "stepTimings": [{"tokens_in": tokens, "tokens_out": 0}],
            **(extra or {}),
        }
        if result is not None:
            context[RESULT_KEY] = result
        await db.execute(
            update(m.AgentRun)
            .where(m.AgentRun.id == run.id)
            .values(state=state.value, context=context)
        )
    if record:
        async with app_session(run.tenant_id) as db:
            await record_run(db, run.id)


async def _notifications(
    app_session: AppSessionFactory, tenant: uuid.UUID, kind: str
) -> list[m.MemberNotification]:
    async with app_session(tenant) as db:
        return list(
            (
                await db.execute(
                    select(m.MemberNotification).where(m.MemberNotification.kind == kind)
                )
            )
            .scalars()
            .all()
        )


async def test_start_runs_rows_one_at_a_time(app_session: AppSessionFactory) -> None:
    agent, member_id, batch_id = await _setup(app_session, 3)
    await _start(app_session, agent, batch_id)

    runs = await _runs(app_session, agent.tenant_id)
    assert len(runs) == 1
    (run,) = runs
    batch = await _batch(app_session, agent.tenant_id, batch_id)
    assert batch.status == "running"
    assert batch.started_at is not None
    assert run.agent_version_id == batch.agent_version_id == agent.current_version_id
    assert run.idempotency_key == f"batch:{batch_id}:{run.context['batch']['row_id']}:1"
    assert run.context["on_behalf_of"] == str(member_id)
    assert run.context["originating_operator"] == "anna"
    assert run.context["batch"]["row_index"] == 0

    await _end(app_session, run, result={"Score": 4})
    rows = await _rows(app_session, agent.tenant_id, batch_id, rehearsal=False)
    assert [r.status for r in rows] == ["done", "running", "queued"]
    assert rows[0].result == {"Score": 4}
    assert rows[0].tokens == 10
    assert rows[1].attempts == 1
    assert len(await _runs(app_session, agent.tenant_id)) == 2


async def test_waiting_row_moves_aside(app_session: AppSessionFactory) -> None:
    agent, _member_id, batch_id = await _setup(app_session, 3)
    await _start(app_session, agent, batch_id)
    (first,) = await _runs(app_session, agent.tenant_id)
    await _end(app_session, first, state=RunState.WAITING_FOR_APPROVAL)

    rows = await _rows(app_session, agent.tenant_id, batch_id, rehearsal=False)
    assert [r.status for r in rows] == ["waiting", "running", "queued"]
    for _ in range(2):
        await _end(
            app_session, (await _runs(app_session, agent.tenant_id))[-1], result={"Score": 1}
        )
    rows = await _rows(app_session, agent.tenant_id, batch_id, rehearsal=False)
    assert [r.status for r in rows] == ["waiting", "done", "done"]
    assert (await _batch(app_session, agent.tenant_id, batch_id)).status == "running"
    assert len(await _runs(app_session, agent.tenant_id)) == 3

    await _end(app_session, first, result={"Score": 5})
    rows = await _rows(app_session, agent.tenant_id, batch_id, rehearsal=False)
    assert [r.status for r in rows] == ["done", "done", "done"]
    batch = await _batch(app_session, agent.tenant_id, batch_id)
    assert batch.status == "completed"
    assert batch.finished_at is not None


async def test_rejected_or_cancelled_run_fails_only_its_row(
    app_session: AppSessionFactory,
) -> None:
    agent, member_id, batch_id = await _setup(app_session, 3)
    await _start(app_session, agent, batch_id)
    (first,) = await _runs(app_session, agent.tenant_id)
    # Row 0 waits on an approval, which then expires and fails its run.
    await _end(app_session, first, state=RunState.WAITING_FOR_APPROVAL)
    await _end(app_session, first, state=RunState.FAILED, extra={"error": "The approval expired"})
    # Row 1's run is cancelled by an operator.
    second = (await _runs(app_session, agent.tenant_id))[-1]
    async with app_session(agent.tenant_id) as db:
        run = await db.get(m.AgentRun, second.id)
        assert run is not None
        await record_operator_cancel(db, run=run, principal=None, actor_id=member_id)
    await _end(
        app_session,
        second,
        state=RunState.INTERRUPTED,
        extra={"cancellation_kind": "operator_interrupted"},
    )
    rows = await _rows(app_session, agent.tenant_id, batch_id, rehearsal=False)
    assert [r.status for r in rows] == ["failed", "failed", "running"]
    assert rows[0].error == "The approval expired"
    assert rows[1].error == "operator_interrupted"

    await _end(app_session, (await _runs(app_session, agent.tenant_id))[-1], result={"Score": 3})
    batch = await _batch(app_session, agent.tenant_id, batch_id)
    assert batch.status == "completed"


async def test_done_without_result_fails_the_row(app_session: AppSessionFactory) -> None:
    agent, _member_id, batch_id = await _setup(app_session, 1)
    await _start(app_session, agent, batch_id)
    (run,) = await _runs(app_session, agent.tenant_id)
    await _end(app_session, run, output="I could not")
    (row,) = await _rows(app_session, agent.tenant_id, batch_id, rehearsal=False)
    assert row.status == "failed"
    assert row.error == "No result submitted: I could not"


async def test_double_record_enqueues_once(app_session: AppSessionFactory) -> None:
    """The run-end hook and the sweep can record the same run at once, on two
    sessions: exactly one next row starts."""
    agent, _member_id, batch_id = await _setup(app_session, 3)
    await _start(app_session, agent, batch_id)
    (run,) = await _runs(app_session, agent.tenant_id)
    await _end(app_session, run, result={"Score": 2}, record=False)

    async def once() -> None:
        async with app_session(agent.tenant_id) as db:
            await record_run(db, run.id)

    await asyncio.gather(once(), once())
    assert len(await _runs(app_session, agent.tenant_id)) == 2
    rows = await _rows(app_session, agent.tenant_id, batch_id, rehearsal=False)
    assert [r.status for r in rows] == ["done", "running", "queued"]
    assert rows[0].tokens == 10
    assert rows[1].attempts == 1


async def test_token_cap_pauses_and_resume_needs_room(app_session: AppSessionFactory) -> None:
    agent, _member_id, batch_id = await _setup(app_session, 3, token_cap=100)
    await _start(app_session, agent, batch_id)
    (run,) = await _runs(app_session, agent.tenant_id)
    await _end(app_session, run, result={"Score": 1}, tokens=150)

    batch = await _batch(app_session, agent.tenant_id, batch_id)
    assert batch.status == "paused"
    assert batch.pause_reason == "token_cap"
    assert len(await _runs(app_session, agent.tenant_id)) == 1

    async with app_session(agent.tenant_id) as db:
        live = await db.get(m.AgentBatch, batch_id)
        assert live is not None
        with pytest.raises(BatchStateError) as refused:
            await resume(db, live)
        assert refused.value.status == "token_cap"
    async with app_session(agent.tenant_id) as db:
        await db.execute(
            update(m.AgentBatch).where(m.AgentBatch.id == batch_id).values(token_cap=1_000)
        )
    async with app_session(agent.tenant_id) as db:
        live = await db.get(m.AgentBatch, batch_id)
        assert live is not None
        await resume(db, live)
    batch = await _batch(app_session, agent.tenant_id, batch_id)
    assert batch.status == "running"
    assert batch.pause_reason is None
    assert len(await _runs(app_session, agent.tenant_id)) == 2


async def test_pause_stops_enqueuing_but_records(app_session: AppSessionFactory) -> None:
    agent, _member_id, batch_id = await _setup(app_session, 3)
    await _start(app_session, agent, batch_id)
    async with app_session(agent.tenant_id) as db:
        live = await db.get(m.AgentBatch, batch_id)
        assert live is not None
        await pause(db, live)
    (run,) = await _runs(app_session, agent.tenant_id)
    await _end(app_session, run, result={"Score": 2})

    rows = await _rows(app_session, agent.tenant_id, batch_id, rehearsal=False)
    assert [r.status for r in rows] == ["done", "queued", "queued"]
    batch = await _batch(app_session, agent.tenant_id, batch_id)
    assert (batch.status, batch.pause_reason) == ("paused", "manual")
    assert len(await _runs(app_session, agent.tenant_id)) == 1
    async with app_session(agent.tenant_id) as db:
        live = await db.get(m.AgentBatch, batch_id)
        assert live is not None
        with pytest.raises(BatchStateError):
            await pause(db, live)


async def _cancel_with_a_waiting_and_a_running_row(
    app_session: AppSessionFactory, *, by_creator: bool
) -> tuple[m.Agent, uuid.UUID, list[m.AgentRun]]:
    agent, member_id, batch_id = await _setup(app_session, 4)
    await _start(app_session, agent, batch_id)
    (first,) = await _runs(app_session, agent.tenant_id)
    await _end(app_session, first, state=RunState.WAITING_FOR_APPROVAL)
    runs = await _runs(app_session, agent.tenant_id)
    assert len(runs) == 2
    async with app_session(agent.tenant_id) as db:
        canceller = member_id
        if not by_creator:
            admin = m.OrgMember(
                tenant_id=agent.tenant_id, subject="admin", subject_uuid=uuid.uuid4()
            )
            db.add(admin)
            await db.flush()
            canceller = admin.id
        live = await db.get(m.AgentBatch, batch_id)
        assert live is not None
        await driver.cancel(db, live, member_id=canceller, principal=None)
    return agent, batch_id, runs


@pytest.mark.parametrize("by_creator", [True, False])
async def test_cancel_skips_the_rest_and_cancels_live_runs(
    app_session: AppSessionFactory, by_creator: bool
) -> None:
    agent, batch_id, runs = await _cancel_with_a_waiting_and_a_running_row(
        app_session, by_creator=by_creator
    )
    async with app_session(agent.tenant_id) as db:
        cancelled = (
            (
                await db.execute(
                    select(m.RunCancellation.run_id).where(
                        m.RunCancellation.run_id.in_([r.id for r in runs])
                    )
                )
            )
            .scalars()
            .all()
        )
    assert set(cancelled) == {r.id for r in runs}
    rows = await _rows(app_session, agent.tenant_id, batch_id, rehearsal=False)
    assert [r.status for r in rows] == ["skipped"] * 4
    batch = await _batch(app_session, agent.tenant_id, batch_id)
    assert batch.status == "cancelled"
    assert batch.cancelled_by is not None
    assert batch.finished_at is not None
    notes = await _notifications(app_session, agent.tenant_id, "batch.finished")
    assert len(notes) == (0 if by_creator else 1)
    if notes:
        assert notes[0].title["en"] == "Batch 'Leads Q1' cancelled"
        assert notes[0].body["en"] == "0 done, 0 failed, 4 skipped"

    # A cancelled run ending afterwards changes nothing.
    await _end(app_session, runs[1], state=RunState.INTERRUPTED)
    rows = await _rows(app_session, agent.tenant_id, batch_id, rehearsal=False)
    assert [r.status for r in rows] == ["skipped"] * 4
    assert len(await _runs(app_session, agent.tenant_id)) == 2


async def test_cancel_ends_a_row_waiting_on_a_question(app_session: AppSessionFactory) -> None:
    """A skipped row's question will never be answered: cancelling closes it
    (gone from My work) and re-queues the run so the before-start check ends
    it; the row stays skipped."""
    agent, member_id, batch_id = await _setup(app_session, 2)
    await _start(app_session, agent, batch_id)
    (run,) = await _runs(app_session, agent.tenant_id)
    async with app_session(agent.tenant_id) as db:
        db.add(
            m.Clarification(
                tenant_id=agent.tenant_id,
                run_id=run.id,
                agent_id=agent.id,
                question="Which Acme?",
                status="open",
            )
        )
    await _end(app_session, run, state=RunState.WAITING_FOR_INPUT)
    async with app_session(agent.tenant_id) as db:
        live = await db.get(m.AgentBatch, batch_id)
        assert live is not None
        await driver.cancel(db, live, member_id=member_id, principal=None)

    async with app_session(agent.tenant_id) as db:
        clars = (await db.execute(select(m.Clarification))).scalars().all()
        assert [c.status for c in clars] == ["answered"]
        assert (
            await db.scalar(
                select(func.count(m.RunCancellation.id)).where(m.RunCancellation.run_id == run.id)
            )
            == 1
        )
        woken = await db.get(m.AgentRun, run.id)
        assert woken is not None
        assert woken.state == RunState.QUEUED.value
    rows = await _rows(app_session, agent.tenant_id, batch_id, rehearsal=False)
    assert [r.status for r in rows] == ["skipped", "skipped"]

    # The worker's before-start check ends it; recording that changes nothing.
    await _end(app_session, run, state=RunState.INTERRUPTED)
    rows = await _rows(app_session, agent.tenant_id, batch_id, rehearsal=False)
    assert [r.status for r in rows] == ["skipped", "skipped"]


async def test_a_plain_cancel_also_wakes_a_question_wait(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Outside a batch too, a stop of a run waiting for input ends it: its
    questions are closed and it is re-queued, so the before-start check ends
    it (agent control, force stop: "runs waiting for input can be stopped")."""
    monkeypatch.setattr("oc8.runtime.intake.get_run_queue", lambda: _NoQueue())
    agent = await _make_agent(app_session, status="idle")
    async with app_session(agent.tenant_id) as db:
        run = m.AgentRun(
            tenant_id=agent.tenant_id, agent_id=agent.id, state="waiting_for_input", context={}
        )
        db.add(run)
        await db.flush()
        db.add(
            m.Clarification(
                tenant_id=agent.tenant_id,
                run_id=run.id,
                agent_id=agent.id,
                question="Which Acme?",
                status="open",
            )
        )
        await record_operator_cancel(db, run=run, principal=None, actor_id=None)
        run_id = run.id
    async with app_session(agent.tenant_id) as db:
        woken = await db.get(m.AgentRun, run_id)
        assert woken is not None
        assert woken.state == "queued"
        clar = (await db.execute(select(m.Clarification))).scalar_one()
        assert clar.status == "answered"


class _NoQueue:
    async def enqueue(self, *, run_id: object, tenant_id: object) -> None:
        return None


async def test_retry_failed_respects_three_attempts(app_session: AppSessionFactory) -> None:
    agent, _member_id, batch_id = await _setup(app_session, 2)
    await _start(app_session, agent, batch_id)
    for _ in range(2):
        await _end(app_session, (await _runs(app_session, agent.tenant_id))[-1], output="no")
    async with app_session(agent.tenant_id) as db:
        rows = (
            (
                await db.execute(
                    select(m.AgentBatchRow)
                    .where(m.AgentBatchRow.batch_id == batch_id)
                    .order_by(m.AgentBatchRow.row_index)
                )
            )
            .scalars()
            .all()
        )
        rows[0].attempts = 3
    assert (await _batch(app_session, agent.tenant_id, batch_id)).status == "completed"

    async with app_session(agent.tenant_id) as db:
        live = await db.get(m.AgentBatch, batch_id)
        assert live is not None
        assert await retry_failed(db, live) == 1

    rows = await _rows(app_session, agent.tenant_id, batch_id, rehearsal=False)
    assert [r.status for r in rows] == ["failed", "running"]
    assert rows[1].error is None
    assert rows[1].attempts == 2
    runs = await _runs(app_session, agent.tenant_id)
    assert len(runs) == 3
    assert runs[-1].idempotency_key == f"batch:{batch_id}:{rows[1].id}:2"
    assert (await _batch(app_session, agent.tenant_id, batch_id)).status == "running"


async def test_a_row_stays_withheld_for_what_any_try_of_it_read(
    app_session: AppSessionFactory,
) -> None:
    """Tried again by hand, stopped, and given back by the budget: the row
    counts every run it had, whatever became of it, and no other row's."""
    agent, member_id, batch_id = await _setup(app_session, 2)
    tenant = agent.tenant_id
    await _start(app_session, agent, batch_id)
    (first,) = await _runs(app_session, tenant)
    read = {"data_areas": ["odoo_mcp/primary:accounting"], "data_areas_unasked": True}
    await _end(app_session, first, state=RunState.FAILED, extra={"error": "owes 4711", **read})

    async def withheld() -> list[bool]:
        async with app_session(tenant) as db:
            batch = await db.get_one(m.AgentBatch, batch_id)
            rows = await _rows(app_session, tenant, batch_id, rehearsal=False)
            hidden = await _withheld_rows(db, batch, rows, member_id=member_id)
            return [row.id in hidden for row in rows]

    assert await withheld() == [True, False]
    async with app_session(tenant) as db:
        assert await retry_failed(db, await db.get_one(m.AgentBatch, batch_id)) == 1
    assert await withheld() == [True, False]
    other = (await _runs(app_session, tenant))[1]
    await _end(app_session, other, result={"Score": 1})
    rows = await _rows(app_session, tenant, batch_id, rehearsal=False)
    assert rows[0].status == "running" and rows[0].agent_run_id not in (None, first.id)
    async with app_session(tenant) as db:
        batch = await db.get_one(m.AgentBatch, batch_id)
        await driver.cancel(db, batch, member_id=member_id, principal=None)
    rows = await _rows(app_session, tenant, batch_id, rehearsal=False)
    assert [row.status for row in rows] == ["skipped", "done"]
    assert await withheld() == [True, False]


async def test_a_trial_rows_run_is_found_however_the_row_ended(
    app_session: AppSessionFactory,
) -> None:
    agent, member_id, batch_id = await _setup(app_session, 1)
    tenant = agent.tenant_id
    async with app_session(tenant) as db:
        batch = await db.get_one(m.AgentBatch, batch_id)
        await rehearse(db, batch=batch, agent=await db.get_one(m.Agent, agent.id))
    (trial,) = await _runs(app_session, tenant, "rehearsal")
    read = {"data_areas": ["odoo_mcp/primary:accounting"], "data_areas_unasked": True}
    await _end(app_session, trial, state=RunState.FAILED, extra={"error": "owes", **read})
    async with app_session(tenant) as db:
        # As a run enqueued a moment ago, not noted on its row yet.
        await db.execute(update(m.AgentBatchRow).values(agent_run_id=None))
    async with app_session(tenant) as db:
        batch = await db.get_one(m.AgentBatch, batch_id)
        rows = await _rows(app_session, tenant, batch_id, rehearsal=True)
        assert await _withheld_rows(db, batch, rows, member_id=member_id) == {rows[0].id}


async def test_a_long_batch_asks_no_more_than_a_short_one(app_session: AppSessionFactory) -> None:
    async def asked(count: int) -> int:
        agent, member_id, batch_id = await _setup(app_session, count)
        read = {"data_areas": ["odoo_mcp/primary:accounting"], "data_areas_unasked": True}
        async with app_session(agent.tenant_id) as db:
            for row in await db.scalars(select(m.AgentBatchRow)):
                row.status, row.error, row.runs_started = "skipped", "owes", 3
                db.add(
                    m.AgentRun(
                        tenant_id=agent.tenant_id,
                        agent_id=agent.id,
                        state="failed",
                        source="batch",
                        idempotency_key=f"batch:{batch_id}:{row.id}:2",
                        context=dict(read),
                    )
                )
        rows = await _rows(app_session, agent.tenant_id, batch_id, rehearsal=False)
        statements: list[str] = []
        async with app_session(agent.tenant_id) as db:
            batch = await db.get_one(m.AgentBatch, batch_id)
            connection = (await db.connection()).sync_connection
            assert connection is not None
            event.listen(
                connection, "before_cursor_execute", lambda *a: statements.append(str(a[2]))
            )
            hidden = await _withheld_rows(db, batch, rows, member_id=member_id)
        assert hidden == {row.id for row in rows}
        return len(statements)

    assert await asked(1000) == await asked(1)


async def test_rehearsal_then_ready_then_version_changed(app_session: AppSessionFactory) -> None:
    agent, _member_id, batch_id = await _setup(app_session, 5)
    async with app_session(agent.tenant_id) as db:
        batch = await db.get(m.AgentBatch, batch_id)
        live = await db.get(m.Agent, agent.id)
        assert batch is not None and live is not None
        await rehearse(db, batch=batch, agent=live)
    trial = await _rows(app_session, agent.tenant_id, batch_id, rehearsal=True)
    assert len(trial) == 3
    assert [r.input for r in trial] == [{"Company": f"Company {i}"} for i in range(3)]
    batch = await _batch(app_session, agent.tenant_id, batch_id)
    assert batch.status == "rehearsing"
    v1 = batch.agent_version_id
    assert v1 == agent.current_version_id

    for n in range(3):
        runs = await _runs(app_session, agent.tenant_id, "rehearsal")
        assert len(runs) == n + 1
        assert runs[-1].context["rehearsal"] == {"batch_row_id": str(trial[n].id)}
        await _end(app_session, runs[-1], result={"Score": n})
    assert (await _batch(app_session, agent.tenant_id, batch_id)).status == "ready"
    assert await _runs(app_session, agent.tenant_id) == []
    trial = await _rows(app_session, agent.tenant_id, batch_id, rehearsal=True)
    assert [r.status for r in trial] == ["done"] * 3

    async with app_session(agent.tenant_id) as db:
        live = await db.get(m.Agent, agent.id)
        assert live is not None
        live.mission = "Changed"
        await db.flush()
        v2 = await publish_version(db, live, origin="system")
    async with app_session(agent.tenant_id) as db:
        batch = await db.get(m.AgentBatch, batch_id)
        live = await db.get(m.Agent, agent.id)
        assert batch is not None and live is not None
        with pytest.raises(VersionChanged) as changed:
            await start(db, batch=batch, agent=live)
        assert changed.value.rehearsed_version_id == v1
        assert changed.value.current_version_id == v2.id
    async with app_session(agent.tenant_id) as db:
        batch = await db.get(m.AgentBatch, batch_id)
        live = await db.get(m.Agent, agent.id)
        assert batch is not None and live is not None
        await start(db, batch=batch, agent=live, keep_rehearsed_version=True)
    (run,) = await _runs(app_session, agent.tenant_id)
    assert run.agent_version_id == v1


async def test_unpublished_and_foreign_runtime_refuse(app_session: AppSessionFactory) -> None:
    agent, _member_id, batch_id = await _setup(app_session, 2)
    async with app_session(agent.tenant_id) as db:
        batch = await db.get(m.AgentBatch, batch_id)
        live = await db.get(m.Agent, agent.id)
        assert batch is not None and live is not None
        live.current_version_id = None
        with pytest.raises(BatchUnavailable) as unpublished:
            await start(db, batch=batch, agent=live)
        assert unpublished.value.reason == "unpublished"
        await db.rollback()
    async with app_session(agent.tenant_id) as db:
        batch = await db.get(m.AgentBatch, batch_id)
        live = await db.get(m.Agent, agent.id)
        assert batch is not None and live is not None
        live.runtime_ref = "plugin:acme"
        with pytest.raises(BatchUnavailable) as foreign:
            await rehearse(db, batch=batch, agent=live)
        assert foreign.value.reason == "runtime"
        await db.rollback()
    assert await _runs(app_session, agent.tenant_id) == []
    assert (await _batch(app_session, agent.tenant_id, batch_id)).status == "draft"


async def test_a_row_never_runs_without_a_frozen_version(app_session: AppSessionFactory) -> None:
    """Every row runs the version the batch was frozen to; a batch that lost
    it fails rather than running whatever is current."""
    agent, _member_id, batch_id = await _setup(app_session, 2)
    await _start(app_session, agent, batch_id)
    async with app_session(agent.tenant_id) as db:
        await db.execute(
            update(m.AgentBatch).where(m.AgentBatch.id == batch_id).values(agent_version_id=None)
        )
    await _end(app_session, (await _runs(app_session, agent.tenant_id))[0], result={"Score": 1})

    assert len(await _runs(app_session, agent.tenant_id)) == 1
    rows = await _rows(app_session, agent.tenant_id, batch_id, rehearsal=False)
    assert [r.status for r in rows] == ["done", "failed"]
    assert rows[1].error == "batch has no frozen version"
    batch = await _batch(app_session, agent.tenant_id, batch_id)
    assert batch.status == "failed"
    assert batch.error == "batch has no frozen version"
    (note,) = await _notifications(app_session, agent.tenant_id, "batch.finished")
    assert note.title == {"en": "Batch 'Leads Q1' failed", "de": "Batch ‚Leads Q1‘ fehlgeschlagen"}  # noqa: RUF001


async def test_sweep_recovers_a_missed_hook_and_a_stall(app_session: AppSessionFactory) -> None:
    # A run that ended with nobody recording it.
    agent, _member_id, missed_id = await _setup(app_session, 2)
    await _start(app_session, agent, missed_id)
    (missed,) = await _runs(app_session, agent.tenant_id)
    await _end(app_session, missed, result={"Score": 1}, record=False)
    async with app_session(agent.tenant_id) as db:
        await sweep_batches(db)
    rows = await _rows(app_session, agent.tenant_id, missed_id, rehearsal=False)
    assert [r.status for r in rows] == ["done", "running"]

    # A row whose run vanished, with no progress for 31 minutes; and a row
    # waiting on a person for two hours.
    stalled_agent, _m, stalled_id = await _setup(app_session, 3)
    await _start(app_session, stalled_agent, stalled_id)
    (waiter,) = await _runs(app_session, stalled_agent.tenant_id)
    await _end(app_session, waiter, state=RunState.WAITING_FOR_INPUT)
    now = dt.datetime.now(dt.UTC)
    async with app_session(stalled_agent.tenant_id) as db:
        await db.execute(
            update(m.AgentBatchRow)
            .where(m.AgentBatchRow.batch_id == stalled_id, m.AgentBatchRow.row_index == 1)
            .values(agent_run_id=uuid.uuid4(), updated_at=now - dt.timedelta(minutes=31))
        )
        await db.execute(
            update(m.AgentBatchRow)
            .where(m.AgentBatchRow.batch_id == stalled_id, m.AgentBatchRow.row_index != 1)
            .values(updated_at=now - dt.timedelta(hours=2))
        )
    async with app_session(stalled_agent.tenant_id) as db:
        await sweep_batches(db)
    rows = await _rows(app_session, stalled_agent.tenant_id, stalled_id, rehearsal=False)
    assert [r.status for r in rows] == ["waiting", "failed", "running"]
    assert rows[1].error == driver.STALLED
    assert len(await _runs(app_session, stalled_agent.tenant_id)) == 3

    # A fresh stall-free row is left alone.
    async with app_session(stalled_agent.tenant_id) as db:
        await sweep_batches(db)
    rows = await _rows(app_session, stalled_agent.tenant_id, stalled_id, rehearsal=False)
    assert [r.status for r in rows] == ["waiting", "failed", "running"]


async def test_failed_run_without_an_error_keeps_its_output_as_the_row_error(
    app_session: AppSessionFactory,
) -> None:
    """A run the engine ended `failed` says why in its output, not in an
    `error`: the row (and its export's Error column) says the same, not
    just "failed"."""
    agent, _member_id, batch_id = await _setup(app_session, 2)
    await _start(app_session, agent, batch_id)
    (first,) = await _runs(app_session, agent.tenant_id)
    await _end(
        app_session, first, state=RunState.FAILED, output="Auto model router misconfigured: x"
    )
    rows = await _rows(app_session, agent.tenant_id, batch_id, rehearsal=False)
    assert (rows[0].status, rows[0].error) == ("failed", "Auto model router misconfigured: x")


async def test_one_notification_per_batch(app_session: AppSessionFactory) -> None:
    agent, member_id, batch_id = await _setup(app_session, 3)
    await _start(app_session, agent, batch_id)
    await _end(app_session, (await _runs(app_session, agent.tenant_id))[-1], output="no")
    await _end(
        app_session,
        (await _runs(app_session, agent.tenant_id))[-1],
        state=RunState.FAILED,
        extra={"error": "boom"},
    )
    await _end(app_session, (await _runs(app_session, agent.tenant_id))[-1], result={"Score": 1})
    # Recording again after the end changes nothing.
    async with app_session(agent.tenant_id) as db:
        await sweep_batches(db)

    assert (await _batch(app_session, agent.tenant_id, batch_id)).status == "completed"
    (note,) = await _notifications(app_session, agent.tenant_id, "batch.finished")
    assert note.member_id == member_id
    assert note.subject_id == batch_id
    assert note.title == {"en": "Batch 'Leads Q1' finished", "de": "Batch ‚Leads Q1‘ beendet"}  # noqa: RUF001
    assert note.body == {
        "en": "1 done, 2 failed, 0 skipped",
        "de": "1 erledigt, 2 fehlgeschlagen, 0 übersprungen",
    }
    assert note.link == f"/agents/{agent.id}?tab=batch&batchId={batch_id}"
    assert await _notifications(app_session, agent.tenant_id, "run.failed") == []
    async with app_session(agent.tenant_id) as db:
        count = await db.scalar(select(func.count(m.MemberNotification.id)))
    assert count == 1


async def test_a_batch_run_ending_schedules_its_recording(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The run-end hook: a batch row's run that ends or starts waiting asks
    the driver to record it once the transition is committed."""
    from oc8.runtime.repository import RunRepository

    scheduled: list[uuid.UUID] = []
    monkeypatch.setattr(
        driver, "schedule_record", lambda *, tenant_id, run_id: scheduled.append(run_id)
    )
    agent, _member_id, batch_id = await _setup(app_session, 1)
    await _start(app_session, agent, batch_id)
    (run,) = await _runs(app_session, agent.tenant_id)
    async with app_session(agent.tenant_id) as db:
        live = await db.get(m.AgentRun, run.id)
        assert live is not None
        repo = RunRepository(db)
        await repo.transition(live, RunState.RUNNING)
        await db.commit()
        assert scheduled == []
        await db.execute(
            text("SELECT set_config('app.tenant_id', :t, true)"), {"t": str(agent.tenant_id)}
        )
        await repo.transition(live, RunState.WAITING_FOR_INPUT)
        assert scheduled == []
        await db.commit()
        assert scheduled == [run.id]
    plain = await _make_agent(app_session)
    async with app_session(plain.tenant_id) as db:
        other = m.AgentRun(
            tenant_id=plain.tenant_id, agent_id=plain.id, state="running", context={}
        )
        db.add(other)
        await db.flush()
        await RunRepository(db).transition(other, RunState.DONE)
        await db.commit()
    assert scheduled == [run.id]


async def test_an_inactive_organisation_pauses_the_batch_and_keeps_the_ended_row(
    app_session: AppSessionFactory,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Starting the next row is refused while the organisation may not run:
    the row that just ended stays recorded, the next one goes back as it was
    and the batch pauses with the reason, instead of failing every tick."""
    agent, _member_id, batch_id = await _setup(app_session, 3)
    await _start(app_session, agent, batch_id)
    (run,) = await _runs(app_session, agent.tenant_id)

    async def inactive(_tenant_id: uuid.UUID) -> bool:
        return False

    monkeypatch.setattr("oc8.runtime.intake.tenant_may_run", inactive)
    await _end(app_session, run, result={"Score": 4})

    rows = await _rows(app_session, agent.tenant_id, batch_id, rehearsal=False)
    assert [r.status for r in rows] == ["done", "queued", "queued"]
    assert rows[0].result == {"Score": 4}
    assert [r.attempts for r in rows] == [1, 0, 0]
    batch = await _batch(app_session, agent.tenant_id, batch_id)
    assert (batch.status, batch.pause_reason) == ("paused", driver.TENANT_INACTIVE)
    with caplog.at_level("WARNING", logger="oc8.batches.driver"):
        async with app_session(agent.tenant_id) as db:
            await sweep_batches(db)
    assert caplog.records == []
    assert len(await _runs(app_session, agent.tenant_id)) == 1

    # Resuming while still inactive pauses again; once it may run, it runs.
    async with app_session(agent.tenant_id) as db:
        live = await db.get(m.AgentBatch, batch_id)
        assert live is not None
        await resume(db, live)
    batch = await _batch(app_session, agent.tenant_id, batch_id)
    assert (batch.status, batch.pause_reason) == ("paused", driver.TENANT_INACTIVE)
    monkeypatch.undo()
    async with app_session(agent.tenant_id) as db:
        live = await db.get(m.AgentBatch, batch_id)
        assert live is not None
        await resume(db, live)
    rows = await _rows(app_session, agent.tenant_id, batch_id, rehearsal=False)
    assert [r.status for r in rows] == ["done", "running", "queued"]
    assert rows[1].attempts == 1


async def test_a_row_that_cannot_start_fails_alone(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    agent, _member_id, batch_id = await _setup(app_session, 3)
    await _start(app_session, agent, batch_id)
    (run,) = await _runs(app_session, agent.tenant_id)
    real = driver.enqueue_run
    calls = 0

    async def flaky(*a: Any, **k: Any) -> Any:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise RuntimeError("queue unavailable")
        return await real(*a, **k)

    monkeypatch.setattr(driver, "enqueue_run", flaky)
    await _end(app_session, run, result={"Score": 4})

    rows = await _rows(app_session, agent.tenant_id, batch_id, rehearsal=False)
    assert [r.status for r in rows] == ["done", "failed", "running"]
    assert rows[1].error == "Could not start the row: RuntimeError"
    assert rows[0].result == {"Score": 4}
    assert len(await _runs(app_session, agent.tenant_id)) == 2
    assert (await _batch(app_session, agent.tenant_id, batch_id)).status == "running"


async def _set_agent(app_session: AppSessionFactory, agent: m.Agent, **values: Any) -> None:
    async with app_session(agent.tenant_id) as db:
        await db.execute(update(m.Agent).where(m.Agent.id == agent.id).values(**values))


async def _resume(app_session: AppSessionFactory, tenant: uuid.UUID, batch_id: uuid.UUID) -> None:
    async with app_session(tenant) as db:
        live = await db.get(m.AgentBatch, batch_id)
        assert live is not None
        await resume(db, live)


_BUDGET_PAUSED: dict[str, Any] = {"status": "paused", "pause_reason": "budget"}
_UNPAUSED: dict[str, Any] = {"status": "idle", "pause_reason": None}


async def test_a_budget_paused_agent_pauses_the_batch(app_session: AppSessionFactory) -> None:
    """Every row started on an agent paused for its budget would only park on
    the budget stop: the batch pauses instead, and resuming while the agent is
    still paused pauses it again."""
    agent, _member_id, batch_id = await _setup(app_session, 3)
    await _start(app_session, agent, batch_id)
    (run,) = await _runs(app_session, agent.tenant_id)
    await _set_agent(app_session, agent, **_BUDGET_PAUSED)
    await _end(app_session, run, result={"Score": 4})

    rows = await _rows(app_session, agent.tenant_id, batch_id, rehearsal=False)
    assert [r.status for r in rows] == ["done", "queued", "queued"]
    batch = await _batch(app_session, agent.tenant_id, batch_id)
    assert (batch.status, batch.pause_reason) == ("paused", driver.AGENT_PAUSED)
    assert len(await _runs(app_session, agent.tenant_id)) == 1

    await _resume(app_session, agent.tenant_id, batch_id)
    batch = await _batch(app_session, agent.tenant_id, batch_id)
    assert (batch.status, batch.pause_reason) == ("paused", driver.AGENT_PAUSED)
    assert len(await _runs(app_session, agent.tenant_id)) == 1

    await _set_agent(app_session, agent, **_UNPAUSED)
    await _resume(app_session, agent.tenant_id, batch_id)
    rows = await _rows(app_session, agent.tenant_id, batch_id, rehearsal=False)
    assert [r.status for r in rows] == ["done", "running", "queued"]


async def _stop_by_the_budget(
    app_session: AppSessionFactory, agent: m.Agent, run: m.AgentRun, *, tokens: int = 0
) -> None:
    """Park `run` as the engine's hard budget stop does: its task is marked
    `budget_exceeded` and the run waits for approval."""
    async with app_session(agent.tenant_id) as db:
        task = m.Task(
            tenant_id=agent.tenant_id,
            department_id=agent.department_id,
            assigned_agent_id=agent.id,
            title="Rate",
            state="budget_exceeded",
        )
        db.add(task)
        await db.flush()
        await db.execute(update(m.AgentRun).where(m.AgentRun.id == run.id).values(task_id=task.id))
    await _end(app_session, run, state=RunState.WAITING_FOR_APPROVAL, tokens=tokens)


async def test_a_row_stopped_by_the_budget_goes_back_to_the_queue(
    app_session: AppSessionFactory,
) -> None:
    """A hard budget stop parks the run as waiting for approval, and nothing
    ever wakes it: the row must not be set aside as waiting. Its run is
    cancelled, the row queued again, and the batch pauses."""
    agent, _member_id, batch_id = await _setup(app_session, 3)
    await _start(app_session, agent, batch_id)
    (run,) = await _runs(app_session, agent.tenant_id)
    await _stop_by_the_budget(app_session, agent, run)

    rows = await _rows(app_session, agent.tenant_id, batch_id, rehearsal=False)
    assert [r.status for r in rows] == ["queued", "queued", "queued"]
    batch = await _batch(app_session, agent.tenant_id, batch_id)
    assert (batch.status, batch.pause_reason) == ("paused", driver.AGENT_PAUSED)
    async with app_session(agent.tenant_id) as db:
        cancelled = await db.scalar(
            select(func.count())
            .select_from(m.RunCancellation)
            .where(m.RunCancellation.run_id == run.id)
        )
    assert cancelled == 1
    assert len(await _runs(app_session, agent.tenant_id)) == 1

    # Once the agent may run again, the row starts over on a fresh run.
    await _set_agent(app_session, agent, **_UNPAUSED)
    await _resume(app_session, agent.tenant_id, batch_id)
    rows = await _rows(app_session, agent.tenant_id, batch_id, rehearsal=False)
    assert [r.status for r in rows] == ["running", "queued", "queued"]
    runs = await _runs(app_session, agent.tenant_id)
    assert len(runs) == 2
    assert runs[1].id != run.id


async def test_a_budget_stop_costs_no_attempt_but_counts_its_tokens(
    app_session: AppSessionFactory,
) -> None:
    """A row the budget stopped goes back without using one of its attempts,
    and the tokens its run used count like those of any other ending. Its
    next run still gets a key of its own: the stopped run, recorded late,
    is not taken for the new one."""
    agent, _member_id, batch_id = await _setup(app_session, 2)
    await _start(app_session, agent, batch_id)
    (stopped,) = await _runs(app_session, agent.tenant_id)
    await _stop_by_the_budget(app_session, agent, stopped, tokens=7)

    rows = await _rows(app_session, agent.tenant_id, batch_id, rehearsal=False)
    assert (rows[0].status, rows[0].attempts, rows[0].tokens) == ("queued", 0, 7)
    async with app_session(agent.tenant_id) as db:
        assert await driver.tokens_used(db, batch_id) == 7

    await _set_agent(app_session, agent, **_UNPAUSED)
    await _resume(app_session, agent.tenant_id, batch_id)
    runs = await _runs(app_session, agent.tenant_id)
    assert len(runs) == 2
    fresh = runs[1]
    assert fresh.id != stopped.id
    assert fresh.idempotency_key == f"batch:{batch_id}:{rows[0].id}:2"
    rows = await _rows(app_session, agent.tenant_id, batch_id, rehearsal=False)
    assert (rows[0].status, rows[0].attempts, rows[0].agent_run_id) == ("running", 1, fresh.id)

    # The stopped run ends (its cancel honoured) and is recorded late: the
    # row keeps its new run.
    await _end(
        app_session,
        stopped,
        state=RunState.INTERRUPTED,
        tokens=0,
        extra={"cancellation_kind": "operator_interrupted"},
    )
    rows = await _rows(app_session, agent.tenant_id, batch_id, rehearsal=False)
    assert (rows[0].status, rows[0].agent_run_id, rows[0].tokens) == ("running", fresh.id, 7)

    # The same before the row learnt its new run's id (a crash in between):
    # neither a late record of the stopped run nor the sweep over unstamped
    # rows takes the `:1` run for it; the sweep stamps the `:2` one.
    async with app_session(agent.tenant_id) as db:
        await db.execute(
            update(m.AgentBatchRow)
            .where(m.AgentBatchRow.id == rows[0].id)
            .values(agent_run_id=None)
        )
    async with app_session(agent.tenant_id) as db:
        await record_run(db, stopped.id)
    rows = await _rows(app_session, agent.tenant_id, batch_id, rehearsal=False)
    assert (rows[0].status, rows[0].agent_run_id, rows[0].attempts) == ("running", None, 1)
    async with app_session(agent.tenant_id) as db:
        await sweep_batches(db)
    rows = await _rows(app_session, agent.tenant_id, batch_id, rehearsal=False)
    assert (rows[0].status, rows[0].agent_run_id, rows[0].tokens) == ("running", fresh.id, 7)
    assert len(await _runs(app_session, agent.tenant_id)) == 2

    await _end(app_session, fresh, result={"Score": 3}, tokens=10)
    rows = await _rows(app_session, agent.tenant_id, batch_id, rehearsal=False)
    assert (rows[0].status, rows[0].attempts, rows[0].tokens) == ("done", 1, 17)


async def test_a_budget_stop_in_a_rehearsal_fails_the_trial_rows_left(
    app_session: AppSessionFactory,
) -> None:
    """Once the budget stopped one trial row, every trial row still queued
    would only be stopped too: they fail with the budget's reason, and no
    further trial run starts."""
    agent, _member_id, batch_id = await _setup(app_session, 5)
    async with app_session(agent.tenant_id) as db:
        batch = await db.get(m.AgentBatch, batch_id)
        live = await db.get(m.Agent, agent.id)
        assert batch is not None and live is not None
        await rehearse(db, batch=batch, agent=live)
    (trial_run,) = await _runs(app_session, agent.tenant_id, "rehearsal")
    await _set_agent(app_session, agent, **_BUDGET_PAUSED)
    await _stop_by_the_budget(app_session, agent, trial_run)

    trial = await _rows(app_session, agent.tenant_id, batch_id, rehearsal=True)
    assert [r.status for r in trial] == ["failed"] * 3
    assert {r.error for r in trial} == {driver.BUDGET_STOPPED}
    assert [r.attempts for r in trial] == [1, 0, 0]
    assert len(await _runs(app_session, agent.tenant_id, "rehearsal")) == 1
    assert (await _batch(app_session, agent.tenant_id, batch_id)).status == "ready"


async def test_a_run_a_budget_hard_stop_cancelled_puts_its_row_back(
    app_session: AppSessionFactory,
) -> None:
    """Another agent's budget breach freezes the scope and cancels its queued
    runs, the row's run among them before it was claimed. That is the
    budget, not the row: the row goes back without using an attempt and the
    batch pauses for the agent, instead of failing the row."""
    from oc8.metering import trigger_budget_hard_stop

    agent, _member_id, batch_id = await _setup(app_session, 2)
    await _start(app_session, agent, batch_id)
    (run,) = await _runs(app_session, agent.tenant_id)
    async with app_session(agent.tenant_id) as db:
        other = m.Agent(
            tenant_id=agent.tenant_id, department_id=agent.department_id, name="Spender"
        )
        db.add(other)
        await db.flush()
        await trigger_budget_hard_stop(db, tenant_id=agent.tenant_id, breaching_agent=other)
        kind = await db.scalar(
            select(m.RunCancellation.cancellation_kind).where(m.RunCancellation.run_id == run.id)
        )
    assert kind == "budget_hard_stop"
    # The worker's before-start check ends it with the kind.
    await _end(
        app_session,
        run,
        state=RunState.INTERRUPTED,
        tokens=0,
        extra={"cancellation_kind": "budget_hard_stop"},
    )

    rows = await _rows(app_session, agent.tenant_id, batch_id, rehearsal=False)
    assert [(r.status, r.attempts, r.error) for r in rows] == [
        ("queued", 0, None),
        ("queued", 0, None),
    ]
    batch = await _batch(app_session, agent.tenant_id, batch_id)
    assert (batch.status, batch.pause_reason) == ("paused", driver.AGENT_PAUSED)
    assert len(await _runs(app_session, agent.tenant_id)) == 1
    assert await _notifications(app_session, agent.tenant_id, "batch.finished") == []

    await _set_agent(app_session, agent, **_UNPAUSED)
    await _resume(app_session, agent.tenant_id, batch_id)
    runs = await _runs(app_session, agent.tenant_id)
    assert len(runs) == 2
    rows = await _rows(app_session, agent.tenant_id, batch_id, rehearsal=False)
    assert (rows[0].status, rows[0].attempts, rows[0].agent_run_id) == ("running", 1, runs[1].id)
    assert runs[1].idempotency_key == f"batch:{batch_id}:{rows[0].id}:2"


async def test_a_run_that_finished_despite_a_hard_stop_keeps_its_result(
    app_session: AppSessionFactory,
) -> None:
    """The hard stop picks the queued runs without a lock and writes their
    cancellation afterwards: a worker can claim the run in between and
    finish it. A run that ended DONE keeps its row's result, cancellation
    row or not; only one interrupted for the hard stop goes back."""
    agent, _member_id, batch_id = await _setup(app_session, 2)
    await _start(app_session, agent, batch_id)
    (run,) = await _runs(app_session, agent.tenant_id)
    async with app_session(agent.tenant_id) as db:
        db.add(
            m.RunCancellation(
                tenant_id=agent.tenant_id,
                run_id=run.id,
                requested_at=dt.datetime.now(dt.UTC),
                cancellation_kind="budget_hard_stop",
            )
        )
    await _end(app_session, run, result={"Score": 5})

    rows = await _rows(app_session, agent.tenant_id, batch_id, rehearsal=False)
    assert (rows[0].status, rows[0].result, rows[0].attempts) == ("done", {"Score": 5}, 1)
    assert rows[1].status == "running"


@pytest.mark.parametrize("stop", ["parked", "hard_stop"])
async def test_a_resumed_row_the_budget_stops_fails(
    app_session: AppSessionFactory, stop: str
) -> None:
    """Only a fresh start gets its attempt back: a waiting row whose approval
    was decided and whose resumed run the budget then stopped fails, as any
    ended run of a waiting row does, rather than starting over."""
    agent, _member_id, batch_id = await _setup(app_session, 2)
    await _start(app_session, agent, batch_id)
    (run,) = await _runs(app_session, agent.tenant_id)
    await _end(app_session, run, state=RunState.WAITING_FOR_APPROVAL)
    rows = await _rows(app_session, agent.tenant_id, batch_id, rehearsal=False)
    assert rows[0].status == "waiting"
    if stop == "parked":
        await _stop_by_the_budget(app_session, agent, run)
    else:
        async with app_session(agent.tenant_id) as db:
            db.add(
                m.RunCancellation(
                    tenant_id=agent.tenant_id,
                    run_id=run.id,
                    requested_at=dt.datetime.now(dt.UTC),
                    cancellation_kind="budget_hard_stop",
                )
            )
        await _end(
            app_session,
            run,
            state=RunState.INTERRUPTED,
            tokens=0,
            extra={"cancellation_kind": "budget_hard_stop"},
        )

    rows = await _rows(app_session, agent.tenant_id, batch_id, rehearsal=False)
    assert (rows[0].status, rows[0].attempts) == ("failed", 1)
    runs = await _runs(app_session, agent.tenant_id)
    assert run.id in {r.id for r in runs}
    assert len(runs) == 2  # only row 1's run started meanwhile


async def test_a_real_approval_wait_survives_a_budget_paused_agent(
    app_session: AppSessionFactory,
) -> None:
    """An agent paused for its budget does not make every approval wait a
    budget stop: a row waiting for a person's decision stays waiting, its run
    is not cancelled and its approval card stays open."""
    agent, _member_id, batch_id = await _setup(app_session, 2)
    await _start(app_session, agent, batch_id)
    (run,) = await _runs(app_session, agent.tenant_id)
    async with app_session(agent.tenant_id) as db:
        task = m.Task(
            tenant_id=agent.tenant_id,
            department_id=agent.department_id,
            assigned_agent_id=agent.id,
            title="Rate",
            state="waiting_for_approval",
        )
        db.add(task)
        await db.flush()
        await db.execute(update(m.AgentRun).where(m.AgentRun.id == run.id).values(task_id=task.id))
        card = m.ApprovalRequest(
            tenant_id=agent.tenant_id,
            agent_id=agent.id,
            task_id=task.id,
            action_type="tool_send",
            status="pending",
            payload={"tool": "send_mail", "arguments": {}, "run_id": str(run.id)},
        )
        db.add(card)
        await db.flush()
        card_id = card.id
    await _set_agent(app_session, agent, **_BUDGET_PAUSED)
    await _end(app_session, run, state=RunState.WAITING_FOR_APPROVAL, tokens=0)

    rows = await _rows(app_session, agent.tenant_id, batch_id, rehearsal=False)
    assert rows[0].status == "waiting"
    assert rows[0].agent_run_id == run.id
    async with app_session(agent.tenant_id) as db:
        parked = await db.get(m.AgentRun, run.id)
        assert parked is not None
        assert parked.state == RunState.WAITING_FOR_APPROVAL.value
        live_card = await db.get(m.ApprovalRequest, card_id)
        assert live_card is not None
        assert live_card.status == "pending"
        cancelled = await db.scalar(
            select(func.count())
            .select_from(m.RunCancellation)
            .where(m.RunCancellation.run_id == run.id)
        )
    assert cancelled == 0
    # The next row does not start on a budget-paused agent: the batch pauses.
    batch = await _batch(app_session, agent.tenant_id, batch_id)
    assert (batch.status, batch.pause_reason) == ("paused", driver.AGENT_PAUSED)
    assert rows[1].status == "queued"


async def test_an_archived_agent_fails_the_batch(app_session: AppSessionFactory) -> None:
    agent, _member_id, batch_id = await _setup(app_session, 3)
    await _start(app_session, agent, batch_id)
    (run,) = await _runs(app_session, agent.tenant_id)
    async with app_session(agent.tenant_id) as db:
        await db.execute(
            update(m.Agent).where(m.Agent.id == agent.id).values(deleted_at=func.now())
        )
    await _end(app_session, run, result={"Score": 4})

    rows = await _rows(app_session, agent.tenant_id, batch_id, rehearsal=False)
    assert [r.status for r in rows] == ["done", "skipped", "skipped"]
    batch = await _batch(app_session, agent.tenant_id, batch_id)
    assert batch.status == "failed"
    assert batch.error == driver.AGENT_ARCHIVED
    assert len(await _runs(app_session, agent.tenant_id)) == 1
    assert len(await _notifications(app_session, agent.tenant_id, "batch.finished")) == 1


async def test_an_archived_agent_ends_a_batch_with_only_waiting_rows(
    app_session: AppSessionFactory,
) -> None:
    """No queued row is left to notice the archive: housekeeping ends the
    batch all the same. The waiting runs are cancelled (a question closed,
    an approval wait woken), their rows skipped, and the creator hears once."""
    agent, _member_id, batch_id = await _setup(app_session, 2)
    await _start(app_session, agent, batch_id)
    (asking,) = await _runs(app_session, agent.tenant_id)
    async with app_session(agent.tenant_id) as db:
        db.add(
            m.Clarification(
                tenant_id=agent.tenant_id,
                run_id=asking.id,
                agent_id=agent.id,
                question="Which Acme?",
                status="open",
            )
        )
    await _end(app_session, asking, state=RunState.WAITING_FOR_INPUT)
    approving = (await _runs(app_session, agent.tenant_id))[-1]
    await _end(app_session, approving, state=RunState.WAITING_FOR_APPROVAL)
    rows = await _rows(app_session, agent.tenant_id, batch_id, rehearsal=False)
    assert [r.status for r in rows] == ["waiting", "waiting"]

    async with app_session(agent.tenant_id) as db:
        await db.execute(
            update(m.Agent).where(m.Agent.id == agent.id).values(deleted_at=func.now())
        )
    async with app_session(agent.tenant_id) as db:
        await sweep_batches(db)

    rows = await _rows(app_session, agent.tenant_id, batch_id, rehearsal=False)
    assert [r.status for r in rows] == ["skipped", "skipped"]
    batch = await _batch(app_session, agent.tenant_id, batch_id)
    assert (batch.status, batch.error) == ("failed", driver.AGENT_ARCHIVED)
    async with app_session(agent.tenant_id) as db:
        kinds = dict(
            (
                await db.execute(
                    select(m.RunCancellation.run_id, m.RunCancellation.cancellation_kind)
                )
            ).all()
        )
        assert kinds == {asking.id: "agent_archived", approving.id: "agent_archived"}
        states = {r.id: r.state for r in (await db.execute(select(m.AgentRun))).scalars().all()}
        assert states == {asking.id: "queued", approving.id: "queued"}
        clar = (await db.execute(select(m.Clarification))).scalar_one()
        assert clar.status == "answered"
    assert len(await _notifications(app_session, agent.tenant_id, "batch.finished")) == 1

    # The woken runs end at pickup; recording them changes nothing.
    for run in (asking, approving):
        await _end(app_session, run, state=RunState.INTERRUPTED, tokens=0)
    rows = await _rows(app_session, agent.tenant_id, batch_id, rehearsal=False)
    assert [r.status for r in rows] == ["skipped", "skipped"]
    assert len(await _notifications(app_session, agent.tenant_id, "batch.finished")) == 1


async def test_the_sweep_ends_a_paused_batch_of_an_archived_agent(
    app_session: AppSessionFactory,
) -> None:
    """An agent archived before archiving ended its batches leaves a paused
    batch nothing would ever resume: housekeeping fails it."""
    agent, _member_id, batch_id = await _setup(app_session, 2)
    await _start(app_session, agent, batch_id)
    async with app_session(agent.tenant_id) as db:
        live = await db.get(m.AgentBatch, batch_id)
        assert live is not None
        await pause(db, live)
    (run,) = await _runs(app_session, agent.tenant_id)
    await _end(app_session, run, result={"Score": 1})
    async with app_session(agent.tenant_id) as db:
        await db.execute(
            update(m.Agent).where(m.Agent.id == agent.id).values(deleted_at=func.now())
        )
    async with app_session(agent.tenant_id) as db:
        await sweep_batches(db)

    rows = await _rows(app_session, agent.tenant_id, batch_id, rehearsal=False)
    assert [r.status for r in rows] == ["done", "skipped"]
    batch = await _batch(app_session, agent.tenant_id, batch_id)
    assert (batch.status, batch.error, batch.pause_reason) == (
        "failed",
        driver.AGENT_ARCHIVED,
        None,
    )
    assert len(await _notifications(app_session, agent.tenant_id, "batch.finished")) == 1


async def test_archiving_the_agent_ends_its_batches_at_once(
    app_session: AppSessionFactory,
) -> None:
    """`retire_agent` ends the agent's started batches in its own
    transaction, even when every row left waits for a person: failed, with
    the archived reason, and one notification."""
    from oc8.agents.retire import retire_agent

    agent, _member_id, batch_id = await _setup(app_session, 1)
    await _start(app_session, agent, batch_id)
    (run,) = await _runs(app_session, agent.tenant_id)
    await _end(app_session, run, state=RunState.WAITING_FOR_APPROVAL)
    async with app_session(agent.tenant_id) as db:
        await db.execute(
            update(m.Agent).where(m.Agent.id == agent.id).values(deleted_at=func.now())
        )
        await retire_agent(db, agent_id=agent.id, hard_delete=False, principal=None)

    (row,) = await _rows(app_session, agent.tenant_id, batch_id, rehearsal=False)
    assert row.status == "skipped"
    batch = await _batch(app_session, agent.tenant_id, batch_id)
    assert (batch.status, batch.error) == ("failed", driver.AGENT_ARCHIVED)
    async with app_session(agent.tenant_id) as db:
        cancels = await db.scalar(
            select(func.count())
            .select_from(m.AuditEvent)
            .where(m.AuditEvent.action == "run.cancel")
        )
    assert cancels == 1
    assert len(await _notifications(app_session, agent.tenant_id, "batch.finished")) == 1

    await _end(app_session, run, state=RunState.INTERRUPTED, tokens=0)
    batch = await _batch(app_session, agent.tenant_id, batch_id)
    assert (batch.status, batch.error) == ("failed", driver.AGENT_ARCHIVED)
    assert len(await _notifications(app_session, agent.tenant_id, "batch.finished")) == 1


async def test_a_removed_creator_ends_the_batch(app_session: AppSessionFactory) -> None:
    """A soft-deleted member is no longer a member: no row runs as them."""
    agent, member_id, batch_id = await _setup(app_session, 3)
    await _start(app_session, agent, batch_id)
    (run,) = await _runs(app_session, agent.tenant_id)
    async with app_session(agent.tenant_id) as db:
        await db.execute(
            update(m.OrgMember).where(m.OrgMember.id == member_id).values(deleted_at=func.now())
        )
    await _end(app_session, run, result={"Score": 4})

    rows = await _rows(app_session, agent.tenant_id, batch_id, rehearsal=False)
    assert [r.status for r in rows][:2] == ["done", "failed"]
    assert rows[1].error == driver.NO_CREATOR
    batch = await _batch(app_session, agent.tenant_id, batch_id)
    assert (batch.status, batch.error) == ("failed", driver.NO_CREATOR)
    assert len(await _runs(app_session, agent.tenant_id)) == 1


async def test_offboarding_the_creator_cancels_their_open_batches(
    app_session: AppSessionFactory,
) -> None:
    """Every row acts as its batch's creator: once they leave, nothing more
    of their batches runs. In the offboarding's own transaction."""
    from oc8.copilot.profile import offboard_member

    agent, member_id, batch_id = await _setup(app_session, 3)
    await _start(app_session, agent, batch_id)
    (run,) = await _runs(app_session, agent.tenant_id)
    async with app_session(agent.tenant_id) as db:
        ended = m.AgentBatch(
            tenant_id=agent.tenant_id,
            agent_id=agent.id,
            created_by=member_id,
            name="Old",
            status="completed",
            columns=["Company"],
            result_columns=[],
            token_cap=1,
            source_key="k",
            source_filename="old.csv",
            source_content_type="text/csv",
        )
        db.add(ended)
        await db.flush()
        ended_id = ended.id
    async with app_session(agent.tenant_id) as db:
        await offboard_member(db, tenant_id=agent.tenant_id, member_id=member_id)
        # Nothing committed yet: the caller's soft delete goes with it.
        assert db.in_transaction()

    batch = await _batch(app_session, agent.tenant_id, batch_id)
    assert (batch.status, batch.cancelled_by) == ("cancelled", member_id)
    rows = await _rows(app_session, agent.tenant_id, batch_id, rehearsal=False)
    assert [r.status for r in rows] == ["skipped", "skipped", "skipped"]
    assert (await _batch(app_session, agent.tenant_id, ended_id)).status == "completed"
    async with app_session(agent.tenant_id) as db:
        cancelled = await db.scalar(
            select(func.count())
            .select_from(m.RunCancellation)
            .where(m.RunCancellation.run_id == run.id)
        )
    assert cancelled == 1
    assert await _notifications(app_session, agent.tenant_id, "batch.finished") == []


async def test_a_flow_hears_of_its_batchs_end_once_it_is_committed(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Not at a savepoint's release: the batch has not ended yet for the
    flow's own session. Nor ever after a rollback."""
    told: list[uuid.UUID] = []
    monkeypatch.setattr(
        "oc8.collab.flow_for_each_stage.schedule_batch_end",
        lambda *, tenant_id, batch_id: told.append(batch_id),
    )
    batch = m.AgentBatch(id=uuid.uuid4(), tenant_id=uuid.uuid4())
    for commits in (True, False):
        told.clear()
        async with app_session(batch.tenant_id) as db:
            driver._tell_flow_after_commit(db, batch)
            async with db.begin_nested():
                pass
            assert told == []
            if not commits:
                await db.rollback()
            await db.commit()
            await db.execute(text("SELECT 1"))
            await db.commit()
        assert told == ([batch.id] if commits else [])

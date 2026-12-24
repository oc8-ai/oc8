"""A lead paused while its delegated sub-run finishes gets the result on resume.

The wake-up a finished sub-run owes its lead is an automatic start, so a
paused lead is not woken. The wake-up is not dropped either: it waits on the
lead's task (`oc8.runtime.parked_wakeups`) and the resume hands it over once.
"""

from __future__ import annotations

import asyncio
import json
import logging
import uuid
from typing import Any

import pytest
from sqlalchemy import select

from oc8 import models as m
from oc8.agent.engine import RunResult
from oc8.agents.pause import AGENT_PAUSED
from oc8.runtime import parked_wakeups
from oc8.runtime.executor import execute_run
from oc8.runtime.parked_wakeups import MAX_PENDING_WAKEUPS, PENDING_WAKEUPS
from oc8.runtime.states import RunState
from tests.agents.test_pause import (
    _NeverRuntime,
    _org_agent,
    _pause,
    _RecordingQueue,
    _resume,
    _runs,
)
from tests.conftest import AppSessionFactory
from tests.runtime.test_turn_locks import _message

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("redis_url")]

RESULT = "Angebot geprüft: drei Positionen, Summe 1.240 EUR"


class _DoneRuntime:
    """A sub-run that finishes with `RESULT`."""

    async def execute(self, db: Any, **kw: Any) -> RunResult:
        return RunResult(
            task_id=uuid.uuid4(),
            agent_id=kw["agent"].id,
            status="done",
            output=RESULT,
            tool_calls=[],
            steps=1,
        )


async def _delegated(
    app_session: AppSessionFactory,
) -> tuple[uuid.UUID, uuid.UUID, uuid.UUID, uuid.UUID]:
    """A lead's task with a queued delegated sub-run of a worker:
    (tenant, lead, parent task, sub-run)."""
    tenant, worker_id = await _org_agent(app_session)
    async with app_session(tenant) as db:
        worker = await db.get(m.Agent, worker_id)
        assert worker is not None
        lead = m.Agent(
            tenant_id=tenant, department_id=worker.department_id, name="Lead", status="idle"
        )
        db.add(lead)
        await db.flush()
        parent = m.Task(
            tenant_id=tenant, department_id=lead.department_id, assigned_agent_id=lead.id,
            title="Elternaufgabe", state="in_progress",
        )  # fmt: skip
        db.add(parent)
        await db.flush()
        sub = m.Task(
            tenant_id=tenant, department_id=lead.department_id, assigned_agent_id=worker.id,
            title="Teilaufgabe", state="in_progress", parent_task_id=parent.id,
            delegation_depth=1,
        )  # fmt: skip
        db.add(sub)
        await db.flush()
        run = m.AgentRun(
            tenant_id=tenant, agent_id=worker.id, task_id=sub.id, source="delegation",
            context={
                "task": "Angebot prüfen",
                "parent_task_id": str(parent.id),
                "delegation_depth": 1,
            },
        )  # fmt: skip
        db.add(run)
        await db.flush()
        return tenant, lead.id, parent.id, run.id


async def _finish(tenant: uuid.UUID, run_id: uuid.UUID) -> None:
    runtime: Any = _DoneRuntime()
    await asyncio.wait_for(execute_run(_message(run_id, tenant), runtime=runtime), timeout=30)


async def _lead_runs(
    app_session: AppSessionFactory, tenant: uuid.UUID, lead_id: uuid.UUID
) -> list[m.AgentRun]:
    return [r for r in await _runs(app_session, tenant) if r.agent_id == lead_id]


async def _parked_on_paused_lead(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> tuple[uuid.UUID, uuid.UUID, uuid.UUID, uuid.UUID, _RecordingQueue]:
    queue = _RecordingQueue()
    monkeypatch.setattr("oc8.runtime.intake.get_run_queue", lambda: queue)
    tenant, lead_id, parent_id, run_id = await _delegated(app_session)
    await _pause(app_session, tenant, lead_id)
    await _finish(tenant, run_id)
    return tenant, lead_id, parent_id, run_id, queue


def _assert_carries_the_result(
    wake: m.AgentRun, *, parent_id: uuid.UUID, child_id: uuid.UUID
) -> None:
    assert wake.source == "delegation"
    assert wake.state == RunState.QUEUED.value
    assert 'Sub-task "Angebot prüfen" completed.' in wake.context["task"]
    assert RESULT in wake.context["task"]
    assert wake.context["parent_task_id"] == str(parent_id)
    assert wake.context["wake_of_run_id"] == str(child_id)


async def test_a_sub_run_finishing_while_its_lead_is_paused_wakes_nobody_now(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    tenant, lead_id, parent_id, run_id, queue = await _parked_on_paused_lead(
        app_session, monkeypatch
    )
    async with app_session(tenant) as db:
        sub_run = await db.get(m.AgentRun, run_id)
        assert sub_run is not None and sub_run.state == RunState.DONE.value
        parent = await db.get(m.Task, parent_id)
        assert parent is not None
        (pending,) = parent.payload[PENDING_WAKEUPS]
        # Only the reference: the result itself stays on the sub-run.
        assert set(pending) == {"child_run_id", "parked_at"}
        assert pending["child_run_id"] == str(run_id)
        assert RESULT not in json.dumps(parent.payload)
        lines = (
            (await db.execute(select(m.ActivityEvent).where(m.ActivityEvent.agent_id == lead_id)))
            .scalars()
            .all()
        )
        (told,) = [line.message for line in lines if "paused" in line.message]
        assert told.startswith("Lead: a sub-task finished")
        # Everybody who sees the agent reads the line, a title may hold a record.
        assert "Elternaufgabe" not in told and "Teilaufgabe" not in told
    assert await _lead_runs(app_session, tenant, lead_id) == []
    assert queue.enqueued == []


async def test_resuming_the_lead_hands_it_the_sub_run_result_once(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    tenant, lead_id, parent_id, run_id, queue = await _parked_on_paused_lead(
        app_session, monkeypatch
    )
    await _resume(app_session, tenant, lead_id)
    (wake,) = await _lead_runs(app_session, tenant, lead_id)
    _assert_carries_the_result(wake, parent_id=parent_id, child_id=run_id)
    assert queue.enqueued == [wake.id]
    async with app_session(tenant) as db:
        parent = await db.get(m.Task, parent_id)
        assert parent is not None and PENDING_WAKEUPS not in parent.payload


async def test_a_second_resume_hands_the_result_over_no_second_time(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    tenant, lead_id, _parent_id, run_id, queue = await _parked_on_paused_lead(
        app_session, monkeypatch
    )
    await _resume(app_session, tenant, lead_id)
    await _pause(app_session, tenant, lead_id)
    await _resume(app_session, tenant, lead_id)
    await _resume(app_session, tenant, lead_id)
    wakes = await _lead_runs(app_session, tenant, lead_id)
    assert len(wakes) == 1
    assert wakes[0].context["wake_of_run_id"] == str(run_id)
    assert queue.enqueued == [wakes[0].id]


async def test_two_resumes_at_once_hand_the_result_over_once(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    tenant, lead_id, _parent_id, _run_id, _queue = await _parked_on_paused_lead(
        app_session, monkeypatch
    )
    await asyncio.gather(
        _resume(app_session, tenant, lead_id), _resume(app_session, tenant, lead_id)
    )
    assert len(await _lead_runs(app_session, tenant, lead_id)) == 1


async def test_the_budgets_resume_hands_a_paused_lead_its_sub_run_result(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    from oc8.metering.budget import resume_budget_scope

    queue = _RecordingQueue()
    monkeypatch.setattr("oc8.runtime.intake.get_run_queue", lambda: queue)
    tenant, lead_id, parent_id, run_id = await _delegated(app_session)
    async with app_session(tenant) as db:
        lead = await db.get(m.Agent, lead_id)
        assert lead is not None
        lead.status, lead.pause_reason = "paused", "budget"
    await _finish(tenant, run_id)
    assert await _lead_runs(app_session, tenant, lead_id) == []
    async with app_session(tenant) as db:
        assert await resume_budget_scope(db, tenant_id=tenant, department_id=None) == 1
    (wake,) = await _lead_runs(app_session, tenant, lead_id)
    _assert_carries_the_result(wake, parent_id=parent_id, child_id=run_id)


async def test_a_wake_up_queued_before_the_pause_is_kept_for_the_resume(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The sub-run finished while the lead was free; the lead was paused
    before its wake-up started. The wake-up ends `agent_paused`, its result
    waits on the lead's task, and the resume hands it over once."""
    queue = _RecordingQueue()
    monkeypatch.setattr("oc8.runtime.intake.get_run_queue", lambda: queue)
    tenant, lead_id, parent_id, run_id = await _delegated(app_session)
    await _finish(tenant, run_id)
    (dropped,) = await _lead_runs(app_session, tenant, lead_id)
    await _pause(app_session, tenant, lead_id)
    await asyncio.wait_for(
        execute_run(_message(dropped.id, tenant), runtime=_NeverRuntime()),
        timeout=30,
    )
    async with app_session(tenant) as db:
        ended = await db.get(m.AgentRun, dropped.id)
        assert ended is not None and ended.context["cancellation_kind"] == AGENT_PAUSED
        parent = await db.get(m.Task, parent_id)
        assert parent is not None
        (pending,) = parent.payload[PENDING_WAKEUPS]
        assert set(pending) == {"child_run_id", "parked_at"}
        assert pending["child_run_id"] == str(run_id)

    await _resume(app_session, tenant, lead_id)
    await _resume(app_session, tenant, lead_id)
    wakes = [r for r in await _lead_runs(app_session, tenant, lead_id) if r.id != dropped.id]
    assert len(wakes) == 1
    _assert_carries_the_result(wakes[0], parent_id=parent_id, child_id=run_id)


async def test_a_lead_that_was_not_paused_is_woken_at_once(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    queue = _RecordingQueue()
    monkeypatch.setattr("oc8.runtime.intake.get_run_queue", lambda: queue)
    tenant, lead_id, parent_id, run_id = await _delegated(app_session)
    await _finish(tenant, run_id)
    (wake,) = await _lead_runs(app_session, tenant, lead_id)
    _assert_carries_the_result(wake, parent_id=parent_id, child_id=run_id)
    async with app_session(tenant) as db:
        parent = await db.get(m.Task, parent_id)
        assert parent is not None and PENDING_WAKEUPS not in parent.payload


# ------------------------------------------------------------- review R14


async def test_a_resume_landing_between_the_check_and_the_park_wakes_the_lead_normally(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The finishing sub-run read the lead as paused, then a resume committed
    before the result was parked: the park sees the resume and the lead is
    woken as usual -- nothing is left on a task nobody will resume again."""
    from oc8.runtime.executor import wake_parent_for
    from oc8.runtime.repository import RunRepository

    queue = _RecordingQueue()
    monkeypatch.setattr("oc8.runtime.intake.get_run_queue", lambda: queue)
    tenant, lead_id, parent_id, run_id = await _delegated(app_session)
    await _finish_without_waking(app_session, tenant, run_id)
    await _pause(app_session, tenant, lead_id)
    async with app_session(tenant) as db:
        stale_lead = await db.get(m.Agent, lead_id)
        assert stale_lead is not None and stale_lead.pause_reason == "manual"
        await _resume(app_session, tenant, lead_id)  # commits in another session
        child = await db.get(m.AgentRun, run_id)
        assert child is not None
        wake_id = await wake_parent_for(
            db,
            RunRepository(db),
            child,
            parent_task_id=parent_id,
            sub_task_label="Angebot prüfen",
            delegation_depth=1,
            output=RESULT,
            succeeded=True,
            restricted=False,
        )
    assert wake_id is not None
    (wake,) = await _lead_runs(app_session, tenant, lead_id)
    assert wake.id == wake_id
    async with app_session(tenant) as db:
        parent = await db.get(m.Task, parent_id)
        assert parent is not None and PENDING_WAKEUPS not in parent.payload


async def _finish_without_waking(
    app_session: AppSessionFactory, tenant: uuid.UUID, run_id: uuid.UUID
) -> None:
    """Mark the sub-run done with `RESULT`, as the executor leaves it, without
    the executor's wake-up."""
    async with app_session(tenant) as db:
        run = await db.get(m.AgentRun, run_id)
        assert run is not None
        run.state = RunState.DONE.value
        run.context = {**run.context, "output": RESULT}


async def _park_by_hand(
    app_session: AppSessionFactory, tenant: uuid.UUID, task_id: uuid.UUID, *child_ids: uuid.UUID
) -> None:
    async with app_session(tenant) as db:
        task = await db.get(m.Task, task_id)
        assert task is not None
        task.payload = {
            **task.payload,
            PENDING_WAKEUPS: [
                {"child_run_id": str(c), "parked_at": "2026-12-13T00:00:00+00:00"}
                for c in child_ids
            ],
        }


async def test_delivery_reads_the_result_off_the_sub_run_not_the_entry(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    queue = _RecordingQueue()
    monkeypatch.setattr("oc8.runtime.intake.get_run_queue", lambda: queue)
    tenant, lead_id, parent_id, run_id = await _delegated(app_session)
    await _finish_without_waking(app_session, tenant, run_id)
    await _pause(app_session, tenant, lead_id)
    await _park_by_hand(app_session, tenant, parent_id, run_id)
    await _resume(app_session, tenant, lead_id)
    (wake,) = await _lead_runs(app_session, tenant, lead_id)
    _assert_carries_the_result(wake, parent_id=parent_id, child_id=run_id)


async def test_delivery_drops_an_entry_whose_sub_run_belongs_to_another_task(
    app_session: AppSessionFactory,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    queue = _RecordingQueue()
    monkeypatch.setattr("oc8.runtime.intake.get_run_queue", lambda: queue)
    tenant, lead_id, _parent_id, run_id = await _delegated(app_session)
    await _finish_without_waking(app_session, tenant, run_id)
    async with app_session(tenant) as db:
        lead = await db.get(m.Agent, lead_id)
        assert lead is not None
        other = m.Task(
            tenant_id=tenant, department_id=lead.department_id, assigned_agent_id=lead_id,
            title="Andere Aufgabe", state="in_progress",
        )  # fmt: skip
        db.add(other)
        await db.flush()
        other_id = other.id
    await _pause(app_session, tenant, lead_id)
    missing = uuid.uuid4()
    await _park_by_hand(app_session, tenant, other_id, run_id, missing)
    with caplog.at_level(logging.INFO, logger="oc8.runtime.parked_wakeups"):
        await _resume(app_session, tenant, lead_id)
    assert await _lead_runs(app_session, tenant, lead_id) == []
    dropped = [r.getMessage() for r in caplog.records if "dropped" in r.getMessage()]
    assert any(str(run_id) in line for line in dropped)
    assert any(str(missing) in line for line in dropped)
    async with app_session(tenant) as db:
        other_task = await db.get(m.Task, other_id)
        assert other_task is not None and PENDING_WAKEUPS not in other_task.payload


async def test_delivery_drops_an_entry_whose_sub_run_has_not_ended(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    queue = _RecordingQueue()
    monkeypatch.setattr("oc8.runtime.intake.get_run_queue", lambda: queue)
    tenant, lead_id, parent_id, run_id = await _delegated(app_session)  # still queued
    await _pause(app_session, tenant, lead_id)
    await _park_by_hand(app_session, tenant, parent_id, run_id)
    await _resume(app_session, tenant, lead_id)
    assert await _lead_runs(app_session, tenant, lead_id) == []


async def test_a_task_keeps_at_most_the_capped_number_of_pending_results(
    app_session: AppSessionFactory,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    tenant, lead_id, parent_id, _run_id = await _delegated(app_session)
    await _pause(app_session, tenant, lead_id)
    async with app_session(tenant) as db:
        lead = await db.get(m.Agent, lead_id)
        assert lead is not None
        for _ in range(MAX_PENDING_WAKEUPS):
            assert await parked_wakeups.park_wakeup(
                db, task_id=parent_id, lead=lead, child_run_id=uuid.uuid4()
            )
        with caplog.at_level(logging.WARNING, logger="oc8.runtime.parked_wakeups"):
            overflow = uuid.uuid4()
            assert await parked_wakeups.park_wakeup(
                db, task_id=parent_id, lead=lead, child_run_id=overflow
            )
        task = await db.get(m.Task, parent_id)
        assert task is not None
        assert len(task.payload[PENDING_WAKEUPS]) == MAX_PENDING_WAKEUPS
        assert str(overflow) not in json.dumps(task.payload)
    assert any(str(overflow) in r.getMessage() for r in caplog.records)


async def test_an_organisation_that_may_not_run_keeps_the_pending_result(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    from oc8.tenants.activity import set_tenant_activity_gate

    queue = _RecordingQueue()
    monkeypatch.setattr("oc8.runtime.intake.get_run_queue", lambda: queue)
    tenant, lead_id, parent_id, run_id = await _delegated(app_session)
    await _finish_without_waking(app_session, tenant, run_id)
    await _pause(app_session, tenant, lead_id)
    await _park_by_hand(app_session, tenant, parent_id, run_id)

    async def _inactive(_tenant: uuid.UUID) -> bool:
        return False

    set_tenant_activity_gate(_inactive)
    try:
        await _resume(app_session, tenant, lead_id)
    finally:
        set_tenant_activity_gate(None)
    assert await _lead_runs(app_session, tenant, lead_id) == []
    async with app_session(tenant) as db:
        parent = await db.get(m.Task, parent_id)
        assert parent is not None and len(parent.payload[PENDING_WAKEUPS]) == 1
        # The organisation may run again: the next resume hands it over.
        lead = await db.get(m.Agent, lead_id)
        assert lead is not None
        lead.status, lead.pause_reason = "paused", "manual"
    await _resume(app_session, tenant, lead_id)
    (wake,) = await _lead_runs(app_session, tenant, lead_id)
    _assert_carries_the_result(wake, parent_id=parent_id, child_id=run_id)


async def test_a_failing_park_on_a_paused_drop_does_not_undo_the_drop(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    queue = _RecordingQueue()
    monkeypatch.setattr("oc8.runtime.intake.get_run_queue", lambda: queue)
    tenant, lead_id, _parent_id, run_id = await _delegated(app_session)
    await _finish(tenant, run_id)
    (dropped,) = await _lead_runs(app_session, tenant, lead_id)
    await _pause(app_session, tenant, lead_id)

    async def _boom(*_a: Any, **_kw: Any) -> bool:
        raise RuntimeError("park failed")

    monkeypatch.setattr(parked_wakeups, "park_wakeup", _boom)
    await asyncio.wait_for(
        execute_run(_message(dropped.id, tenant), runtime=_NeverRuntime()),
        timeout=30,
    )
    async with app_session(tenant) as db:
        ended = await db.get(m.AgentRun, dropped.id)
        assert ended is not None and ended.state == RunState.INTERRUPTED.value
        assert ended.context["cancellation_kind"] == AGENT_PAUSED


async def test_a_parked_handoff_and_a_pending_result_on_one_task_start_one_run(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The lead's handoff task waits parked and a sub-task of it finished:
    the resume starts one lead run, the wake-up with the result."""
    from oc8.collab.intake import PARKED_FOR_PAUSED_LEAD, route_to_team_lead
    from tests.collab.test_handoff_intake import _department as _handoff_department
    from tests.collab.test_handoff_intake import _handoff

    queue = _RecordingQueue()
    monkeypatch.setattr("oc8.runtime.intake.get_run_queue", lambda: queue)
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        db.add(m.Organization(id=tenant, slug=f"t-{tenant.hex[:10]}", name="T"))
        dept, lead = await _handoff_department(db, tenant, with_lead=True)
        assert lead is not None
        lead_id = lead.id
        lead.status, lead.pause_reason = "paused", "manual"
        handoff = await _handoff(db, tenant, dept, {"kunde": "Acme"})
        task_id = await route_to_team_lead(db, handoff, tenant_id=tenant)
        assert task_id is not None
        worker = m.Agent(tenant_id=tenant, department_id=dept.id, name="W", status="idle")
        db.add(worker)
        await db.flush()
        child = m.AgentRun(
            tenant_id=tenant, agent_id=worker.id, source="delegation",
            state=RunState.DONE.value,
            context={
                "task": "Angebot prüfen", "parent_task_id": str(task_id),
                "delegation_depth": 1, "output": RESULT,
            },
        )  # fmt: skip
        db.add(child)
        await db.flush()
        child_id = child.id
    await _park_by_hand(app_session, tenant, task_id, child_id)
    await _resume(app_session, tenant, lead_id)
    (wake,) = await _lead_runs(app_session, tenant, lead_id)
    _assert_carries_the_result(wake, parent_id=task_id, child_id=child_id)
    assert queue.enqueued == [wake.id]
    async with app_session(tenant) as db:
        task = await db.get(m.Task, task_id)
        assert task is not None
        assert PARKED_FOR_PAUSED_LEAD not in task.payload
        assert task.state == "in_progress"

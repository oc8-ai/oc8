"""A lead paused while its delegated sub-run finishes gets the result on resume.

The wake-up a finished sub-run owes its lead is an automatic start, so a
paused lead is not woken. The wake-up is not dropped either: it waits on the
lead's task (`oc8.runtime.parked_wakeups`) and the resume hands it over once.
"""

from __future__ import annotations

import asyncio
import uuid
from typing import Any

import pytest
from sqlalchemy import select

from oc8 import models as m
from oc8.agent.engine import RunResult
from oc8.agents.pause import AGENT_PAUSED
from oc8.runtime.executor import execute_run
from oc8.runtime.parked_wakeups import PENDING_WAKEUPS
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
        assert pending["child_run_id"] == str(run_id)
        assert pending["succeeded"] is True
        assert pending["output"] == RESULT
        lines = (
            (await db.execute(select(m.ActivityEvent).where(m.ActivityEvent.agent_id == lead_id)))
            .scalars()
            .all()
        )
        assert any("Elternaufgabe" in line.message and "paused" in line.message for line in lines)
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
        assert pending["child_run_id"] == str(run_id)
        assert pending["output"] == RESULT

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

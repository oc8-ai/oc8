"""A wake-up continues restricted work as restricted (re-review I-new).

The lead's wake-up reads the sub-run's result ("Result: ...") in its task.
When that sub-run read restricted material, or the delegating turn already
was restricted, the wake-up must be restricted too -- one-way, like every
other leg -- so its model calls stay local and Web stays off."""

from __future__ import annotations

import uuid
from typing import Any

import pytest

from oc8 import models as m
from oc8.agent.assistant import get_or_create_assistant
from oc8.agent.control_tools import start_delegation
from oc8.agent.engine import run_agent
from oc8.runtime.chat_turn import CHAT_TURN_KEY, turn_snapshot
from oc8.runtime.executor import _maybe_wake_parent
from oc8.runtime.repository import RunRepository
from tests.agents.test_chat_wrap_up import _Stream
from tests.conftest import AppSessionFactory
from tests.copilot.helpers import copilot_seat
from tests.copilot.test_notes import _notes_run

pytestmark = pytest.mark.asyncio


async def _lead_and_sub(db: Any, tenant: uuid.UUID) -> tuple[m.Agent, m.Task, m.Agent]:
    dept = m.Department(tenant_id=tenant, name="Ops", frame={})
    db.add(dept)
    await db.flush()
    lead = m.Agent(tenant_id=tenant, department_id=dept.id, name="Lead", is_team_lead=True)
    sub = m.Agent(tenant_id=tenant, department_id=dept.id, name="Sub")
    db.add_all([lead, sub])
    await db.flush()
    task = m.Task(
        tenant_id=tenant, department_id=dept.id, assigned_agent_id=lead.id, title="t",
        state="in_progress",
    )  # fmt: skip
    db.add(task)
    await db.flush()
    return lead, task, sub


def test_a_restricted_turn_hands_no_web_to_its_wake_up() -> None:
    snap = turn_snapshot({"web_search": True, "url_fetches": 2, "contains_restricted": True})
    assert snap == {"url_fetches": 2}


async def test_a_restricted_delegating_turn_wakes_restricted_without_web(
    app_session: AppSessionFactory,
) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        cop = await get_or_create_assistant(db, tenant_id=tenant)
        lisa = await copilot_seat(db, tenant, "lisa@example.com")
        run = await _notes_run(
            db, tenant, cop, lisa, door="web", web_search=True, contains_restricted=True
        )
        dept = m.Department(tenant_id=tenant, name="D", frame={})
        db.add(dept)
        await db.flush()
        nora = m.Agent(tenant_id=tenant, department_id=dept.id, name="Nora", is_team_lead=True)
        db.add(nora)
        await db.flush()
        sub = await start_delegation(
            db, parent_run=run, delegator=cop, target=nora, task_text="look it up"
        )
        wake_id = await _maybe_wake_parent(
            db, repo=RunRepository(db), tenant_id=tenant, parent_task_id=lisa.task_id,
            delegation_depth=1, finished_agent_id=nora.id, sub_task_label="x",
            output="done", succeeded=True, mcp_conn=None,
            chat_session_id=str(lisa.session_id), door="web",
            chat_turn=sub.context.get(CHAT_TURN_KEY), finished_run_id=sub.id,
        )  # fmt: skip
        assert wake_id is not None
        woken = await db.get(m.AgentRun, wake_id)
    assert woken is not None
    assert "web_search" not in woken.context
    assert woken.context.get("contains_restricted") is True


async def test_a_restricted_sub_run_result_stays_off_cloud_models(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Before this fix the wake-up carried the restricted result in its task
    with no flag, and the engine did not read a run's flag at start: the
    result went to whatever (cloud) model the lead used."""
    stream = _Stream(empty_after=0, wrap_text="ok")
    monkeypatch.setattr("oc8.agent.engine.stream_completion_with_fallback", stream)
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        lead, task, sub = await _lead_and_sub(db, tenant)
        wake_id = await _maybe_wake_parent(
            db, repo=RunRepository(db), tenant_id=tenant, parent_task_id=task.id,
            delegation_depth=1, finished_agent_id=sub.id, sub_task_label="x",
            output="Salary of Jane: 9000", succeeded=True, mcp_conn=None,
            chat_turn={"web_search": True}, restricted=True,
        )  # fmt: skip
        assert wake_id is not None
        woken = await db.get(m.AgentRun, wake_id)
        assert woken is not None
        assert woken.context.get("contains_restricted") is True
        assert "web_search" not in woken.context
        await run_agent(
            db, agent=lead, task_text=woken.context["task"], tenant_id=tenant, run_id=wake_id
        )
    assert stream.calls
    assert all(call.get("contains_restricted") is True for call in stream.calls)


async def test_an_old_restricted_turn_does_not_restrict_a_later_wake_up(
    app_session: AppSessionFactory,
) -> None:
    """The Copilot's task is the chat's: an earlier restricted turn is another
    run of it. A later, unrestricted turn's wake-up replays no transcript and
    reads only its sub-run's result, so it stays unrestricted and keeps Web."""
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        cop = await get_or_create_assistant(db, tenant_id=tenant)
        lisa = await copilot_seat(db, tenant, "lisa@example.com")
        await _notes_run(db, tenant, cop, lisa, door="web", contains_restricted=True)
        run = await _notes_run(db, tenant, cop, lisa, door="web", web_search=True)
        dept = m.Department(tenant_id=tenant, name="D", frame={})
        db.add(dept)
        await db.flush()
        nora = m.Agent(tenant_id=tenant, department_id=dept.id, name="Nora", is_team_lead=True)
        db.add(nora)
        await db.flush()
        sub = await start_delegation(
            db, parent_run=run, delegator=cop, target=nora, task_text="look it up"
        )
        wake_id = await _maybe_wake_parent(
            db, repo=RunRepository(db), tenant_id=tenant, parent_task_id=lisa.task_id,
            delegation_depth=1, finished_agent_id=nora.id, sub_task_label="x",
            output="done", succeeded=True, mcp_conn=None,
            chat_session_id=str(lisa.session_id), door="web",
            chat_turn=sub.context.get(CHAT_TURN_KEY), finished_run_id=sub.id,
        )  # fmt: skip
        assert wake_id is not None
        woken = await db.get(m.AgentRun, wake_id)
    assert woken is not None
    assert not woken.context.get("contains_restricted")
    assert woken.context.get("web_search") is True
    # The wake-up replays nothing: no older turn can reach its prompt.
    assert "transcript_until" not in woken.context


async def test_a_sub_run_that_read_restricted_and_raised_wakes_restricted(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The failure path: the engine marks the run restricted (merge_context on
    the executor's session) and then raises. The executor does not roll that
    session back, so the flag is still on the sub-run when the lead is woken."""
    from oc8.runtime.executor import execute_run
    from oc8.runtime.run_context import merge_context
    from tests.runtime.test_wakeup import _delegated_setup, _FnRuntime, _msg, _RecordingQueue

    tenant = uuid.uuid4()
    _lead_id, _sub_task_id, sub_run_id = await _delegated_setup(app_session, tenant)
    queue = _RecordingQueue()
    monkeypatch.setattr("oc8.runtime.intake.get_run_queue", lambda: queue)

    async def read_restricted_then_fail(db: Any, **kw: Any) -> Any:
        run = await db.get(m.AgentRun, sub_run_id)
        await merge_context(db, run, {"contains_restricted": True})
        raise RuntimeError("model router exhausted")

    await execute_run(_msg(sub_run_id, tenant), runtime=_FnRuntime(read_restricted_then_fail))
    assert len(queue.enqueued) == 1
    async with app_session(tenant) as s:
        sub = await s.get(m.AgentRun, sub_run_id)
        wake = await s.get(m.AgentRun, queue.enqueued[0])
    assert sub is not None and sub.context.get("contains_restricted") is True
    assert wake is not None and wake.context.get("contains_restricted") is True


async def test_a_turn_restricted_after_it_delegated_wakes_without_web(
    app_session: AppSessionFactory,
) -> None:
    """The sub-run still carries the turn's Web switch from before."""
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        cop = await get_or_create_assistant(db, tenant_id=tenant)
        lisa = await copilot_seat(db, tenant, "lisa@example.com")
        run = await _notes_run(db, tenant, cop, lisa, door="web", web_search=True)
        _lead, _task, sub_agent = await _lead_and_sub(db, tenant)
        sub = await start_delegation(
            db, parent_run=run, delegator=cop, target=sub_agent, task_text="look it up"
        )
        assert sub.context[CHAT_TURN_KEY]["web_search"] is True
        run.context = {**run.context, "contains_restricted": True}
        await db.flush()
        wake_id = await _maybe_wake_parent(
            db, repo=RunRepository(db), tenant_id=tenant, parent_task_id=lisa.task_id,
            delegation_depth=1, finished_agent_id=sub_agent.id, sub_task_label="x",
            output="done", succeeded=True, mcp_conn=None,
            chat_session_id=str(lisa.session_id), door="web",
            chat_turn=sub.context.get(CHAT_TURN_KEY), finished_run_id=sub.id,
        )  # fmt: skip
        assert wake_id is not None
        woken = await db.get_one(m.AgentRun, wake_id)
    assert woken.context.get("contains_restricted") is True
    assert "web_search" not in woken.context

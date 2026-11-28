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
            chat_turn=sub.context.get(CHAT_TURN_KEY),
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

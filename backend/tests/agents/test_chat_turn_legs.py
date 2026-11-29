"""A Copilot turn's budget and web terms per leg (spec §11, review I3).

A follow-up is the Copilot's own errand: it keeps the framework step budget
and the fetch gate does not apply, but a follow-up that runs out of steps
still answers with the wrap-up. A turn's wake-up (after a delegation) is a
chat leg of its own: the chat budget, the turn's fetch count, and Web only
if the turn had it."""

from __future__ import annotations

import uuid
from typing import Any

import pytest

from oc8 import models as m
from oc8.agent.assistant import get_or_create_assistant
from oc8.agent.control_tools import fetch_url_offered, start_delegation
from oc8.agent.engine import _max_steps, is_assistant_chat_turn, run_agent
from oc8.agent.harness.wrap_up import step_limit_wrap_up_applies, wrap_up_applies
from oc8.config import get_settings
from oc8.runtime.chat_turn import CHAT_TURN_KEY, turn_snapshot, wake_context
from tests.agents.test_chat_wrap_up import _seed, _Stream
from tests.conftest import AppSessionFactory
from tests.copilot.helpers import copilot_seat
from tests.copilot.test_notes import _notes_run

_FOLLOWUP = {"followup": {"responsibility_id": str(uuid.uuid4())}}


def _assistant() -> m.Agent:
    return m.Agent(tenant_id=uuid.uuid4(), name="Copilot", is_tenant_assistant=True)


def _run(**ctx: Any) -> m.AgentRun:
    return m.AgentRun(tenant_id=uuid.uuid4(), agent_id=uuid.uuid4(), source="chat", context=ctx)


def test_a_followup_keeps_the_framework_budget() -> None:
    agent = _assistant()
    assert is_assistant_chat_turn(agent, _run())
    assert not is_assistant_chat_turn(agent, _run(**_FOLLOWUP))
    assert _max_steps({}, chat_assistant=is_assistant_chat_turn(agent, _run(**_FOLLOWUP))) == (
        get_settings().agent_max_steps
    )


def test_a_followup_is_not_fetch_gated() -> None:
    agent = _assistant()
    assert not fetch_url_offered(agent, source="chat", context={"task": "Was kostet oc8?"})
    assert fetch_url_offered(agent, source="chat", context={"task": "x", **_FOLLOWUP})


def test_a_followup_wraps_up_at_the_step_limit_only() -> None:
    assert step_limit_wrap_up_applies("chat", _FOLLOWUP)
    assert not wrap_up_applies("chat", _FOLLOWUP)
    assert not step_limit_wrap_up_applies("routine", {})


@pytest.mark.asyncio
async def test_a_followup_that_ran_out_of_steps_answers(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    tenant = uuid.uuid4()
    stream = _Stream()
    monkeypatch.setattr("oc8.agent.engine.stream_completion_with_fallback", stream)
    agent_id, run_id = await _seed(app_session, tenant, context=_FOLLOWUP, max_steps=2)
    async with app_session(tenant) as db:
        agent = await db.get(m.Agent, agent_id)
        assert agent is not None
        result = await run_agent(db, agent=agent, task_text="x", tenant_id=tenant, run_id=run_id)
        run = await db.get(m.AgentRun, run_id)
        assert run is not None and (run.context or {}).get("ended_reason") == "step_limit"
    assert result.output == "Here is what I found."
    assert not stream.calls[-1]["tools"]


def test_the_turn_snapshot_carries_web_and_the_fetch_count() -> None:
    assert turn_snapshot({"web_search": True, "url_fetches": 3}) == {
        "web_search": True,
        "url_fetches": 3,
    }
    assert turn_snapshot({"web_search": False}) is None
    # A chain several hops deep passes the turn's snapshot on unchanged.
    assert turn_snapshot({CHAT_TURN_KEY: {"url_fetches": 2}, "url_fetches": 9}) == {
        "url_fetches": 2
    }
    assert wake_context({"web_search": True, "url_fetches": 3}) == {
        "web_search": True,
        "url_fetches": 3,
    }
    assert wake_context(None) == {}


@pytest.mark.asyncio
@pytest.mark.parametrize("web", [True, False])
async def test_a_wake_up_answers_under_the_turns_terms(
    app_session: AppSessionFactory, web: bool
) -> None:
    from oc8.runtime.executor import _maybe_wake_parent
    from oc8.runtime.repository import RunRepository

    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        cop = await get_or_create_assistant(db, tenant_id=tenant)
        lisa = await copilot_seat(db, tenant, "lisa@example.com")
        turn_ctx: dict[str, Any] = {"door": "web", "url_fetches": 4}
        if web:
            turn_ctx["web_search"] = True
        run = await _notes_run(db, tenant, cop, lisa, **turn_ctx)
        dept = m.Department(tenant_id=tenant, name="D", frame={})
        db.add(dept)
        await db.flush()
        nora = m.Agent(tenant_id=tenant, department_id=dept.id, name="Nora", is_team_lead=True)
        db.add(nora)
        await db.flush()
        sub = await start_delegation(
            db, parent_run=run, delegator=cop, target=nora, task_text="look it up"
        )
        # The department agent never gains Web from the person's switch.
        assert "web_search" not in sub.context and "url_fetches" not in sub.context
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
    assert woken.source == "chat" and is_assistant_chat_turn(cop, woken)
    assert woken.context.get("url_fetches") == 4
    assert woken.context.get("web_search") is (True if web else None)

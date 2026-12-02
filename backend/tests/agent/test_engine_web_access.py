"""Web access asks per host on the in-process engine (b_web_access): a host or
a search the person approved themselves on the turn passes, any other asks
(with the fields "always allow" reads), and a host approved on one leg of a
run passes on the next leg too."""

from __future__ import annotations

import json
import uuid
from typing import Any

import pytest
from sqlalchemy import select
from tests.agent.test_engine_parallel_reads import _fixture, _ScriptedStream, _turn
from tests.conftest import AppSessionFactory

from oc8 import models as m
from oc8.agent.harness.calls import call_sig
from oc8.agent.harness.stages.b_web_access import RUN_CONTEXT_KEY
from oc8.modelrouter import ToolCall
from oc8.runtime.approval_resume import Decisions

pytestmark = pytest.mark.asyncio


@pytest.fixture
def fetched(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    seen: list[str] = []

    async def fake_safe_fetch(url: str, **_: Any) -> tuple[str, str]:
        seen.append(url)
        return "page text", "text/plain"

    monkeypatch.setattr("oc8.knowledge.connectors.fetcher.safe_fetch", fake_safe_fetch)
    return seen


def _fetch(call_id: str, url: str) -> ToolCall:
    return ToolCall(id=call_id, name="fetch_url", arguments={"url": url})


async def _copilot_chat(
    db: Any, tenant: uuid.UUID, said: str, **turn: Any
) -> tuple[m.Agent, m.AgentRun]:
    agent, _conn = await _fixture(db, tenant, tool_scopes={"read": ["read_a"]})
    agent.is_tenant_assistant = True
    session = m.ChatSession(tenant_id=tenant, agent_id=agent.id, member_id=uuid.uuid4())
    db.add(session)
    await db.flush()
    run = m.AgentRun(
        tenant_id=tenant,
        agent_id=agent.id,
        state="running",
        source="chat",
        context={
            "task": f"Alice: {said}",
            "turn_message": said,
            "turn_role": "user",
            "chat_session_id": str(session.id),
            **turn,
        },
    )
    db.add(run)
    await db.flush()
    return agent, run


async def _approvals(db: Any, tenant: uuid.UUID) -> list[m.ApprovalRequest]:
    rows = await db.execute(select(m.ApprovalRequest).where(m.ApprovalRequest.tenant_id == tenant))
    return list(rows.scalars())


async def test_a_host_the_person_named_passes_in_a_copilot_chat(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch, fetched: list[str]
) -> None:
    from oc8.agent.engine import run_agent

    script = _ScriptedStream(
        [_turn("", _fetch("c1", "https://named.example/pricing")), _turn("It costs 5.")]
    )
    monkeypatch.setattr("oc8.agent.engine.stream_completion_with_fallback", script)
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        agent, run = await _copilot_chat(db, tenant, "Was steht auf https://named.example/a?")
        result = await run_agent(
            db, agent=agent, task_text="go", tenant_id=tenant, mcp_conn=None, run_id=run.id
        )
        assert result.status == "done", result
        assert fetched == ["https://named.example/pricing"]
        assert await _approvals(db, tenant) == []


async def test_a_host_the_person_did_not_name_asks_in_a_copilot_chat(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch, fetched: list[str]
) -> None:
    from oc8.agent.engine import run_agent

    script = _ScriptedStream([_turn("", _fetch("c1", "https://other.example/x")), _turn("unused")])
    monkeypatch.setattr("oc8.agent.engine.stream_completion_with_fallback", script)
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        agent, run = await _copilot_chat(db, tenant, "Was steht auf https://named.example/a?")
        result = await run_agent(
            db, agent=agent, task_text="go", tenant_id=tenant, mcp_conn=None, run_id=run.id
        )
        assert result.status == "waiting_for_approval", result
        assert fetched == []
        (card,) = await _approvals(db, tenant)
        assert card.payload["tool"] == "fetch_url"
        assert card.payload["scope"] == "other.example"
        assert card.payload["risk_tier"] == "write"
        assert "connection_id" in card.payload and card.payload["connection_id"] is None
        assert "other.example" in card.payload["preview"]


async def test_a_host_approved_on_one_leg_passes_on_the_next(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch, fetched: list[str]
) -> None:
    """Leg 1 runs the approved fetch to a.example, then is held on b.example;
    leg 2 (the resume, a new run_agent call) fetches a.example again without
    a card."""
    from oc8.agent.engine import run_agent

    first = _fetch("c1", "https://a.example/1")
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        agent, _conn = await _fixture(
            db,
            tenant,
            tool_scopes={"read": ["read_a"]},
            agent_definition={"autonomy": "autonomous"},
        )
        run = m.AgentRun(
            tenant_id=tenant, agent_id=agent.id, state="running", context={"task": "go"}
        )
        db.add(run)
        await db.flush()

        monkeypatch.setattr(
            "oc8.agent.engine.stream_completion_with_fallback",
            _ScriptedStream(
                [_turn("", first), _turn("", _fetch("c2", "https://b.example/")), _turn("x")]
            ),
        )
        leg1 = await run_agent(
            db,
            agent=agent,
            task_text="go",
            tenant_id=tenant,
            mcp_conn=None,
            run_id=run.id,
            pre_decided=Decisions.of({call_sig(first): "approve"}),
        )
        assert leg1.status == "waiting_for_approval", leg1
        assert fetched == ["https://a.example/1"]
        await db.refresh(run)
        assert run.context[RUN_CONTEXT_KEY] == ["a.example"]
        (card,) = await _approvals(db, tenant)
        assert card.payload["scope"] == "b.example"

        monkeypatch.setattr(
            "oc8.agent.engine.stream_completion_with_fallback",
            _ScriptedStream([_turn("", _fetch("c3", "https://a.example/2")), _turn("Done.")]),
        )
        leg2 = await run_agent(
            db, agent=agent, task_text="go", tenant_id=tenant, mcp_conn=None, run_id=run.id
        )
        assert leg2.status == "done", leg2
        assert fetched == ["https://a.example/1", "https://a.example/2"]
        assert len(await _approvals(db, tenant)) == 1


async def test_an_oc8_notice_turn_naming_a_host_still_asks(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch, fetched: list[str]
) -> None:
    """A notice turn's text is oc8's (and the Copilot's proposal), not the
    person's own words: the host in it is no consent."""
    from oc8.agent.engine import run_agent

    script = _ScriptedStream(
        [_turn("", _fetch("c1", "https://named.example/pricing")), _turn("unused")]
    )
    monkeypatch.setattr("oc8.agent.engine.stream_completion_with_fallback", script)
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        agent, run = await _copilot_chat(
            db,
            tenant,
            "Vorschlag angenommen: https://named.example/a",
            turn_role="followup",
            notice={"kind": "proposal"},
            door="web",
        )
        result = await run_agent(
            db, agent=agent, task_text="go", tenant_id=tenant, mcp_conn=None, run_id=run.id
        )
        assert result.status == "waiting_for_approval", result
        assert fetched == []


@pytest.mark.parametrize("url", ["https://x@evil.com/", "https://evil.com\\@good.com/"])
async def test_an_unclear_host_is_refused_on_the_routine_path_and_never_fetched(
    app_session: AppSessionFactory,
    monkeypatch: pytest.MonkeyPatch,
    fetched: list[str],
    url: str,
) -> None:
    """A Copilot chat (no bound connection: fetch_url runs under the routine
    frame denial) still goes through the gate, which refuses the URL."""
    from oc8.agent.engine import run_agent

    script = _ScriptedStream([_turn("", _fetch("c1", url)), _turn("Could not read it.")])
    monkeypatch.setattr("oc8.agent.engine.stream_completion_with_fallback", script)
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        agent, run = await _copilot_chat(db, tenant, f"Lies {url}", web_search=True)
        result = await run_agent(
            db, agent=agent, task_text="go", tenant_id=tenant, mcp_conn=None, run_id=run.id
        )
        assert result.status == "done", result
        assert fetched == []
        assert await _approvals(db, tenant) == []
        (call,) = [t for t in result.tool_calls if t.get("tool") == "fetch_url"]
        assert "could not be determined unambiguously" in json.dumps(call)

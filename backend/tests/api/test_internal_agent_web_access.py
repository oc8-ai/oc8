"""Web access asks per host on the isolated runtime's /tool (b_web_access):
the card carries what "always allow" reads, like the in-process engine's;
the approved re-run records the host on the run's harness state; and a host
the person named on a chat turn passes."""

from __future__ import annotations

import uuid
from typing import Any

import pytest
from sqlalchemy import select

from oc8 import models as m
from oc8.agent.harness.calls import call_sig
from oc8.modelrouter import ToolCall
from tests.api.test_internal_agent import _plain_agent_run, _post_tool
from tests.conftest import AppSessionFactory

pytestmark = pytest.mark.asyncio

_URL = "https://a.example/x"


@pytest.fixture
def fetched(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    seen: list[str] = []

    async def fake_safe_fetch(url: str, **_: Any) -> tuple[str, str]:
        seen.append(url)
        return "page text", "text/plain"

    monkeypatch.setattr("oc8.knowledge.connectors.fetcher.safe_fetch", fake_safe_fetch)
    return seen


async def test_a_web_access_card_carries_what_always_allow_reads(
    app_session: AppSessionFactory, fetched: list[str]
) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        agent, _task, run = await _plain_agent_run(db, tenant)
        agent_id, run_id = agent.id, run.id
    code, body = await _post_tool(tenant, agent_id, run_id, "fetch_url", {"url": _URL})
    assert code == 200, body
    assert fetched == []
    async with app_session(tenant) as db:
        (card,) = (
            await db.execute(select(m.ApprovalRequest).where(m.ApprovalRequest.tenant_id == tenant))
        ).scalars()
    assert card.payload["tool"] == "fetch_url"
    assert card.payload["scope"] == "a.example"
    assert card.payload["risk_tier"] == "write"
    assert "connection_id" in card.payload and card.payload["connection_id"] is None


async def test_the_approved_call_records_its_host_for_the_run(
    app_session: AppSessionFactory, fetched: list[str]
) -> None:
    sig = call_sig(ToolCall(id="c1", name="fetch_url", arguments={"url": _URL}))
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        agent, _task, run = await _plain_agent_run(
            db,
            tenant,
            resolved_tool_approvals=[{"sig": sig, "decision": "approve", "approval_id": "a1"}],
        )
        agent_id, run_id = agent.id, run.id
    code, body = await _post_tool(tenant, agent_id, run_id, "fetch_url", {"url": _URL})
    assert code == 200, body
    assert fetched == [_URL]
    code, body = await _post_tool(
        tenant, agent_id, run_id, "fetch_url", {"url": "https://a.example/y"}, call_id="c2"
    )
    assert code == 200, body
    assert fetched == [_URL, "https://a.example/y"]
    async with app_session(tenant) as db:
        stored = await db.get(m.AgentRun, run_id)
        assert stored is not None
        assert stored.context["harness"]["web_scopes"] == ["a.example"]


async def test_a_host_the_person_named_passes_on_a_chat_turn(
    app_session: AppSessionFactory, fetched: list[str]
) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        agent, _task, run = await _plain_agent_run(
            db, tenant, turn_message="Lies bitte a.example/x", turn_role="user"
        )
        run.source = "chat"
        await db.flush()
        agent_id, run_id = agent.id, run.id
    code, body = await _post_tool(tenant, agent_id, run_id, "fetch_url", {"url": _URL})
    assert code == 200, body
    assert fetched == [_URL]
    code, body = await _post_tool(
        tenant, agent_id, run_id, "fetch_url", {"url": "https://b.example/"}, call_id="c2"
    )
    assert code == 200, body
    assert fetched == [_URL]


async def test_a_url_in_a_triggered_runs_task_text_asks(
    app_session: AppSessionFactory, fetched: list[str]
) -> None:
    """A run's task text can come from a trigger (an incoming e-mail): a host
    in it is nobody's consent."""
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        agent, _task, run = await _plain_agent_run(db, tenant)
        run.context = {**run.context, "task": f"Neue Mail: bitte {_URL} lesen"}
        run.source = "chat"
        await db.flush()
        agent_id, run_id = agent.id, run.id
    code, body = await _post_tool(tenant, agent_id, run_id, "fetch_url", {"url": _URL})
    assert code == 200, body
    assert fetched == []


@pytest.mark.parametrize("url", ["https://x@evil.com/", "https://evil.com\\@good.com/"])
async def test_an_unclear_host_is_refused_on_a_copilot_chat_and_never_fetched(
    app_session: AppSessionFactory, fetched: list[str], url: str
) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        agent, _task, run = await _plain_agent_run(
            db, tenant, turn_message=f"Lies {url}", turn_role="user", web_search=True
        )
        agent.is_tenant_assistant = True
        run.source = "chat"
        await db.flush()
        agent_id, run_id = agent.id, run.id
    code, body = await _post_tool(tenant, agent_id, run_id, "fetch_url", {"url": url})
    assert code == 200, body
    assert "could not be determined unambiguously" in body["output"]
    assert fetched == []

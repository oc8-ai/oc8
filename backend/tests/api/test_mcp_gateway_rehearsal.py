"""A rehearsal (test run) through the tool gateway: only provably read-only
calls reach a connection; writes and anything that would wait for a person are
answered with a simulated result, and the run is never parked."""

from __future__ import annotations

import uuid
from typing import Any

import pytest
from sqlalchemy import select

from oc8 import models as m
from tests.api.test_mcp_gateway import _FakeMcp, _rpc, _seed, _token
from tests.conftest import AppSessionFactory

pytestmark = pytest.mark.asyncio

REHEARSAL = {"rehearsal": {"suite_run_id": str(uuid.uuid4()), "case_id": str(uuid.uuid4())}}


@pytest.fixture(autouse=True)
async def _no_session_leaks_between_tests() -> Any:
    from oc8.agent import mcp_pool

    await mcp_pool.close_all()
    yield
    await mcp_pool.close_all()


async def _rehearsal_run(
    app_session: AppSessionFactory, tenant: uuid.UUID, **seed: Any
) -> tuple[str, uuid.UUID]:
    async with app_session(tenant) as db:
        agent_id, run_id, _t = await _seed(db, tenant, **seed)
        run = await db.get(m.AgentRun, run_id)
        assert run is not None
        run.source = "rehearsal"
        run.context = {**run.context, **REHEARSAL}
    return _token(tenant, agent_id, run_id), run_id


async def _call(token: str, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    code, body = await _rpc(token, "tools/call", {"name": name, "arguments": arguments})
    assert code == 200, body
    return body["result"]


async def test_gateway_rehearsal_simulates_writes_and_ask_user(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("oc8.agent.mcp_client.McpSession", _FakeMcp)
    _FakeMcp.calls = []
    tenant = uuid.uuid4()
    token, run_id = await _rehearsal_run(app_session, tenant)

    write = await _call(token, "create_record", {"model": "sale.order"})
    asked = await _call(token, "ask_user", {"question": "Which invoice number?"})

    assert _FakeMcp.calls == []
    assert write["isError"] is False
    assert write["content"][0]["text"].startswith("[test run]")
    assert asked["isError"] is False
    assert asked["content"][0]["text"].startswith("[test run]")
    async with app_session(tenant) as db:
        run = await db.get(m.AgentRun, run_id)
        assert run is not None
        assert "isolated_result" not in run.context

    read = await _call(token, "search_records", {"model": "sale.order"})
    assert read["isError"] is False
    assert [name for name, _args in _FakeMcp.calls] == ["search_records"]


async def test_gateway_rehearsal_never_raises_an_approval(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("oc8.agent.mcp_client.McpSession", _FakeMcp)
    _FakeMcp.calls = []
    tenant = uuid.uuid4()
    token, run_id = await _rehearsal_run(app_session, tenant)

    # Over the department's 3000 EUR threshold: a person would be asked.
    result = await _call(token, "create_record", {"model": "sale.order", "amount_total": 9000})

    assert _FakeMcp.calls == []
    assert result["isError"] is False
    assert "approval" in result["content"][0]["text"]
    async with app_session(tenant) as db:
        run = await db.get(m.AgentRun, run_id)
        assert run is not None
        assert "isolated_result" not in run.context
        assert (await db.execute(select(m.ApprovalRequest))).scalars().all() == []


async def test_gateway_rehearsal_never_parks_an_unroutable_call(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With two connections a name no route resolves has no connection. Should
    the policy ask for an approval anyway (forced here: today the frame denies
    a call without a connection first), a rehearsal must not raise it."""
    from oc8.authz.pdp import Decision, Effect
    from tests.api.test_mcp_gateway import _second_connection

    monkeypatch.setattr(
        "oc8.api.mcp_gateway._authorize",
        lambda *a, **kw: Decision(Effect.REQUIRE_APPROVAL, "over the threshold"),
    )

    _FakeMcp.by_command = {}
    monkeypatch.setattr("oc8.agent.mcp_client.McpSession", _FakeMcp)
    _FakeMcp.calls = []
    tenant = uuid.uuid4()
    frame = {
        "tools": {
            "odoo": {"enabled": True, "read": True, "modify": True, "approval_eur": 3000},
            "gitea": {"enabled": True, "read": True, "modify": True},
        },
        "approval_eur": 3000,
    }
    token, run_id = await _rehearsal_run(app_session, tenant, frame=frame)
    async with app_session(tenant) as db:
        run = await db.get(m.AgentRun, run_id)
        assert run is not None
        agent = await db.get(m.Agent, run.agent_id)
        assert agent is not None
        await _second_connection(
            db,
            tenant,
            agent.department_id,
            name="gitea",
            command="gitea",
            tools=["list_issues", "create_issue"],
        )
        # Both systems, from the department: no single pinned connection.
        run.context = {k: v for k, v in run.context.items() if k != "mcp_connection_id"}

    result = await _call(token, "nowhere_tool", {"amount_total": 9000})

    assert _FakeMcp.calls == []
    assert result["isError"] is False
    assert result["content"][0]["text"].startswith("[test run]")
    async with app_session(tenant) as db:
        run = await db.get(m.AgentRun, run_id)
        assert run is not None
        assert "isolated_result" not in run.context
        assert (await db.execute(select(m.ApprovalRequest))).scalars().all() == []

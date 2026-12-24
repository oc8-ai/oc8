"""The isolated runtime's first step lists the connected systems' tools
beside building the run's preamble, to keep the MCP handshake off the
critical path. Both used to share one database session: the listing
resolved each connection's login on it while the preamble queried it too,
and SQLAlchemy refused the overlap ("This session is provisioning a new
connection; concurrent operations are not permitted") -- the mail
assistant lost its email tools (live 2026-11-30).

Only the login resolution touches the database; it now runs before the
overlap, one connection after another. The overlapping part (starting the
bridges and listing) gets no session at all."""

from __future__ import annotations

import asyncio
import inspect
import uuid
from types import SimpleNamespace
from typing import Any

import pytest

from oc8.agent import mcp_pool
from oc8.api.v1 import internal_agent
from oc8.connections.runtime_env import McpLaunchEnv
from oc8.guardrails.runtime import context_from
from oc8.modelrouter.types import NeutralTool

pytestmark = pytest.mark.asyncio

FRAME = {
    "tools": {
        "email": {"enabled": True, "read": True, "modify": True},
        "odoo": {"enabled": True, "read": True, "modify": True},
    }
}


def _conn(name: str) -> Any:
    return SimpleNamespace(
        id=uuid.uuid4(),
        tenant_id=uuid.uuid4(),
        name=name,
        transport="stdio",
        server_url="",
        config={},
        scopes=None,
    )


async def test_logins_are_resolved_one_at_a_time_and_listing_needs_no_session(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    active = 0
    most = 0
    session = object()

    async def fake_env(conn: Any, db: Any, run: Any, **_: Any) -> McpLaunchEnv:
        nonlocal active, most
        assert db is session
        active += 1
        most = max(most, active)
        await asyncio.sleep(0.01)
        active -= 1
        return McpLaunchEnv({"WHO": conn.name}, reusable=True)

    async def fake_tools(connection_id: uuid.UUID, **kwargs: Any) -> list[NeutralTool]:
        return [NeutralTool(name=f"{kwargs['env']['WHO']}_read", description="", parameters={})]

    async def nothing(*_: Any, **__: Any) -> list[Any]:
        return []

    async def allowed(db: Any, *_: Any) -> bool:
        assert db is session
        return True

    monkeypatch.setattr(internal_agent, "_mcp_env", fake_env)
    # Whose data the listing may name is a database question; there is none.
    monkeypatch.setattr(internal_agent, "_resources_allowed", allowed)
    monkeypatch.setattr(mcp_pool, "tools", fake_tools)
    monkeypatch.setattr(mcp_pool, "resources", nothing)
    monkeypatch.setattr(mcp_pool, "prompt_names", nothing)

    prepared = await internal_agent._prepare_connection_tools(
        session,  # type: ignore[arg-type]
        run=SimpleNamespace(),  # type: ignore[arg-type]
        dept=SimpleNamespace(frame=FRAME),  # type: ignore[arg-type]
        conns=[_conn("email"), _conn("odoo")],
        pinned={"narrowing": {}},
        # No database here: the agent's rules are handed in.
        guardrails=context_from(
            payload={"narrowing": {}}, frame=FRAME, statuses={}, agent_threshold_eur=None
        ),
    )
    assert most == 1
    # What runs beside the preamble takes no session to misuse.
    assert "db" not in inspect.signature(internal_agent._list_connection_tools).parameters
    (
        schemas,
        routes,
        unavailable,
        _resources,
        _prompts,
    ) = await internal_agent._list_connection_tools(prepared)
    assert unavailable == []
    assert sorted(s["name"] for s in schemas) == ["email_read", "odoo_read"]
    assert set(routes) == {"email_read", "odoo_read"}


async def test_a_login_that_fails_to_resolve_is_named_not_dropped(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def failing_env(*_: Any, **__: Any) -> McpLaunchEnv:
        raise RuntimeError("secret store unreachable")

    monkeypatch.setattr(internal_agent, "_mcp_env", failing_env)
    prepared = await internal_agent._prepare_connection_tools(
        object(),  # type: ignore[arg-type]
        run=SimpleNamespace(),  # type: ignore[arg-type]
        dept=SimpleNamespace(frame=FRAME),  # type: ignore[arg-type]
        conns=[_conn("email")],
        pinned={"narrowing": {}},
        # No database here: the agent's rules are handed in.
        guardrails=context_from(
            payload={"narrowing": {}}, frame=FRAME, statuses={}, agent_threshold_eur=None
        ),
    )
    schemas, _routes, unavailable, _r, _p = await internal_agent._list_connection_tools(prepared)
    assert schemas == []
    assert unavailable == [{"name": "email", "reason": "secret store unreachable"}]

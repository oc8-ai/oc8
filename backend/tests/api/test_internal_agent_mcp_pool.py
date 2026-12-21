"""Isolated /tool and /step must reuse mcp_pool instead of a fresh McpSession."""

from __future__ import annotations

import uuid
from typing import Any

import pytest

from oc8.modelrouter.types import NeutralTool


def _agent_token(tenant: uuid.UUID, agent_id: uuid.UUID, run_id: uuid.UUID) -> str:
    from oc8.auth import get_identity_provider

    return get_identity_provider().mint(
        tenant_id=tenant,
        subject=f"agent:{agent_id}",
        role="agent_default",
        kind="agent",
        scopes=[f"run:{run_id}"],
    )


async def _seed_mcp_run(
    db: Any,
    tenant: uuid.UUID,
    *,
    oauth: bool = False,
    http: bool = False,
) -> tuple[uuid.UUID, uuid.UUID, uuid.UUID]:
    """Agent + run bound to an odoo MCP connection. Returns (agent_id, run_id, conn_id)."""
    from oc8 import models as m

    dept = m.Department(
        tenant_id=tenant,
        name="Vertrieb",
        frame={"tools": {"odoo": {"enabled": True, "read": True, "modify": True}}},
    )
    db.add(dept)
    await db.flush()
    agent = m.Agent(
        tenant_id=tenant,
        department_id=dept.id,
        name="Nora",
        status="running",
        narrowing={},
        definition={},
        presentation={},
    )
    db.add(agent)
    await db.flush()
    cfg: dict[str, Any] = {"command": "x", "args": []}
    if oauth:
        cfg["secret_env"] = {"GRAPH_ACCESS_TOKEN": "oauth:graph_access_token"}
    conn = m.McpConnection(
        tenant_id=tenant,
        department_id=dept.id,
        name="odoo",
        transport="http" if http else "stdio",
        server_url="https://odoo.example.test/mcp" if http else "stdio://odoo",
        connected=True,
        config=cfg,
        scopes={"read": ["search_records"], "write": ["create_record"]},
    )
    task = m.Task(
        tenant_id=tenant,
        department_id=dept.id,
        assigned_agent_id=agent.id,
        title="Angebot",
        state="in_progress",
    )
    db.add_all([conn, task])
    await db.flush()
    run = m.AgentRun(
        tenant_id=tenant,
        agent_id=agent.id,
        task_id=task.id,
        state="running",
        # Listed, as a run is before it calls a tool: where its tools take a file is known.
        context={
            "task": "x",
            "mcp_connection_id": str(conn.id),
            "tool_file_arguments": {},
            "tool_file_connections": ["odoo"],
        },
    )
    db.add(run)
    await db.flush()
    return agent.id, run.id, conn.id


async def _post_tool(
    tenant: uuid.UUID,
    agent_id: uuid.UUID,
    run_id: uuid.UUID,
    name: str,
    arguments: dict[str, Any],
) -> tuple[int, dict[str, Any]]:
    from asgi_lifespan import LifespanManager
    from httpx import ASGITransport, AsyncClient

    from oc8.main import create_app

    token = _agent_token(tenant, agent_id, run_id)
    app = create_app()
    async with LifespanManager(app):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
            r = await c.post(
                f"/api/v1/internal/agent/{run_id}/tool",
                json={"id": "c1", "name": name, "arguments": arguments},
                headers={"Authorization": f"Bearer {token}"},
            )
            return r.status_code, (r.json() if r.content else {})


async def _post_finish(
    tenant: uuid.UUID, agent_id: uuid.UUID, run_id: uuid.UUID
) -> tuple[int, dict[str, Any]]:
    from asgi_lifespan import LifespanManager
    from httpx import ASGITransport, AsyncClient

    from oc8.main import create_app

    token = _agent_token(tenant, agent_id, run_id)
    app = create_app()
    async with LifespanManager(app):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
            r = await c.post(
                f"/api/v1/internal/agent/{run_id}/finish",
                json={"status": "done", "output": "fertig"},
                headers={"Authorization": f"Bearer {token}"},
            )
            return r.status_code, (r.json() if r.content else {})


async def _post_step(
    tenant: uuid.UUID, agent_id: uuid.UUID, run_id: uuid.UUID
) -> tuple[int, dict[str, Any]]:
    from asgi_lifespan import LifespanManager
    from httpx import ASGITransport, AsyncClient

    from oc8.main import create_app

    token = _agent_token(tenant, agent_id, run_id)
    app = create_app()
    async with LifespanManager(app):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
            r = await c.post(
                f"/api/v1/internal/agent/{run_id}/step",
                headers={"Authorization": f"Bearer {token}"},
            )
            return r.status_code, (r.json() if r.content else {})


class _ForbiddenSession:
    """Raised if /tool or /step still builds a direct McpSession."""

    def __init__(self, *a: Any, **kw: Any) -> None:
        raise AssertionError("McpSession must not be constructed; use mcp_pool")


@pytest.mark.asyncio
async def test_two_tool_calls_share_one_pool_call_setup(
    app_session: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The second /tool must pass reusable=True for a non-oauth cfg."""
    seen: list[bool] = []

    async def fake_call(connection_id: uuid.UUID, *, reusable: bool = True, **kwargs: Any) -> str:
        seen.append(reusable)
        return "ok"

    monkeypatch.setattr("oc8.api.v1.internal_agent.mcp_pool.call", fake_call)
    monkeypatch.setattr("oc8.agent.mcp_client.McpSession", _ForbiddenSession)

    tenant = uuid.uuid4()
    async with app_session(tenant) as db:  # type: ignore[operator]
        agent_id, run_id, _conn_id = await _seed_mcp_run(db, tenant)

    code1, body1 = await _post_tool(
        tenant, agent_id, run_id, "search_records", {"model": "crm.lead"}
    )
    code2, body2 = await _post_tool(
        tenant, agent_id, run_id, "search_records", {"model": "crm.lead"}
    )

    assert code1 == 200 and code2 == 200, (body1, body2)
    assert seen == [True, True]


@pytest.mark.asyncio
async def test_oauth_tool_call_passes_reusable_false(
    app_session: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[bool] = []

    async def fake_call(connection_id: uuid.UUID, *, reusable: bool = True, **kwargs: Any) -> str:
        seen.append(reusable)
        return "ok"

    async def fake_env(*a: Any, **kw: Any) -> dict[str, str]:
        return {"GRAPH_ACCESS_TOKEN": "minted"}

    monkeypatch.setattr("oc8.api.v1.internal_agent.mcp_pool.call", fake_call)
    # Only the mint is faked: the run's own resolution decides `reusable`.
    monkeypatch.setattr("oc8.connections.runtime_env.resolve_mcp_env", fake_env)
    monkeypatch.setattr("oc8.agent.mcp_client.McpSession", _ForbiddenSession)

    tenant = uuid.uuid4()
    async with app_session(tenant) as db:  # type: ignore[operator]
        agent_id, run_id, _conn_id = await _seed_mcp_run(db, tenant, oauth=True)

    code, body = await _post_tool(tenant, agent_id, run_id, "search_records", {"model": "crm.lead"})
    assert code == 200, body
    assert seen == [False]


@pytest.mark.asyncio
async def test_finish_closes_the_pool(app_session: object, monkeypatch: pytest.MonkeyPatch) -> None:
    closed: list[uuid.UUID] = []

    async def fake_close(connection_id: uuid.UUID) -> None:
        closed.append(connection_id)

    monkeypatch.setattr("oc8.api.v1.internal_agent.mcp_pool.close", fake_close)

    tenant = uuid.uuid4()
    async with app_session(tenant) as db:  # type: ignore[operator]
        agent_id, run_id, conn_id = await _seed_mcp_run(db, tenant)

    code, body = await _post_finish(tenant, agent_id, run_id)
    assert code == 200, body
    assert closed == [conn_id]


@pytest.mark.asyncio
async def test_first_step_lists_tools_through_the_pool(
    app_session: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Schema discovery on the first /step must go through mcp_pool.tools."""
    from oc8.modelrouter.types import CompletionResult, Usage

    seen: list[bool] = []

    async def fake_tools(
        connection_id: uuid.UUID, *, reusable: bool = True, **kwargs: Any
    ) -> list[NeutralTool]:
        seen.append(reusable)
        return [
            NeutralTool(
                name="search_records",
                description="search",
                parameters={"type": "object", "properties": {}},
            )
        ]

    async def fake_complete(*args: object, **kw: object) -> CompletionResult:
        return CompletionResult(
            text="fertig",
            tool_calls=[],
            usage=Usage(tokens_in=1, tokens_out=1),
            stop_reason="stop",
            provider="fake",
            model="fake",
        )

    def _as_stream(fake: Any) -> Any:
        from oc8.modelrouter import chunk_from_result

        async def _stream(*args: object, **kw: object) -> Any:
            yield chunk_from_result(await fake(*args, **kw))

        return _stream

    monkeypatch.setattr("oc8.api.v1.internal_agent.mcp_pool.tools", fake_tools)
    monkeypatch.setattr("oc8.agent.mcp_client.McpSession", _ForbiddenSession)
    monkeypatch.setattr(
        "oc8.api.v1.internal_agent.stream_completion_with_fallback", _as_stream(fake_complete)
    )

    tenant = uuid.uuid4()
    async with app_session(tenant) as db:  # type: ignore[operator]
        agent_id, run_id, _conn_id = await _seed_mcp_run(db, tenant)

    code, body = await _post_step(tenant, agent_id, run_id)
    assert code == 200, body
    assert seen == [True]


@pytest.mark.asyncio
async def test_a_tool_call_carries_its_runs_files(
    app_session: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    """/tool hands the pool the run the call belongs to, so a file the tool
    takes resolves among the run's files and a file it returns is kept."""
    from oc8.agent.run_files import RunFiles

    seen: list[Any] = []

    async def fake_call(connection_id: uuid.UUID, **kwargs: Any) -> str:
        seen.append(kwargs.get("files"))
        return "ok"

    monkeypatch.setattr("oc8.api.v1.internal_agent.mcp_pool.call", fake_call)
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:  # type: ignore[operator]
        agent_id, run_id, _conn_id = await _seed_mcp_run(db, tenant)

    code, body = await _post_tool(tenant, agent_id, run_id, "search_records", {"model": "x"})
    assert code == 200, body
    [files] = seen
    assert isinstance(files, RunFiles)
    assert (files.tenant_id, files.run_id, files.agent_id) == (tenant, run_id, agent_id)


# ------------------------------------------------- one launch, one pool key

#: The launch arguments `mcp_pool.pool_key` takes.
_LAUNCH_KEYS = (
    "command",
    "args",
    "env",
    "transport",
    "server_url",
    "headers",
    "http_tools",
    "login",
)


def _key_of(connection_id: uuid.UUID, kwargs: dict[str, Any]) -> Any:
    """The pool key a captured `mcp_pool` call would be pooled under."""
    from oc8.agent import mcp_pool

    return mcp_pool.pool_key(
        connection_id,
        kwargs.get("identity", mcp_pool.NOBODY),
        **{k: kwargs.get(k) for k in _LAUNCH_KEYS},
    )


class _PooledSession:
    """A bridge behind the real pool, for any transport. Counts handshakes."""

    opened = 0
    closed = 0
    sessions: list[_PooledSession] = []

    def __init__(self, *a: Any, **kw: Any) -> None:
        self.env = dict(a[2] or {}) if len(a) > 2 else {}
        self.tools = [
            NeutralTool(
                name="search_records",
                description="search",
                parameters={"type": "object", "properties": {}},
            )
        ]
        self.resources: list[dict[str, str]] = []
        self.prompt_names: list[str] = []
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.reads: list[str] = []
        type(self).sessions.append(self)

    async def __aenter__(self) -> _PooledSession:
        type(self).opened += 1
        return self

    async def __aexit__(self, *a: Any) -> None:
        type(self).closed += 1

    async def ping(self) -> None:
        return None

    async def call(self, tool: str, arguments: dict[str, Any]) -> str:
        self.calls.append((tool, arguments))
        return f"ok:{tool}"

    async def read_resource(self, uri: str) -> str:
        self.reads.append(uri)
        return "body"


@pytest.fixture
async def real_pool(monkeypatch: pytest.MonkeyPatch) -> Any:
    from oc8.agent import mcp_pool

    monkeypatch.setattr("oc8.agent.mcp_client.McpSession", _PooledSession)
    _PooledSession.opened = 0
    _PooledSession.closed = 0
    _PooledSession.sessions = []
    await mcp_pool.close_all()
    yield mcp_pool
    await mcp_pool.close_all()


async def _read_resource(tenant: uuid.UUID, run_id: uuid.UUID, app_session: Any) -> str:
    from oc8 import models as m
    from oc8.agent.control_tools import _execute_read_resource
    from oc8.modelrouter.types import ToolCall

    async with app_session(tenant) as db:
        run = await db.get(m.AgentRun, run_id)
        agent = await db.get(m.Agent, run.agent_id)
        outcome = await _execute_read_resource(
            db,
            tenant_id=tenant,
            agent=agent,
            tc=ToolCall(
                id="r1",
                name="read_resource",
                arguments={"connection": "odoo", "uri": "odoo://res.partner/fields"},
            ),
            run_id=run_id,
        )
    return outcome.output


@pytest.mark.asyncio
async def test_every_call_site_builds_one_pool_key_for_one_launch(
    app_session: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A listing, a call and a resource read of one launch of an HTTP
    connection land on one key: one that left out the server's address
    opened another session and evicted the calls' one."""
    from oc8.modelrouter.types import CompletionResult, Usage

    seen: dict[str, dict[str, Any]] = {}

    async def fake_tools(connection_id: uuid.UUID, **kwargs: Any) -> list[NeutralTool]:
        seen["tools"] = kwargs
        return [
            NeutralTool(
                name="search_records",
                description="search",
                parameters={"type": "object", "properties": {}},
            )
        ]

    async def fake_names(connection_id: uuid.UUID, **kwargs: Any) -> list[Any]:
        return []

    async def fake_call(connection_id: uuid.UUID, **kwargs: Any) -> str:
        seen["call"] = kwargs
        return "ok"

    async def fake_read(connection_id: uuid.UUID, **kwargs: Any) -> str:
        seen["read_resource"] = kwargs
        return "body"

    async def fake_complete(*args: object, **kw: object) -> CompletionResult:
        return CompletionResult(
            text="fertig",
            tool_calls=[],
            usage=Usage(tokens_in=1, tokens_out=1),
            stop_reason="stop",
            provider="fake",
            model="fake",
        )

    async def _stream(*args: object, **kw: object) -> Any:
        from oc8.modelrouter import chunk_from_result

        yield chunk_from_result(await fake_complete(*args, **kw))

    monkeypatch.setattr("oc8.agent.mcp_pool.tools", fake_tools)
    monkeypatch.setattr("oc8.agent.mcp_pool.resources", fake_names)
    monkeypatch.setattr("oc8.agent.mcp_pool.prompt_names", fake_names)
    monkeypatch.setattr("oc8.agent.mcp_pool.call", fake_call)
    monkeypatch.setattr("oc8.agent.mcp_pool.read_resource", fake_read)
    monkeypatch.setattr("oc8.api.v1.internal_agent.stream_completion_with_fallback", _stream)

    tenant = uuid.uuid4()
    async with app_session(tenant) as db:  # type: ignore[operator]
        agent_id, run_id, conn_id = await _seed_mcp_run(db, tenant, http=True)

    code, body = await _post_step(tenant, agent_id, run_id)
    assert code == 200, body
    code, body = await _post_tool(tenant, agent_id, run_id, "search_records", {"model": "x"})
    assert code == 200, body
    assert await _read_resource(tenant, run_id, app_session) == "body"

    assert set(seen) == {"tools", "call", "read_resource"}
    keys = {site: _key_of(conn_id, kwargs) for site, kwargs in seen.items()}
    assert keys["tools"] == keys["call"] == keys["read_resource"], keys
    assert seen["read_resource"]["server_url"] == "https://odoo.example.test/mcp"


@pytest.mark.asyncio
async def test_a_resource_read_reuses_an_http_calls_session(
    app_session: object, real_pool: Any
) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:  # type: ignore[operator]
        agent_id, run_id, conn_id = await _seed_mcp_run(db, tenant, http=True)

    code, body = await _post_tool(tenant, agent_id, run_id, "search_records", {"model": "x"})
    assert code == 200, body
    assert await _read_resource(tenant, run_id, app_session) == "body"

    assert _PooledSession.opened == 1, "the read opened a session of its own"
    assert _PooledSession.closed == 0, "and evicted the call's"
    [session] = _PooledSession.sessions
    assert session.reads == ["odoo://res.partner/fields"]
    assert real_pool.live_count(conn_id) == 1

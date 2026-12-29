"""Isolated /tool and /step must reuse mcp_pool instead of a fresh McpSession."""

from __future__ import annotations

import uuid
from typing import Any

import pytest

from oc8.modelrouter.types import NeutralTool
from tests.data_rights.rights import NOBODY_ASKED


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
            **NOBODY_ASKED,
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
async def test_oauth_tool_call_is_pooled_under_its_token(
    app_session: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A minted token is part of the key (its fingerprint), so the session
    is kept: a refreshed token is a new key on the first call that gets it."""
    seen: list[bool] = []
    identities: list[Any] = []

    async def fake_call(connection_id: uuid.UUID, *, reusable: bool = True, **kwargs: Any) -> str:
        seen.append(reusable)
        identities.append(kwargs["identity"])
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

    for _ in range(2):
        code, body = await _post_tool(
            tenant, agent_id, run_id, "search_records", {"model": "crm.lead"}
        )
        assert code == 200, body
    assert seen == [True, True]
    assert identities[0] == identities[1]


@pytest.mark.asyncio
async def test_finish_leaves_the_pool_to_its_idle_timeout(
    app_session: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    """/finish no longer closes the connection's sessions: that ended reuse
    across runs and could cut another run's call in half. The idle timeout
    reaps them."""
    closed: list[uuid.UUID] = []

    async def fake_close(connection_id: uuid.UUID) -> None:
        closed.append(connection_id)

    monkeypatch.setattr("oc8.api.v1.internal_agent.mcp_pool.close", fake_close)

    tenant = uuid.uuid4()
    async with app_session(tenant) as db:  # type: ignore[operator]
        agent_id, run_id, _conn_id = await _seed_mcp_run(db, tenant)

    code, body = await _post_finish(tenant, agent_id, run_id)
    assert code == 200, body
    assert closed == []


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


# ------------------------------------------------- reuse under the identity
#
# The real pool behind /tool, the bridge faked at the class every caller
# constructs. The identity decides which session a call may be given.

_ODOO_CFG: dict[str, Any] = {
    "_plugin_name": "odoo_mcp",
    "_connection_key": "primary",
    "command": "uv",
    "args": ["tool", "run", "mcp-server-odoo"],
    "env": {},
    "secret_env": {},
}
_RW = {"enabled": True, "read": True, "modify": True}


async def _department(db: Any, tenant: uuid.UUID, name: str = "Vertrieb") -> Any:
    from oc8 import models as m

    dept = m.Department(tenant_id=tenant, name=name, frame={"tools": {"odoo": dict(_RW)}})
    db.add(dept)
    await db.flush()
    return dept


async def _agent(db: Any, tenant: uuid.UUID, dept: Any, **extra: Any) -> Any:
    from oc8 import models as m

    agent = m.Agent(
        tenant_id=tenant,
        department_id=dept.id,
        name="Nora",
        status="running",
        narrowing={},
        definition={},
        presentation={},
        **extra,
    )
    db.add(agent)
    await db.flush()
    return agent


async def _person(db: Any, tenant: uuid.UUID, subject: str) -> uuid.UUID:
    from oc8 import models as m

    row = m.OrgMember(
        tenant_id=tenant,
        subject=subject,
        subject_uuid=uuid.uuid4(),
        display_name=subject,
        email=subject,
    )
    db.add(row)
    await db.flush()
    return row.id


async def _run(
    db: Any, tenant: uuid.UUID, agent: Any, conn: Any, *, acting: uuid.UUID | None = None
) -> uuid.UUID:
    from oc8 import models as m

    task = m.Task(
        tenant_id=tenant,
        department_id=agent.department_id,
        assigned_agent_id=agent.id,
        title="Angebot",
        state="in_progress",
    )
    db.add(task)
    await db.flush()
    context: dict[str, Any] = {
        "task": "x",
        "mcp_connection_id": str(conn.id),
        "tool_file_arguments": {},
        "tool_file_connections": ["odoo"],
    }
    if acting is not None:
        context["on_behalf_of"] = str(acting)
    run = m.AgentRun(
        tenant_id=tenant,
        agent_id=agent.id,
        task_id=task.id,
        state="running",
        context={**NOBODY_ASKED, **context},
    )
    db.add(run)
    await db.flush()
    return run.id


async def _odoo(db: Any, tenant: uuid.UUID, dept: Any | None = None) -> Any:
    """The Odoo integration's one row (no login on it)."""
    from oc8 import models as m

    conn = m.McpConnection(
        tenant_id=tenant,
        department_id=dept.id if dept is not None else None,
        name="odoo",
        transport="stdio",
        server_url="",
        connected=True,
        config=dict(_ODOO_CFG),
    )
    db.add(conn)
    await db.flush()
    return conn


async def _login(
    db: Any, tenant: uuid.UUID, *, owner: uuid.UUID | None = None, password: str = "pw-1"
) -> Any:
    """A saved Odoo login, through the credentials service."""
    from oc8.credentials.service import create_credential

    return await create_credential(
        db,
        tenant_id=tenant,
        name=f"odoo {owner or 'organisation'}",
        credential_type="odoo_login",
        field_values={
            "url": "https://odoo.acme.test",
            "database": "acme",
            "username": "bot" if owner is None else str(owner)[:8],
            "password": password,
        },
        owner_member_id=owner,
    )


@pytest.fixture
def odoo_plugin(monkeypatch: pytest.MonkeyPatch) -> Any:
    """The real plugins on disk (the Odoo login type) and a key for secrets."""
    import base64
    from pathlib import Path

    from oc8 import config

    monkeypatch.setenv("OC8_CAPAS_PATH", str(Path(__file__).resolve().parents[3] / "capas"))
    config.get_settings.cache_clear()
    settings = config.get_settings()
    monkeypatch.setattr(
        settings, "secret_kek", base64.b64encode(bytes(range(32))).decode(), raising=False
    )
    yield
    config.get_settings.cache_clear()


async def _enable_odoo(app_session: Any, tenant: uuid.UUID) -> None:
    from tests.connections.helpers import enable_plugin_row

    await enable_plugin_row(app_session, tenant, "odoo_mcp")


async def _search(tenant: uuid.UUID, agent_id: uuid.UUID, run_id: uuid.UUID) -> dict[str, Any]:
    code, body = await _post_tool(tenant, agent_id, run_id, "search_records", {"model": "x"})
    assert code == 200, body
    return body


@pytest.mark.asyncio
async def test_a_saved_login_reuses_one_session_across_calls_and_runs(
    app_session: object, real_pool: Any, odoo_plugin: None
) -> None:
    tenant = uuid.uuid4()
    await _enable_odoo(app_session, tenant)
    async with app_session(tenant) as db:  # type: ignore[operator]
        dept = await _department(db, tenant)
        agent = await _agent(db, tenant, dept)
        conn = await _odoo(db, tenant)
        await _login(db, tenant)
        first = await _run(db, tenant, agent, conn)
        second = await _run(db, tenant, agent, conn)

    await _search(tenant, agent.id, first)
    await _search(tenant, agent.id, first)
    await _search(tenant, agent.id, second)

    assert _PooledSession.opened == 1
    assert [c[0] for c in _PooledSession.sessions[0].calls] == ["search_records"] * 3


@pytest.mark.asyncio
async def test_two_members_on_one_saved_login_never_share_a_session(
    app_session: object, real_pool: Any, odoo_plugin: None
) -> None:
    """The same organisation login, so byte-identical environments: only the
    person the run acts for tells the sessions apart."""
    tenant = uuid.uuid4()
    await _enable_odoo(app_session, tenant)
    async with app_session(tenant) as db:  # type: ignore[operator]
        dept = await _department(db, tenant)
        agent = await _agent(db, tenant, dept)
        conn = await _odoo(db, tenant)
        await _login(db, tenant)
        anna = await _person(db, tenant, "anna@acme.test")
        ben = await _person(db, tenant, "ben@acme.test")
        for_anna = await _run(db, tenant, agent, conn, acting=anna)
        for_ben = await _run(db, tenant, agent, conn, acting=ben)

    await _search(tenant, agent.id, for_anna)
    await _search(tenant, agent.id, for_ben)
    await _search(tenant, agent.id, for_anna)

    assert _PooledSession.opened == 2
    assert {k.identity.on_behalf_of for k in real_pool._LANES} == {anna, ben}
    anna_session, ben_session = _PooledSession.sessions
    assert anna_session.env == ben_session.env  # nothing but the identity differs
    assert len(anna_session.calls) == 2 and len(ben_session.calls) == 1


@pytest.mark.asyncio
async def test_two_departments_never_share_a_session(app_session: object, real_pool: Any) -> None:
    """One legacy connection, the same config and environment, reached by
    agents of two departments."""
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:  # type: ignore[operator]
        _agent_id, sales_run, conn_id = await _seed_mcp_run(db, tenant)
        from oc8 import models as m

        conn = await db.get(m.McpConnection, conn_id)
        marketing = await _department(db, tenant, "Marketing")
        other = await _agent(db, tenant, marketing)
        marketing_run = await _run(db, tenant, other, conn)
        sales_agent = (await db.get(m.AgentRun, sales_run)).agent_id

    await _search(tenant, sales_agent, sales_run)
    await _search(tenant, other.id, marketing_run)

    assert _PooledSession.opened == 2
    assert {k.identity.department_id for k in real_pool._LANES} == {
        marketing.id,
        (await _department_of(app_session, tenant, sales_agent)),
    }


async def _department_of(app_session: Any, tenant: uuid.UUID, agent_id: uuid.UUID) -> uuid.UUID:
    from oc8 import models as m

    async with app_session(tenant) as db:
        agent = await db.get(m.Agent, agent_id)
        return agent.department_id


@pytest.mark.asyncio
async def test_a_revoked_login_is_refused_on_the_next_call_although_its_session_is_warm(
    app_session: object, real_pool: Any, odoo_plugin: None
) -> None:
    """The access decision is made for every call: a warm session of a login
    that is gone serves no further call."""
    from oc8 import models as m

    tenant = uuid.uuid4()
    await _enable_odoo(app_session, tenant)
    async with app_session(tenant) as db:  # type: ignore[operator]
        dept = await _department(db, tenant)
        agent = await _agent(db, tenant, dept)
        conn = await _odoo(db, tenant)
        anna = await _person(db, tenant, "anna@acme.test")
        own = await _login(db, tenant, owner=anna)
        db.add(m.AgentToolAccess(tenant_id=tenant, agent_id=agent.id, tool_key="odoo", mode="user"))
        run_id = await _run(db, tenant, agent, conn, acting=anna)

    first = await _search(tenant, agent.id, run_id)
    assert "ERROR" not in str(first), first
    assert real_pool.live_count(conn.id) == 1

    async with app_session(tenant) as db:  # type: ignore[operator]
        await db.delete(await db.get(m.Credential, own.id))

    second = await _search(tenant, agent.id, run_id)
    output = str(second.get("output", ""))
    assert "ERROR" in output and "connection_required" in output, second
    [session] = _PooledSession.sessions
    assert [c[0] for c in session.calls] == ["search_records"], "only the first reached it"


async def _per_member_world(
    app_session: Any,
) -> tuple[uuid.UUID, Any, Any, uuid.UUID, Any, uuid.UUID]:
    """An agent acting with each person's own login (access "user"), a run
    acting for Anna and her own Odoo login. Returns (tenant, agent, conn,
    anna, her login, run id)."""
    from oc8 import models as m

    tenant = uuid.uuid4()
    await _enable_odoo(app_session, tenant)
    async with app_session(tenant) as db:
        dept = await _department(db, tenant)
        agent = await _agent(db, tenant, dept)
        conn = await _odoo(db, tenant)
        anna = await _person(db, tenant, "anna@acme.test")
        own = await _login(db, tenant, owner=anna)
        db.add(m.AgentToolAccess(tenant_id=tenant, agent_id=agent.id, tool_key="odoo", mode="user"))
        run_id = await _run(db, tenant, agent, conn, acting=anna)
    return tenant, agent, conn, anna, own, run_id


async def _refused_on_the_warm_session(
    tenant: uuid.UUID, agent: Any, run_id: uuid.UUID, real_pool: Any, conn: Any
) -> None:
    """The next call is refused, although Anna's session is still warm, and
    the bridge only ever saw the first call."""
    assert real_pool.live_count(conn.id) == 1, "still warm"
    second = await _search(tenant, agent.id, run_id)
    output = str(second.get("output", ""))
    assert "ERROR" in output, second
    [session] = _PooledSession.sessions
    assert [c[0] for c in session.calls] == ["search_records"], "only the first reached it"


@pytest.mark.asyncio
async def test_a_revoked_tool_access_is_refused_on_the_next_call_although_its_session_is_warm(
    app_session: object, real_pool: Any, odoo_plugin: None
) -> None:
    """The agent's access row that lent Anna's own login is removed: no
    other login resolves, and the warm session serves no further call."""
    from sqlalchemy import delete

    from oc8 import models as m

    tenant, agent, conn, _anna, _own, run_id = await _per_member_world(app_session)
    first = await _search(tenant, agent.id, run_id)
    assert "ERROR" not in str(first), first

    async with app_session(tenant) as db:  # type: ignore[operator]
        await db.execute(delete(m.AgentToolAccess).where(m.AgentToolAccess.agent_id == agent.id))

    await _refused_on_the_warm_session(tenant, agent, run_id, real_pool, conn)


@pytest.mark.asyncio
async def test_an_ended_seat_is_refused_on_the_next_call_although_its_session_is_warm(
    app_session: object, real_pool: Any, odoo_plugin: None
) -> None:
    """Anna leaves the organisation (her membership ends; written directly,
    so nothing closes her session): the run acts for nobody now, and her
    warm session serves no further call."""
    import datetime as dt

    from oc8 import models as m

    tenant, agent, conn, anna, _own, run_id = await _per_member_world(app_session)
    first = await _search(tenant, agent.id, run_id)
    assert "ERROR" not in str(first), first

    async with app_session(tenant) as db:  # type: ignore[operator]
        member = await db.get(m.OrgMember, anna)
        member.deleted_at = dt.datetime.now(tz=dt.UTC)

    await _refused_on_the_warm_session(tenant, agent, run_id, real_pool, conn)


@pytest.mark.asyncio
async def test_deleting_a_persons_login_closes_their_sessions(
    app_session: object, real_pool: Any, odoo_plugin: None
) -> None:
    """Her login's secret does not linger in an idle bridge until the idle
    timeout: the delete closes every session acting for her."""
    from oc8.credentials.service import delete_credential

    tenant, agent, conn, anna, own, run_id = await _per_member_world(app_session)
    await _search(tenant, agent.id, run_id)
    assert real_pool.live_count(conn.id) == 1

    async with app_session(tenant) as db:  # type: ignore[operator]
        await delete_credential(db, tenant_id=tenant, credential_id=own.id, force=True)
    await _after_commit()

    assert real_pool.live_count(conn.id) == 0
    assert _PooledSession.closed == 1
    assert not any(k.identity.on_behalf_of == anna for k in real_pool._LANES)


@pytest.mark.asyncio
async def test_revoking_a_persons_oauth_sign_in_closes_their_sessions(
    app_session: object, real_pool: Any, odoo_plugin: None
) -> None:
    from oc8 import models as m
    from oc8.connections.revoke import revoke_oauth_connection
    from tests.connections.helpers import oauth_row

    tenant = uuid.uuid4()
    async with app_session(tenant) as db:  # type: ignore[operator]
        anna = await _person(db, tenant, "anna@acme.test")
        ben = await _person(db, tenant, "ben@acme.test")
    mine = await oauth_row(app_session, tenant, owner=anna)  # type: ignore[arg-type]
    conn_id = uuid.uuid4()
    for person in (anna, ben):
        await real_pool.call(
            conn_id,
            command="x",
            args=[],
            env={"GRAPH_ACCESS_TOKEN": f"token-of-{person}"},
            tool="mail_get",
            arguments={},
            identity=real_pool.SessionIdentity(person, uuid.uuid4(), "modify"),
        )
    assert real_pool.live_count(conn_id) == 2

    async with app_session(tenant) as db:  # type: ignore[operator]
        await revoke_oauth_connection(db, await db.get(m.OAuthConnection, mine))
    await _after_commit()

    assert {k.identity.on_behalf_of for k in real_pool._LANES} == {ben}


async def _after_commit() -> None:
    """The closes a delete queued for after its commit, done."""
    import asyncio

    from oc8.realtime import emit

    await asyncio.gather(*list(emit._after_commit_tasks))


async def _shared_login_world(
    app_session: Any,
) -> tuple[uuid.UUID, Any, Any, Any, uuid.UUID, uuid.UUID, uuid.UUID]:
    """One organisation Odoo login (no owner) serving three runs of one
    agent: for Anna, for Ben, and for nobody. Returns (tenant, agent, conn,
    the login, anna, ben, and the three run ids' first: Anna's)."""
    tenant = uuid.uuid4()
    await _enable_odoo(app_session, tenant)
    async with app_session(tenant) as db:  # type: ignore[operator]
        dept = await _department(db, tenant)
        agent = await _agent(db, tenant, dept)
        conn = await _odoo(db, tenant)
        shared = await _login(db, tenant)
        anna = await _person(db, tenant, "anna@acme.test")
        ben = await _person(db, tenant, "ben@acme.test")
        runs = [
            await _run(db, tenant, agent, conn, acting=anna),
            await _run(db, tenant, agent, conn, acting=ben),
            await _run(db, tenant, agent, conn),
        ]
    for run_id in runs:
        await _search(tenant, agent.id, run_id)
    return tenant, agent, conn, shared, anna, ben, runs[0]


@pytest.mark.asyncio
async def test_deleting_an_organisation_login_closes_every_session_started_with_it(
    app_session: object, real_pool: Any, odoo_plugin: None
) -> None:
    """No owner to close by: the sessions started with the login, whoever
    they act for (nobody included), go once the delete commits."""
    from oc8.credentials.service import delete_credential

    tenant, _agent, conn, shared, _anna, _ben, _run_id = await _shared_login_world(app_session)
    assert real_pool.live_count(conn.id) == 3
    assert {k.identity.login for k in real_pool._LANES} == {shared.id}

    async with app_session(tenant) as db:  # type: ignore[operator]
        await delete_credential(db, tenant_id=tenant, credential_id=shared.id, force=True)
    await _after_commit()

    assert real_pool.live_count(conn.id) == 0
    assert _PooledSession.closed == 3
    assert not real_pool._LANES


@pytest.mark.asyncio
async def test_a_login_delete_closes_nothing_before_its_commit_nor_after_a_rollback(
    app_session: object, real_pool: Any, odoo_plugin: None
) -> None:
    from oc8 import models as m
    from oc8.connections.revoke import delete_credential_with_secrets

    tenant, agent, conn, _anna, own, run_id = await _per_member_world(app_session)
    await _search(tenant, agent.id, run_id)

    async with app_session(tenant) as db:  # type: ignore[operator]
        await delete_credential_with_secrets(db, await db.get(m.Credential, own.id))
        await _after_commit()
        assert real_pool.live_count(conn.id) == 1, "closed before the delete committed"
        await db.rollback()
    await _after_commit()

    assert real_pool.live_count(conn.id) == 1
    assert _PooledSession.closed == 0


@pytest.mark.asyncio
async def test_delete_credential_with_secrets_closes_the_sessions_of_the_login(
    app_session: object, real_pool: Any, odoo_plugin: None
) -> None:
    from oc8 import models as m
    from oc8.connections.revoke import delete_credential_with_secrets

    tenant, agent, conn, anna, own, run_id = await _per_member_world(app_session)
    await _search(tenant, agent.id, run_id)
    assert real_pool.live_count(conn.id) == 1

    async with app_session(tenant) as db:  # type: ignore[operator]
        await delete_credential_with_secrets(db, await db.get(m.Credential, own.id))
    await _after_commit()

    assert real_pool.live_count(conn.id) == 0
    assert not any(k.identity.on_behalf_of == anna for k in real_pool._LANES)


@pytest.mark.asyncio
async def test_purging_a_member_closes_their_sessions_on_a_shared_login_too(
    app_session: object, real_pool: Any, odoo_plugin: None
) -> None:
    """Anna leaves: she owns no login, but her sessions on the organisation's
    login act for her and go; Ben's and the run acting for nobody stay."""
    from oc8.connections.revoke import purge_member_connections

    tenant, _agent, conn, _shared, anna, ben, _run_id = await _shared_login_world(app_session)

    async with app_session(tenant) as db:  # type: ignore[operator]
        await purge_member_connections(db, tenant_id=tenant, member_id=anna)
    await _after_commit()

    assert real_pool.live_count(conn.id) == 2
    assert {k.identity.on_behalf_of for k in real_pool._LANES} == {ben, None}


@pytest.mark.asyncio
async def test_a_rotated_secret_starts_a_new_session_and_closes_the_old(
    app_session: object, real_pool: Any, odoo_plugin: None
) -> None:
    from oc8.credentials.service import update_credential

    tenant = uuid.uuid4()
    await _enable_odoo(app_session, tenant)
    async with app_session(tenant) as db:  # type: ignore[operator]
        dept = await _department(db, tenant)
        agent = await _agent(db, tenant, dept)
        conn = await _odoo(db, tenant)
        login = await _login(db, tenant, password="pw-1")
        run_id = await _run(db, tenant, agent, conn)

    await _search(tenant, agent.id, run_id)
    async with app_session(tenant) as db:  # type: ignore[operator]
        await update_credential(
            db, tenant_id=tenant, credential_id=login.id, field_values={"password": "pw-2"}
        )
    await _search(tenant, agent.id, run_id)
    await real_pool.drain_closes()

    assert _PooledSession.opened == 2 and _PooledSession.closed == 1
    assert real_pool.live_count(conn.id) == 1
    old, new = _PooledSession.sessions
    assert old.env["ODOO_PASSWORD"] == "pw-1" and new.env["ODOO_PASSWORD"] == "pw-2"


@pytest.mark.asyncio
async def test_a_refreshed_oauth_token_starts_a_new_session(
    app_session: object, real_pool: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    from oc8 import models as m

    tokens = iter(["tok-1", "tok-2"])

    async def fake_token(*a: Any, **kw: Any) -> str:
        return next(tokens)

    monkeypatch.setattr("oc8.agent.mcp_env.get_access_token", fake_token)
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:  # type: ignore[operator]
        agent_id, run_id, conn_id = await _seed_mcp_run(db, tenant, oauth=True)
        # The organisation's sign-in: one that is not stored is refused.
        signed_in = m.OAuthConnection(
            tenant_id=tenant,
            provider="microsoft",
            account_label="Ours",
            scopes=[],
            access_secret_ref="none",
            client_source="tenant",
        )
        db.add(signed_in)
        await db.flush()
        conn = await db.get(m.McpConnection, conn_id)
        conn.config = {**conn.config, "oauth_connection_id": str(signed_in.id)}

    await _search(tenant, agent_id, run_id)
    await _search(tenant, agent_id, run_id)
    await real_pool.drain_closes()

    assert _PooledSession.opened == 2 and _PooledSession.closed == 1
    assert [s.env["GRAPH_ACCESS_TOKEN"] for s in _PooledSession.sessions] == ["tok-1", "tok-2"]
    assert real_pool.live_count(conn_id) == 1


#: How the rule below reads a record before a call on it.
_CHECK_PATH: dict[str, Any] = {
    "read_tool": "get_record",
    "from_call": {"record_id": "record_id"},
    "id_arg": "record_id",
    "response_id": "id",
    "field": "amount",
}


@pytest.mark.asyncio
async def test_a_record_read_reuses_the_calls_session(
    app_session: object, real_pool: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A rule that reads the record before a write reads it on the session
    the write itself then uses."""
    import json

    from oc8 import models as m
    from oc8.guardrails.model import GuardrailRule, rule_hash

    async def answer(self: _PooledSession, tool: str, arguments: dict[str, Any]) -> str:
        self.calls.append((tool, arguments))
        if tool == "get_record":
            return json.dumps({"id": 1, "amount": 120})
        return f"ok:{tool}"

    monkeypatch.setattr(_PooledSession, "call", answer)
    rule = {
        "id": "rv1",
        "scope": {"connection": "odoo", "tool": "update_record"},
        "state": "auto",
        "accepted": True,
        "conditions": [
            {
                "field": {"source": "record", "check_path": _CHECK_PATH},
                "type": "number",
                "op": "gt",
                "value": 2000,
                "then": "approval",
            }
        ],
    }
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:  # type: ignore[operator]
        dept = await _department(db, tenant)
        agent = await _agent(
            db,
            tenant,
            dept,
            guardrails={"schema_version": 1, "basic": "ausgewogen", "rules": [rule]},
        )
        agent.definition = {"clarify_before_irreversible": False}
        db.add(
            m.AgentGuardrailRuleStatus(
                tenant_id=tenant,
                agent_id=agent.id,
                rule_id="rv1",
                rule_hash=rule_hash(GuardrailRule.model_validate(rule)),
                check="checkable",
                detail={},
            )
        )
        conn = m.McpConnection(
            tenant_id=tenant,
            department_id=dept.id,
            name="odoo",
            transport="stdio",
            server_url="stdio://odoo",
            connected=True,
            config={"command": "x", "args": [], "read_before_write": False},
            scopes={"read": ["get_record"], "modify": ["update_record"]},
        )
        db.add(conn)
        await db.flush()
        run_id = await _run(db, tenant, agent, conn)

    code, body = await _post_tool(
        tenant, agent.id, run_id, "update_record", {"record_id": 1, "values": {}}
    )
    assert code == 200, body
    assert "ERROR" not in str(body), body

    assert _PooledSession.opened == 1
    [session] = _PooledSession.sessions
    assert [c[0] for c in session.calls] == ["get_record", "update_record"]


# ------------------------------------------------- warm-up on a leg's first step


def _no_model_turn(monkeypatch: pytest.MonkeyPatch) -> None:
    """The step's model turn answers at once, without a tool call."""
    from oc8.modelrouter import chunk_from_result
    from oc8.modelrouter.types import CompletionResult, Usage

    async def _stream(*args: object, **kw: object) -> Any:
        yield chunk_from_result(
            CompletionResult(
                text="fertig",
                tool_calls=[],
                usage=Usage(tokens_in=1, tokens_out=1),
                stop_reason="stop",
                provider="fake",
                model="fake",
            )
        )

    monkeypatch.setattr("oc8.api.v1.internal_agent.stream_completion_with_fallback", _stream)


async def _starting_run(app_session: Any, tenant: uuid.UUID, *, listed: bool) -> tuple[Any, Any]:
    """A run whose leg is starting (its first /step of the leg is next).
    `listed`: its tools were listed by an earlier leg."""
    from oc8 import models as m
    from oc8.runtime.start_phase import STARTING

    async with app_session(tenant) as db:
        agent_id, run_id, _conn_id = await _seed_mcp_run(db, tenant)
        run = await db.get(m.AgentRun, run_id)
        run.phase = STARTING
        if listed:
            run.context = {
                **run.context,
                "tool_schemas": [
                    {
                        "name": "search_records",
                        "description": "search",
                        "parameters": {"type": "object", "properties": {}},
                    }
                ],
                "tool_routes": {"search_records": {"connection": "odoo", "tool": "search_records"}},
            }
    return agent_id, run_id


@pytest.mark.asyncio
async def test_a_resumed_legs_first_step_warms_without_waiting(
    app_session: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Its tools are known already, so nothing on the step opens a session:
    the warm-up is started, and the step does not wait for it."""
    import asyncio

    started: list[tuple[uuid.UUID, uuid.UUID]] = []
    pending: list[asyncio.Task[int]] = []

    def fake_start(tenant_id: uuid.UUID, run_id: uuid.UUID) -> asyncio.Task[int]:
        started.append((tenant_id, run_id))

        async def never() -> int:
            await asyncio.Event().wait()
            return 0

        task = asyncio.get_running_loop().create_task(never())
        pending.append(task)
        return task

    monkeypatch.setattr("oc8.agent.mcp_warmup.start_warm_up", fake_start)
    _no_model_turn(monkeypatch)
    tenant = uuid.uuid4()
    agent_id, run_id = await _starting_run(app_session, tenant, listed=True)

    code, body = await _post_step(tenant, agent_id, run_id)

    assert code == 200, body
    assert started == [(tenant, run_id)]
    assert not pending[0].done(), "the step waited for the warm-up"
    pending[0].cancel()


@pytest.mark.asyncio
async def test_a_step_that_lists_tools_starts_no_warm_up(
    app_session: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Listing opens the same sessions on the step's own path: a warm-up
    beside it would only race it."""
    started: list[tuple[uuid.UUID, uuid.UUID]] = []

    async def fake_tools(connection_id: uuid.UUID, **kwargs: Any) -> list[NeutralTool]:
        return [
            NeutralTool(
                name="search_records",
                description="search",
                parameters={"type": "object", "properties": {}},
            )
        ]

    monkeypatch.setattr(
        "oc8.agent.mcp_warmup.start_warm_up",
        lambda tenant_id, run_id: started.append((tenant_id, run_id)),
    )
    monkeypatch.setattr("oc8.api.v1.internal_agent.mcp_pool.tools", fake_tools)
    _no_model_turn(monkeypatch)
    tenant = uuid.uuid4()
    agent_id, run_id = await _starting_run(app_session, tenant, listed=False)

    code, body = await _post_step(tenant, agent_id, run_id)

    assert code == 200, body
    assert started == []


@pytest.mark.asyncio
async def test_a_later_step_of_the_leg_starts_no_warm_up(
    app_session: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Only the leg's first step warms: by the next one its calls have run."""
    from oc8 import models as m

    started: list[tuple[uuid.UUID, uuid.UUID]] = []
    monkeypatch.setattr(
        "oc8.agent.mcp_warmup.start_warm_up",
        lambda tenant_id, run_id: started.append((tenant_id, run_id)),
    )
    _no_model_turn(monkeypatch)
    tenant = uuid.uuid4()
    agent_id, run_id = await _starting_run(app_session, tenant, listed=True)
    async with app_session(tenant) as db:  # type: ignore[operator]
        (await db.get(m.AgentRun, run_id)).phase = None

    code, body = await _post_step(tenant, agent_id, run_id)

    assert code == 200, body
    assert started == []

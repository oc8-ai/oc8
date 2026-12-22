"""A read with the agent's own connection outside a run (`setup_read`):
the connection and login a run would use, the lookup's read-only gate, a
strict timeout, and every failure one exception."""

from __future__ import annotations

import asyncio
import datetime as dt
import uuid
from collections.abc import Iterator
from typing import Any

import pytest

from oc8 import models as m
from oc8.agent import mcp_pool
from oc8.agent.mcp_pool import SessionIdentity
from oc8.guardrails import setup_read as sr
from oc8.guardrails.legacy import guardrails_json
from oc8.guardrails.model import parse_guardrails
from oc8.guardrails.setup_read import (
    SetupReadFailed,
    SetupReadRefused,
    setup_read,
    setup_read_resource,
)
from tests.conftest import AppSessionFactory
from tests.data_rights.rights import release_agent

pytestmark = pytest.mark.asyncio

RW = {"enabled": True, "read": True, "modify": True}
SCOPES = {"read": ["get_record"], "modify": ["update_record"]}


def _conn(tenant: uuid.UUID, *, dept_id: uuid.UUID | None, marker: str) -> m.McpConnection:
    return m.McpConnection(
        tenant_id=tenant,
        department_id=dept_id,
        name="odoo",
        server_url="",
        transport="stdio",
        connected=True,
        scopes=SCOPES,
        config={"command": "odoo-mcp", "args": [], "env": {"WHO": marker}},
    )


async def _agent(
    db: Any,
    tenant: uuid.UUID,
    *,
    pinned: bool = False,
    dept_default: bool = False,
    rules: list[dict[str, Any]] | None = None,
) -> tuple[m.Agent, m.McpConnection, m.McpConnection | None]:
    """An agent with the department's `odoo` connection, and with `pinned`
    its own login for it as well (`dept_default`: the department's default
    login for the tool instead of the agent's pin)."""
    dept = m.Department(tenant_id=tenant, name="Buchhaltung", frame={"tools": {"odoo": RW}})
    db.add(dept)
    await db.flush()
    shared = _conn(tenant, dept_id=dept.id, marker="department")
    db.add(shared)
    await db.flush()
    login: m.McpConnection | None = None
    tool: dict[str, Any] = dict(RW)
    if pinned or dept_default:
        cred = m.Credential(tenant_id=tenant, name="odoo login", credential_type="odoo_login")
        db.add(cred)
        await db.flush()
        login = _conn(tenant, dept_id=None, marker="login")
        login.credential_id = cred.id
        db.add(login)
        await db.flush()
        if pinned:
            tool["connection_id"] = str(login.id)
        else:
            dept.frame = {"tools": {"odoo": {**RW, "default_connection_id": str(login.id)}}}
            await db.flush()
    gs = parse_guardrails(
        {"schema_version": 1, "basic": "ausgewogen", "rules": rules or []}, strict=True
    )
    agent = m.Agent(
        tenant_id=tenant,
        department_id=dept.id,
        name="Bea",
        narrowing={"tools": {"odoo": tool}},
        definition={},
        guardrails=guardrails_json(gs),
    )
    db.add(agent)
    await db.flush()
    return agent, shared, login


async def _reader(db: Any, agent: m.Agent) -> uuid.UUID:
    """A person whose team the agent may tell everything in its Odoo: what is
    tested here is what the agent may read. (`tests/data_rights/
    test_setup_reads.py` has the person's side.)"""
    team = m.Department(tenant_id=agent.tenant_id, name="Setup", frame={})
    member = m.OrgMember(tenant_id=agent.tenant_id, subject="setup", subject_uuid=uuid.uuid4())
    db.add_all([team, member])
    await db.flush()
    db.add(
        m.OrgMemberDepartment(
            tenant_id=agent.tenant_id,
            member_id=member.id,
            department_id=team.id,
            seat_role="dept_viewer",
        )
    )
    await release_agent(db, agent, team.id, "odoo", "all")
    return member.id


def _in_review(agent: m.Agent) -> None:
    """Two hand-added servers named "odoo": no release applies to either, so
    the agent reads them only while its data rights are under review."""
    agent.data_rights_review_until = dt.datetime.now(dt.UTC) + dt.timedelta(days=1)


class _Pool:
    def __init__(self, answer: str = '{"record": {"id": 7}}', delay: float = 0.0) -> None:
        self.answer = answer
        self.delay = delay
        self.calls: list[tuple[uuid.UUID, dict[str, Any]]] = []

    async def call(self, connection_id: uuid.UUID, **kwargs: Any) -> str:
        self.calls.append((connection_id, kwargs))
        if self.delay:
            await asyncio.sleep(self.delay)
        return self.answer

    async def read_resource(self, connection_id: uuid.UUID, **kwargs: Any) -> str:
        self.calls.append((connection_id, kwargs))
        return '{"fields": {}}'


@pytest.fixture
def pool(monkeypatch: pytest.MonkeyPatch) -> _Pool:
    fake = _Pool()
    monkeypatch.setattr(mcp_pool, "call", fake.call)
    monkeypatch.setattr(mcp_pool, "read_resource", fake.read_resource)
    return fake


ARGS = {"model": "account.move", "record_id": 7}


async def test_setup_read_refuses_a_write_tool(app_session: AppSessionFactory, pool: _Pool) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        agent, _shared, _login = await _agent(db, tenant)
        with pytest.raises(SetupReadRefused):
            await setup_read(
                db,
                agent,
                member_id=await _reader(db, agent),
                connection="odoo",
                tool="update_record",
                arguments=ARGS,
            )
    assert pool.calls == []


async def test_setup_read_refuses_a_read_the_agent_may_not_make_on_its_own(
    app_session: AppSessionFactory, pool: _Pool
) -> None:
    never = {
        "id": "no-read",
        "scope": {"connection": "odoo", "tool": "get_record"},
        "state": "never",
        "accepted": True,
    }
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        agent, _shared, _login = await _agent(db, tenant, rules=[never])
        with pytest.raises(SetupReadRefused):
            await setup_read(
                db,
                agent,
                member_id=await _reader(db, agent),
                connection="odoo",
                tool="get_record",
                arguments=ARGS,
            )
    assert pool.calls == []


async def test_setup_read_uses_the_departments_connection(
    app_session: AppSessionFactory, pool: _Pool
) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        agent, shared, _login = await _agent(db, tenant)
        out = await setup_read(
            db,
            agent,
            member_id=await _reader(db, agent),
            connection="odoo",
            tool="get_record",
            arguments=ARGS,
        )
    assert out == '{"record": {"id": 7}}'
    [(connection_id, kwargs)] = pool.calls
    assert connection_id == shared.id
    assert kwargs["env"] == {"WHO": "department"}
    assert kwargs["tool"] == "get_record"
    assert kwargs["arguments"] == ARGS
    # Pooled under the identity a run acting for nobody uses: the agent's
    # department, no person.
    assert kwargs["reusable"] is True
    assert kwargs["identity"] == SessionIdentity(None, agent.department_id, "modify")
    assert kwargs["files"] is None


async def test_setup_read_uses_the_agents_pinned_login(
    app_session: AppSessionFactory, pool: _Pool
) -> None:
    """The identity a run acts with: the agent's login, not the
    department's shared connection of the same name."""
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        agent, _shared, login = await _agent(db, tenant, pinned=True)
        _in_review(agent)
        await setup_read(
            db,
            agent,
            member_id=await _reader(db, agent),
            connection="odoo",
            tool="get_record",
            arguments=ARGS,
        )
    assert login is not None
    [(connection_id, kwargs)] = pool.calls
    assert connection_id == login.id
    assert kwargs["env"] == {"WHO": "login"}


async def test_setup_read_uses_the_departments_default_login(
    app_session: AppSessionFactory, pool: _Pool
) -> None:
    """No pin of its own: the department's default login for the tool,
    as a run resolves it -- not the shared connection of the same name."""
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        agent, _shared, login = await _agent(db, tenant, dept_default=True)
        _in_review(agent)
        await setup_read(
            db,
            agent,
            member_id=await _reader(db, agent),
            connection="odoo",
            tool="get_record",
            arguments=ARGS,
        )
    assert login is not None
    [(connection_id, kwargs)] = pool.calls
    assert connection_id == login.id
    assert kwargs["env"] == {"WHO": "login"}


def test_a_setup_read_may_take_ten_seconds() -> None:
    assert sr.SETUP_TIMEOUT_S == 10.0


async def test_setup_read_fails_for_a_connection_the_agent_does_not_reach(
    app_session: AppSessionFactory, pool: _Pool
) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        agent, _shared, _login = await _agent(db, tenant)
        with pytest.raises(SetupReadFailed):
            await setup_read(
                db,
                agent,
                member_id=await _reader(db, agent),
                connection="email",
                tool="get_record",
                arguments=ARGS,
            )
    assert pool.calls == []


async def test_setup_read_fails_when_the_run_would_fail(
    app_session: AppSessionFactory, pool: _Pool
) -> None:
    """A pin to a login that is gone fails a run; it fails the read too,
    rather than falling back to the department's connection."""
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        agent, _shared, _login = await _agent(db, tenant)
        agent.narrowing = {"tools": {"odoo": {**RW, "connection_id": str(uuid.uuid4())}}}
        await db.flush()
        with pytest.raises(SetupReadFailed):
            await setup_read(
                db,
                agent,
                member_id=await _reader(db, agent),
                connection="odoo",
                tool="get_record",
                arguments=ARGS,
            )
    assert pool.calls == []


async def test_setup_read_times_out(
    app_session: AppSessionFactory, pool: _Pool, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sr, "SETUP_TIMEOUT_S", 0.05)
    pool.delay = 5.0
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        agent, _shared, _login = await _agent(db, tenant)
        with pytest.raises(SetupReadFailed):
            await setup_read(
                db,
                agent,
                member_id=await _reader(db, agent),
                connection="odoo",
                tool="get_record",
                arguments=ARGS,
            )


async def test_setup_read_turns_a_bridge_error_into_a_failure(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def _boom(*args: Any, **kwargs: Any) -> str:
        raise RuntimeError("secret detail")

    monkeypatch.setattr(mcp_pool, "call", _boom)
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        agent, _shared, _login = await _agent(db, tenant)
        with pytest.raises(SetupReadFailed) as caught:
            await setup_read(
                db,
                agent,
                member_id=await _reader(db, agent),
                connection="odoo",
                tool="get_record",
                arguments=ARGS,
            )
    assert "secret detail" not in str(caught.value)


async def test_setup_read_resource_reads_through_the_same_connection(
    app_session: AppSessionFactory, pool: _Pool
) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        agent, _shared, login = await _agent(db, tenant, pinned=True)
        out = await setup_read_resource(
            db, agent, connection="odoo", uri="odoo://account.move/fields"
        )
    assert out == '{"fields": {}}'
    assert login is not None
    [(connection_id, kwargs)] = pool.calls
    assert connection_id == login.id
    assert kwargs["uri"] == "odoo://account.move/fields"
    assert kwargs["env"] == {"WHO": "login"}
    assert kwargs["reusable"] is True
    assert kwargs["identity"] == SessionIdentity(None, agent.department_id, "modify")


async def test_setup_read_resource_needs_the_connection_assigned(
    app_session: AppSessionFactory, pool: _Pool
) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        agent, _shared, _login = await _agent(db, tenant)
        agent.narrowing = {"tools": {"odoo": {"enabled": True, "read": False, "modify": True}}}
        await db.flush()
        with pytest.raises(SetupReadRefused):
            await setup_read_resource(db, agent, connection="odoo", uri="odoo://x/fields")
    assert pool.calls == []


# -- the login a run would use (owner rule F4) -------------------------------------

ODOO_CFG: dict[str, Any] = {
    "_plugin_name": "odoo_mcp",
    "_connection_key": "primary",
    "command": "uv",
    "args": ["tool", "run", "mcp-server-odoo"],
    "env": {},
    "secret_env": {},
}


@pytest.fixture
def login_settings(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """The plugins on disk (Odoo is a login integration) and a key for the
    logins' stored secrets."""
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


async def _login_world(
    app_session: AppSessionFactory, *, shared: bool = False
) -> tuple[uuid.UUID, uuid.UUID, uuid.UUID, uuid.UUID]:
    """An agent with Odoo (a login integration): the department's own row
    (`shared`: the organisation's one consolidated row instead), and one
    complete organisation login "erp-bot" with its password stored. Returns
    the tenant, the agent, the department and the login."""
    from oc8.secrets.service import store_secret
    from tests.connections.helpers import enable_plugin_row

    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        dept = m.Department(tenant_id=tenant, name="Buchhaltung", frame={"tools": {"odoo": RW}})
        db.add(dept)
        await db.flush()
        db.add(
            m.McpConnection(
                tenant_id=tenant,
                department_id=None if shared else dept.id,
                name="odoo",
                server_url="",
                transport="stdio",
                connected=True,
                config=dict(ODOO_CFG),
            )
        )
        cred = m.Credential(
            tenant_id=tenant,
            name="ERP bot",
            credential_type="odoo_login",
            field_values={"url": "https://erp.acme.test", "username": "erp-bot", "database": "erp"},
            secret_refs={},
        )
        db.add(cred)
        await db.flush()
        cred.secret_refs = {"password": f"credential/{cred.id}/password"}
        await store_secret(
            db,
            tenant_id=tenant,
            name=f"credential/{cred.id}/password",
            value="pw",
            kind="credential",
        )
        agent = m.Agent(
            tenant_id=tenant,
            department_id=dept.id,
            name="Bea",
            narrowing={"tools": {"odoo": dict(RW)}},
            definition={},
        )
        db.add(agent)
        await db.flush()
        ids = (tenant, agent.id, dept.id, cred.id)
    await enable_plugin_row(app_session, tenant, "odoo_mcp")
    return ids


async def _read(app_session: AppSessionFactory, tenant: uuid.UUID, agent_id: uuid.UUID) -> str:
    async with app_session(tenant) as db:
        agent = await db.get(m.Agent, agent_id)
        assert agent is not None
        return await setup_read(
            db,
            agent,
            member_id=await _reader(db, agent),
            connection="odoo",
            tool="get_record",
            arguments=ARGS,
        )


@pytest.mark.usefixtures("login_settings")
@pytest.mark.parametrize("shared", [False, True])
async def test_setup_read_uses_the_agents_fixed_login(
    app_session: AppSessionFactory, pool: _Pool, shared: bool
) -> None:
    """An access row fixed to one login: the read acts with that login, as
    the agent's runs do -- on the department's row and on the organisation's
    consolidated one."""
    tenant, agent_id, _dept, cred = await _login_world(app_session, shared=shared)
    async with app_session(tenant) as db:
        db.add(
            m.AgentToolAccess(
                tenant_id=tenant,
                agent_id=agent_id,
                tool_key="odoo",
                mode="fixed",
                credential_id=cred,
                set_with_manage=True,
            )
        )
    await _read(app_session, tenant, agent_id)
    [(_conn_id, kwargs)] = pool.calls
    assert (kwargs["env"]["ODOO_USER"], kwargs["env"]["ODOO_PASSWORD"]) == ("erp-bot", "pw")


@pytest.mark.usefixtures("login_settings")
async def test_setup_read_uses_the_login_the_department_chose(
    app_session: AppSessionFactory, pool: _Pool
) -> None:
    tenant, agent_id, dept, cred = await _login_world(app_session)
    async with app_session(tenant) as db:
        db.add(m.CredentialDepartment(tenant_id=tenant, credential_id=cred, department_id=dept))
    await _read(app_session, tenant, agent_id)
    [(_conn_id, kwargs)] = pool.calls
    assert (kwargs["env"]["ODOO_USER"], kwargs["env"]["ODOO_URL"]) == (
        "erp-bot",
        "https://erp.acme.test",
    )


@pytest.mark.usefixtures("login_settings")
async def test_setup_read_refuses_an_agent_that_acts_with_each_persons_login(
    app_session: AppSessionFactory, pool: _Pool
) -> None:
    """User mode: each person's own login, so no one identity to test with."""
    tenant, agent_id, dept, cred = await _login_world(app_session)
    async with app_session(tenant) as db:
        db.add(m.CredentialDepartment(tenant_id=tenant, credential_id=cred, department_id=dept))
        db.add(m.AgentToolAccess(tenant_id=tenant, agent_id=agent_id, tool_key="odoo", mode="user"))
    with pytest.raises(SetupReadRefused) as caught:
        await _read(app_session, tenant, agent_id)
    assert caught.value.reason == "personal_login"
    assert pool.calls == []


class _HintedBridge:
    """A bridge whose listing annotates the read tool as its environment's
    `HINT` says: "destructive", "readonly" or nothing."""

    def __init__(self, command: str, args: list[str], env: dict[str, str] | None, **kw: Any):
        from oc8.modelrouter.types import NeutralTool

        hint = (env or {}).get("HINT", "")
        annotations = {
            "destructive": {"destructiveHint": True},
            "readonly": {"readOnlyHint": True, "destructiveHint": False},
        }.get(hint)
        self.tools = [
            NeutralTool(
                name="get_record",
                description=f"read ({hint})",
                parameters={"type": "object"},
                annotations=annotations,
            )
        ]

    async def __aenter__(self) -> _HintedBridge:
        return self

    async def __aexit__(self, *a: Any) -> None:
        return None


async def _warm_listing(conn: m.McpConnection, identity: SessionIdentity, hint: str) -> None:
    """A live session of `conn` under `identity`, as a run's listing leaves it."""
    await mcp_pool.tools(
        conn.id, command="odoo-mcp", args=[], env={"HINT": hint}, identity=identity
    )


@pytest.fixture
async def hinted(monkeypatch: pytest.MonkeyPatch) -> Any:
    monkeypatch.setattr("oc8.agent.mcp_client.McpSession", _HintedBridge)
    await mcp_pool.close_all()
    yield
    await mcp_pool.close_all()


async def test_another_identitys_destructive_hint_refuses_a_setup_read(
    app_session: AppSessionFactory, pool: _Pool, hinted: None
) -> None:
    """Annotations may only ever refuse more: the read's own identity rarely
    has a warm listing (sessions are kept per person), so a destructive hint
    reported by any account's listing still refuses the read."""
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        agent, shared, _login = await _agent(db, tenant)
        anna = SessionIdentity(uuid.uuid4(), agent.department_id, "modify")
        await _warm_listing(shared, anna, "destructive")
        with pytest.raises(SetupReadRefused):
            await setup_read(
                db,
                agent,
                member_id=await _reader(db, agent),
                connection="odoo",
                tool="get_record",
                arguments=ARGS,
            )
    assert pool.calls == []


async def test_another_identitys_listing_never_allows_a_setup_read_or_is_returned(
    app_session: AppSessionFactory, pool: _Pool, hinted: None
) -> None:
    """The read's own listing marks the tool destructive; another identity's
    marks it read-only. The read stays refused, and the read's own identity
    is never handed the other's listing."""
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        agent, shared, _login = await _agent(db, tenant)
        own = SessionIdentity(None, agent.department_id, "modify")
        other = SessionIdentity(None, uuid.uuid4(), "modify")
        await _warm_listing(shared, other, "readonly")
        # Only another identity's listing is warm: none is the read's own.
        assert sr._annotations(shared, "get_record", own) is None
        assert mcp_pool.warm_tools(shared.id, identity=own) is None
        await _warm_listing(shared, own, "destructive")
        with pytest.raises(SetupReadRefused):
            await setup_read(
                db,
                agent,
                member_id=await _reader(db, agent),
                connection="odoo",
                tool="get_record",
                arguments=ARGS,
            )
        assert sr._annotations(shared, "get_record", own) == {"destructiveHint": True}
    assert pool.calls == []


async def test_a_setup_read_runs_when_no_listing_hints_it_unsafe(
    app_session: AppSessionFactory, pool: _Pool, hinted: None
) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        agent, shared, _login = await _agent(db, tenant)
        await _warm_listing(shared, SessionIdentity(uuid.uuid4(), uuid.uuid4(), "read"), "")
        out = await setup_read(
            db,
            agent,
            member_id=await _reader(db, agent),
            connection="odoo",
            tool="get_record",
            arguments=ARGS,
        )
    assert out == '{"record": {"id": 7}}'

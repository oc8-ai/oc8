"""A read with the agent's own connection outside a run (`setup_read`):
the connection and login a run would use, the lookup's read-only gate, a
strict timeout, and every failure one exception."""

from __future__ import annotations

import asyncio
import uuid
from typing import Any

import pytest

from oc8 import models as m
from oc8.agent import mcp_pool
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
            await setup_read(db, agent, connection="odoo", tool="update_record", arguments=ARGS)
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
            await setup_read(db, agent, connection="odoo", tool="get_record", arguments=ARGS)
    assert pool.calls == []


async def test_setup_read_uses_the_departments_connection(
    app_session: AppSessionFactory, pool: _Pool
) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        agent, shared, _login = await _agent(db, tenant)
        out = await setup_read(db, agent, connection="odoo", tool="get_record", arguments=ARGS)
    assert out == '{"record": {"id": 7}}'
    [(connection_id, kwargs)] = pool.calls
    assert connection_id == shared.id
    assert kwargs["env"] == {"WHO": "department"}
    assert kwargs["tool"] == "get_record"
    assert kwargs["arguments"] == ARGS
    assert kwargs["reusable"] is False
    assert kwargs["files"] is None


async def test_setup_read_uses_the_agents_pinned_login(
    app_session: AppSessionFactory, pool: _Pool
) -> None:
    """The identity a run acts with: the agent's login, not the
    department's shared connection of the same name."""
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        agent, _shared, login = await _agent(db, tenant, pinned=True)
        await setup_read(db, agent, connection="odoo", tool="get_record", arguments=ARGS)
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
        await setup_read(db, agent, connection="odoo", tool="get_record", arguments=ARGS)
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
            await setup_read(db, agent, connection="email", tool="get_record", arguments=ARGS)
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
            await setup_read(db, agent, connection="odoo", tool="get_record", arguments=ARGS)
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
            await setup_read(db, agent, connection="odoo", tool="get_record", arguments=ARGS)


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
            await setup_read(db, agent, connection="odoo", tool="get_record", arguments=ARGS)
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
    assert kwargs["reusable"] is False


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

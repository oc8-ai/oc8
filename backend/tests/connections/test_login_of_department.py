"""An agent works with the logins of its own department: a connection named in
its narrowing or its department's frame is checked when it is saved, and a
login that is gone or a person's own is refused when it is used. What was
stored before keeps working and is listed for the administrator."""

from __future__ import annotations

import asyncio
import json
import logging
import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy import select, text

from oc8 import cli
from oc8 import models as m
from oc8.agent import mcp_pool
from oc8.agent.engine import RunResult
from oc8.auth import Principal
from oc8.capas.service import instantiate_department
from oc8.connections.blocked import set_blocked_systems
from oc8.connections.pins import ForeignConnection, foreign_connections, log_foreign_connections
from oc8.connections.tool_connection import FOLDED_KEY, RETIRED_KEY
from oc8.copilot.capabilities import InvalidOperation, apply_operation
from oc8.copilot.proposals import ProposalRejected, apply_proposal, create_proposal
from oc8.modelrouter import CompletionResult, NeutralTool, ToolCall, Usage, chunk_from_result
from oc8.runtime.adapter import Oc8AgentRuntime
from oc8.runtime.executor import execute_run
from oc8.runtime.queue import RunMessage
from tests.api.test_internal_agent import _post_tool
from tests.api.test_mcp_gateway import _rpc, _token
from tests.conftest import AppSessionFactory
from tests.connections.helpers import api, headers, install, member, oauth_row
from tests.data_rights.rights import NOBODY_ASKED

pytestmark = pytest.mark.asyncio

BEN = "ben@acme.test"
ADMIN = "admin@acme.test"
SCOPES = {"read": ["list_things"], "modify": ["write_things"]}
OPEN = {"enabled": True, "read": True, "modify": True}
MODES = ("engine", "gateway", "isolated")


# ------------------------------------------------------------------- fixtures


class _Server:
    """An MCP server that notes which stored secret it was started with."""

    used: list[str] = []

    def __init__(
        self, _command: str = "", _args: Any = None, env: dict[str, str] | None = None, **_k: Any
    ) -> None:
        self.who = (env or {}).get("TOKEN", "none")
        self.resources: list[Any] = []
        self.prompt_names: list[str] = []
        self.tools: list[NeutralTool] = []

    async def __aenter__(self) -> _Server:
        self.tools = [
            NeutralTool(name=name, description=name, parameters={"type": "object"})
            for name in (*SCOPES["read"], *SCOPES["modify"])
        ]
        return self

    async def __aexit__(self, *_a: Any) -> bool:
        return False

    async def call(self, _name: str, _arguments: Any, **_k: Any) -> str:
        _Server.used.append(self.who)
        return "things"


class _Model:
    """Calls `list_things` once, then answers."""

    def __init__(self) -> None:
        self.called = False

    async def complete(self, _req: Any) -> CompletionResult:
        calls = [] if self.called else [ToolCall(id="c0", name="list_things", arguments={})]
        self.called = True
        return CompletionResult(
            text="" if calls else "Done.",
            tool_calls=calls,
            usage=Usage(tokens_in=1, tokens_out=1),
            stop_reason="tool_use" if calls else "stop",
            provider="fake",
            model="fake",
        )

    async def stream(self, req: Any) -> AsyncIterator[Any]:
        yield chunk_from_result(await self.complete(req))


@pytest.fixture(autouse=True)
async def _servers(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[None]:
    _Server.used = []
    await mcp_pool.close_all()
    monkeypatch.setattr("oc8.agent.mcp_client.McpSession", _Server)
    yield
    await mcp_pool.close_all()


@dataclass
class World:
    """Department A and department B with the agent Nora. Ben may manage B's
    agents and nothing else; Anna has a login of her own."""

    tenant: uuid.UUID
    a: uuid.UUID
    b: uuid.UUID
    agent: uuid.UUID
    ben: uuid.UUID
    anna: uuid.UUID
    rows: dict[str, uuid.UUID] = field(default_factory=dict)


def _conn(tenant: uuid.UUID, who: str, dept: uuid.UUID | None, **kw: Any) -> m.McpConnection:
    config = {"command": "x", "args": [], "env": {"TOKEN": who}, **kw.pop("config", {})}
    return m.McpConnection(
        tenant_id=tenant,
        department_id=dept,
        name=kw.pop("name", "billing"),
        transport="stdio",
        server_url="",
        connected=True,
        config=config,
        scopes=SCOPES,
        **kw,
    )


async def _world(app_session: AppSessionFactory) -> World:
    """One `billing` row of every kind, by what it is to department B."""
    t = uuid.uuid4()
    ben, anna = await member(app_session, t, BEN), await member(app_session, t, "anna@acme.test")
    annas_sign_in = await oauth_row(app_session, t, owner=anna)
    other = uuid.uuid4()
    async with app_session(other) as db:
        theirs = _conn(other, "other-tenant", None)
        db.add(theirs)
        await db.flush()
        other_tenant = theirs.id
    async with app_session(t) as db:
        a = m.Department(tenant_id=t, name="Sales", frame={})
        b = m.Department(tenant_id=t, name="Support", frame={})
        model = m.ModelConfig(tenant_id=t, provider="fake", model="fake", params={})
        db.add_all([a, b, model])
        await db.flush()
        db.add(
            m.OrgMemberDepartment(
                tenant_id=t,
                member_id=ben,
                department_id=b.id,
                seat_role="dept_viewer",
                agent_manage=True,
            )
        )
        agent = m.Agent(
            tenant_id=t,
            department_id=b.id,
            name="Nora",
            status="running",
            narrowing={},
            definition={},
            presentation={},
            model_config_id=model.id,
            guardrails={"schema_version": 1, "basic": "selbststaendig", "rules": []},
        )
        friend = m.Agent(tenant_id=t, department_id=b.id, name="Max", narrowing={})
        db.add_all([agent, friend])
        creds = {
            name: m.Credential(
                tenant_id=t, name=name, credential_type="odoo_login", owner_member_id=owner
            )
            for name, owner in {
                "login_of_a": None,
                "login_of_b": None,
                "login_for_all": None,
                "login_of_friend": None,
                "annas_login": anna,
            }.items()
        }
        creds["login_for_all"].all_departments = True
        db.add_all(creds.values())
        await db.flush()
        for name, dept in (("login_of_a", a.id), ("login_of_b", b.id)):
            db.add(
                m.CredentialDepartment(
                    tenant_id=t, credential_id=creds[name].id, department_id=dept
                )
            )
        db.add(
            m.CredentialAgent(
                tenant_id=t, credential_id=creds["login_of_friend"].id, agent_id=friend.id
            )
        )
        rows = {
            "server_of_a": _conn(t, "server_of_a", a.id),
            "server_of_b": _conn(t, "server_of_b", b.id),
            "shared": _conn(t, "shared", None),
            **{name: _conn(t, name, None, credential_id=cred.id) for name, cred in creds.items()},
            "login_for_both": _conn(
                t, "login_for_both", a.id, credential_id=creds["login_of_b"].id
            ),
            "login_gone": _conn(t, "login_gone", None, credential_id=uuid.uuid4()),
            "annas_sign_in": _conn(
                t, "annas_sign_in", None, config={"oauth_connection_id": str(annas_sign_in)}
            ),
            "other_system": _conn(t, "other_system", b.id, name="crm"),
        }
        db.add_all(rows.values())
        await db.flush()
        ids = {name: row.id for name, row in rows.items()}
        ids |= {"other_tenant": other_tenant, "nothing": uuid.uuid4()}
        return World(t, a.id, b.id, agent.id, ben, anna, ids)


#: What Ben may not choose for department B; an administrator may the first two.
FOREIGN = ("server_of_a", "login_of_a")
NEVER = (
    "login_of_friend",
    "annas_login",
    "login_gone",
    "annas_sign_in",
    "other_system",
    "other_tenant",
    "nothing",
)
OWN = ("server_of_b", "shared", "login_of_b", "login_for_both", "login_for_all")


def _pin(raw: object, *, key: str = "connection_id", enabled: bool = True) -> dict[str, Any]:
    return {"tools": {"billing": {**OPEN, "enabled": enabled, key: str(raw)}}}


async def _put(c: AsyncClient, w: World, narrowing: dict[str, Any], who: dict[str, str]) -> Any:
    return await c.put(
        f"/api/v1/agents/{w.agent}/narrowing", headers=who, json={"narrowing": narrowing}
    )


def _ben(w: World) -> dict[str, str]:
    return headers(w.tenant, BEN)


def _admin(w: World) -> dict[str, str]:
    return headers(w.tenant, ADMIN, "org_admin")


async def _only(app_session: AppSessionFactory, w: World, *names: str) -> None:
    """The organisation as if it had these connections alone."""
    keep = [w.rows[name] for name in names]
    async with app_session(w.tenant) as db:
        for row in await db.scalars(select(m.McpConnection).where(m.McpConnection.id.not_in(keep))):
            await db.delete(row)


async def _store(app_session: AppSessionFactory, w: World, narrowing: dict[str, Any]) -> None:
    """As a version before the check stored it."""
    async with app_session(w.tenant) as db:
        (await db.get_one(m.Agent, w.agent)).narrowing = narrowing


REFUSED = {"detail": {"error": "connection_not_available", "tool": "billing"}}


# ------------------------------------------------------------------ when saved


async def test_only_what_the_department_has_may_be_chosen(
    app_session: AppSessionFactory, redis_url: str
) -> None:
    w = await _world(app_session)
    async with api() as c:
        for name in (*FOREIGN, *NEVER):
            for key, enabled in (("connection_id", True), ("default_connection_id", False)):
                r = await _put(c, w, _pin(w.rows[name], key=key, enabled=enabled), _ben(w))
                # One answer for all: it does not tell which ids exist.
                assert (r.status_code, r.json()) == (422, REFUSED), name
        r = await _put(c, w, _pin("no-id"), _ben(w))
        assert (r.status_code, r.json()) == (422, REFUSED)
        async with app_session(w.tenant) as db:
            assert (await db.get_one(m.Agent, w.agent)).narrowing == {}
        for name in OWN:
            r = await _put(c, w, _pin(w.rows[name]), _ben(w))
            assert r.status_code == 200, (name, r.text)


async def test_an_administrator_may_share_but_never_lend_a_persons_login(
    app_session: AppSessionFactory, redis_url: str
) -> None:
    w = await _world(app_session)
    async with api() as c:
        for name in (*FOREIGN, *OWN):
            r = await _put(c, w, _pin(w.rows[name]), _admin(w))
            assert r.status_code == 200, (name, r.text)
        for name in NEVER:
            r = await _put(c, w, _pin(w.rows[name]), _admin(w))
            assert (r.status_code, r.json()) == (422, REFUSED), name


async def test_what_is_stored_still_saves(app_session: AppSessionFactory, redis_url: str) -> None:
    w = await _world(app_session)
    async with api() as c:
        for name in (*FOREIGN, *NEVER):
            await _store(app_session, w, _pin(w.rows[name]))
            for enabled in (False, True):
                r = await _put(c, w, _pin(w.rows[name], enabled=enabled), _ben(w))
                assert r.status_code == 200, (name, r.text)
        # The same id in another spelling is the same one.
        for name in ("server_of_a", "login_gone"):
            row = w.rows[name]
            for stored, sent in ((row, str(row).upper()), (row, row.hex), (row.hex.upper(), row)):
                await _store(app_session, w, _pin(stored))
                r = await _put(c, w, _pin(sent), _ben(w))
                assert r.status_code == 200, (name, r.text)
        # Another one is new again, and so is this one for another field.
        await _store(app_session, w, _pin(w.rows["server_of_a"]))
        assert (await _put(c, w, _pin(w.rows["login_of_a"]), _ben(w))).status_code == 422
        await _store(app_session, w, _pin(w.rows["server_of_a"], key="default_connection_id"))
        assert (await _put(c, w, _pin(w.rows["server_of_a"]), _ben(w))).status_code == 422


async def test_the_departments_own_default_may_be_chosen(
    app_session: AppSessionFactory, redis_url: str
) -> None:
    w = await _world(app_session)
    async with app_session(w.tenant) as db:
        (await db.get_one(m.Department, w.b)).frame = _pin(
            w.rows["server_of_a"], key="default_connection_id"
        )
    async with api() as c:
        assert (await _put(c, w, _pin(w.rows["server_of_a"]), _ben(w))).status_code == 200


async def test_a_hire_is_checked_the_same_way(
    app_session: AppSessionFactory, redis_url: str
) -> None:
    w = await _world(app_session)
    async with api() as c:

        async def hire(name: str, who: dict[str, str]) -> Any:
            body = {"name": name, "departmentId": str(w.b), "narrowing": _pin(w.rows[name])}
            return await c.post("/api/v1/agents", headers=who, json=body)

        for name in (*FOREIGN, *NEVER):
            r = await hire(name, _ben(w))
            assert (r.status_code, r.json()) == (422, REFUSED), name
        for name, who in (("server_of_b", _ben(w)), ("server_of_a", _admin(w))):
            r = await hire(name, who)
            assert r.status_code == 201, r.text


async def test_a_rollback_is_checked_the_same_way(
    app_session: AppSessionFactory, redis_url: str
) -> None:
    w = await _world(app_session)
    path = f"/api/v1/agents/{w.agent}/versions"
    async with api() as c:
        for current, name in ((None, "server_of_a"), (1, "server_of_b")):
            assert (await _put(c, w, _pin(w.rows[name]), _admin(w))).status_code == 200
            r = await c.post(path, headers=_admin(w), json={"expectedCurrentVersionNo": current})
            assert r.status_code in (200, 201), r.text
        manager = headers(w.tenant, "dm@acme.test", "dept_manager")
        r = await c.post(f"{path}/1/rollback", headers=manager)
        assert (r.status_code, r.json()) == (422, REFUSED)
        async with app_session(w.tenant) as db:
            stored = (await db.get_one(m.Agent, w.agent)).narrowing
            assert stored["tools"]["billing"]["connection_id"] == str(w.rows["server_of_b"])
        r = await c.post(f"{path}/1/rollback", headers=_admin(w))
        assert r.status_code in (200, 201), r.text


async def test_a_proposal_is_checked_as_the_person_who_applies_it(
    app_session: AppSessionFactory, redis_url: str
) -> None:
    w = await _world(app_session)
    root = Principal(subject=ADMIN, tenant_id=w.tenant, role="org_admin", kind="operator")

    def change(name: str) -> dict[str, Any]:
        narrowing = {"tools": {"billing": {"enabled": True, "connection_id": str(w.rows[name])}}}
        return {"type": "agent.narrowing.set", "agentId": str(w.agent), "narrowing": narrowing}

    async with app_session(w.tenant) as db:
        for name in ("server_of_a", "login_gone"):
            # Nobody named: nobody who may.
            with pytest.raises(InvalidOperation) as refused:
                await apply_operation(db, tenant_id=w.tenant, data=change(name))
            assert refused.value.reason == "system_login_needed"
        await apply_operation(db, tenant_id=w.tenant, data=change("server_of_b"))
    async with app_session(w.tenant) as db:
        proposal = await create_proposal(db, root, [change("annas_login")])
        with pytest.raises(ProposalRejected):
            await apply_proposal(db, proposal.id, root)
    async with app_session(w.tenant) as db:
        proposal = await create_proposal(db, root, [change("server_of_a")])
        await apply_proposal(db, proposal.id, root)
        stored = (await db.get_one(m.Agent, w.agent)).narrowing
        assert stored["tools"]["billing"]["connection_id"] == str(w.rows["server_of_a"])


async def test_a_departments_default_is_checked_the_same_way(
    app_session: AppSessionFactory, redis_url: str
) -> None:
    w = await _world(app_session)
    manager = headers(w.tenant, "dm@acme.test", "dept_manager")
    path = f"/api/v1/departments/{w.b}/tools"

    def body(name: str) -> dict[str, Any]:
        return {"tools": {"billing": {**OPEN, "defaultConnectionId": str(w.rows[name])}}}

    async with api() as c:
        for name in (*FOREIGN, *NEVER):
            r = await c.put(path, headers=manager, json=body(name))
            assert (r.status_code, r.json()) == (422, REFUSED), name
        for name in OWN:
            r = await c.put(path, headers=manager, json=body(name))
            assert r.status_code == 200, (name, r.text)
        for name in NEVER:
            r = await c.put(path, headers=_admin(w), json=body(name))
            assert (r.status_code, r.json()) == (422, REFUSED), name
        for who in (_admin(w), manager):  # new for the one, unchanged for the other
            r = await c.put(path, headers=who, json=body("server_of_a"))
            assert r.status_code == 200, r.text


async def test_resetting_a_departments_tool_is_checked_the_same_way(
    app_session: AppSessionFactory, redis_url: str
) -> None:
    w = await _world(app_session)
    async with app_session(w.tenant) as db:
        dept = await db.get_one(m.Department, w.b)
        dept.frame = {"tools": {"billing": dict(OPEN)}}
        dept.frame_capa_defaults = _pin(w.rows["server_of_a"], key="default_connection_id")
    path = f"/api/v1/departments/{w.b}/tools/billing/reset"
    async with api() as c:
        manager = headers(w.tenant, "dm@acme.test", "dept_manager")
        r = await c.post(path, headers=manager)
        assert (r.status_code, r.json()) == (422, REFUSED)
        assert (await c.post(path, headers=_admin(w))).status_code == 200


async def test_the_default_of_personal_departments_takes_shared_connections(
    app_session: AppSessionFactory, redis_url: str
) -> None:
    w = await _world(app_session)
    async with app_session(w.tenant) as db:
        db.add(m.Organization(id=w.tenant, name="Acme", slug=f"acme-{w.tenant.hex[:8]}"))
    manager = headers(w.tenant, "dm@acme.test", "dept_manager")
    async with api() as c:
        for name, who, status in (
            ("server_of_b", manager, 422),
            ("login_of_b", manager, 422),
            ("annas_login", _admin(w), 422),
            ("shared", manager, 200),
            ("login_for_all", manager, 200),
            ("server_of_b", _admin(w), 200),
            ("server_of_b", manager, 200),
        ):
            tools = {"billing": {**OPEN, "defaultConnectionId": str(w.rows[name])}}
            r = await c.put(
                "/api/v1/personal-departments/default-frame", headers=who, json={"tools": tools}
            )
            assert r.status_code == status, (name, r.text)


async def test_a_template_brings_no_login(app_session: AppSessionFactory) -> None:
    w = await _world(app_session)
    raw = str(w.rows["server_of_a"])
    spec = {
        "frame": _pin(raw, key="default_connection_id"),
        "agents": [{"name": "Lead", "narrowing": _pin(raw)}],
    }
    async with app_session(w.tenant) as db:
        capa = m.Capa(tenant_id=w.tenant, name="team", type="department_template")
        db.add(capa)
        await db.flush()
        version = m.CapaVersion(
            tenant_id=w.tenant,
            capa_id=capa.id,
            semver="1.0.0",
            artifact_hash=b"x",
            manifest={"type": "department_template", "name": "team", "department_template": spec},
        )
        db.add(version)
        await db.flush()
        dept = await instantiate_department(db, tenant_id=w.tenant, version=version)
        lead = await db.scalar(select(m.Agent).where(m.Agent.department_id == dept.id))
        assert lead is not None
        stored = json.dumps([dept.frame, dept.frame_capa_defaults, lead.narrowing])
        assert raw not in stored
        assert lead.narrowing["tools"]["billing"]["enabled"] is True


# ------------------------------------------------------------------- when used


async def _run(
    app_session: AppSessionFactory,
    monkeypatch: pytest.MonkeyPatch,
    w: World,
    mode: str,
    *,
    context: dict[str, Any] | None = None,
) -> tuple[list[str], str]:
    """One run of the agent that calls `list_things`: the secrets the servers
    were started with, and all the run and the call answered."""
    _Server.used = []
    await mcp_pool.close_all()
    async with app_session(w.tenant) as db:
        run = m.AgentRun(
            tenant_id=w.tenant,
            agent_id=w.agent,
            state="queued",
            source="cron",
            context={**NOBODY_ASKED, "task": "x", **(context or {})},
        )
        db.add(run)
        await db.flush()
        run_id = run.id
    model = _Model()
    monkeypatch.setattr("oc8.agent.engine.get_model_router", lambda: model)
    said: list[str] = []

    class _Outside:
        async def execute(self, db: Any, **_k: Any) -> RunResult:
            await db.commit()
            if mode == "gateway":
                token = _token(w.tenant, w.agent, run_id)
                _s, body = await _rpc(token, "tools/call", {"name": "list_things", "arguments": {}})
            else:
                _s, body = await _post_tool(
                    w.tenant, w.agent, run_id, "list_things", {}, call_id="c0"
                )
            said.append(json.dumps(body))
            # The commit above ended the transaction the tenant was bound to.
            await db.execute(
                text("SELECT set_config('app.tenant_id', :tid, true)"), {"tid": str(w.tenant)}
            )
            return RunResult(uuid.uuid4(), w.agent, "done", "x", [], 1)

    message = RunMessage(
        run_id=str(run_id), tenant_id=str(w.tenant), entry_id="0-0", redelivered=False
    )
    await execute_run(message, runtime=Oc8AgentRuntime() if mode == "engine" else _Outside())
    async with app_session(w.tenant) as db:
        run = await db.get_one(m.AgentRun, run_id)
        said.append(json.dumps(run.context, default=str))
        # One run of the agent at a time.
        run.state = "done"
        (await db.get_one(m.Agent, w.agent)).status = "idle"
    return _Server.used, " ".join(said)


@pytest.mark.parametrize("mode", MODES)
async def test_what_was_stored_before_keeps_working(
    app_session: AppSessionFactory, redis_url: str, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    w = await _world(app_session)
    logins, servers = ("login_of_a", "login_of_b"), ("server_of_a", "server_of_b")
    for name in (*logins, *servers):
        if name == servers[0]:
            await _only(app_session, w, *servers)
        await _store(app_session, w, _pin(w.rows[name]))
        used, said = await _run(app_session, monkeypatch, w, mode)
        assert used == [name], said


@pytest.mark.parametrize("mode", MODES)
async def test_a_login_that_is_gone_or_a_persons_own_is_not_used(
    app_session: AppSessionFactory, redis_url: str, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    w = await _world(app_session)
    for name in ("annas_login", "login_gone"):
        await _store(app_session, w, _pin(w.rows[name]))
        used, said = await _run(app_session, monkeypatch, w, mode)
        assert used == [], said
        await _store(app_session, w, {"tools": {"billing": dict(OPEN)}})
        async with app_session(w.tenant) as db:
            (await db.get_one(m.Department, w.b)).frame = _pin(
                w.rows[name], key="default_connection_id"
            )
        used, said = await _run(app_session, monkeypatch, w, mode)
        assert used == [], said


async def _shipped(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> tuple[World, dict[str, uuid.UUID]]:
    """The Odoo tool pack with three login rows, by the login they name."""
    w = await _world(app_session)
    async with api() as c:
        await install(c, _admin(w), "odoo_mcp")
    mark = {"_plugin_name": "odoo_mcp", "_connection_key": "primary"}
    async with app_session(w.tenant) as db:
        billing = {
            name: await db.get_one(m.McpConnection, w.rows[name])
            for name in ("annas_login", "login_gone", "login_of_b")
        }
        rows = {
            name: _conn(
                w.tenant, name, None, name="odoo", credential_id=row.credential_id, config=mark
            )
            for name, row in billing.items()
        }
        db.add_all(rows.values())
        await db.flush()
        ids = {name: row.id for name, row in rows.items()}
    monkeypatch.setitem(SCOPES, "read", ["list_things", "search_records"])
    return w, ids


@pytest.mark.parametrize("mode", MODES)
async def test_a_shipped_tools_login_row_is_held_to_the_same(
    app_session: AppSessionFactory, redis_url: str, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    """The Odoo tool pack's login rows, whose login the resolver chooses."""
    w, ids = await _shipped(app_session, monkeypatch)
    for name, expected in (("annas_login", []), ("login_gone", []), ("login_of_b", ["login_of_b"])):
        await _store(app_session, w, {"tools": {"odoo": {**OPEN, "connection_id": str(ids[name])}}})
        used, said = await _run(app_session, monkeypatch, w, mode)
        assert used == expected, said
        # The agent's page says the same.
        async with api() as c:
            r = await c.get(f"/api/v1/agents/{w.agent}/tool-access/odoo/effective", headers=_ben(w))
        assert r.status_code == 200, r.text
        assert r.json()["credentialName"] == (name if expected else None)
        assert expected or r.json()["reason"] == "login_unusable"


async def _block(app_session: AppSessionFactory, w: World, *names: str) -> None:
    async with app_session(w.tenant) as db:
        if await db.get(m.Organization, w.tenant) is None:
            db.add(m.Organization(id=w.tenant, name="Acme", slug=f"acme-{w.tenant.hex[:8]}"))
            await db.flush()
        await set_blocked_systems(db, tenant_id=w.tenant, tool_keys=list(names))


@pytest.mark.parametrize("mode", MODES)
async def test_a_block_is_told_after_a_login_that_is_gone_and_before_a_persons_own(
    app_session: AppSessionFactory, redis_url: str, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    """Of the three reasons a login is not used one is told, the same one everywhere. The
    organisation's login goes on: a block is about people's own."""
    w, ids = await _shipped(app_session, monkeypatch)
    await _block(app_session, w, "odoo")
    told = {
        "login_gone": ("is gone or a person's own", "login_unusable"),
        "annas_login": ("does not allow people's own", "blocked"),
        "login_of_b": (None, "incomplete"),
    }
    for name, (words, reason) in told.items():
        expected = [] if words else [name]
        await _store(app_session, w, {"tools": {"odoo": {**OPEN, "connection_id": str(ids[name])}}})
        used, said = await _run(app_session, monkeypatch, w, mode)
        assert used == expected, said
        for other in ("is gone or a person's own", "does not allow people's own"):
            assert other == words or other not in said, (name, said)
        if mode == "engine":  # it has no other system, so it asks for this one
            assert words is None or f'"reason": "{reason}"' in said, (name, said)
        elif reason == "blocked":  # a login that is gone: the data check says no before
            assert words in said, said
        async with api() as c:
            r = await c.get(f"/api/v1/agents/{w.agent}/tool-access/odoo/effective", headers=_ben(w))
        assert r.status_code == 200, r.text
        assert r.json()["reason"] == reason, (name, r.text)
        assert r.json()["credentialName"] == (name if expected else None)


async def test_a_block_changes_nothing_about_what_may_be_chosen_or_is_listed(
    app_session: AppSessionFactory, redis_url: str
) -> None:
    w = await _world(app_session)
    await _store(app_session, w, _pin(w.rows["login_gone"]))
    async with app_session(w.tenant) as db:
        (await db.get_one(m.Department, w.b)).frame = _pin(
            w.rows["server_of_a"], key="default_connection_id"
        )
    async with app_session(w.tenant) as db:
        before = await foreign_connections(db, w.tenant)
    assert [f.keeps_working for f in before] == [True, False]
    await _block(app_session, w, "billing", "crm")
    async with app_session(w.tenant) as db:
        assert await foreign_connections(db, w.tenant) == before
    async with api() as c:
        for name in ("login_of_a", "annas_login", "other_system"):
            r = await _put(c, w, _pin(w.rows[name]), _ben(w))
            assert (r.status_code, r.json()) == (422, REFUSED), name
        for name in OWN:
            r = await _put(c, w, _pin(w.rows[name]), _ben(w))
            assert r.status_code == 200, (name, r.text)


async def test_a_change_of_a_blocked_system_is_checked_for_that_system_alone(
    app_session: AppSessionFactory, redis_url: str
) -> None:
    """A solution names the systems it changes: what the agent has stored of the others stays
    and is not asked about, and a block takes nothing of the organisation's away."""
    w = await _world(app_session)
    await _block(app_session, w, "billing", "crm")
    await _store(app_session, w, _pin(w.rows["annas_login"]))

    def change(**named: str) -> dict[str, Any]:
        tools = {
            system: {"enabled": True, "connection_id": str(w.rows[name])}
            for system, name in named.items()
        }
        return {
            "type": "agent.narrowing.set",
            "agentId": str(w.agent),
            "narrowing": {"tools": tools},
        }

    kept = change(billing="annas_login", crm="other_system")
    async with app_session(w.tenant) as db:
        await apply_operation(db, tenant_id=w.tenant, data=kept, systems=frozenset({"crm"}))
        stored = (await db.get_one(m.Agent, w.agent)).narrowing["tools"]
        assert {key: one["connection_id"] for key, one in stored.items()} == {
            "billing": str(w.rows["annas_login"]),
            "crm": str(w.rows["other_system"]),
        }
    named = frozenset({"billing"})
    async with app_session(w.tenant) as db:
        for name in ("login_gone", "server_of_a"):
            with pytest.raises(InvalidOperation) as refused:
                await apply_operation(
                    db, tenant_id=w.tenant, data=change(billing=name), systems=named
                )
            assert refused.value.reason == "system_login_needed"
        await apply_operation(
            db, tenant_id=w.tenant, data=change(billing="login_of_b"), systems=named
        )


@pytest.mark.parametrize("mode", MODES)
async def test_a_consolidated_row_leads_to_the_one_that_replaced_it(
    app_session: AppSessionFactory, redis_url: str, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    w = await _world(app_session)
    await _only(app_session, w, "shared", "other_system")
    folded = uuid.uuid4()
    async with app_session(w.tenant) as db:
        old = _conn(w.tenant, "old", None, config={RETIRED_KEY: str(w.rows["shared"])})
        # Into another system: leads nowhere, and is not used itself.
        astray = _conn(w.tenant, "astray", None, config={RETIRED_KEY: str(w.rows["other_system"])})
        old.connected = astray.connected = False
        db.add_all([old, astray])
        await db.flush()
        shared = await db.get_one(m.McpConnection, w.rows["shared"])
        shared.config = {**shared.config, FOLDED_KEY: [str(folded)]}
        ids = {old.id: ["shared"], folded: ["shared"], astray.id: []}
    for raw, expected in ids.items():
        await _store(app_session, w, _pin(raw))
        used, said = await _run(app_session, monkeypatch, w, mode)
        assert used == expected, said


# --------------------------------------------------------- for the administrator


async def test_what_was_stored_before_is_listed(
    app_session: AppSessionFactory,
    redis_url: str,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    w = await _world(app_session)
    async with app_session(w.tenant) as db:
        assert await foreign_connections(db, w.tenant) == []
    await _store(app_session, w, _pin(w.rows["server_of_a"]))
    async with app_session(w.tenant) as db:
        dept = await db.get_one(m.Department, w.b)
        dept.frame = _pin(w.rows["login_of_a"], key="default_connection_id")
        max_ = await db.scalar(select(m.Agent).where(m.Agent.name == "Max"))
        assert max_ is not None
        max_.narrowing = _pin(w.rows["server_of_b"])
    async with app_session(w.tenant) as db:
        found = await foreign_connections(db, w.tenant)
    assert [(f.agent, f.department, f.system, f.keeps_working) for f in found] == [
        (None, "Support", "billing", True),
        ("Nora", "Support", "billing", True),
    ]
    assert found[1].belongs_to == "Sales"
    assert found[1].as_dict()["what"] == "belongs to another department, keeps working"

    async def tenants() -> list[uuid.UUID]:
        return [w.tenant]

    # A login that is gone or a person's own is listed whoever's row names it.
    async with app_session(w.tenant) as db:
        own = _conn(w.tenant, "own", w.b, name="crm", credential_id=uuid.uuid4())
        annas = await db.get_one(m.McpConnection, w.rows["annas_login"])
        lent = _conn(w.tenant, "lent", w.b, name="mail", credential_id=annas.credential_id)
        db.add_all([own, lent])
        await db.flush()
        dept = await db.get_one(m.Department, w.b)
        dept.frame = {
            "tools": {
                **dept.frame["tools"],
                "mail": {**OPEN, "default_connection_id": str(lent.id)},
            }
        }
        max_ = await db.scalar(select(m.Agent).where(m.Agent.name == "Max"))
        assert max_ is not None
        max_.narrowing = {
            "tools": {
                "crm": {**OPEN, "connection_id": str(own.id)},
                "billing": {**OPEN, "connection_id": str(w.rows["login_gone"])},
            }
        }
    async with app_session(w.tenant) as db:
        found = await foreign_connections(db, w.tenant)
    assert {(f.agent, f.system, f.keeps_working) for f in found} == {
        (None, "billing", True),
        ("Nora", "billing", True),
        (None, "mail", False),
        ("Max", "crm", False),
        ("Max", "billing", False),
    }
    assert {f.as_dict()["what"] for f in found if not f.keeps_working} == {
        "login gone or a person's own: no longer used, choose another"
    }

    monkeypatch.setattr("oc8.triggers.scheduler.list_active_tenant_ids", tenants)
    monkeypatch.setattr("oc8.db.session.tenant_session", app_session)
    with caplog.at_level(logging.WARNING, logger="oc8.connections.pins"):
        await log_foreign_connections()
    lines = [r.getMessage() for r in caplog.records if r.name == "oc8.connections.pins"]
    assert lines == [
        f"tenant {w.tenant}: 2 connections the department does not have (keep working), "
        "3 of a login that is gone or a person's own (no longer used); "
        "oc8 foreign-connections lists them"
    ]
    # Nothing found, nothing said.
    async with app_session(w.tenant) as db:
        for each in await db.scalars(select(m.Agent)):
            each.narrowing = {}
        (await db.get_one(m.Department, w.b)).frame = {}
    caplog.clear()
    await log_foreign_connections()
    assert not [r for r in caplog.records if r.name == "oc8.connections.pins"]
    async with app_session(w.tenant) as db:
        ids = [str(i) for i in await db.scalars(select(m.Credential.id))]
    ids += [str(row) for row in w.rows.values()]
    said = " ".join(lines) + json.dumps([f.as_dict() for f in found])
    assert not any(each in said for each in ids)


async def test_a_choice_whose_login_was_deleted_is_listed(
    app_session: AppSessionFactory, redis_url: str
) -> None:
    """Of the agent's own choices only a fixed one that names nothing: "the person's
    own" never named a login."""
    w = await _world(app_session)
    async with app_session(w.tenant) as db:
        agents = {a.name: a.id for a in await db.scalars(select(m.Agent))}
        gone = await oauth_row(app_session, w.tenant, owner=None)
        kept = await db.scalar(select(m.Credential.id).where(m.Credential.name == "login_of_b"))
        for name, system, fields in (
            ("Nora", "odoo", {"mode": "fixed", "credential_id": kept}),
            ("Nora", "microsoft365", {"mode": "user"}),
            ("Max", "odoo", {"mode": "fixed"}),
            ("Max", "microsoft365", {"mode": "fixed", "oauth_connection_id": gone}),
        ):
            db.add(
                m.AgentToolAccess(
                    tenant_id=w.tenant, agent_id=agents[name], tool_key=system, **fields
                )
            )
    async with app_session(w.tenant) as db:
        await db.delete(await db.get_one(m.OAuthConnection, gone))
    async with app_session(w.tenant) as db:
        found = await foreign_connections(db, w.tenant)
        assert [(f.department, f.agent, f.system, f.keeps_working) for f in found] == [
            ("Support", "Max", "microsoft365", False),
            ("Support", "Max", "odoo", False),
        ]
        (await db.get_one(m.Agent, agents["Max"])).deleted_at = datetime.now(UTC)
        await db.flush()
        assert await foreign_connections(db, w.tenant) == []


async def test_the_command_prints_the_list(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    tenant = uuid.uuid4()
    asked: list[uuid.UUID | None] = []

    async def found(only: uuid.UUID | None = None) -> Any:
        asked.append(only)
        return [(tenant, [ForeignConnection("Support", "Nora", "billing", "Sales", False)])]

    monkeypatch.setattr("oc8.connections.pins.foreign_connections_of", found)
    monkeypatch.setattr("sys.argv", ["oc8", "foreign-connections", "--tenant", str(tenant)])
    # The command brings its own event loop.
    await asyncio.to_thread(cli.main)
    assert asked == [tenant]
    assert json.loads(capsys.readouterr().out) == {
        "tenant": str(tenant),
        "agent": "Nora",
        "department": "Support",
        "system": "billing",
        "belongs_to": "Sales",
        "keeps_working": False,
        "what": "login gone or a person's own: no longer used, choose another",
    }

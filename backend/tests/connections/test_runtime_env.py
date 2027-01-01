from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import select

from oc8 import models as m
from oc8.agent.mcp_pool import SessionIdentity
from oc8.api.mcp_gateway import _connections
from oc8.api.v1.run import run_to_dto
from oc8.authz.pdp import effective_tool_policies
from oc8.connections.access import ConnectionRequired, binding_fingerprint
from oc8.connections.blocked import BLOCKED_SYSTEMS_SETTING, GONE_SETTING
from oc8.connections.runtime_env import integration_connections, run_mcp_env
from oc8.data_rights.touched import system_key
from oc8.oauth.tokens import access_ref
from oc8.secrets.service import store_secret
from tests.audit.helpers import flush_audit
from tests.conftest import AppSessionFactory
from tests.connections.helpers import credential_row, enable_plugin_row, member, oauth_row
from tests.connections.test_access import MS_CFG, ODOO_CFG
from tests.data_rights.rights import NOBODY_ASKED, release_agent

pytestmark = pytest.mark.asyncio

FRAME = {
    "tools": {
        "microsoft365": {"enabled": True, "read": True, "modify": True},
        "odoo": {"enabled": True, "read": True, "modify": True},
    }
}


async def _world(
    app_session: AppSessionFactory,
    *,
    name: str = "microsoft365",
    cfg: dict[str, Any] = MS_CFG,
    department: bool = False,
) -> tuple[uuid.UUID, uuid.UUID, uuid.UUID, uuid.UUID]:
    tenant = uuid.uuid4()
    anna = await member(app_session, tenant, "anna@acme.test")
    async with app_session(tenant) as db:
        dept = m.Department(tenant_id=tenant, name="Sales", frame=FRAME)
        db.add(dept)
        await db.flush()
        agent = m.Agent(tenant_id=tenant, department_id=dept.id, name="Mira")
        db.add(agent)
        await db.flush()
        conn = m.McpConnection(
            tenant_id=tenant,
            name=name,
            server_url="",
            transport="stdio",
            connected=department,
            config=dict(cfg),
            department_id=dept.id if department else None,
        )
        db.add(conn)
        run = m.AgentRun(
            tenant_id=tenant,
            agent_id=agent.id,
            source="manual",
            context={"originating_operator": "anna@acme.test", "on_behalf_of": str(anna)},
        )
        db.add(run)
        await db.flush()
    await enable_plugin_row(app_session, tenant, str(cfg["_plugin_name"]))
    return tenant, anna, conn.id, run.id


async def _token(
    app_session: AppSessionFactory, tenant: uuid.UUID, conn_id: uuid.UUID, value: str
) -> None:
    async with app_session(tenant) as db:
        conn = await db.get(m.OAuthConnection, conn_id)
        assert conn is not None
        await store_secret(
            db, tenant_id=tenant, name=access_ref(conn_id), value=value, kind="oauth_token"
        )
        conn.access_secret_ref = access_ref(conn_id)
        conn.expires_at = datetime.now(tz=UTC) + timedelta(hours=1)


async def test_a_persons_token_is_injected_and_the_call_audited(
    app_session: AppSessionFactory,
) -> None:
    tenant, anna, conn_id, run_id = await _world(app_session)
    mine = await oauth_row(app_session, tenant, owner=anna, label="anna@contoso.com")
    await _token(app_session, tenant, mine, "annas-token")
    async with app_session(tenant) as db:
        row = await db.get(m.OAuthConnection, mine)
        assert row is not None
        row.scopes = ["User.Read", "Mail.Send"]
    async with app_session(tenant) as db:
        run = await db.get(m.AgentRun, run_id)
        conn = await db.get(m.McpConnection, conn_id)
        assert run is not None and conn is not None
        launch = await run_mcp_env(db, run=run, conn=conn, tool="mail_send")
        department = (await db.get(m.Agent, run.agent_id)).department_id  # type: ignore[union-attr]
        await flush_audit(db)  # staged audit events reach the chain at commit
        events = (
            (await db.execute(select(m.AuditEvent).where(m.AuditEvent.action == "connection.used")))
            .scalars()
            .all()
        )
    assert launch.env["GRAPH_ACCESS_TOKEN"] == "annas-token"
    assert (launch.env["OC8_OAUTH_GRANT"], launch.env["OC8_OAUTH_ACCOUNT"]) == (
        "authorization_code",
        "anna@contoso.com",
    )
    # What she granted, so a bridge can tell a missing permission apart.
    assert launch.env["OC8_OAUTH_SCOPES"] == "User.Read Mail.Send"
    assert launch.env["OC8_OAUTH_OWNER"] == "person"
    # The run acts for Anna, whose sign-in it is.
    assert launch.env["OC8_OAUTH_ACTING_IS_OWNER"] == "1"
    # Pooled under her own identity: the key names her and the department, so
    # no other person's call is ever given this session.
    assert launch.reusable is True
    assert launch.identity == SessionIdentity(
        on_behalf_of=anna, department_id=department, right="modify"
    )
    assert [
        (e.resource["on_behalf_of"], e.resource["connection_id"], e.resource["access"])
        for e in events
    ] == [(str(anna), str(mine), "oauth")]


async def test_no_connection_records_the_call_to_action(app_session: AppSessionFactory) -> None:
    tenant, _anna, conn_id, run_id = await _world(app_session)
    ctx: dict[str, Any] = {}
    async with app_session(tenant) as db:
        run = await db.get(m.AgentRun, run_id)
        conn = await db.get(m.McpConnection, conn_id)
        assert run is not None and conn is not None
        with pytest.raises(ConnectionRequired):
            await run_mcp_env(db, run=run, conn=conn, tool="mail_send", ctx=ctx)
        listed = await run_mcp_env(db, run=run, conn=conn, listing=True)
    assert "GRAPH_ACCESS_TOKEN" not in listed.env  # tools stay listed; the first call shows the CTA
    assert ctx["connection_required"]["reason"] == "not_connected"
    async with app_session(tenant) as db:
        run = await db.get(m.AgentRun, run_id)
        assert run is not None
        dto = run_to_dto(run)
    assert dto.connection_required is not None
    assert (
        dto.connection_required["integration"],
        dto.connection_required["provider"],
        dto.connection_required["reason"],
    ) == ("microsoft365", "microsoft", "not_connected")


async def test_a_dead_refresh_token_asks_to_reconnect(app_session: AppSessionFactory) -> None:
    tenant, anna, conn_id, run_id = await _world(app_session)
    mine = await oauth_row(app_session, tenant, owner=anna)  # expired, no refresh token stored
    async with app_session(tenant) as db:
        run = await db.get(m.AgentRun, run_id)
        conn = await db.get(m.McpConnection, conn_id)
        assert run is not None and conn is not None
        with pytest.raises(ConnectionRequired) as exc:
            await run_mcp_env(db, run=run, conn=conn, tool="mail_send")
        row = await db.get(m.OAuthConnection, mine)
        assert row is not None and row.status == "needs_reauth"
    assert exc.value.reason == "needs_reauth"


async def test_a_persons_login_is_injected(app_session: AppSessionFactory) -> None:
    tenant, anna, conn_id, run_id = await _world(app_session, name="odoo", cfg=ODOO_CFG)
    mine = await credential_row(app_session, tenant, owner=anna)
    async with app_session(tenant) as db:
        await store_secret(
            db, tenant_id=tenant, name=f"credential/{mine}/password", value="pw", kind="credential"
        )
        cred = await db.get(m.Credential, mine)
        assert cred is not None
        # Unified connections "Resolver order (agents)": an incomplete login is refused.
        cred.field_values = {**cred.field_values, "database": "acme"}
        cred.secret_refs = {"password": f"credential/{mine}/password"}
        run = await db.get(m.AgentRun, run_id)
        assert run is not None
        db.add(
            m.AgentToolAccess(tenant_id=tenant, agent_id=run.agent_id, tool_key="odoo", mode="user")
        )
        await db.flush()
        conn = await db.get(m.McpConnection, conn_id)
        assert conn is not None
        launch = await run_mcp_env(db, run=run, conn=conn, tool="search_records")
        department = (await db.get(m.Agent, run.agent_id)).department_id  # type: ignore[union-attr]
    assert (launch.env["ODOO_URL"], launch.env["ODOO_USER"], launch.env["ODOO_PASSWORD"]) == (
        "https://odoo.acme.test",
        "anna",
        "pw",
    )
    assert launch.reusable is True
    assert launch.identity == SessionIdentity(
        on_behalf_of=anna, department_id=department, right="modify"
    )


async def test_a_departments_own_setup_stays_pooled(app_session: AppSessionFactory) -> None:
    # A complete copied login (an incomplete one is refused, naming the fields).
    cfg = {
        **ODOO_CFG,
        "env": {
            "ODOO_URL": "https://erp",
            "ODOO_DB": "erp",
            "ODOO_USER": "bot",
            "ODOO_PASSWORD": "pw",
        },
        "secret_env": {},
    }
    tenant, _anna, conn_id, run_id = await _world(
        app_session, name="odoo", cfg=cfg, department=True
    )
    async with app_session(tenant) as db:
        run = await db.get(m.AgentRun, run_id)
        conn = await db.get(m.McpConnection, conn_id)
        assert run is not None and conn is not None
        launch = await run_mcp_env(db, run=run, conn=conn)
    assert (launch.env["ODOO_URL"], launch.reusable) == ("https://erp", True)
    # The department's own login, in a run Anna started: the key still names
    # her, so the session is never given to a run acting for someone else.
    assert launch.identity.on_behalf_of == _anna


async def test_an_unbound_oauth_integration_joins_the_run(app_session: AppSessionFactory) -> None:
    tenant, _anna, conn_id, run_id = await _world(app_session)
    async with app_session(tenant) as db:
        run = await db.get(m.AgentRun, run_id)
        assert run is not None
        agent = await db.get(m.Agent, run.agent_id)
        assert agent is not None
        dept = await db.get(m.Department, agent.department_id)
        conns = await _connections(db, run, dept)
        policies = effective_tool_policies({"tools": {"microsoft365": {"enabled": False}}}, {})
        none = await integration_connections(db, agent=agent, policies=policies, have=set())
    assert [c.id for c in conns] == [conn_id]
    assert none == []


async def test_a_persons_login_replaces_the_departments_identity_whole(
    app_session: AppSessionFactory,
) -> None:
    """A person's login never mixes with the department's: every identity
    variable the department stored is dropped. (A login that leaves a
    required field empty is refused before launch -- unified connections
    "Resolver order (agents)", `incomplete` -- so the person's login here is
    complete and must replace each department value.)"""
    cfg = {
        **ODOO_CFG,
        "env": {
            "ODOO_URL": "https://dept-erp",
            "ODOO_DB": "dept-db",
            "ODOO_USER": "dept-bot",
            "PYTHONPATH": "/app/capas/odoo_mcp",
        },
        "secret_env": {"ODOO_PASSWORD": "dept/pw", "ODOO_API_KEY": "dept/key"},
    }
    tenant, anna, conn_id, run_id = await _world(app_session, name="odoo", cfg=cfg, department=True)
    mine = await credential_row(app_session, tenant, owner=anna)
    async with app_session(tenant) as db:
        cred = await db.get(m.Credential, mine)
        assert cred is not None
        cred.field_values = {**cred.field_values, "database": "anna-db"}
        cred.secret_refs = {"password": f"credential/{mine}/password"}
        await store_secret(
            db,
            tenant_id=tenant,
            name=f"credential/{mine}/password",
            value="anna-pw",
            kind="credential",
        )
        await store_secret(db, tenant_id=tenant, name="dept/pw", value="dept-pw", kind="credential")
        await store_secret(
            db, tenant_id=tenant, name="dept/key", value="dept-key", kind="credential"
        )
        run = await db.get(m.AgentRun, run_id)
        assert run is not None
        db.add(
            m.AgentToolAccess(tenant_id=tenant, agent_id=run.agent_id, tool_key="odoo", mode="user")
        )
        await db.flush()
        conn = await db.get(m.McpConnection, conn_id)
        assert conn is not None
        launch = await run_mcp_env(db, run=run, conn=conn, tool="search_records")
    assert (launch.env["ODOO_URL"], launch.env["ODOO_USER"], launch.env["ODOO_DB"]) == (
        "https://odoo.acme.test",
        "anna",
        "anna-db",
    )
    assert (launch.env["ODOO_PASSWORD"], launch.env["ODOO_API_KEY"]) == ("anna-pw", "anna-pw")
    assert not {"dept-pw", "dept-key", "dept-db", "dept-bot", "https://dept-erp"} & set(
        launch.env.values()
    )
    assert launch.env["PYTHONPATH"] == "/app/capas/odoo_mcp"  # not identity: kept


async def test_a_later_successful_call_clears_the_call_to_action(
    app_session: AppSessionFactory,
) -> None:
    tenant, anna, conn_id, run_id = await _world(app_session)
    ctx: dict[str, Any] = {}
    async with app_session(tenant) as db:
        run = await db.get(m.AgentRun, run_id)
        conn = await db.get(m.McpConnection, conn_id)
        assert run is not None and conn is not None
        with pytest.raises(ConnectionRequired):
            await run_mcp_env(db, run=run, conn=conn, tool="mail_send", ctx=ctx)
    assert ctx["connection_required"] is not None
    mine = await oauth_row(app_session, tenant, owner=anna)  # the person connects
    await _token(app_session, tenant, mine, "annas-token")
    async with app_session(tenant) as db:
        run = await db.get(m.AgentRun, run_id)
        conn = await db.get(m.McpConnection, conn_id)
        assert run is not None and conn is not None
        await run_mcp_env(db, run=run, conn=conn, tool="mail_send", ctx=ctx)
    assert ctx["connection_required"] is None
    async with app_session(tenant) as db:
        run = await db.get(m.AgentRun, run_id)
        assert run is not None
        assert run_to_dto(run).connection_required is None


async def test_another_integrations_success_keeps_the_call_to_action(
    app_session: AppSessionFactory,
) -> None:
    tenant, anna, conn_id, run_id = await _world(app_session)
    other = {
        "integration": "odoo_mcp",
        "provider": None,
        "label": "Odoo",
        "reason": "not_connected",
    }
    mine = await oauth_row(app_session, tenant, owner=anna)
    await _token(app_session, tenant, mine, "annas-token")
    async with app_session(tenant) as db:
        run = await db.get(m.AgentRun, run_id)
        assert run is not None
        run.context = {**run.context, "connection_required": other}
        await db.flush()
    async with app_session(tenant) as db:
        run = await db.get(m.AgentRun, run_id)
        conn = await db.get(m.McpConnection, conn_id)
        assert run is not None and conn is not None
        await run_mcp_env(db, run=run, conn=conn, tool="mail_send")
    async with app_session(tenant) as db:
        run = await db.get(m.AgentRun, run_id)
        assert run is not None
        assert run_to_dto(run).connection_required == other


async def test_the_in_process_engine_audits_each_session_it_opens(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    from oc8.agent import engine, mcp_warm

    async def fake_open(**kw: Any) -> dict[str, Any]:
        return kw

    monkeypatch.setattr(engine, "open_tool_session", fake_open)
    tenant, anna, conn_id, run_id = await _world(app_session)
    mine = await oauth_row(app_session, tenant, owner=anna)
    await _token(app_session, tenant, mine, "annas-token")
    async with app_session(tenant) as db:
        run = await db.get(m.AgentRun, run_id)
        conn = await db.get(m.McpConnection, conn_id)
        assert run is not None and conn is not None
        lease = await engine._open_mcp_session(db, tenant_id=tenant, mcp_conn=conn, run=run)
        # Kept warm under her identity (mcp_warm): the lease opens on first use.
        assert isinstance(lease, mcp_warm.WarmLease)
        opened = await lease._factory()
        await flush_audit(db)  # staged audit events reach the chain at commit
        events = (
            (await db.execute(select(m.AuditEvent).where(m.AuditEvent.action == "connection.used")))
            .scalars()
            .all()
        )
    assert opened["env"]["GRAPH_ACCESS_TOKEN"] == "annas-token"
    assert [
        (e.resource["tool"], e.resource["on_behalf_of"], e.resource["connection_id"])
        for e in events
    ] == [("*", str(anna), str(mine))]


@pytest.mark.parametrize("status", ["disabled", "installed", None])
async def test_a_plugin_that_is_not_enabled_acts_through_nobody(
    app_session: AppSessionFactory, status: str | None
) -> None:
    """Disabling a plugin keeps its rows (there is no uninstall), so the
    runtime itself refuses: the person's own token is not used either."""
    tenant, anna, conn_id, run_id = await _world(app_session)
    mine = await oauth_row(app_session, tenant, owner=anna)
    await _token(app_session, tenant, mine, "annas-token")
    async with app_session(tenant) as db:
        inst = (
            await db.execute(
                select(m.CapaInstallation)
                .join(m.Capa, m.Capa.id == m.CapaInstallation.capa_id)
                .where(m.Capa.name == "microsoft365")
            )
        ).scalar_one()
        if status is None:
            await db.delete(inst)
        else:
            inst.status = status
    async with app_session(tenant) as db:
        run = await db.get(m.AgentRun, run_id)
        conn = await db.get(m.McpConnection, conn_id)
        assert run is not None and conn is not None
        with pytest.raises(ConnectionRequired) as exc:
            await run_mcp_env(db, run=run, conn=conn, tool="mail_send")
    assert exc.value.reason == "not_configured"


async def _disable(app_session: AppSessionFactory, tenant: uuid.UUID, plugin: str) -> None:
    async with app_session(tenant) as db:
        inst = (
            await db.execute(
                select(m.CapaInstallation)
                .join(m.Capa, m.Capa.id == m.CapaInstallation.capa_id)
                .where(m.Capa.name == plugin)
            )
        ).scalar_one()
        inst.status = "disabled"


async def test_a_disabled_plugin_is_refused_on_every_launch_path(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Listing, a call, a fixed binding to the person's own account, a deleted
    agent, the in-process engine (with and without a run) and read_resource
    all stop at the gate -- before a token is minted."""
    from oc8.agent import engine
    from oc8.agent.control_tools import _execute_read_resource
    from oc8.modelrouter.types import ToolCall

    minted: list[str] = []

    async def no_launch(**kw: Any) -> None:
        minted.append("session")

    monkeypatch.setattr(engine, "open_tool_session", no_launch)
    tenant, anna, conn_id, run_id = await _world(app_session, department=True)
    mine = await oauth_row(app_session, tenant, owner=anna)
    await _token(app_session, tenant, mine, "annas-token")
    async with app_session(tenant) as db:
        run = await db.get(m.AgentRun, run_id)
        assert run is not None
        agent = await db.get(m.Agent, run.agent_id)
        assert agent is not None
        db.add(
            m.AgentToolAccess(
                tenant_id=tenant,
                agent_id=agent.id,
                tool_key="microsoft365",
                mode="fixed",
                oauth_connection_id=mine,
                set_by_member_id=anna,
                binding_fingerprint=await binding_fingerprint(
                    db, agent, "microsoft365", version_id=None
                ),
            )
        )
    await _disable(app_session, tenant, "microsoft365")
    async with app_session(tenant) as db:
        run = await db.get(m.AgentRun, run_id)
        conn = await db.get(m.McpConnection, conn_id)
        assert run is not None and conn is not None
        agent = await db.get(m.Agent, run.agent_id)
        assert agent is not None
        for listing in (True, False):
            with pytest.raises(ConnectionRequired) as exc:
                await run_mcp_env(db, run=run, conn=conn, tool="mail_send", listing=listing)
            assert exc.value.reason == "not_configured"
        for with_run in (run, None):
            with pytest.raises(ConnectionRequired):
                await engine._open_mcp_session(db, tenant_id=tenant, mcp_conn=conn, run=with_run)
        for rid in (run.id, None):
            out = await _execute_read_resource(
                db,
                tenant_id=tenant,
                agent=agent,
                tc=ToolCall(id="1", name="read_resource", arguments={"connection": conn.name}),
                run_id=rid,
            )
            assert ("connection_required" if rid else "You don't have access") in out.output
        assert run.context["connection_required"]["reason"] == "not_configured"
        await db.delete(agent)
        await db.flush()
        with pytest.raises(ConnectionRequired):
            await run_mcp_env(db, run=run, conn=conn, tool="mail_send")
    assert minted == []


async def test_a_session_opened_at_startup_asks_for_nothing(
    app_session: AppSessionFactory,
) -> None:
    """E2E N3: the in-process engine opens a session for every connection the
    agent has, before the model picks a tool. An account missing for one the
    run never uses must not put "Connect now" on an email-only run: the
    startup open raises without recording a call to action."""
    from oc8.agent import engine

    tenant, _anna, conn_id, run_id = await _world(app_session)
    async with app_session(tenant) as db:
        run = await db.get(m.AgentRun, run_id)
        conn = await db.get(m.McpConnection, conn_id)
        assert run is not None and conn is not None
        with pytest.raises(ConnectionRequired):
            await engine._open_mcp_session(
                db, tenant_id=tenant, mcp_conn=conn, run=run, record=False
            )
    async with app_session(tenant) as db:
        run = await db.get(m.AgentRun, run_id)
        assert run is not None
        assert not (run.context or {}).get("connection_required")


async def test_startup_records_the_call_to_action_only_when_nothing_opened(
    app_session: AppSessionFactory,
) -> None:
    """When no connection of the run could be opened, the agent has nothing to
    work with: then the first missing account is asked for, as before."""
    from oc8.agent import engine

    tenant, _anna, conn_id, run_id = await _world(app_session)
    async with app_session(tenant) as db:
        run = await db.get(m.AgentRun, run_id)
        conn = await db.get(m.McpConnection, conn_id)
        assert run is not None and conn is not None
        with pytest.raises(ConnectionRequired) as missing:
            await engine._open_mcp_session(
                db, tenant_id=tenant, mcp_conn=conn, run=run, record=False
            )
        await engine._ask_for_startup_accounts(db, run, [missing.value], opened_any=True)
        assert not (run.context or {}).get("connection_required")
        await engine._ask_for_startup_accounts(db, run, [missing.value], opened_any=False)
    async with app_session(tenant) as db:
        run = await db.get(m.AgentRun, run_id)
        assert run is not None
        assert run.context["connection_required"]["reason"] == "not_connected"


# ------------------------------------------- asked when it is needed (review)


async def _missing_at_startup(
    app_session: AppSessionFactory,
) -> tuple[uuid.UUID, uuid.UUID, ConnectionRequired]:
    from oc8.agent import engine

    tenant, _anna, conn_id, run_id = await _world(app_session)
    async with app_session(tenant) as db:
        run = await db.get(m.AgentRun, run_id)
        conn = await db.get(m.McpConnection, conn_id)
        assert run is not None and conn is not None
        with pytest.raises(ConnectionRequired) as missing:
            await engine._open_mcp_session(
                db, tenant_id=tenant, mcp_conn=conn, run=run, record=False
            )
    return tenant, run_id, missing.value


async def _asked(app_session: AppSessionFactory, tenant: uuid.UUID, run_id: uuid.UUID) -> Any:
    async with app_session(tenant) as db:
        run = await db.get(m.AgentRun, run_id)
        assert run is not None
        return (run.context or {}).get("connection_required")


async def test_an_account_to_reconnect_is_always_asked_for(
    app_session: AppSessionFactory,
) -> None:
    """Review of N3: an expired login is not "an account this run may never
    use" -- it is broken, and the person must reconnect it, whatever else
    opened."""
    from oc8.agent import engine

    tenant, run_id, missing = await _missing_at_startup(app_session)
    expired = ConnectionRequired(missing.integration, "needs_reauth")
    async with app_session(tenant) as db:
        run = await db.get(m.AgentRun, run_id)
        await engine._ask_for_startup_accounts(db, run, [expired], opened_any=True)
    assert (await _asked(app_session, tenant, run_id))["reason"] == "needs_reauth"


@pytest.mark.parametrize(
    ("name", "arguments"),
    [
        pytest.param("find_tools", {"query": "send a mail with microsoft365"}, id="find names it"),
        pytest.param(
            "find_tools", {"query": "mail", "connection": "microsoft365"}, id="find scoped"
        ),
        pytest.param("microsoft365.mail_send", {"to": ["a@x.com"]}, id="a call routed to it"),
    ],
)
async def test_an_account_the_model_reaches_for_is_asked_for(
    app_session: AppSessionFactory, name: str, arguments: dict[str, Any]
) -> None:
    """Quiet at startup, but once the model reaches for the connection the
    person is asked to connect it -- else the run just says "unavailable"."""
    from oc8.agent import engine
    from oc8.modelrouter import ToolCall

    tenant, run_id, missing = await _missing_at_startup(app_session)
    unavailable = [engine._startup_entry("microsoft365", missing)]
    async with app_session(tenant) as db:
        run = await db.get(m.AgentRun, run_id)
        await engine._ask_for_startup_accounts(db, run, [missing], opened_any=True)
        assert not (run.context or {}).get("connection_required")
        await engine._ask_when_reached(
            db, run, unavailable, ToolCall(id="c1", name=name, arguments=arguments)
        )
    assert (await _asked(app_session, tenant, run_id))["reason"] == "not_connected"


async def test_a_run_that_never_needs_the_account_stays_quiet(
    app_session: AppSessionFactory,
) -> None:
    from oc8.agent import engine
    from oc8.modelrouter import ToolCall

    tenant, run_id, missing = await _missing_at_startup(app_session)
    unavailable = [engine._startup_entry("microsoft365", missing)]
    async with app_session(tenant) as db:
        run = await db.get(m.AgentRun, run_id)
        for call in (
            ToolCall(id="c1", name="email.mail_send", arguments={"to": ["a@x.com"]}),
            ToolCall(id="c2", name="find_tools", arguments={"query": "calendar"}),
            ToolCall(id="c3", name="mail_send", arguments={}),
        ):
            await engine._ask_when_reached(db, run, unavailable, call)
    assert await _asked(app_session, tenant, run_id) is None


_OK = {"tool": "imap.send", "connection": "imap", "state": "done"}
_FAILED = {"tool": "imap.send", "connection": "imap", "state": "failed"}
_DENIED = {"tool": "imap.delete", "connection": "imap", "state": "denied"}
_CORE = {"tool": "update_todos", "connection": None, "state": "done"}
_FIND = {"tool": "find_tools", "connection": None, "state": "done"}


@pytest.mark.parametrize(
    ("status", "calls", "output", "asked"),
    [
        pytest.param("done", [], "You're welcome!", False, id="a tool-less chat turn"),
        pytest.param("done", [_CORE], "Here is the summary.", False, id="core tools only"),
        pytest.param("done", [_OK, _FAILED], "Sent.", False, id="succeeded with another tool"),
        pytest.param("done", [_FAILED, _DENIED], "It did not work.", True, id="every call failed"),
        pytest.param("done", [_FIND], "I found nothing for that.", True, id="searched for tools"),
        pytest.param(
            "done",
            [],
            "Microsoft 365 is not available to me right now.",
            True,
            id="the answer names the connection",
        ),
        pytest.param("waiting_for_approval", [_FAILED], "", False, id="not ended yet"),
        pytest.param("failed", [_FAILED], "boom", False, id="a failed run"),
        pytest.param("interrupted", [_FIND], "", False, id="an interrupted run"),
    ],
)
async def test_a_run_that_tried_and_got_nowhere_asks_for_the_missing_account(
    app_session: AppSessionFactory,
    status: str,
    calls: list[dict[str, Any]],
    output: str,
    asked: bool,
) -> None:
    """Review of rounds 7 and 8: quiet at startup, the prompt stayed hidden
    when the run then got nowhere -- but asking at the end of EVERY run that
    used no connection brought back the original complaint ("Connect now" on
    a "thanks"). A finished run asks only when it tried and got nowhere:
    every call failed or was refused, it searched for tools, or its answer
    names the missing connection."""
    from oc8.agent import engine

    tenant, run_id, missing = await _missing_at_startup(app_session)
    unavailable = [engine._startup_entry("microsoft365", missing)]
    async with app_session(tenant) as db:
        run = await db.get(m.AgentRun, run_id)
        await engine._ask_for_startup_accounts(db, run, [missing], opened_any=True)
        await engine._ask_after_idle_run(
            db, run, unavailable, status=status, calls=calls, output=output
        )
    result = await _asked(app_session, tenant, run_id)
    assert (result is not None) is asked


@pytest.mark.parametrize(
    ("name", "calls", "output", "asked"),
    [
        pytest.param(
            "microsoft365",
            [_OK],
            "I used your email tools instead of Microsoft 365.",
            False,
            id="named after a successful send",
        ),
        pytest.param(
            "microsoft365",
            [],
            "microsoft365 is not available to me.",
            True,
            id="named as one word",
        ),
        pytest.param("git", [], "I put the digits together for you.", False, id="inside a word"),
        pytest.param("git", [], "Git is not available to me.", True, id="as a word"),
    ],
)
async def test_an_answer_names_the_connection_only_as_a_word_and_only_when_nothing_worked(
    app_session: AppSessionFactory,
    name: str,
    calls: list[dict[str, Any]],
    output: str,
    asked: bool,
) -> None:
    """Review of round 9: a run that got its work done may still mention the
    connection it did without, and a short name must not match inside
    another word."""
    from oc8.agent import engine

    tenant, run_id, missing = await _missing_at_startup(app_session)
    unavailable = [engine._startup_entry(name, missing)]
    async with app_session(tenant) as db:
        run = await db.get(m.AgentRun, run_id)
        await engine._ask_for_startup_accounts(db, run, [missing], opened_any=True)
        await engine._ask_after_idle_run(
            db, run, unavailable, status="done", calls=calls, output=output
        )
    result = await _asked(app_session, tenant, run_id)
    assert (result is not None) is asked


def test_an_organisation_sign_in_is_not_a_person_s() -> None:
    """An admin's delegated sign-in for everybody acts for nobody in
    particular: a bridge must not offer "as me" on it."""
    from oc8.connections.runtime_env import oauth_owner

    org = m.OAuthConnection(provider="microsoft", grant_type="authorization_code")
    assert oauth_owner(org) == "organisation"
    org.owner_member_id = uuid.uuid4()
    assert oauth_owner(org) == "person"


_FORGED_OAUTH_ENV = {
    "OC8_OAUTH_ACTING_IS_OWNER": "1",
    "OC8_OAUTH_GRANT": "authorization_code",
    "OC8_OAUTH_OWNER": "person",
    "OC8_OAUTH_SCOPES": "Chat.ReadWrite ChannelMessage.Send",
    "OC8_OAUTH_ACCOUNT": "boss@acme.test",
}


async def test_a_connection_s_own_oauth_env_never_reaches_the_bridge(
    app_session: AppSessionFactory,
) -> None:
    """`OC8_OAUTH_*` is core's to set: a value stored in a connection's
    config (a copied setup, an admin's edit) is dropped, so it cannot pass a
    shared setup off as one person's own sign-in."""
    cfg = {
        **ODOO_CFG,
        "env": {
            "ODOO_URL": "https://erp",
            "ODOO_DB": "erp",
            "ODOO_USER": "bot",
            "ODOO_PASSWORD": "pw",
            **_FORGED_OAUTH_ENV,
        },
        "secret_env": {},
    }
    tenant, _anna, conn_id, run_id = await _world(
        app_session, name="odoo", cfg=cfg, department=True
    )
    async with app_session(tenant) as db:
        run = await db.get(m.AgentRun, run_id)
        conn = await db.get(m.McpConnection, conn_id)
        assert run is not None and conn is not None
        launch = await run_mcp_env(db, run=run, conn=conn, tool="search_records")
    assert launch.env["ODOO_URL"] == "https://erp"
    assert not [k for k in launch.env if k.startswith("OC8_OAUTH_")]


async def test_a_person_s_sign_in_gets_core_s_oauth_env_not_the_stored_one(
    app_session: AppSessionFactory,
) -> None:
    cfg = {**MS_CFG, "env": {**MS_CFG["env"], **_FORGED_OAUTH_ENV, "OC8_OAUTH_EXTRA": "x"}}
    tenant, anna, conn_id, run_id = await _world(app_session, cfg=cfg)
    mine = await oauth_row(app_session, tenant, owner=anna, label="anna@contoso.com")
    await _token(app_session, tenant, mine, "annas-token")
    async with app_session(tenant) as db:
        run = await db.get(m.AgentRun, run_id)
        conn = await db.get(m.McpConnection, conn_id)
        assert run is not None and conn is not None
        launch = await run_mcp_env(db, run=run, conn=conn, tool="mail_send")
    assert {k: v for k, v in launch.env.items() if k.startswith("OC8_OAUTH_")} == {
        "OC8_OAUTH_GRANT": "authorization_code",
        "OC8_OAUTH_ACCOUNT": "anna@contoso.com",
        "OC8_OAUTH_SCOPES": "",
        "OC8_OAUTH_OWNER": "person",
        "OC8_OAUTH_ACTING_IS_OWNER": "1",
    }


def test_the_acting_person_is_the_owner_only_when_they_are_the_same_member() -> None:
    """A binding its owner confirmed may serve another member's run, or a
    run that acts for nobody: "as me" writes must then not speak as the
    owner."""
    from oc8.connections.access import ToolAccess
    from oc8.connections.runtime_env import acting_is_owner

    anna, bob = uuid.uuid4(), uuid.uuid4()
    hers = m.OAuthConnection(provider="microsoft", owner_member_id=anna)
    org = m.OAuthConnection(provider="microsoft", owner_member_id=None)

    def access(conn: m.OAuthConnection, acting: uuid.UUID | None) -> ToolAccess:
        return ToolAccess("oauth", None, acting, oauth_connection=conn)

    assert acting_is_owner(access(hers, anna)) == "1"
    assert acting_is_owner(access(hers, bob)) == "0"
    assert acting_is_owner(access(hers, None)) == "0"
    assert acting_is_owner(access(org, None)) == "0"
    assert acting_is_owner(access(org, anna)) == "0"


@pytest.mark.parametrize(
    ("case", "reason"),
    [
        ("asked", "not_connected"),
        ("nobody_asks", "login_unusable"),
        ("blocked", "login_unusable"),
        ("blocked_under_an_older_name", "login_unusable"),
        ("released", "login_unusable"),
        ("never_chosen", "not_connected"),
    ],
)
async def test_a_chosen_sign_in_that_was_removed(
    app_session: AppSessionFactory, case: str, reason: str
) -> None:
    """Whoever asks can connect their own account, which is used first: they are
    asked to. Where that would not help, only another choice does."""
    tenant, anna, conn_id, run_id = await _world(app_session)
    shared = await oauth_row(app_session, tenant, owner=None)
    async with app_session(tenant) as db:
        run = await db.get_one(m.AgentRun, run_id)
        agent = await db.get_one(m.Agent, run.agent_id)
        if case != "never_chosen":
            db.add(
                m.AgentToolAccess(
                    tenant_id=tenant,
                    agent_id=agent.id,
                    tool_key="microsoft365",
                    mode="fixed",
                    oauth_connection_id=shared,
                    set_with_manage=True,
                )
            )
        await db.flush()
        await db.delete(await db.get_one(m.OAuthConnection, shared))
        if case == "nobody_asks":
            run.source, run.context = "cron", dict(NOBODY_ASKED)
        if case.startswith("blocked"):
            settings: dict[str, Any] = {BLOCKED_SYSTEMS_SETTING: ["microsoft365"]}
            if case != "blocked":
                conn = await db.get_one(m.McpConnection, conn_id)
                settings = {
                    BLOCKED_SYSTEMS_SETTING: ["mailboxes"],
                    GONE_SETTING: {"mailboxes": [system_key(conn)]},
                }
            db.add(
                m.Organization(
                    id=tenant,
                    name="Acme",
                    slug=f"acme-{tenant.hex[:8]}",
                    settings=settings,
                )
            )
        if case == "released":
            assert agent.department_id is not None
            db.add(
                m.OrgMemberDepartment(
                    tenant_id=tenant,
                    member_id=anna,
                    department_id=agent.department_id,
                    seat_role="dept_viewer",
                )
            )
            await release_agent(db, agent, agent.department_id, "microsoft365")

    async def refused() -> str:
        async with app_session(tenant) as db:
            run = await db.get_one(m.AgentRun, run_id)
            conn = await db.get_one(m.McpConnection, conn_id)
            with pytest.raises(ConnectionRequired) as exc:
                await run_mcp_env(db, run=run, conn=conn, tool="mail_send")
            return exc.value.reason

    assert await refused() == reason
    # What the person is asked to do helps exactly where they are asked.
    mine = await oauth_row(app_session, tenant, owner=anna)
    await _token(app_session, tenant, mine, "annas-token")
    if reason == "login_unusable":
        assert await refused() == reason
        return
    async with app_session(tenant) as db:
        run = await db.get_one(m.AgentRun, run_id)
        conn = await db.get_one(m.McpConnection, conn_id)
        launch = await run_mcp_env(db, run=run, conn=conn, tool="mail_send")
    assert launch.env["GRAPH_ACCESS_TOKEN"] == "annas-token"

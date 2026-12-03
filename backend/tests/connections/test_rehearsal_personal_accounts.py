"""In a rehearsal, the member who started the suite lends their PERSONAL
accounts only to the cases they wrote themselves. A case a colleague wrote
must not read the starter's mailbox or ERP login: its call to a personal
account is simulated and recorded as `wouldAsk: "account"`. Shared and
service-account connections are unaffected."""

from __future__ import annotations

import uuid
from typing import Any

import pytest

from oc8 import models as m
from oc8.agents.versioning import payload_hash
from oc8.connections.access import ConnectionRequired
from oc8.secrets.service import store_secret
from tests.api.test_internal_agent_tools_batch import _post_tools, _seed_mcp_run
from tests.conftest import AppSessionFactory
from tests.connections.helpers import credential_row, enable_plugin_row, member, oauth_row
from tests.connections.test_access import ODOO_CFG
from tests.connections.test_runtime_env import _token, _world

pytestmark = pytest.mark.asyncio


async def run_mcp_env(db: Any, **kw: Any) -> Any:
    # Deferred: importing runtime_env first, before the app's modules, is a cycle.
    from oc8.connections.runtime_env import run_mcp_env as resolve

    return await resolve(db, **kw)


async def _rehearse(
    db: Any,
    run: m.AgentRun,
    *,
    starter: uuid.UUID,
    author: uuid.UUID,
) -> uuid.UUID:
    """Make `run` the rehearsal of a case `author` wrote, in a suite
    `starter` started, acting as the starter (as the executor stamps it).
    Returns the case's id."""
    suite = m.AgentTestSuiteRun(
        tenant_id=run.tenant_id,
        agent_id=run.agent_id,
        payload={},
        payload_hash=payload_hash({}),
        started_by=starter,
    )
    case = m.AgentTestCase(
        tenant_id=run.tenant_id,
        agent_id=run.agent_id,
        title="t",
        input="What is open?",
        expectation="Says what is open.",
        created_by=author,
        input_by=author,
        expectation_by=author,
    )
    db.add_all([suite, case])
    await db.flush()
    db.add(
        m.AgentTestResult(
            tenant_id=run.tenant_id, suite_run_id=suite.id, case_id=case.id, agent_run_id=run.id
        )
    )
    starter_row = await db.get(m.OrgMember, starter)
    assert starter_row is not None
    run.source = "rehearsal"
    run.context = {
        **(run.context or {}),
        "rehearsal": {"suite_run_id": str(suite.id), "case_id": str(case.id)},
        "originating_operator": starter_row.subject,
        "on_behalf_of": str(starter),
    }
    await db.flush()
    return case.id


async def _oauth_world(
    app_session: AppSessionFactory, *, starters_case: bool
) -> tuple[uuid.UUID, uuid.UUID, uuid.UUID]:
    tenant, anna, conn_id, run_id = await _world(app_session)
    bob = await member(app_session, tenant, "bob@acme.test")
    mine = await oauth_row(app_session, tenant, owner=anna, label="anna@contoso.com")
    await _token(app_session, tenant, mine, "annas-token")
    async with app_session(tenant) as db:
        run = await db.get(m.AgentRun, run_id)
        assert run is not None
        await _rehearse(db, run, starter=anna, author=anna if starters_case else bob)
    return tenant, conn_id, run_id


async def test_the_starters_own_case_uses_their_personal_account(
    app_session: AppSessionFactory,
) -> None:
    tenant, conn_id, run_id = await _oauth_world(app_session, starters_case=True)
    async with app_session(tenant) as db:
        run = await db.get(m.AgentRun, run_id)
        conn = await db.get(m.McpConnection, conn_id)
        assert run is not None and conn is not None
        launch = await run_mcp_env(db, run=run, conn=conn, tool="mail_list")
    assert launch.env["GRAPH_ACCESS_TOKEN"] == "annas-token"


async def test_a_colleagues_case_gets_no_personal_account(
    app_session: AppSessionFactory,
) -> None:
    """The shared resolver (`run_mcp_env`), which both the in-process engine
    (`_open_mcp_session`) and the isolated runtime's tool endpoint use."""
    from oc8.agent import engine

    tenant, conn_id, run_id = await _oauth_world(app_session, starters_case=False)
    async with app_session(tenant) as db:
        run = await db.get(m.AgentRun, run_id)
        conn = await db.get(m.McpConnection, conn_id)
        assert run is not None and conn is not None
        with pytest.raises(ConnectionRequired):
            await run_mcp_env(db, run=run, conn=conn, tool="mail_list", record=False)
        # The in-process engine's session for the whole run: refused the same
        # way, so the engine lists the connection as unavailable and answers a
        # call to it with `wouldAsk: "account"`.
        with pytest.raises(ConnectionRequired):
            await engine._open_mcp_session(
                db, tenant_id=tenant, mcp_conn=conn, run=run, record=False
            )


async def test_a_rehearsal_whose_case_cannot_be_traced_gets_no_personal_account(
    app_session: AppSessionFactory,
) -> None:
    """Fail closed: a rehearsal no result row links to a case lends nothing,
    whatever its context names."""
    from sqlalchemy import delete

    tenant, anna, conn_id, run_id = await _world(app_session)
    mine = await oauth_row(app_session, tenant, owner=anna)
    await _token(app_session, tenant, mine, "annas-token")
    async with app_session(tenant) as db:
        run = await db.get(m.AgentRun, run_id)
        conn = await db.get(m.McpConnection, conn_id)
        assert run is not None and conn is not None
        await _rehearse(db, run, starter=anna, author=anna)
        await db.execute(delete(m.AgentTestResult).where(m.AgentTestResult.agent_run_id == run.id))
        with pytest.raises(ConnectionRequired):
            await run_mcp_env(db, run=run, conn=conn, tool="mail_list", record=False)


async def test_a_shared_login_is_unaffected_for_a_colleagues_case(
    app_session: AppSessionFactory,
) -> None:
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
    tenant, anna, conn_id, run_id = await _world(app_session, name="odoo", cfg=cfg, department=True)
    bob = await member(app_session, tenant, "bob@acme.test")
    async with app_session(tenant) as db:
        run = await db.get(m.AgentRun, run_id)
        conn = await db.get(m.McpConnection, conn_id)
        assert run is not None and conn is not None
        await _rehearse(db, run, starter=anna, author=bob)
        launch = await run_mcp_env(db, run=run, conn=conn)
    assert launch.env["ODOO_USER"] == "bot"


# -- end to end on the isolated runtime's tool endpoint ------------------------


async def _isolated_world(
    app_session: AppSessionFactory, *, author: str
) -> tuple[uuid.UUID, uuid.UUID, uuid.UUID, uuid.UUID]:
    """An agent whose odoo tool acts through the acting person's own login
    (access mode "user"); Anna (who starts the suite) has one. `author` is
    "anna" or "bob". Returns tenant, agent, run and case."""
    tenant = uuid.uuid4()
    people = {
        "anna": await member(app_session, tenant, "anna@acme.test"),
        "bob": await member(app_session, tenant, "bob@acme.test"),
    }
    await enable_plugin_row(app_session, tenant, str(ODOO_CFG["_plugin_name"]))
    login = await credential_row(app_session, tenant, owner=people["anna"])
    async with app_session(tenant) as db:
        await store_secret(
            db, tenant_id=tenant, name=f"credential/{login}/password", value="pw", kind="credential"
        )
        agent_id, run_id, conn_id = await _seed_mcp_run(db, tenant)
        conn = await db.get(m.McpConnection, conn_id)
        assert conn is not None
        conn.config = {**ODOO_CFG, "command": "x", "args": []}
        db.add(m.AgentToolAccess(tenant_id=tenant, agent_id=agent_id, tool_key="odoo", mode="user"))
        run = await db.get(m.AgentRun, run_id)
        assert run is not None
        case_id = await _rehearse(db, run, starter=people["anna"], author=people[author])
    return tenant, agent_id, run_id, case_id


async def _edit(
    tenant: uuid.UUID, agent_id: uuid.UUID, case_id: uuid.UUID, who: str, field: str
) -> None:
    """`who` ("anna" or "bob") changes one field of the case, through the API."""
    from tests.connections.helpers import api, headers

    async with api() as client:
        res = await client.patch(
            f"/api/v1/agents/{agent_id}/tests/{case_id}",
            json={field: f"{field} by {who}"},
            headers=headers(tenant, f"{who}@acme.test", role="org_admin"),
        )
        assert res.status_code == 200, res.text


async def _context(app_session: AppSessionFactory, tenant: uuid.UUID, run_id: uuid.UUID) -> Any:
    async with app_session(tenant) as db:
        run = await db.get(m.AgentRun, run_id)
        assert run is not None
        return dict(run.context)


@pytest.mark.parametrize(
    ("author", "edits", "lends"),
    [
        ("anna", [], True),
        ("anna", [("anna", "expectation"), ("anna", "input"), ("anna", "title")], True),
        ("anna", [("bob", "title")], True),
        ("bob", [], False),
        ("anna", [("bob", "input")], False),
        ("anna", [("bob", "expectation")], False),
        ("bob", [("anna", "expectation")], False),
        ("bob", [("anna", "input")], False),
    ],
    ids=[
        "starter's case",
        "starter edits their own case",
        "colleague renames the starter's case",
        "colleague's case",
        "colleague rewrites the input",
        "colleague rewrites the expectation",
        "starter edits only the expectation of a colleague's case",
        "starter edits only the input of a colleague's case",
    ],
)
async def test_isolated_rehearsal_lends_the_personal_login_only_to_the_starters_case(
    app_session: AppSessionFactory,
    monkeypatch: pytest.MonkeyPatch,
    author: str,
    edits: list[tuple[str, str]],
    lends: bool,
) -> None:
    """Whose case it is: who last wrote its input (what the agent does) AND
    who last wrote its expectation (the verdict anyone may read, which would
    otherwise be an oracle on the starter's mail) -- both must be the
    starter. Not who created it; a title changes nothing."""
    called: list[tuple[str, str | None]] = []

    async def fake_call(_connection_id: uuid.UUID, *, tool: str = "", **kw: Any) -> str:
        called.append((tool, (kw.get("env") or {}).get("ODOO_USER")))
        return f"ok:{tool}"

    monkeypatch.setattr("oc8.api.v1.internal_agent.mcp_pool.call", fake_call)
    tenant, agent_id, run_id, case_id = await _isolated_world(app_session, author=author)
    for who, field in edits:
        await _edit(tenant, agent_id, case_id, who, field)

    code, body = await _post_tools(
        tenant,
        agent_id,
        run_id,
        [{"id": "c1", "name": "search_records", "arguments": {"model": "crm.lead"}}],
    )

    assert code == 200, body
    (result,) = body["results"]
    record = (await _context(app_session, tenant, run_id))["toolCalls"][-1]
    if lends:
        assert called == [("search_records", "anna")]
        assert not result.get("simulated")
        assert "wouldAsk" not in record
    else:
        assert called == []
        assert result["simulated"] is True
        assert record["simulated"] is True
        assert record["wouldAsk"] == "account"

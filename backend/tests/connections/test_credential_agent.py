"""An organisation login granted to one agent (`credential_agent`): that agent's
department setup includes it -- a non-admin may bind it, the runtime accepts it
and the "System verbinden" window reports it as the agent's own -- and no other
agent, nor the department, gets it."""

from __future__ import annotations

import uuid

import pytest
from sqlalchemy import select

from oc8 import models as m
from oc8.agents.retire import delete_or_archive_agent
from oc8.connections.access import unconfirmed_reason
from oc8.connections.integrations import Integration, enabled_tool_pack_connection
from oc8.connections.systems import connected_scope
from oc8.credentials.enablement import enabled_credentials
from tests.conftest import AppSessionFactory
from tests.connections.helpers import api, credential_row, headers, install, member
from tests.factories import _make_agent

pytestmark = pytest.mark.asyncio

ADMIN = "org_admin"
MANAGER = "dept_manager"


async def _granted(app_session: AppSessionFactory) -> tuple[m.Agent, uuid.UUID]:
    """Agent A with an organisation login (no owner, no department) granted
    to it alone, the Odoo plugin installed, and Ben, a department manager."""
    agent = await _make_agent(app_session)
    tenant = agent.tenant_id
    await member(app_session, tenant, "ben@acme.test", name="Ben")
    cred = await credential_row(app_session, tenant, owner=None, name="Odoo for A")
    async with app_session(tenant) as db:
        db.add(m.CredentialAgent(tenant_id=tenant, credential_id=cred, agent_id=agent.id))
    async with api() as c:
        await install(c, headers(tenant, "root@acme.test", ADMIN), "odoo_mcp")
    return agent, cred


async def _sibling(app_session: AppSessionFactory, agent: m.Agent) -> m.Agent:
    async with app_session(agent.tenant_id) as db:
        other = m.Agent(tenant_id=agent.tenant_id, department_id=agent.department_id, name="B")
        db.add(other)
        await db.flush()
        return other


async def _odoo(app_session: AppSessionFactory, tenant: uuid.UUID) -> Integration:
    async with app_session(tenant) as db:
        found = await enabled_tool_pack_connection(db, "odoo")
    assert found is not None
    return found[2]


async def test_an_agent_grant_lets_a_non_admin_bind_it(app_session: AppSessionFactory) -> None:
    agent, cred = await _granted(app_session)
    manager = headers(agent.tenant_id, "ben@acme.test", MANAGER)
    async with api() as c:
        url = f"/api/v1/agents/{agent.id}/tool-access/odoo"
        options = (await c.get(url + "/options", headers=manager)).json()
        assert str(cred) in {o["id"] for o in options}
        r = await c.put(url, json={"mode": "fixed", "credentialId": str(cred)}, headers=manager)
    assert r.status_code == 200, r.text
    assert r.json()["needsConfirmation"] is False


async def test_the_grant_is_for_that_agent_only(app_session: AppSessionFactory) -> None:
    agent, cred = await _granted(app_session)
    other = await _sibling(app_session, agent)
    manager = headers(agent.tenant_id, "ben@acme.test", MANAGER)
    async with api() as c:
        url = f"/api/v1/agents/{other.id}/tool-access/odoo"
        options = (await c.get(url + "/options", headers=manager)).json()
        assert str(cred) not in {o["id"] for o in options}
        r = await c.put(url, json={"mode": "fixed", "credentialId": str(cred)}, headers=manager)
    assert r.status_code == 403, r.text
    assert "only an administrator" in r.json()["detail"]
    assert agent.department_id is not None
    async with app_session(agent.tenant_id) as db:
        listed = await enabled_credentials(
            db, credential_type="odoo_login", department_id=agent.department_id
        )
    assert cred not in {c.id for c in listed}


async def test_the_runtime_accepts_the_granted_login(app_session: AppSessionFactory) -> None:
    agent, cred = await _granted(app_session)
    other = await _sibling(app_session, agent)
    async with app_session(agent.tenant_id) as db:
        for who in (agent, other):
            db.add(
                m.AgentToolAccess(
                    tenant_id=agent.tenant_id,
                    agent_id=who.id,
                    tool_key="odoo",
                    mode="fixed",
                    credential_id=cred,
                    set_with_manage=False,
                )
            )
        await db.flush()
        rows = {
            r.agent_id: r
            for r in (await db.execute(select(m.AgentToolAccess))).scalars()
            if r.agent_id in (agent.id, other.id)
        }
        live = await db.get(m.Agent, agent.id)
        sibling = await db.get(m.Agent, other.id)
        assert live is not None and sibling is not None
        ours = await unconfirmed_reason(
            db, rows[agent.id], live, "odoo", cred, None, version_id=live.current_version_id
        )
        theirs = await unconfirmed_reason(
            db, rows[other.id], sibling, "odoo", cred, None, version_id=None
        )
    assert ours is None
    assert theirs == "not_confirmed"


async def test_deleting_the_agent_drops_the_grant(app_session: AppSessionFactory) -> None:
    agent, cred = await _granted(app_session)
    async with app_session(agent.tenant_id) as db:
        live = await db.get(m.Agent, agent.id)
        assert live is not None
        assert await delete_or_archive_agent(db, live, principal=None) == "deleted"
    async with app_session(agent.tenant_id) as db:
        left = (
            await db.execute(
                select(m.CredentialAgent).where(m.CredentialAgent.credential_id == cred)
            )
        ).all()
        assert left == []
        assert await db.get(m.Credential, cred) is not None


async def test_connected_scope_reports_an_agents_own_login(
    app_session: AppSessionFactory,
) -> None:
    """The window shows the granted login as the agent's; a fixed access to
    it too; and a sibling agent has none."""
    agent, cred = await _granted(app_session)
    other = await _sibling(app_session, agent)
    odoo = await _odoo(app_session, agent.tenant_id)
    async with app_session(agent.tenant_id) as db:
        live = await db.get(m.Agent, agent.id)
        sibling = await db.get(m.Agent, other.id)
        dept = await db.get(m.Department, agent.department_id)
        assert live is not None and sibling is not None
        assert await connected_scope(db, integration=odoo, agent=live, department=dept) == (
            "agent",
            cred,
        )
        assert await connected_scope(db, integration=odoo, agent=sibling, department=dept) == (
            None,
            None,
        )
        assert await connected_scope(db, integration=odoo, agent=None, department=dept) == (
            None,
            None,
        )
        db.add(
            m.AgentToolAccess(
                tenant_id=agent.tenant_id,
                agent_id=agent.id,
                tool_key="odoo",
                mode="fixed",
                credential_id=cred,
                set_with_manage=True,
            )
        )
        await db.flush()
        assert await connected_scope(db, integration=odoo, agent=live, department=dept) == (
            "agent",
            cred,
        )


async def test_an_agent_grant_comes_before_the_departments_login(
    app_session: AppSessionFactory,
) -> None:
    """With a department login as well, the agent's own grant is what the
    window reports for it."""
    from oc8.credentials.enablement import set_departments

    agent, cred = await _granted(app_session)
    shared = await credential_row(app_session, agent.tenant_id, owner=None, name="Dept Odoo")
    odoo = await _odoo(app_session, agent.tenant_id)
    async with app_session(agent.tenant_id) as db:
        row = await db.get(m.Credential, shared)
        assert row is not None and agent.department_id is not None
        await set_departments(db, row, department_ids={agent.department_id}, all_departments=False)
        live = await db.get(m.Agent, agent.id)
        assert live is not None
        assert await connected_scope(db, integration=odoo, agent=live, department=None) == (
            "agent",
            cred,
        )

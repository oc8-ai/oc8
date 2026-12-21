"""`POST /systems/connect`: install (shipped only), enable, set up on the first
connect, create the login at the chosen scope, test it on the server, share
it, bind the agent and audit -- in one transaction that a failed test or a
refusal leaves without a trace."""

from __future__ import annotations

import dataclasses
import uuid
from typing import Any
from unittest.mock import ANY

import pytest
from httpx import AsyncClient
from sqlalchemy import func, select

from oc8 import models as m
from oc8.authz.permissions import SEAT_VIEWER
from oc8.capas.discovery import find_plugin
from oc8.capas.service import install_with_dependencies
from oc8.credentials.enablement import grant_to_agent
from tests.conftest import AppSessionFactory
from tests.connections.helpers import api, credential_row, headers, install, member

pytestmark = pytest.mark.asyncio

ODOO = {
    "url": "https://odoo.acme.test",
    "database": "acme",
    "username": "anna",
    "password": "s3cret",
}
URL = "/api/v1/systems/connect"


async def _department(
    app_session: AppSessionFactory,
    tenant: uuid.UUID,
    *,
    personal_of: uuid.UUID | None = None,
    seat: tuple[uuid.UUID, bool] | None = None,
) -> uuid.UUID:
    async with app_session(tenant) as db:
        dept = m.Department(
            tenant_id=tenant,
            name="Sales" if personal_of is None else "Anna",
            frame={"closed": True} if personal_of else {},
            kind="personal" if personal_of else "standard",
            owner_member_id=personal_of,
        )
        db.add(dept)
        await db.flush()
        if seat is not None:
            db.add(
                m.OrgMemberDepartment(
                    tenant_id=tenant,
                    member_id=seat[0],
                    department_id=dept.id,
                    seat_role=SEAT_VIEWER,
                    agent_manage=seat[1],
                )
            )
            await db.flush()
        return dept.id


async def _agent(app_session: AppSessionFactory, tenant: uuid.UUID, dept: uuid.UUID) -> uuid.UUID:
    async with app_session(tenant) as db:
        agent = m.Agent(tenant_id=tenant, department_id=dept, name="A")
        db.add(agent)
        await db.flush()
        return agent.id


async def _rows(app_session: AppSessionFactory, tenant: uuid.UUID, model: Any) -> list[Any]:
    async with app_session(tenant) as db:
        return list((await db.execute(select(model))).scalars().all())


async def _actions(app_session: AppSessionFactory, tenant: uuid.UUID) -> list[str]:
    return [e.action for e in await _rows(app_session, tenant, m.AuditEvent)]


async def _connect(c: AsyncClient, who: dict[str, str], **body: Any) -> Any:
    return await c.post(URL, headers=who, json={"capa": "odoo_mcp", "fieldValues": ODOO, **body})


async def _manager_with_agent(
    app_session: AppSessionFactory, tenant: uuid.UUID
) -> tuple[uuid.UUID, uuid.UUID, uuid.UUID]:
    """Ben, a department manager with an agent seat in D; agent A in D."""
    ben = await member(app_session, tenant, "ben@acme.test", name="Ben")
    dept = await _department(app_session, tenant, seat=(ben, True))
    return ben, dept, await _agent(app_session, tenant, dept)


async def test_admin_connects_odoo_org_wide_in_one_call(
    app_session: AppSessionFactory, system_validator: list[dict[str, str]]
) -> None:
    tenant = uuid.uuid4()
    admin = headers(tenant, "admin@acme.test", "org_admin")
    async with api() as c:
        r = await _connect(c, admin, scope="org")
    assert r.status_code == 201, r.text
    out = r.json()
    assert out["installedNow"] is True and out["check"]["ok"] is True
    assert out["check"]["label"] == "Anna" and out["scope"] == "org"
    assert out["credential"]["allDepartments"] is True and out["toolKey"] == "odoo"
    assert "s3cret" not in r.text
    (capa,) = await _rows(app_session, tenant, m.Capa)
    (inst,) = await _rows(app_session, tenant, m.CapaInstallation)
    (admin_member,) = await _rows(app_session, tenant, m.OrgMember)
    assert capa.name == "odoo_mcp" and inst.status == "enabled"
    assert inst.installed_on_connect_by == admin_member.id
    assert "mcp:connect" in inst.granted_permissions
    assert "knowledge:write" not in inst.granted_permissions
    (cred,) = await _rows(app_session, tenant, m.Credential)
    assert str(cred.id) == out["credential"]["id"] and cred.owner_member_id is None
    assert cred.last_test_ok is True
    conns = [
        c
        for c in await _rows(app_session, tenant, m.McpConnection)
        if (c.config or {}).get("_plugin_name") == "odoo_mcp"
    ]
    assert len(conns) == 1 and out["connectionId"] == str(conns[0].id)
    actions = await _actions(app_session, tenant)
    assert "system.connected" in actions and "capa.installed_on_connect" in actions
    async with app_session(tenant) as db:
        event = await db.scalar(
            select(m.AuditEvent).where(m.AuditEvent.action == "system.connected")
        )
    assert event is not None and event.category == "connection"
    assert event.resource["credential_id"] == str(cred.id)
    assert event.resource["installed_now"] is True and event.resource["setup_ran"] is True


async def test_a_connect_that_only_enables_is_audited_for_admins(
    app_session: AppSessionFactory, system_validator: list[dict[str, str]]
) -> None:
    """A capa installed but not enabled is enabled by the connect, which grants
    its permissions tenant-wide: the admin log says who did it."""
    tenant = uuid.uuid4()
    admin = headers(tenant, "admin@acme.test", "org_admin")
    found = find_plugin("odoo_mcp")
    assert found is not None
    async with app_session(tenant) as db:
        await install_with_dependencies(db, tenant_id=tenant, found=found, origin="local")
    # Installed, not enabled.
    assert [i.status for i in await _rows(app_session, tenant, m.CapaInstallation)] in (
        [],
        ["installed"],
    )
    async with api() as c:
        r = await _connect(c, admin, scope="org")
    assert r.status_code == 201, r.text
    assert r.json()["installedNow"] is False
    actions = await _actions(app_session, tenant)
    assert "capa.enabled_on_connect" in actions and "system.connected" in actions
    assert "capa.installed_on_connect" not in actions
    (admin_member,) = await _rows(app_session, tenant, m.OrgMember)
    async with app_session(tenant) as db:
        event = await db.scalar(
            select(m.AuditEvent).where(m.AuditEvent.action == "capa.enabled_on_connect")
        )
    assert event is not None and event.category == "admin"
    assert event.actor_id == admin_member.id
    assert event.resource["name"] == "odoo_mcp"
    assert event.resource["installed_now"] is False and event.resource["enabled_now"] is True
    assert "mcp:connect" in event.resource["granted_permissions"]


async def test_a_connect_to_an_enabled_system_writes_no_capa_event(
    app_session: AppSessionFactory, system_validator: list[dict[str, str]]
) -> None:
    tenant = uuid.uuid4()
    admin = headers(tenant, "admin@acme.test", "org_admin")
    async with api() as c:
        await install(c, admin, "odoo_mcp")
        r = await _connect(c, admin, scope="org")
    assert r.status_code == 201, r.text
    actions = await _actions(app_session, tenant)
    assert actions.count("system.connected") == 1
    assert not [a for a in actions if a.endswith("_on_connect")]


async def test_manager_connects_for_one_agent(
    app_session: AppSessionFactory, system_validator: list[dict[str, str]]
) -> None:
    tenant = uuid.uuid4()
    _ben, _dept, agent = await _manager_with_agent(app_session, tenant)
    manager = headers(tenant, "ben@acme.test", "dept_manager")
    async with api() as c:
        r = await _connect(c, manager, scope="agent", agentId=str(agent))
        assert r.status_code == 201, r.text
        # The run's own resolver uses the granted login (a fixed access).
        effective = await c.get(
            f"/api/v1/agents/{agent}/tool-access/odoo/effective", headers=manager
        )
    (cred,) = await _rows(app_session, tenant, m.Credential)
    assert cred.owner_member_id is None and cred.all_departments is False
    assert await _rows(app_session, tenant, m.CredentialDepartment) == []
    (grant,) = await _rows(app_session, tenant, m.CredentialAgent)
    assert (grant.credential_id, grant.agent_id) == (cred.id, agent)
    (access,) = await _rows(app_session, tenant, m.AgentToolAccess)
    assert (access.agent_id, access.tool_key, access.mode, access.credential_id) == (
        agent,
        "odoo",
        "fixed",
        cred.id,
    )
    assert effective.status_code == 200, effective.text
    assert effective.json()["credentialId"] == str(cred.id)
    assert effective.json().get("reason") is None
    assert r.json()["credential"]["allDepartments"] is False


async def test_personal_agent_scope_is_a_personal_login(
    app_session: AppSessionFactory, system_validator: list[dict[str, str]]
) -> None:
    tenant = uuid.uuid4()
    anna = await member(app_session, tenant, "anna@acme.test", name="Anna")
    mine = await _department(app_session, tenant, personal_of=anna, seat=(anna, True))
    agent = await _agent(app_session, tenant, mine)
    async with api() as c:
        r = await _connect(c, headers(tenant, "anna@acme.test"), scope="agent", agentId=str(agent))
    assert r.status_code == 201, r.text
    (cred,) = await _rows(app_session, tenant, m.Credential)
    assert cred.owner_member_id == anna
    assert await _rows(app_session, tenant, m.CredentialAgent) == []
    (access,) = await _rows(app_session, tenant, m.AgentToolAccess)
    assert access.mode == "fixed" and access.credential_id == cred.id
    assert access.set_by_member_id == anna
    assert r.json()["credential"]["owner"] == "me"


async def test_failed_final_test_leaves_nothing_behind(
    app_session: AppSessionFactory,
    system_validator: list[dict[str, str]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    forgot: list[uuid.UUID] = []

    async def forget(tenant_id: uuid.UUID, capa_id: uuid.UUID) -> None:
        forgot.append(capa_id)

    monkeypatch.setattr("oc8.connections.connect.forget_plugin_runtime", forget)
    tenant = uuid.uuid4()
    _ben, _dept, agent = await _manager_with_agent(app_session, tenant)
    manager = headers(tenant, "ben@acme.test", "dept_manager")
    async with api() as c:
        r = await c.post(
            URL,
            headers=manager,
            json={
                "capa": "odoo_mcp",
                "fieldValues": {**ODOO, "password": "nope"},
                "scope": "agent",
                "agentId": str(agent),
            },
        )
    assert r.status_code == 422, r.text
    assert r.json()["detail"] == {
        "code": "connection_test_failed",
        "check": {"ok": False, "reason": "auth", "detail": ANY, "label": None},
    }
    assert "nope" not in r.text
    for model in (m.Capa, m.CapaInstallation, m.Credential, m.AgentToolAccess, m.CredentialAgent):
        assert await _rows(app_session, tenant, model) == [], model
    async with app_session(tenant) as db:
        secrets = await db.scalar(
            select(func.count()).select_from(m.Secret).where(m.Secret.name.like("credential/%"))
        )
    assert secrets == 0
    assert len(forgot) == 1


async def test_the_permission_matrix_is_checked_before_anything_is_written(
    app_session: AppSessionFactory, system_validator: list[dict[str, str]]
) -> None:
    tenant = uuid.uuid4()
    await member(app_session, tenant, "anna@acme.test")
    operator_id = await member(app_session, tenant, "olga@acme.test")
    _ben, dept, agent = await _manager_with_agent(app_session, tenant)
    async with app_session(tenant) as db:
        db.add(
            m.OrgMemberDepartment(
                tenant_id=tenant,
                member_id=operator_id,
                department_id=dept,
                seat_role=SEAT_VIEWER,
                agent_manage=False,
            )
        )
    async with api() as c:
        as_member = await _connect(c, headers(tenant, "anna@acme.test"), scope="org")
        as_manager = await _connect(
            c, headers(tenant, "ben@acme.test", "dept_manager"), scope="org"
        )
        as_operator = await _connect(
            c, headers(tenant, "olga@acme.test", "operator"), scope="agent", agentId=str(agent)
        )
    assert as_member.status_code == 403, as_member.text
    assert as_member.json()["detail"] == {"code": "scope_not_allowed", "reason": "not_allowed"}
    assert as_manager.status_code == 403
    assert as_manager.json()["detail"]["code"] == "scope_not_allowed"
    assert as_operator.status_code == 403, as_operator.text
    assert await _rows(app_session, tenant, m.Capa) == []
    assert system_validator == []


async def test_department_scope_needs_a_department(
    app_session: AppSessionFactory, system_validator: list[dict[str, str]]
) -> None:
    tenant = uuid.uuid4()
    admin = headers(tenant, "admin@acme.test", "org_admin")
    async with api() as c:
        r = await _connect(c, admin, scope="department")
        no_agent = await _connect(c, admin, scope="agent")
    assert r.status_code == 422
    assert r.json()["detail"] == {"code": "department_required"}
    assert no_agent.status_code == 422
    assert no_agent.json()["detail"] == {"code": "agent_required"}
    assert await _rows(app_session, tenant, m.Capa) == []


async def test_department_scope_shares_with_that_department(
    app_session: AppSessionFactory, system_validator: list[dict[str, str]]
) -> None:
    tenant = uuid.uuid4()
    dept = await _department(app_session, tenant)
    admin = headers(tenant, "admin@acme.test", "org_admin")
    async with api() as c:
        r = await _connect(c, admin, scope="department", departmentId=str(dept))
    assert r.status_code == 201, r.text
    (cred,) = await _rows(app_session, tenant, m.Credential)
    assert cred.all_departments is False
    (link,) = await _rows(app_session, tenant, m.CredentialDepartment)
    assert (link.credential_id, link.department_id) == (cred.id, dept)
    assert r.json()["credential"]["departmentIds"] == [str(dept)]


async def test_connect_refuses_a_department_that_has_a_login(
    app_session: AppSessionFactory, system_validator: list[dict[str, str]]
) -> None:
    tenant = uuid.uuid4()
    dept = await _department(app_session, tenant)
    login = await credential_row(app_session, tenant, owner=None, name="Odoo Sales")
    async with app_session(tenant) as db:
        db.add(m.CredentialDepartment(tenant_id=tenant, credential_id=login, department_id=dept))
    admin = headers(tenant, "admin@acme.test", "org_admin")
    async with api() as c:
        r = await _connect(c, admin, scope="department", departmentId=str(dept))
    assert r.status_code == 403
    assert r.json()["detail"] == {"code": "scope_not_allowed", "reason": "department_has_login"}
    assert await _rows(app_session, tenant, m.Capa) == []


async def test_second_connect_never_reruns_setup(
    app_session: AppSessionFactory, system_validator: list[dict[str, str]]
) -> None:
    tenant = uuid.uuid4()
    _ben, _dept, agent = await _manager_with_agent(app_session, tenant)
    admin = headers(tenant, "admin@acme.test", "org_admin")
    async with api() as c:
        first = await _connect(c, admin, scope="org")
        assert first.status_code == 201, first.text
        async with app_session(tenant) as db:
            conn = await db.get(m.McpConnection, uuid.UUID(first.json()["connectionId"]))
            assert conn is not None
            before = (dict(conn.config or {}), conn.connected, conn.department_id)
        second = await _connect(
            c, headers(tenant, "ben@acme.test", "dept_manager"), scope="agent", agentId=str(agent)
        )
    assert second.status_code == 201, second.text
    assert second.json()["installedNow"] is False
    assert second.json()["connectionId"] == first.json()["connectionId"]
    async with app_session(tenant) as db:
        conn = await db.get(m.McpConnection, uuid.UUID(first.json()["connectionId"]))
        assert conn is not None
        assert (dict(conn.config or {}), conn.connected, conn.department_id) == before
        event = (
            (
                await db.execute(
                    select(m.AuditEvent)
                    .where(m.AuditEvent.action == "system.connected")
                    .order_by(m.AuditEvent.seq.desc())
                )
            )
            .scalars()
            .first()
        )
    assert event is not None and event.resource["setup_ran"] is False
    assert len(await _rows(app_session, tenant, m.Capa)) == 1
    assert len(await _rows(app_session, tenant, m.Credential)) == 2


async def test_only_shipped_capas_install_as_a_side_effect(
    app_session: AppSessionFactory,
    system_validator: list[dict[str, str]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from oc8.capas.discovery import find_plugin

    def community(name: str) -> Any:
        found = find_plugin(name)
        if found is None:
            return None
        return dataclasses.replace(found, trust="community")

    tenant = uuid.uuid4()
    admin = headers(tenant, "admin@acme.test", "org_admin")
    with monkeypatch.context() as patch:
        patch.setattr("oc8.connections.systems.find_plugin", community)
        async with api() as c:
            r = await _connect(c, admin, scope="org")
    assert r.status_code == 404, r.text
    assert await _rows(app_session, tenant, m.Capa) == []

    # An enabled capa oc8 does not ship connects, without an install.
    other = uuid.uuid4()
    other_admin = headers(other, "admin@acme.test", "org_admin")
    async with api() as c:
        await install(c, other_admin, "odoo_mcp")
        monkeypatch.setattr("oc8.connections.systems.shipped_plugin", lambda name: None)
        ok = await _connect(c, other_admin, scope="org")
    assert ok.status_code == 201, ok.text
    assert ok.json()["installedNow"] is False


async def test_capas_listing_names_who_installed_on_connect(
    app_session: AppSessionFactory, system_validator: list[dict[str, str]]
) -> None:
    tenant = uuid.uuid4()
    await member(app_session, tenant, "admin@acme.test", name="Ada Admin")
    admin = headers(tenant, "admin@acme.test", "org_admin")
    async with api() as c:
        assert (await _connect(c, admin, scope="org")).status_code == 201
        listed = await c.get("/api/v1/capas/available", params={"limit": 1000}, headers=admin)
    assert listed.status_code == 200
    odoo = next(p for p in listed.json()["items"] if p["name"] == "odoo_mcp")
    assert odoo["installedOnConnectBy"] == "Ada Admin"
    slack = next(p for p in listed.json()["items"] if p["name"] == "slack")
    assert slack["installedOnConnectBy"] is None


async def test_another_tenants_agent_is_refused(
    app_session: AppSessionFactory, system_validator: list[dict[str, str]]
) -> None:
    tenant, other = uuid.uuid4(), uuid.uuid4()
    other_dept = await _department(app_session, other)
    foreign = await _agent(app_session, other, other_dept)
    admin = headers(tenant, "admin@acme.test", "org_admin")
    async with api() as c:
        r = await _connect(c, admin, scope="agent", agentId=str(foreign))
    assert r.status_code == 404
    assert await _rows(app_session, tenant, m.Capa) == []
    assert await _rows(app_session, other, m.CredentialAgent) == []


async def test_the_grant_writer_stays_in_the_tenant_and_takes_no_personal_login(
    app_session: AppSessionFactory,
) -> None:
    tenant = uuid.uuid4()
    anna = await member(app_session, tenant, "anna@acme.test")
    dept = await _department(app_session, tenant)
    agent_id = await _agent(app_session, tenant, dept)
    org_login = await credential_row(app_session, tenant, owner=None, name="Org")
    own_login = await credential_row(app_session, tenant, owner=anna, name="Mine")
    async with app_session(tenant) as db:
        agent = await db.get(m.Agent, agent_id)
        org = await db.get(m.Credential, org_login)
        own = await db.get(m.Credential, own_login)
        assert agent is not None and org is not None and own is not None
        foreign = m.Agent(id=uuid.uuid4(), tenant_id=uuid.uuid4(), name="X")
        with pytest.raises(ValueError, match="tenant"):
            await grant_to_agent(db, org, foreign)
        with pytest.raises(ValueError, match="personal"):
            await grant_to_agent(db, own, agent)
        await grant_to_agent(db, org, agent)
        await grant_to_agent(db, org, agent)  # idempotent
    (grant,) = await _rows(app_session, tenant, m.CredentialAgent)
    assert (grant.credential_id, grant.agent_id) == (org_login, agent_id)


async def test_a_login_committed_while_waiting_for_the_lock_is_refused(
    app_session: AppSessionFactory,
    system_validator: list[dict[str, str]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A second org connect of an installed system that passed the scope
    check before the first one committed its org login is refused once it
    holds the capa lock -- never two logins for every department."""
    import oc8.api.v1.capas as capas_api

    tenant = uuid.uuid4()
    admin = headers(tenant, "admin@acme.test", "org_admin")
    async with api() as c:
        await install(c, admin, "odoo_mcp")
    first = await credential_row(app_session, tenant, owner=None, name="Odoo first")
    real_lock = capas_api._lock_capa

    async def lock_after_a_concurrent_connect(db: Any, tenant_id: Any, capa_id: Any) -> Any:
        # The other connect commits its org login while this one waits.
        async with app_session(tenant) as other:
            cred = await other.get(m.Credential, first)
            assert cred is not None
            cred.all_departments = True
        return await real_lock(db, tenant_id, capa_id)

    monkeypatch.setattr(capas_api, "_lock_capa", lock_after_a_concurrent_connect)
    async with api() as c:
        r = await _connect(c, admin, scope="org")
    assert r.status_code == 403, r.text
    assert r.json()["detail"] == {"code": "scope_not_allowed", "reason": "org_has_login"}
    assert [c.id for c in await _rows(app_session, tenant, m.Credential)] == [first]
    assert "system.connected" not in await _actions(app_session, tenant)
    assert system_validator == []


async def test_a_concurrent_first_install_answers_409(
    app_session: AppSessionFactory,
    system_validator: list[dict[str, str]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The capa was installed by a concurrent connect after this one looked:
    the unique name answers 409 `connect_in_progress`, and nothing of this
    request stays."""
    tenant = uuid.uuid4()
    admin = headers(tenant, "admin@acme.test", "org_admin")

    async def installed_meanwhile(db: Any, *, tenant_id: Any, found: Any, origin: str) -> Any:
        async with app_session(tenant) as other:
            other.add(m.Capa(tenant_id=tenant, name="odoo_mcp", type="tool_pack"))
        db.add(m.Capa(tenant_id=tenant_id, name="odoo_mcp", type="tool_pack"))
        await db.flush()  # the insert the race ends in

    monkeypatch.setattr("oc8.connections.connect.install_with_dependencies", installed_meanwhile)
    async with api() as c:
        r = await _connect(c, admin, scope="org")
    assert r.status_code == 409, r.text
    assert r.json()["detail"] == {"code": "connect_in_progress"}
    assert len(await _rows(app_session, tenant, m.Capa)) == 1
    assert await _rows(app_session, tenant, m.Credential) == []
    assert await _rows(app_session, tenant, m.CapaInstallation) == []


async def test_two_simultaneous_org_connects_leave_one_login(
    app_session: AppSessionFactory, system_validator: list[dict[str, str]]
) -> None:
    """A double click on "Verbinden": one connect succeeds, the other is
    refused cleanly (409 while the first installs, else 403 `org_has_login`),
    never a 500 and never a second organisation-wide login."""
    import asyncio

    tenant = uuid.uuid4()
    admin = headers(tenant, "admin@acme.test", "org_admin")
    async with api() as c:
        await c.get("/api/v1/systems", headers=admin)  # mint the member first
        results = await asyncio.gather(
            _connect(c, admin, scope="org"), _connect(c, admin, scope="org")
        )
    codes = sorted(r.status_code for r in results)
    assert codes[0] == 201 and codes[1] in (403, 409), [r.text for r in results]
    (cred,) = await _rows(app_session, tenant, m.Credential)
    assert cred.all_departments is True
    assert len(await _rows(app_session, tenant, m.Capa)) == 1

"""A hire that connects systems ("System verbinden" during a hire): `POST
/agents` and `POST /capas/{id}/instantiate` take `connect`, and create the
login, its grant and the agent's binding in the hire's own transaction. A
failed test or a refusal hires nobody and leaves nothing behind."""

from __future__ import annotations

import base64
import uuid
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy import select

from oc8 import config
from oc8 import models as m
from oc8.authz.permissions import SEAT_VIEWER
from oc8.capas.lifecycle import enable_plugin
from oc8.capas.service import install_plugin
from oc8.credentials.errors import CredentialCheckFailed
from tests.conftest import AppSessionFactory
from tests.connections.helpers import api, headers, member

pytestmark = pytest.mark.asyncio

_CAPAS = Path(__file__).resolve().parents[3] / "capas"

ODOO = {
    "url": "https://odoo.acme.test",
    "database": "acme",
    "username": "anna",
    "password": "s3cret",
}
SLACK = {"token": "xoxb-test-token"}


@pytest.fixture(autouse=True)
def _settings(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("OC8_CAPAS_PATH", str(_CAPAS))
    config.get_settings.cache_clear()
    s = config.get_settings()
    monkeypatch.setattr(s, "secret_kek", base64.b64encode(bytes(range(32))).decode(), raising=False)
    monkeypatch.setattr(s, "frontend_base_url", "https://app.example.com", raising=False)
    monkeypatch.setattr(s, "oauth_redirect_base_url", "https://api.example.com", raising=False)
    yield
    config.get_settings.cache_clear()


@pytest.fixture
def system_validator(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, str]]:
    """Replace the live login check of every type: any values pass unless one
    of them contains "nope"."""
    seen: list[dict[str, str]] = []

    async def validate(values: dict[str, str]) -> str:
        seen.append(values)
        if any("nope" in str(v) for v in values.values()):
            raise CredentialCheckFailed("Access Denied: wrong login/password")
        return "Anna"

    async def load(db: Any, *, tenant_id: Any, credential_type: str, cred_type: Any) -> Any:
        return validate

    async def load_owner(owner: Any, cred_type: Any) -> Any:
        return validate

    monkeypatch.setattr("oc8.credentials.service._load_validator", load)
    monkeypatch.setattr("oc8.credentials.service._load_owner_validator", load_owner)
    monkeypatch.setattr("oc8.net.outbound.resolve_ips", lambda host: ["93.184.216.34"])
    return seen


@pytest.fixture
def forgot(monkeypatch: pytest.MonkeyPatch) -> list[uuid.UUID]:
    """The capas whose in-process registration a failed hire dropped."""
    out: list[uuid.UUID] = []

    async def forget(tenant_id: uuid.UUID, capa_id: uuid.UUID) -> None:
        out.append(capa_id)

    monkeypatch.setattr("oc8.connections.connect.forget_plugin_runtime", forget)
    return out


async def _department(
    app_session: AppSessionFactory, tenant: uuid.UUID, seat: tuple[uuid.UUID, bool]
) -> uuid.UUID:
    async with app_session(tenant) as db:
        dept = m.Department(tenant_id=tenant, name="Sales", frame={}, kind="standard")
        db.add(dept)
        await db.flush()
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


async def _rows(app_session: AppSessionFactory, tenant: uuid.UUID, model: Any) -> list[Any]:
    async with app_session(tenant) as db:
        return list((await db.execute(select(model))).scalars().all())


async def _manager(
    app_session: AppSessionFactory, tenant: uuid.UUID
) -> tuple[uuid.UUID, dict[str, str]]:
    """Ben, a department manager with an agent seat in a new department."""
    ben = await member(app_session, tenant, "ben@acme.test", name="Ben")
    dept = await _department(app_session, tenant, (ben, True))
    return dept, headers(tenant, "ben@acme.test", "dept_manager")


async def _hire(c: AsyncClient, who: dict[str, str], dept: uuid.UUID, **body: Any) -> Any:
    return await c.post(
        "/api/v1/agents", headers=who, json={"name": "PM", "departmentId": str(dept), **body}
    )


def _odoo(scope: str, **values: str) -> dict[str, Any]:
    return {"capa": "odoo_mcp", "fieldValues": {**ODOO, **values}, "scope": scope}


async def test_scratch_hire_connects_a_new_system(
    app_session: AppSessionFactory, system_validator: list[dict[str, str]]
) -> None:
    tenant = uuid.uuid4()
    dept, manager = await _manager(app_session, tenant)
    async with api() as c:
        r = await _hire(c, manager, dept, connect=[_odoo("agent")])
        assert r.status_code == 201, r.text
        agent_id = uuid.UUID(r.json()["id"])
        effective = await c.get(
            f"/api/v1/agents/{agent_id}/tool-access/odoo/effective", headers=manager
        )
    (cred,) = await _rows(app_session, tenant, m.Credential)
    assert cred.owner_member_id is None and cred.all_departments is False
    assert await _rows(app_session, tenant, m.CredentialDepartment) == []
    (grant,) = await _rows(app_session, tenant, m.CredentialAgent)
    assert (grant.credential_id, grant.agent_id) == (cred.id, agent_id)
    (access,) = await _rows(app_session, tenant, m.AgentToolAccess)
    assert (access.agent_id, access.tool_key, access.mode, access.credential_id) == (
        agent_id,
        "odoo",
        "fixed",
        cred.id,
    )
    (inst,) = await _rows(app_session, tenant, m.CapaInstallation)
    assert inst.status == "enabled"
    # The run's default resolver uses it.
    assert effective.status_code == 200, effective.text
    assert effective.json()["credentialId"] == str(cred.id)
    assert system_validator, "the login was tested on the server"


async def test_a_hire_that_installs_a_system_is_audited(
    app_session: AppSessionFactory, system_validator: list[dict[str, str]]
) -> None:
    """The hire writes the same events as `POST /systems/connect`, once."""
    tenant = uuid.uuid4()
    dept, manager = await _manager(app_session, tenant)
    async with api() as c:
        r = await _hire(c, manager, dept, connect=[_odoo("agent")])
    assert r.status_code == 201, r.text
    agent_id = r.json()["id"]
    (cred,) = await _rows(app_session, tenant, m.Credential)
    events = await _rows(app_session, tenant, m.AuditEvent)
    by_action: dict[str, list[Any]] = {}
    for event in events:
        by_action.setdefault(event.action, []).append(event)
    ben = next(
        r.id for r in await _rows(app_session, tenant, m.OrgMember) if r.subject.startswith("ben")
    )
    (installed,) = by_action["capa.installed_on_connect"]
    assert installed.category == "admin" and installed.actor_id == ben
    assert installed.resource["name"] == "odoo_mcp"
    assert installed.resource["installed_now"] is True
    (connected,) = by_action["system.connected"]
    assert connected.category == "connection" and connected.actor_id == ben
    assert connected.resource["credential_id"] == str(cred.id)
    assert connected.resource["agent_id"] == agent_id
    assert connected.resource["scope"] == "agent"
    assert "s3cret" not in str(connected.resource)


async def test_a_failed_test_hires_nobody(
    app_session: AppSessionFactory,
    system_validator: list[dict[str, str]],
    forgot: list[uuid.UUID],
) -> None:
    tenant = uuid.uuid4()
    dept, manager = await _manager(app_session, tenant)
    async with api() as c:
        r = await _hire(c, manager, dept, connect=[_odoo("agent", password="nope")])
    assert r.status_code == 422, r.text
    detail = r.json()["detail"]
    assert detail["code"] == "connection_test_failed" and detail["capa"] == "odoo_mcp"
    assert detail["check"]["ok"] is False
    assert "nope" not in r.text
    for model in (
        m.Agent,
        m.Credential,
        m.Capa,
        m.CapaInstallation,
        m.CredentialAgent,
        m.AgentToolAccess,
    ):
        assert await _rows(app_session, tenant, model) == [], model
    assert len(forgot) == 1


async def test_duplicate_systems_are_refused(
    app_session: AppSessionFactory, system_validator: list[dict[str, str]]
) -> None:
    tenant = uuid.uuid4()
    dept, manager = await _manager(app_session, tenant)
    async with api() as c:
        r = await _hire(c, manager, dept, connect=[_odoo("agent"), _odoo("agent")])
    assert r.status_code == 422, r.text
    assert r.json()["detail"] == {"code": "duplicate_system"}
    assert await _rows(app_session, tenant, m.Agent) == []
    assert await _rows(app_session, tenant, m.Capa) == []
    assert system_validator == []


async def test_department_scope_needs_its_right_on_hire(
    app_session: AppSessionFactory, system_validator: list[dict[str, str]]
) -> None:
    tenant = uuid.uuid4()
    dept, manager = await _manager(app_session, tenant)
    olga = await member(app_session, tenant, "olga@acme.test")
    async with app_session(tenant) as db:
        db.add(
            m.OrgMemberDepartment(
                tenant_id=tenant,
                member_id=olga,
                department_id=dept,
                seat_role=SEAT_VIEWER,
                agent_manage=True,
            )
        )
    async with api() as c:
        refused = await _hire(
            c, headers(tenant, "olga@acme.test"), dept, connect=[_odoo("department")]
        )
        assert refused.status_code == 403, refused.text
        assert refused.json()["detail"]["code"] == "scope_not_allowed"
        assert await _rows(app_session, tenant, m.Agent) == []
        assert await _rows(app_session, tenant, m.Capa) == []

        ok = await _hire(c, manager, dept, connect=[_odoo("department")])
    assert ok.status_code == 201, ok.text
    (cred,) = await _rows(app_session, tenant, m.Credential)
    (enabled,) = await _rows(app_session, tenant, m.CredentialDepartment)
    assert enabled.credential_id == cred.id and enabled.department_id == dept
    assert await _rows(app_session, tenant, m.CredentialAgent) == []
    (access,) = await _rows(app_session, tenant, m.AgentToolAccess)
    assert access.mode == "fixed" and access.credential_id == cred.id


async def _install(c: AsyncClient, admin: dict[str, str], plugin: str) -> str:
    r = await c.post("/api/v1/capas/install-from-disk", json={"pluginId": plugin}, headers=admin)
    assert r.status_code == 201, r.text
    capa_id = str(r.json()["pluginId"])
    r = await c.post(
        f"/api/v1/capas/{capa_id}/enable", json={"grantedPermissions": []}, headers=admin
    )
    assert r.status_code == 200, r.text
    return capa_id


async def _template_world(
    app_session: AppSessionFactory, c: AsyncClient
) -> tuple[uuid.UUID, uuid.UUID, dict[str, str], str]:
    """An administrator, a department, community_bot enabled, slack not installed."""
    tenant = uuid.uuid4()
    admin = headers(tenant, "admin@acme.test", "org_admin")
    async with app_session(tenant) as db:
        dept = m.Department(tenant_id=tenant, name="Community", frame={})
        db.add(dept)
        await db.flush()
        dept_id = dept.id
    template = await _install(c, admin, "community_bot")
    return tenant, dept_id, admin, template


async def test_template_hire_connects_its_system(
    app_session: AppSessionFactory, system_validator: list[dict[str, str]]
) -> None:
    async with api() as c:
        tenant, dept, admin, template = await _template_world(app_session, c)
        r = await c.post(
            f"/api/v1/capas/{template}/instantiate",
            headers=admin,
            json={
                "departmentId": str(dept),
                "connection": {"integration": "slack"},
                "connect": [{"capa": "slack", "fieldValues": SLACK, "scope": "agent"}],
            },
        )
        assert r.status_code == 201, r.text
        agent_id = uuid.UUID(r.json()["agentId"])
        # The run's default resolver uses the new login.
        effective = await c.get(
            f"/api/v1/agents/{agent_id}/tool-access/slack/effective", headers=admin
        )
    assert effective.status_code == 200, effective.text
    assert effective.json().get("reason") is None
    (cred,) = await _rows(app_session, tenant, m.Credential)
    assert cred.credential_type == "slack_bot" and cred.owner_member_id is None
    assert cred.all_departments is False
    assert await _rows(app_session, tenant, m.CredentialDepartment) == []
    (grant,) = await _rows(app_session, tenant, m.CredentialAgent)
    assert (grant.credential_id, grant.agent_id) == (cred.id, agent_id)
    access = {
        row.tool_key: (row.mode, row.credential_id)
        for row in await _rows(app_session, tenant, m.AgentToolAccess)
        if row.agent_id == agent_id
    }
    assert access == {"slack": ("fixed", cred.id)}
    assert effective.json()["credentialId"] == str(cred.id)
    slack = [c for c in await _rows(app_session, tenant, m.Capa) if c.name == "slack"]
    assert len(slack) == 1
    connected = [
        e for e in await _rows(app_session, tenant, m.AuditEvent) if e.action == "system.connected"
    ]
    assert [e.resource["credential_id"] for e in connected] == [str(cred.id)]


async def test_a_failed_template_hire_leaves_nothing(
    app_session: AppSessionFactory,
    system_validator: list[dict[str, str]],
    forgot: list[uuid.UUID],
) -> None:
    async with api() as c:
        tenant, dept, admin, template = await _template_world(app_session, c)
        r = await c.post(
            f"/api/v1/capas/{template}/instantiate",
            headers=admin,
            json={
                "departmentId": str(dept),
                "connection": {"integration": "slack"},
                "connect": [{"capa": "slack", "fieldValues": {"token": "nope"}, "scope": "agent"}],
            },
        )
    assert r.status_code == 422, r.text
    assert r.json()["detail"]["code"] == "connection_test_failed"
    assert r.json()["detail"]["capa"] == "slack"
    assert await _rows(app_session, tenant, m.Agent) == []
    assert await _rows(app_session, tenant, m.Credential) == []
    assert [c.name for c in await _rows(app_session, tenant, m.Capa)] == ["community_bot"]
    assert len(forgot) == 1


async def test_template_hire_refuses_duplicate_systems(
    app_session: AppSessionFactory, system_validator: list[dict[str, str]]
) -> None:
    item = {"capa": "slack", "fieldValues": SLACK, "scope": "agent"}
    async with api() as c:
        tenant, dept, admin, template = await _template_world(app_session, c)
        r = await c.post(
            f"/api/v1/capas/{template}/instantiate",
            headers=admin,
            json={
                "departmentId": str(dept),
                "connection": {"integration": "slack"},
                "connect": [item, item],
            },
        )
    assert r.status_code == 422, r.text
    assert r.json()["detail"] == {"code": "duplicate_system"}
    assert await _rows(app_session, tenant, m.Agent) == []


async def test_a_refused_second_system_writes_nothing(
    app_session: AppSessionFactory,
    system_validator: list[dict[str, str]],
    forgot: list[uuid.UUID],
) -> None:
    """Every system's scope is checked before anything is written: the first
    one is neither installed nor enabled when the second is refused."""
    tenant = uuid.uuid4()
    dept, manager = await _manager(app_session, tenant)
    slack_org = {"capa": "slack", "fieldValues": SLACK, "scope": "org"}
    async with api() as c:
        r = await _hire(c, manager, dept, connect=[_odoo("agent"), slack_org])
    assert r.status_code == 403, r.text
    assert r.json()["detail"]["code"] == "scope_not_allowed"
    for model in (m.Agent, m.Capa, m.CapaInstallation, m.Credential, m.AgentToolAccess):
        assert await _rows(app_session, tenant, model) == [], model
    assert forgot == []
    assert system_validator == []


async def test_a_second_system_failing_its_test_leaves_nothing(
    app_session: AppSessionFactory,
    system_validator: list[dict[str, str]],
    forgot: list[uuid.UUID],
) -> None:
    tenant = uuid.uuid4()
    dept, manager = await _manager(app_session, tenant)
    slack_bad = {"capa": "slack", "fieldValues": {"token": "nope"}, "scope": "agent"}
    async with api() as c:
        r = await _hire(c, manager, dept, connect=[_odoo("agent"), slack_bad])
    assert r.status_code == 422, r.text
    detail = r.json()["detail"]
    assert detail["code"] == "connection_test_failed" and detail["capa"] == "slack"
    for model in (
        m.Agent,
        m.Capa,
        m.CapaInstallation,
        m.Credential,
        m.CredentialAgent,
        m.AgentToolAccess,
    ):
        assert await _rows(app_session, tenant, model) == [], model
    # Both systems were enabled by this hire, and both are forgotten.
    assert len(forgot) == 2 and len(set(forgot)) == 2


async def test_a_refused_second_system_on_a_template_hire_writes_nothing(
    app_session: AppSessionFactory,
    system_validator: list[dict[str, str]],
    forgot: list[uuid.UUID],
) -> None:
    async with api() as c:
        tenant, dept, admin, template = await _template_world(app_session, c)
        async with app_session(tenant) as db:
            # The department already has a Slack login: a second one is refused.
            cred = m.Credential(
                tenant_id=tenant,
                name="Slack",
                credential_type="slack_bot",
                field_values={},
                secret_refs={},
            )
            db.add(cred)
            await db.flush()
            db.add(
                m.CredentialDepartment(tenant_id=tenant, credential_id=cred.id, department_id=dept)
            )
        r = await c.post(
            f"/api/v1/capas/{template}/instantiate",
            headers=admin,
            json={
                "departmentId": str(dept),
                "connect": [
                    {"capa": "discord", "fieldValues": {"token": "t"}, "scope": "agent"},
                    {"capa": "slack", "fieldValues": SLACK, "scope": "department"},
                ],
            },
        )
    assert r.status_code == 403, r.text
    assert r.json()["detail"] == {"code": "scope_not_allowed", "reason": "department_has_login"}
    assert await _rows(app_session, tenant, m.Agent) == []
    assert [c.name for c in await _rows(app_session, tenant, m.Capa)] == ["community_bot"]
    assert forgot == [] and system_validator == []


async def _optional_template(app_session: AppSessionFactory, tenant: uuid.UUID) -> str:
    """A department template that offers Slack only as an optional connection."""
    manifest: dict[str, Any] = {
        "name": "slack_helper",
        "version": "1.0.0",
        "type": "agent_template",
        "trust": "first_party",
        "summary": "Helps on Slack",
        "agent_template": {
            "name": "Mia",
            "mission": "Help the team.",
            "scope": "department",
            "connections_optional": ["slack"],
        },
    }
    async with app_session(tenant) as db:
        version = await install_plugin(db, tenant_id=tenant, manifest_data=manifest)
        await enable_plugin(db, tenant_id=tenant, capa_id=version.capa_id, granted_permissions=[])
        return str(version.capa_id)


async def test_an_optional_only_system_is_bound_as_an_optional_connection(
    app_session: AppSessionFactory, system_validator: list[dict[str, str]]
) -> None:
    async with api() as c:
        tenant, dept, admin, _community = await _template_world(app_session, c)
        template = await _optional_template(app_session, tenant)
        r = await c.post(
            f"/api/v1/capas/{template}/instantiate",
            headers=admin,
            json={
                "departmentId": str(dept),
                "connect": [{"capa": "slack", "fieldValues": SLACK, "scope": "agent"}],
            },
        )
    assert r.status_code == 201, r.text
    agent_id = uuid.UUID(r.json()["agentId"])
    (cred,) = await _rows(app_session, tenant, m.Credential)
    (grant,) = await _rows(app_session, tenant, m.CredentialAgent)
    assert (grant.credential_id, grant.agent_id) == (cred.id, agent_id)
    access = {
        row.tool_key: (row.mode, row.credential_id)
        for row in await _rows(app_session, tenant, m.AgentToolAccess)
        if row.agent_id == agent_id
    }
    assert access == {"slack": ("fixed", cred.id)}


async def test_a_system_the_template_does_not_offer_is_refused_up_front(
    app_session: AppSessionFactory, system_validator: list[dict[str, str]]
) -> None:
    async with api() as c:
        tenant, dept, admin, _community = await _template_world(app_session, c)
        template = await _optional_template(app_session, tenant)
        r = await c.post(
            f"/api/v1/capas/{template}/instantiate",
            headers=admin,
            json={
                "departmentId": str(dept),
                "connect": [{"capa": "odoo_mcp", "fieldValues": ODOO, "scope": "agent"}],
            },
        )
    assert r.status_code == 422, r.text
    assert r.json()["detail"] == {"code": "connection_not_offered", "capa": "odoo_mcp"}
    assert await _rows(app_session, tenant, m.Agent) == []
    assert "odoo_mcp" not in {c.name for c in await _rows(app_session, tenant, m.Capa)}
    assert system_validator == []


async def test_another_agents_own_login_is_bound_to_nobody_else(
    app_session: AppSessionFactory, system_validator: list[dict[str, str]]
) -> None:
    """A login connected "only for this agent" is listed with its agent and is
    bound to no other agent -- by an administrator neither."""
    tenant = uuid.uuid4()
    dept, manager = await _manager(app_session, tenant)
    admin = headers(tenant, "admin@acme.test", "org_admin")
    async with api() as c:
        first = await _hire(c, manager, dept, connect=[_odoo("agent")])
        assert first.status_code == 201, first.text
        second = await _hire(c, manager, dept)
        assert second.status_code == 201, second.text
        listed = await c.get("/api/v1/credentials", headers=admin)
        (cred,) = await _rows(app_session, tenant, m.Credential)
        refused = await c.put(
            f"/api/v1/agents/{second.json()['id']}/tool-access/odoo",
            headers=admin,
            json={"mode": "fixed", "credentialId": str(cred.id)},
        )
        own = await c.put(
            f"/api/v1/agents/{first.json()['id']}/tool-access/odoo",
            headers=admin,
            json={"mode": "fixed", "credentialId": str(cred.id)},
        )
    assert listed.status_code == 200, listed.text
    (row,) = listed.json()
    assert row["agentIds"] == [first.json()["id"]] and row["departmentIds"] == []
    assert refused.status_code == 422, refused.text
    assert refused.json()["detail"] == {"code": "login_for_another_agent"}
    assert own.status_code == 200, own.text
    bound = {r.agent_id for r in await _rows(app_session, tenant, m.AgentToolAccess)}
    assert bound == {uuid.UUID(first.json()["id"])}

"""The "System verbinden" catalogue: `GET /systems` (what can be connected, and at
which scope the caller may), the icon route, and `POST /systems/check` (test the
values of a system that is not installed yet, without storing anything)."""

from __future__ import annotations

import uuid
from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy import select

from oc8 import models as m
from oc8.authz.permissions import SEAT_VIEWER
from oc8.capas.discovery import discover_plugins
from oc8.capas.manifest import ManifestError, parse_manifest
from tests.conftest import AppSessionFactory
from tests.connections.helpers import api, credential_row, headers, install, member

pytestmark = pytest.mark.asyncio

ODOO = {
    "url": "https://odoo.acme.test",
    "database": "acme",
    "username": "anna",
    "password": "s3cret",
}


async def _department(
    app_session: AppSessionFactory,
    tenant: uuid.UUID,
    *,
    personal_of: uuid.UUID | None = None,
    seat: tuple[uuid.UUID, bool] | None = None,
) -> uuid.UUID:
    """A department; `personal_of`: the member's personal one; `seat`: a member
    seated in it, with the agent-manage toggle."""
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


async def _enable_for(
    app_session: AppSessionFactory,
    tenant: uuid.UUID,
    credential_id: uuid.UUID,
    department_id: uuid.UUID | None,
) -> None:
    """Enable an organisation login for a department, or for all of them."""
    async with app_session(tenant) as db:
        if department_id is None:
            cred = await db.get(m.Credential, credential_id)
            assert cred is not None
            cred.all_departments = True
        else:
            db.add(
                m.CredentialDepartment(
                    tenant_id=tenant, credential_id=credential_id, department_id=department_id
                )
            )
        await db.flush()


async def _systems(c: AsyncClient, who: dict[str, str], **query: Any) -> list[dict[str, Any]]:
    r = await c.get("/api/v1/systems", params=query, headers=who)
    assert r.status_code == 200, r.text
    body: list[dict[str, Any]] = r.json()
    return body


def _odoo(body: list[dict[str, Any]]) -> dict[str, Any]:
    return next(s for s in body if s["name"] == "odoo_mcp")


async def test_odoo_fields_are_german(
    app_session: AppSessionFactory, system_validator: list[dict[str, str]]
) -> None:
    admin = headers(uuid.uuid4(), "admin@acme.test", "org_admin")
    async with api() as c:
        odoo = _odoo(await _systems(c, admin))
    fields = {f["key"]: f for f in odoo["credentialFields"]}
    assert fields["url"]["label_translations"]["de"] == "Odoo-Adresse"
    assert fields["database"]["label_translations"]["de"] == "Datenbank"
    assert fields["username"]["label_translations"]["de"] == "Benutzer (E-Mail)"
    assert fields["password"]["label_translations"]["de"] == "Passwort oder API-Schlüssel"
    assert not fields["database"].get("default")
    assert not fields["username"].get("default")


async def test_catalogue_says_which_systems_the_map_can_take_in(
    app_session: AppSessionFactory, system_validator: list[dict[str, str]]
) -> None:
    admin = headers(uuid.uuid4(), "admin@acme.test", "org_admin")
    async with api() as c:
        body = await _systems(c, admin)
    assert _odoo(body)["world"] is True
    declared = set()
    for found in discover_plugins():
        pack = (found.manifest or {}).get("tool_pack") or {}
        if any("world" in conn for conn in (pack.get("connections") or [])[:1]):
            declared.add(found.name)
    assert {s["name"] for s in body if s["world"]} == declared
    assert len(declared) < len(body)


async def test_a_custom_capa_of_the_name_has_no_map(
    app_session: AppSessionFactory, system_validator: list[dict[str, str]]
) -> None:
    """The map is read from a shipped capa's manifest only (`world.sources.mapped`)."""
    tenant = uuid.uuid4()
    admin = headers(tenant, "admin@acme.test", "org_admin")
    async with api() as c:
        await install(c, admin, "odoo_mcp")
        assert _odoo(await _systems(c, admin))["world"] is True
        async with app_session(tenant) as db:
            capa = await db.scalar(select(m.Capa).where(m.Capa.name == "odoo_mcp"))
            assert capa is not None
            capa.origin = "custom"
        assert _odoo(await _systems(c, admin))["world"] is False


async def test_catalogue_lists_shipped_systems_before_install(
    app_session: AppSessionFactory, system_validator: list[dict[str, str]]
) -> None:
    tenant = uuid.uuid4()
    admin = headers(tenant, "admin@acme.test", "org_admin")
    async with api() as c:
        body = await _systems(c, admin)
    odoo = _odoo(body)
    assert odoo["installed"] is False and odoo["enabled"] is False
    assert odoo["capaId"] is None and odoo["connectVia"] == "window"
    assert odoo["category"] == "erp" and odoo["credentialType"] == "odoo_login"
    assert odoo["kind"] == "credential" and odoo["toolKey"]
    assert [f["key"] for f in odoo["credentialFields"]] == [
        "url",
        "database",
        "username",
        "password",
        "access",
        "models",
    ]
    assert odoo["scopes"] == {"agent": "no_department", "department": None, "org": None}
    assert odoo["connectedScope"] is None and odoo["connectedCredentialId"] is None
    by_name = {s["name"]: s for s in body}
    assert by_name["microsoft365"]["connectVia"] == "oauth"
    assert by_name["microsoft365"]["scopes"] == dict.fromkeys(
        ("agent", "department", "org"), "not_allowed"
    )
    assert by_name["treg_mcp"]["category"] is None
    # Sorted by label, and a tool pack without a connection is no system.
    labels = [s["label"].lower() for s in body]
    assert labels == sorted(labels)
    assert "agents" not in by_name


async def test_catalogue_reports_an_installed_system(
    app_session: AppSessionFactory, system_validator: list[dict[str, str]]
) -> None:
    tenant = uuid.uuid4()
    admin = headers(tenant, "admin@acme.test", "org_admin")
    async with api() as c:
        capa_id = await install(c, admin, "odoo_mcp")
        odoo = _odoo(await _systems(c, admin))
    assert odoo["installed"] is True and odoo["enabled"] is True
    assert odoo["capaId"] == capa_id and odoo["connectVia"] == "window"


async def test_scopes_follow_the_permission_matrix(app_session: AppSessionFactory) -> None:
    tenant = uuid.uuid4()
    viewer_id = await member(app_session, tenant, "viewer@acme.test")
    manager_id = await member(app_session, tenant, "manager@acme.test")
    lead_id = await member(app_session, tenant, "lead@acme.test")
    dept = await _department(app_session, tenant, seat=(viewer_id, False))
    async with app_session(tenant) as db:
        for who, toggle in ((manager_id, False), (lead_id, True)):
            db.add(
                m.OrgMemberDepartment(
                    tenant_id=tenant,
                    member_id=who,
                    department_id=dept,
                    seat_role=SEAT_VIEWER,
                    agent_manage=toggle,
                )
            )
        await db.flush()
    admin = headers(tenant, "admin@acme.test", "org_admin")
    viewer = headers(tenant, "viewer@acme.test")
    manager = headers(tenant, "manager@acme.test", "dept_manager")
    lead = headers(tenant, "lead@acme.test", "dept_manager")
    async with api() as c:
        got = {
            who: _odoo(await _systems(c, h, departmentId=str(dept)))["scopes"]
            for who, h in (("admin", admin), ("viewer", viewer), ("manager", manager))
        }
        lead_scopes = _odoo(await _systems(c, lead, departmentId=str(dept)))["scopes"]
    assert got["admin"] == {"agent": None, "department": None, "org": None}
    # A seat that only views changes nothing.
    assert got["viewer"] == dict.fromkeys(("agent", "department", "org"), "not_allowed")
    # A department manager manages the department, never the organisation's logins.
    assert got["manager"]["department"] is None and got["manager"]["org"] == "not_allowed"
    assert lead_scopes["agent"] is None and lead_scopes["org"] == "not_allowed"


async def test_a_department_the_caller_cannot_see_is_404(app_session: AppSessionFactory) -> None:
    tenant = uuid.uuid4()
    await member(app_session, tenant, "viewer@acme.test")
    dept = await _department(app_session, tenant)
    async with api() as c:
        r = await c.get(
            "/api/v1/systems",
            params={"departmentId": str(dept)},
            headers=headers(tenant, "viewer@acme.test"),
        )
        gone = await c.get(
            "/api/v1/systems",
            params={"departmentId": str(uuid.uuid4())},
            headers=headers(tenant, "admin@acme.test", "org_admin"),
        )
    assert r.status_code == 404 and gone.status_code == 404


async def test_an_agent_the_caller_may_not_edit_is_refused(
    app_session: AppSessionFactory,
) -> None:
    tenant = uuid.uuid4()
    async with api() as c:
        r = await c.get(
            "/api/v1/systems",
            params={"agentId": str(uuid.uuid4())},
            headers=headers(tenant, "admin@acme.test", "org_admin"),
        )
    assert r.status_code == 404


async def test_scopes_refuse_a_second_login_of_the_type(app_session: AppSessionFactory) -> None:
    tenant = uuid.uuid4()
    dept = await _department(app_session, tenant)
    other = await _department(app_session, tenant)
    admin = headers(tenant, "admin@acme.test", "org_admin")
    login = await credential_row(app_session, tenant, owner=None, name="Odoo Sales")
    await _enable_for(app_session, tenant, login, dept)
    async with api() as c:
        here = _odoo(await _systems(c, admin, departmentId=str(dept)))["scopes"]
        elsewhere = _odoo(await _systems(c, admin, departmentId=str(other)))["scopes"]
    assert here["department"] == "department_has_login" and here["org"] is None
    assert elsewhere["department"] is None
    # An organisation-wide login makes a second one ambiguous everywhere.
    wide = await credential_row(app_session, tenant, owner=None, name="Odoo Org")
    await _enable_for(app_session, tenant, wide, None)
    async with api() as c:
        scopes = _odoo(await _systems(c, admin, departmentId=str(other)))["scopes"]
    assert scopes["org"] == "org_has_login" and scopes["agent"] is None


async def test_personal_department_offers_agent_not_department(
    app_session: AppSessionFactory,
) -> None:
    tenant = uuid.uuid4()
    anna_id = await member(app_session, tenant, "anna@acme.test")
    mine = await _department(app_session, tenant, personal_of=anna_id, seat=(anna_id, True))
    async with api() as c:
        scopes = _odoo(
            await _systems(c, headers(tenant, "anna@acme.test"), departmentId=str(mine))
        )["scopes"]
        # Somebody else's personal department is nobody else's to look at.
        r = await c.get(
            "/api/v1/systems",
            params={"departmentId": str(mine)},
            headers=headers(tenant, "bob@acme.test"),
        )
    assert scopes == {"agent": None, "department": "personal_department", "org": "not_allowed"}
    assert r.status_code == 404


async def test_connected_scope_names_the_login_the_context_uses(
    app_session: AppSessionFactory,
) -> None:
    tenant = uuid.uuid4()
    dept = await _department(app_session, tenant)
    other = await _department(app_session, tenant)
    admin = headers(tenant, "admin@acme.test", "org_admin")
    login = await credential_row(app_session, tenant, owner=None, name="Odoo Sales")
    await _enable_for(app_session, tenant, login, dept)
    async with api() as c:
        here = _odoo(await _systems(c, admin, departmentId=str(dept)))
        elsewhere = _odoo(await _systems(c, admin, departmentId=str(other)))
        nowhere = _odoo(await _systems(c, admin))
    assert here["connectedScope"] == "department"
    assert here["connectedCredentialId"] == str(login)
    assert elsewhere["connectedScope"] is None and nowhere["connectedScope"] is None
    wide = await credential_row(app_session, tenant, owner=None, name="Odoo Org")
    await _enable_for(app_session, tenant, wide, None)
    async with api() as c:
        org = _odoo(await _systems(c, admin))
        for_other = _odoo(await _systems(c, admin, departmentId=str(other)))
    assert (org["connectedScope"], org["connectedCredentialId"]) == ("org", str(wide))
    assert for_other["connectedScope"] == "org"


async def test_icon_is_served_from_the_plugin_folder(app_session: AppSessionFactory) -> None:
    tenant = uuid.uuid4()
    admin = headers(tenant, "admin@acme.test", "org_admin")
    async with api() as c:
        slack = await c.get("/api/v1/systems/slack/icon", headers=admin)
        none = await c.get("/api/v1/systems/nope/icon", headers=admin)
        not_a_system = await c.get("/api/v1/systems/agents/icon", headers=admin)
    assert slack.status_code == 200 and slack.headers["content-type"] == "image/svg+xml"
    assert slack.headers["cache-control"] == "private, max-age=86400"
    assert none.status_code == 404 and not_a_system.status_code == 404


async def test_check_tests_values_of_a_system_not_installed(
    app_session: AppSessionFactory, system_validator: list[dict[str, str]]
) -> None:
    tenant = uuid.uuid4()
    admin = headers(tenant, "admin@acme.test", "org_admin")
    manager = headers(tenant, "manager@acme.test", "dept_manager")
    async with api() as c:
        ok = await c.post(
            "/api/v1/systems/check",
            json={"capa": "odoo_mcp", "fieldValues": ODOO},
            headers=manager,
        )
        bad = await c.post(
            "/api/v1/systems/check",
            json={"capa": "odoo_mcp", "fieldValues": {**ODOO, "password": "nope"}},
            headers=manager,
        )
        listed = _odoo(await _systems(c, admin))
    assert ok.json()["ok"] is True and ok.json()["label"] == "Anna"
    assert bad.json()["ok"] is False and bad.json()["reason"] == "auth"
    assert "s3cret" not in ok.text and "nope" not in bad.text
    # A check installs nothing and stores nothing.
    assert listed["installed"] is False
    async with app_session(tenant) as db:
        assert (await db.scalars(select(m.Credential))).all() == []


async def test_check_never_takes_a_stored_login(app_session: AppSessionFactory) -> None:
    tenant = uuid.uuid4()
    async with api() as c:
        r = await c.post(
            "/api/v1/systems/check",
            json={"capa": "odoo_mcp", "fieldValues": ODOO, "credentialId": str(uuid.uuid4())},
            headers=headers(tenant, "admin@acme.test", "org_admin"),
        )
    assert r.status_code == 422


async def test_check_refuses_a_system_the_window_does_not_connect(
    app_session: AppSessionFactory, system_validator: list[dict[str, str]]
) -> None:
    tenant = uuid.uuid4()
    admin = headers(tenant, "admin@acme.test", "org_admin")
    async with api() as c:
        for capa in ("microsoft365", "nope", "agents"):
            r = await c.post(
                "/api/v1/systems/check",
                json={"capa": capa, "fieldValues": ODOO},
                headers=admin,
            )
            assert r.status_code == 404, capa
    assert system_validator == []


async def test_check_follows_an_enabled_system_oc8_does_not_ship(
    app_session: AppSessionFactory,
    system_validator: list[dict[str, str]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tenant = uuid.uuid4()
    admin = headers(tenant, "admin@acme.test", "org_admin")
    async with api() as c:
        await install(c, admin, "odoo_mcp")
        monkeypatch.setattr("oc8.connections.systems.shipped_plugin", lambda name: None)
        ok = await c.post(
            "/api/v1/systems/check", json={"capa": "odoo_mcp", "fieldValues": ODOO}, headers=admin
        )
        bad = await c.post(
            "/api/v1/systems/check",
            json={"capa": "odoo_mcp", "fieldValues": {**ODOO, "password": "nope"}},
            headers=admin,
        )
        # Neither shipped nor enabled in this tenant: nothing to check.
        other = headers(uuid.uuid4(), "admin@acme.test", "org_admin")
        gone = await c.post(
            "/api/v1/systems/check", json={"capa": "odoo_mcp", "fieldValues": ODOO}, headers=other
        )
    assert ok.status_code == 200 and ok.json()["ok"] is True
    assert bad.json()["ok"] is False and bad.json()["reason"] == "auth"
    assert gone.status_code == 404


async def test_the_manifest_takes_a_category_from_a_fixed_list() -> None:
    base: dict[str, Any] = {"name": "x", "version": "1.0.0", "type": "tool_pack"}
    assert parse_manifest({**base, "category": "erp"}).category == "erp"
    assert parse_manifest(base).category is None
    with pytest.raises(ManifestError):
        parse_manifest({**base, "category": "games"})

from __future__ import annotations

import dataclasses
import uuid
from typing import Any

import pytest

from oc8.connections.checks import classify_check_error
from oc8.credentials.errors import CredentialCheckFailed
from tests.conftest import AppSessionFactory
from tests.connections.helpers import api, credential_row, headers, install, member

pytestmark = pytest.mark.asyncio

ODOO = {
    "url": "https://odoo.acme.test",
    "database": "acme",
    "username": "anna",
    "password": "s3cret",
}


@pytest.fixture
def odoo_validator(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, str]]:
    """Replace the Odoo type's live login check: wrong password -> an auth error."""
    seen: list[dict[str, str]] = []

    async def validate(values: dict[str, str]) -> None:
        seen.append(values)
        if values.get("password") != "s3cret":
            raise CredentialCheckFailed("Access Denied: wrong login/password")

    async def load(db: Any, *, tenant_id: Any, credential_type: str, cred_type: Any) -> Any:
        return validate

    monkeypatch.setattr("oc8.credentials.service._load_validator", load)
    monkeypatch.setattr("oc8.net.outbound.resolve_ips", lambda host: ["93.184.216.34"])
    return seen


def test_errors_are_sorted_into_what_a_person_can_fix() -> None:
    assert classify_check_error("Access Denied: wrong login/password") == "auth"
    assert classify_check_error("HTTP 401 Unauthorized") == "auth"
    assert (
        classify_check_error("ConnectError: [Errno 8] nodename nor servname provided")
        == "unreachable"
    )
    assert classify_check_error("timed out") == "unreachable"
    assert classify_check_error("database 'acme' does not exist") == "invalid"
    # whole words only: a digit run or a longer word must not trigger a class
    assert classify_check_error("record 14013 not found") == "invalid"
    assert classify_check_error("the sslab module is missing") == "invalid"
    assert classify_check_error("field url is required") == "invalid"


async def test_a_member_checks_then_saves_their_own_login(
    app_session: AppSessionFactory, odoo_validator: list[dict[str, str]]
) -> None:
    tenant = uuid.uuid4()
    anna = headers(tenant, "anna@acme.test")
    async with api() as c:
        await install(c, headers(tenant, "admin@acme.test", "org_admin"), "odoo_mcp")
        bad = await c.post(
            "/api/v1/connections/credentials/check",
            json={"integration": "odoo_mcp", "fieldValues": {**ODOO, "password": "nope"}},
            headers=anna,
        )
        assert bad.json() == {
            "ok": False,
            "reason": "auth",
            "detail": "Access Denied: wrong login/password",
            "label": None,
        }
        good = await c.post(
            "/api/v1/connections/credentials/check",
            json={"integration": "odoo_mcp", "fieldValues": ODOO},
            headers=anna,
        )
        assert good.json()["ok"] is True
        assert "s3cret" not in good.text and "s3cret" not in bad.text
        # The check stores nothing.
        assert (await c.get("/api/v1/connections/mine", headers=anna)).json() == []
        saved = await c.post(
            "/api/v1/connections/credentials",
            json={"integration": "odoo_mcp", "fieldValues": ODOO},
            headers=anna,
        )
        assert saved.status_code == 201, saved.text
        body = saved.json()
        assert (body["owner"], body["integration"], body["status"]) == ("me", "odoo_mcp", "ok")
        assert "s3cret" not in saved.text
        mine = (await c.get("/api/v1/connections/mine", headers=anna)).json()
        assert [row["id"] for row in mine] == [body["id"]]


async def test_a_member_cannot_create_an_organisation_access(
    app_session: AppSessionFactory, odoo_validator: list[dict[str, str]]
) -> None:
    tenant = uuid.uuid4()
    async with api() as c:
        await install(c, headers(tenant, "admin@acme.test", "org_admin"), "odoo_mcp")
        r = await c.post(
            "/api/v1/connections/credentials",
            json={"integration": "odoo_mcp", "owner": "organisation", "fieldValues": ODOO},
            headers=headers(tenant, "anna@acme.test"),
        )
    assert r.status_code == 403


async def test_an_admin_creates_the_organisation_access_with_a_free_name(
    app_session: AppSessionFactory, odoo_validator: list[dict[str, str]]
) -> None:
    tenant = uuid.uuid4()
    admin = headers(tenant, "admin@acme.test", "org_admin")
    await credential_row(app_session, tenant, owner=None, name="Odoo")
    async with api() as c:
        await install(c, admin, "odoo_mcp")
        r = await c.post(
            "/api/v1/connections/credentials",
            json={
                "integration": "odoo_mcp",
                "owner": "organisation",
                "name": "Odoo",
                "fieldValues": ODOO,
            },
            headers=admin,
        )
    assert r.status_code == 201, r.text
    assert (r.json()["owner"], r.json()["accountLabel"]) == ("organisation", "Odoo 2")


async def test_testing_another_members_login_is_not_found(
    app_session: AppSessionFactory, odoo_validator: list[dict[str, str]]
) -> None:
    tenant = uuid.uuid4()
    anna = await member(app_session, tenant, "anna@acme.test")
    await member(app_session, tenant, "ben@acme.test")
    annas = await credential_row(app_session, tenant, owner=anna)
    async with api() as c:
        r = await c.post(
            f"/api/v1/connections/credentials/{annas}/test",
            headers=headers(tenant, "ben@acme.test"),
        )
    assert r.status_code == 404


async def _edit(c: Any, who: dict[str, str], cred: uuid.UUID, values: dict[str, str]) -> Any:
    return await c.patch(
        f"/api/v1/connections/credentials/{cred}", json={"fieldValues": values}, headers=who
    )


async def _stored(app_session: AppSessionFactory, tenant: uuid.UUID, cred: uuid.UUID) -> Any:
    from oc8 import models as m

    async with app_session(tenant) as db:
        row = await db.get(m.Credential, cred)
        assert row is not None
        return dict(row.field_values), dict(row.secret_refs)


async def test_a_person_edits_their_own_login(
    app_session: AppSessionFactory, odoo_validator: list[dict[str, str]]
) -> None:
    tenant = uuid.uuid4()
    anna = await member(app_session, tenant, "anna@acme.test")
    mine = await credential_row(app_session, tenant, owner=anna)
    async with api() as c:
        await install(c, headers(tenant, "admin@acme.test", "org_admin"), "odoo_mcp")
        r = await _edit(
            c,
            headers(tenant, "anna@acme.test"),
            mine,
            {**ODOO, "url": "https://new.acme.test", "password": "n3w"},
        )
    assert r.status_code == 200, r.text
    assert (r.json()["id"], r.json()["owner"]) == (str(mine), "me")
    assert "n3w" not in r.text
    values, refs = await _stored(app_session, tenant, mine)
    assert values["url"] == "https://new.acme.test"
    assert refs["password"] == f"credential/{mine}/password"


async def test_a_person_cannot_edit_someone_elses_login(
    app_session: AppSessionFactory,
) -> None:
    tenant = uuid.uuid4()
    anna = await member(app_session, tenant, "anna@acme.test")
    await member(app_session, tenant, "ben@acme.test")
    annas = await credential_row(app_session, tenant, owner=anna)
    async with api() as c:
        r = await _edit(c, headers(tenant, "ben@acme.test"), annas, {"url": "https://x.test"})
    assert r.status_code == 404
    values, _ = await _stored(app_session, tenant, annas)
    assert values["url"] == "https://odoo.acme.test"


async def test_the_personal_route_refuses_an_organisation_login(
    app_session: AppSessionFactory,
) -> None:
    tenant = uuid.uuid4()
    await member(app_session, tenant, "anna@acme.test")
    shared = await credential_row(app_session, tenant, owner=None)
    async with api() as c:
        for who in (
            headers(tenant, "anna@acme.test"),
            headers(tenant, "admin@acme.test", "org_admin"),
        ):
            r = await _edit(c, who, shared, {"url": "https://x.test"})
            assert r.status_code == 404
    values, _ = await _stored(app_session, tenant, shared)
    assert values["url"] == "https://odoo.acme.test"


async def test_an_edit_that_empties_a_required_field_is_refused(
    app_session: AppSessionFactory,
) -> None:
    tenant = uuid.uuid4()
    anna = await member(app_session, tenant, "anna@acme.test")
    mine = await credential_row(app_session, tenant, owner=anna)
    async with api() as c:
        await install(c, headers(tenant, "admin@acme.test", "org_admin"), "odoo_mcp")
        r = await _edit(c, headers(tenant, "anna@acme.test"), mine, {"url": ""})
    assert r.status_code == 422
    assert r.json()["detail"]["code"] == "credential_incomplete"
    assert "url" in r.json()["detail"]["missing"]
    values, _ = await _stored(app_session, tenant, mine)
    assert values["url"] == "https://odoo.acme.test"


async def test_an_empty_password_keeps_the_stored_one(
    app_session: AppSessionFactory, odoo_validator: list[dict[str, str]]
) -> None:
    tenant = uuid.uuid4()
    anna = await member(app_session, tenant, "anna@acme.test")
    mine = await credential_row(app_session, tenant, owner=anna)
    async with api() as c:
        await install(c, headers(tenant, "admin@acme.test", "org_admin"), "odoo_mcp")
        r = await _edit(
            c,
            headers(tenant, "anna@acme.test"),
            mine,
            {"url": "https://new.acme.test", "password": ""},
        )
    assert r.status_code == 200, r.text
    values, refs = await _stored(app_session, tenant, mine)
    assert values["url"] == "https://new.acme.test"
    assert refs == {"password": f"credential/{mine}/password"}


async def test_a_person_reads_their_own_login_without_secrets(
    app_session: AppSessionFactory,
) -> None:
    tenant = uuid.uuid4()
    anna = await member(app_session, tenant, "anna@acme.test")
    mine = await credential_row(app_session, tenant, owner=anna)
    async with api() as c:
        r = await c.get(
            f"/api/v1/connections/credentials/{mine}", headers=headers(tenant, "anna@acme.test")
        )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["id"] == str(mine)
    assert body["fieldValues"]["url"] == "https://odoo.acme.test"
    assert "password" not in body["fieldValues"]
    assert "secret" not in r.text.lower().replace("secretrefs", "")


async def test_a_person_cannot_read_someone_elses_login(
    app_session: AppSessionFactory,
) -> None:
    tenant = uuid.uuid4()
    anna = await member(app_session, tenant, "anna@acme.test")
    await member(app_session, tenant, "ben@acme.test")
    annas = await credential_row(app_session, tenant, owner=anna)
    shared = await credential_row(app_session, tenant, owner=None)
    async with api() as c:
        for who, cred in (
            (headers(tenant, "ben@acme.test"), annas),
            (headers(tenant, "anna@acme.test"), shared),
            (headers(tenant, "admin@acme.test", "org_admin"), shared),
        ):
            r = await c.get(f"/api/v1/connections/credentials/{cred}", headers=who)
            assert r.status_code == 404


async def test_check_with_credential_id_uses_stored_secret(
    app_session: AppSessionFactory, odoo_validator: list[dict[str, str]]
) -> None:
    """The edit form never holds the stored password ("leave empty to keep
    it"): its check names the login, and a blank secret takes the stored
    one, as saving the edit would."""
    tenant = uuid.uuid4()
    anna = headers(tenant, "anna@acme.test")
    async with api() as c:
        await install(c, headers(tenant, "admin@acme.test", "org_admin"), "odoo_mcp")
        saved = await c.post(
            "/api/v1/connections/credentials",
            json={"integration": "odoo_mcp", "fieldValues": ODOO},
            headers=anna,
        )
        assert saved.status_code == 201, saved.text
        cred = saved.json()["id"]
        odoo_validator.clear()
        shown = {k: v for k, v in ODOO.items() if k != "password"}
        r = await c.post(
            "/api/v1/connections/credentials/check",
            json={
                "integration": "odoo_mcp",
                "credentialId": cred,
                "fieldValues": {**shown, "password": ""},
            },
            headers=anna,
        )
        assert r.status_code == 200, r.text
        assert r.json()["ok"] is True
        assert "s3cret" not in r.text
        assert odoo_validator[-1]["password"] == "s3cret"
        # A new password typed in the edit form is the one checked.
        wrong = await c.post(
            "/api/v1/connections/credentials/check",
            json={
                "integration": "odoo_mcp",
                "credentialId": cred,
                "fieldValues": {**shown, "password": "nope"},
            },
            headers=anna,
        )
        assert wrong.json()["reason"] == "auth"
        # A changed address with a typed password: checked as typed.
        moved = await c.post(
            "/api/v1/connections/credentials/check",
            json={
                "integration": "odoo_mcp",
                "credentialId": cred,
                "fieldValues": {**shown, "url": "https://new.acme.test", "password": "s3cret"},
            },
            headers=anna,
        )
        assert moved.json()["ok"] is True
        assert odoo_validator[-1]["url"] == "https://new.acme.test"


@pytest.mark.parametrize(
    "change",
    [
        {"url": "https://attacker.example"},
        {"database": "other"},
        {"username": "mallory"},
    ],
)
async def test_check_never_sends_the_stored_secret_to_changed_values(
    app_session: AppSessionFactory, odoo_validator: list[dict[str, str]], change: dict[str, str]
) -> None:
    """A blank secret with another address (or account) would hand the
    stored password to whatever server the form names: refused, nothing is
    checked, and the person is asked to type the password again."""
    tenant = uuid.uuid4()
    anna = headers(tenant, "anna@acme.test")
    async with api() as c:
        await install(c, headers(tenant, "admin@acme.test", "org_admin"), "odoo_mcp")
        saved = await c.post(
            "/api/v1/connections/credentials",
            json={"integration": "odoo_mcp", "fieldValues": ODOO},
            headers=anna,
        )
        cred = saved.json()["id"]
        odoo_validator.clear()
        shown = {k: v for k, v in ODOO.items() if k != "password"}
        r = await c.post(
            "/api/v1/connections/credentials/check",
            json={
                "integration": "odoo_mcp",
                "credentialId": cred,
                "fieldValues": {**shown, **change, "password": ""},
            },
            headers=anna,
        )
    assert r.status_code == 422, r.text
    assert r.json()["detail"] == {"code": "credential_secret_required", "fields": ["password"]}
    assert odoo_validator == []


async def test_check_with_an_organisation_login_needs_the_right_to_edit_it(
    app_session: AppSessionFactory,
    odoo_validator: list[dict[str, str]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Who may only test an organisation login (integration:manage) may not
    have the check use its stored secret: that is editing's right
    (secret:manage, `PATCH /credentials/{id}`)."""
    from oc8.api.v1 import connections as routes

    tenant = uuid.uuid4()
    admin = headers(tenant, "admin@acme.test", "org_admin")
    async with api() as c:
        await install(c, admin, "odoo_mcp")
        saved = await c.post(
            "/api/v1/connections/credentials",
            json={"integration": "odoo_mcp", "owner": "organisation", "fieldValues": ODOO},
            headers=admin,
        )
        cred = saved.json()["id"]
        odoo_validator.clear()
        shown = {k: v for k, v in ODOO.items() if k != "password"}
        body = {"integration": "odoo_mcp", "credentialId": cred, "fieldValues": shown}
        ok = await c.post("/api/v1/connections/credentials/check", json=body, headers=admin)
        assert ok.json()["ok"] is True
        # The same administrator without secret:manage: may still test it...
        real = routes.authority_for_principal

        async def without_secret_manage(*args: Any, **kwargs: Any) -> Any:
            authority = await real(*args, **kwargs)
            return dataclasses.replace(
                authority, tenant_wide=authority.tenant_wide - {"secret:manage"}
            )

        monkeypatch.setattr(routes, "authority_for_principal", without_secret_manage)
        tested = await c.post(f"/api/v1/connections/credentials/{cred}/test", headers=admin)
        assert tested.json()["ok"] is True
        odoo_validator.clear()
        # ...but not check edited values with its stored secret.
        r = await c.post("/api/v1/connections/credentials/check", json=body, headers=admin)
    assert r.status_code == 404
    assert odoo_validator == []


async def test_check_with_someone_elses_credential_id_is_not_found(
    app_session: AppSessionFactory, odoo_validator: list[dict[str, str]]
) -> None:
    tenant = uuid.uuid4()
    anna = await member(app_session, tenant, "anna@acme.test")
    await member(app_session, tenant, "ben@acme.test")
    annas = await credential_row(app_session, tenant, owner=anna)
    async with api() as c:
        await install(c, headers(tenant, "admin@acme.test", "org_admin"), "odoo_mcp")
        r = await c.post(
            "/api/v1/connections/credentials/check",
            json={
                "integration": "odoo_mcp",
                "credentialId": str(annas),
                "fieldValues": {"url": "https://odoo.acme.test"},
            },
            headers=headers(tenant, "ben@acme.test"),
        )
    assert r.status_code == 404
    assert odoo_validator == []


async def test_check_refuses_an_address_without_scheme_as_saving_does(
    app_session: AppSessionFactory, odoo_validator: list[dict[str, str]]
) -> None:
    """`firma.odoo.com` failed the check as "unreachable" while saving
    refused it with "add https://": both now answer the same."""
    tenant = uuid.uuid4()
    async with api() as c:
        await install(c, headers(tenant, "admin@acme.test", "org_admin"), "odoo_mcp")
        r = await c.post(
            "/api/v1/connections/credentials/check",
            json={"integration": "odoo_mcp", "fieldValues": {**ODOO, "url": "firma.odoo.com"}},
            headers=headers(tenant, "anna@acme.test"),
        )
    assert r.status_code == 422
    assert r.json()["detail"] == {"code": "credential_url_scheme", "fields": ["url"]}
    assert odoo_validator == []

"""A login field that holds a list of entries with a level each (`access_list`),
and the select that decides whether it is used."""

from __future__ import annotations

import base64
import json
import uuid
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError
from sqlalchemy import select

from oc8 import models as m
from oc8.api.v1.capas import _resolve_setup_translations
from oc8.api.v1.credentials import translate_field
from oc8.capas.discovery import discover_plugins
from oc8.capas.manifest import (
    AccessEntry,
    CredentialTypeSpec,
    FieldChoice,
    PluginSetupSpec,
    SetupFieldSpec,
    ShownWhen,
    parse_manifest,
)
from oc8.connections.credential_env import copied_missing, credential_mcp_env
from oc8.credentials import registry, service
from oc8.credentials.access_list import parse_access_list
from oc8.credentials.errors import CredentialCheckFailed, InvalidAccessList
from tests.conftest import AppSessionFactory
from tests.connections.helpers import api, headers, member

_TYPE = "test_access_list_login"
_SECRET = "s3cret-hunter2"
_CAPAS = Path(__file__).resolve().parents[3] / "capas"
_BASE = {"url": "https://a.example.test", "username": "anna"}


def _list_field(**over: Any) -> SetupFieldSpec:
    values: dict[str, Any] = {
        "key": "models",
        "label": "Areas",
        "kind": "access_list",
        "required": False,
        "names_account": False,
        "levels": [FieldChoice(key="read", label="Read"), FieldChoice(key="write", label="Change")],
        "entries": [
            AccessEntry(key="a", label="Area A", help="About A"),
            AccessEntry(key="b", label="Area B"),
        ],
        "shown_when": ShownWhen(field="access", any_of=["direct"]),
        **over,
    }
    return SetupFieldSpec(**values)


def _switch(**over: Any) -> SetupFieldSpec:
    values: dict[str, Any] = {
        "key": "access",
        "label": "Access",
        "kind": "select",
        "options": ["direct", "module"],
        "option_labels": {"direct": "Directly", "module": "Through the module"},
        "default": "module",
        "preselect": "direct",
        "names_account": False,
        **over,
    }
    return SetupFieldSpec(**values)


def _spec() -> CredentialTypeSpec:
    return CredentialTypeSpec(
        name=_TYPE,
        display_name="Test login",
        validate_entry_point="x:y",
        fields=[
            SetupFieldSpec(key="url", label="URL", kind="url"),
            SetupFieldSpec(key="username", label="User"),
            SetupFieldSpec(key="password", label="Password", kind="password"),
            _switch(),
            _list_field(),
        ],
    )


@pytest.fixture(autouse=True)
def _login_type(monkeypatch: pytest.MonkeyPatch) -> None:
    from oc8 import config

    monkeypatch.setattr(
        config.get_settings(),
        "secret_kek",
        base64.b64encode(bytes(range(32))).decode(),
        raising=False,
    )
    monkeypatch.setitem(registry.CORE_CREDENTIAL_TYPES, _TYPE, _spec())


@pytest.fixture
def resets(monkeypatch: pytest.MonkeyPatch) -> Iterator[list[uuid.UUID]]:
    """The logins whose event cursors were reset."""
    seen: list[uuid.UUID] = []

    async def record(db: Any, target: Any) -> None:
        seen.append(target.id)

    monkeypatch.setattr("oc8.events.sources.reset_cursors_on_login", record)
    yield seen


async def _login(
    app_session: AppSessionFactory,
    tenant: uuid.UUID,
    *,
    owner: uuid.UUID | None = None,
    drop: tuple[str, ...] = (),
    name: str = "Tool",
    **values: Any,
) -> uuid.UUID:
    """A stored login; `drop` removes values, as in a row saved before the
    type had the field."""
    async with app_session(tenant) as db:
        cred = await service.create_credential(
            db,
            tenant_id=tenant,
            name=name,
            credential_type=_TYPE,
            field_values={**_BASE, "password": _SECRET, **values},
            owner_member_id=owner,
        )
        cred.field_values = {k: v for k, v in cred.field_values.items() if k not in drop}
        await db.flush()
        return cred.id


async def _edit(
    app_session: AppSessionFactory, tenant: uuid.UUID, cred_id: uuid.UUID, **kwargs: Any
) -> dict[str, Any]:
    async with app_session(tenant) as db:
        cred = await service.update_credential(
            db, tenant_id=tenant, credential_id=cred_id, **kwargs
        )
        return dict(cred.field_values)


# --- the manifest ----------------------------------------------------------


@pytest.mark.parametrize(
    "over",
    [
        {"levels": []},
        {"entries": []},
        {"levels": [FieldChoice(key="read", label="R"), FieldChoice(key="read", label="R2")]},
        {"entries": [AccessEntry(key="a", label="A"), AccessEntry(key="a", label="A2")]},
        {"preselect": '{"a":"admin"}'},
        {"default": '{"a":"read"}'},
        {"required": True},
    ],
)
def test_a_malformed_access_list_field_is_refused(over: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        _list_field(**over)


def test_an_access_list_is_never_required() -> None:
    field = SetupFieldSpec(
        key="models",
        label="Areas",
        kind="access_list",
        levels=[FieldChoice(key="read", label="Read")],
        entries=[AccessEntry(key="a", label="A")],
    )
    assert field.required is False
    assert SetupFieldSpec.model_validate(field.model_dump(mode="json")) == field


@pytest.mark.parametrize(
    "over",
    [
        {"levels": [{"key": "read", "label": "Read"}]},
        {"entries": [{"key": "a", "label": "A"}]},
        {"option_labels": {"other": "Other"}},
        {"preselect": "other"},
    ],
)
def test_a_select_refuses_list_attributes_and_unknown_options(over: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        _switch(**over)


def test_option_labels_belong_to_a_select() -> None:
    with pytest.raises(ValidationError):
        SetupFieldSpec(key="x", label="X", option_labels={"a": "A"})


@pytest.mark.parametrize(
    ("key", "kind"),
    [("password", "password"), ("url", "url"), ("host", "text"), ("smtp_host", "text")],
)
def test_a_secret_or_an_address_always_names_the_account(key: str, kind: str) -> None:
    with pytest.raises(ValidationError, match="names_account"):
        SetupFieldSpec.model_validate(
            {"key": key, "label": "X", "kind": kind, "names_account": False}
        )


@pytest.mark.parametrize("key", ["url", "username", "password"])
def test_a_choice_beside_the_account_cannot_switch_what_names_it(key: str) -> None:
    """Otherwise changing the choice alone would send the stored secret to
    whichever address it brings up."""
    kind = {"url": "url", "password": "password"}.get(key, "text")
    shown = SetupFieldSpec.model_validate(
        {
            "key": key,
            "label": "X",
            "kind": kind,
            "shown_when": {"field": "access", "any_of": ["direct"]},
        }
    )
    with pytest.raises(ValidationError, match="names_account"):
        CredentialTypeSpec(name="t", display_name="T", fields=[_switch(), shown])
    with pytest.raises(ValidationError, match="names_account"):
        PluginSetupSpec(title="T", fields=[_switch(), shown])
    CredentialTypeSpec(name="t", display_name="T", fields=[_switch(names_account=True), shown])


def test_an_access_list_is_no_setup_field() -> None:
    with pytest.raises(ValidationError, match="access_list"):
        PluginSetupSpec(title="T", fields=[_switch(), _list_field()])


# --- the value -------------------------------------------------------------


def test_a_list_is_read_with_its_entries_sorted() -> None:
    raw = '{"b":"read","a":"write","res.partner":"read"}'
    assert list(parse_access_list(_list_field(), raw).items()) == [
        ("a", "write"),
        ("b", "read"),
        ("res.partner", "read"),
    ]
    assert parse_access_list(_list_field(), " ") == {}


_REFUSED = [
    "x",
    "[]",
    '{"a":"admin"}',
    '{"a":1}',
    '{"A B":"read"}',
    '{"a\\n":"read"}',
    json.dumps({f"m{n}": "read" for n in range(201)}),
    json.dumps({"m" * 129: "read"}),
    "[" * 100_000,
]
_REFUSED_IDS = ["text", "array", "level", "number", "key", "newline", "too many", "long", "deep"]


@pytest.mark.parametrize("raw", _REFUSED, ids=_REFUSED_IDS)
async def test_an_invalid_list_is_refused_on_save_and_on_check(
    app_session: AppSessionFactory, raw: str
) -> None:
    tenant = uuid.uuid4()
    cred_id = await _login(app_session, tenant)
    with pytest.raises(InvalidAccessList) as exc:
        await _login(app_session, tenant, access="direct", models=raw)
    assert exc.value.field == "models"
    with pytest.raises(InvalidAccessList):
        await _edit(app_session, tenant, cred_id, field_values={"models": raw})
    with pytest.raises(InvalidAccessList):
        service.collect_required_values(
            _spec(), {**_BASE, "password": "x", "access": "direct", "models": raw}
        )


async def test_two_hundred_entries_are_accepted(app_session: AppSessionFactory) -> None:
    raw = json.dumps({f"m{n}": "read" for n in range(200)})
    assert len(parse_access_list(_list_field(), raw)) == 200
    assert parse_access_list(_list_field(), json.dumps({"m" * 128: "read"}))
    with pytest.raises(ValidationError):
        AccessEntry(key="m" * 129, label="Too long")


async def test_a_stored_list_is_canonical(app_session: AppSessionFactory) -> None:
    tenant = uuid.uuid4()
    raw, canonical = '{"b": "read", "a": "write"}', '{"a":"write","b":"read"}'
    cred_id = await _login(app_session, tenant, access="direct", models=raw)
    async with app_session(tenant) as db:
        cred = await service.get_credential(db, tenant_id=tenant, credential_id=cred_id)
        assert cred.field_values["models"] == canonical
    assert (await _edit(app_session, tenant, cred_id, field_values={"models": "{}"}))[
        "models"
    ] == ""
    assert (await _edit(app_session, tenant, cred_id, field_values={"models": raw}))[
        "models"
    ] == canonical
    checked = service.collect_required_values(
        _spec(), {**_BASE, "password": "x", "access": "direct", "models": raw}
    )
    assert checked["models"] == canonical


async def test_a_stored_list_that_no_longer_fits_fails_its_test(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def ok(db: Any, **kwargs: Any) -> None:
        return None

    monkeypatch.setattr(service, "_run_validate", ok)
    tenant = uuid.uuid4()
    cred_id = await _login(app_session, tenant, access="direct")
    async with app_session(tenant) as db:
        cred = await service.get_credential(db, tenant_id=tenant, credential_id=cred_id)
        cred.field_values = {**cred.field_values, "models": '{"a":"gone"}'}
        with pytest.raises(CredentialCheckFailed) as exc:
            await service.test_credential(db, tenant_id=tenant, credential_id=cred_id)
        assert exc.value.reason == "invalid"
        assert cred.last_test_ok is False


# --- a login from before the switch ----------------------------------------


@pytest.mark.parametrize("resent", [{}, {"access": "module", "models": ""}], ids=["bare", "form"])
async def test_a_login_without_the_switch_keeps_the_default_after_a_rename(
    app_session: AppSessionFactory, resets: list[uuid.UUID], resent: dict[str, str]
) -> None:
    """Also when a form sends back what it shows for the missing values."""
    tenant = uuid.uuid4()
    cred_id = await _login(app_session, tenant, drop=("access",))
    stored = await _edit(
        app_session, tenant, cred_id, name="New", field_values={"password": "new", **resent}
    )
    assert stored == _BASE
    assert resets == []


async def test_a_login_without_the_switch_is_complete_and_can_be_tested(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[dict[str, str]] = []

    async def fake(db: Any, **kwargs: Any) -> None:
        seen.append(dict(kwargs["values"]))

    monkeypatch.setattr(service, "_run_validate", fake)
    spec = _spec()
    assert service.missing_required(spec, _BASE, {"password": "ref"}) == []
    cfg = {"env": dict(_BASE), "secret_env": {"password": "ref"}}
    assert copied_missing(cfg, spec, {}) == []

    tenant = uuid.uuid4()
    cred_id = await _login(app_session, tenant, drop=("access",))
    async with app_session(tenant) as db:
        await service.test_credential(db, tenant_id=tenant, credential_id=cred_id)
        cred = await service.get_credential(db, tenant_id=tenant, credential_id=cred_id)
        assert "access" not in cred.field_values
        env, _secret = credential_mcp_env(cred, spec, {})
        assert "access" not in env
    assert seen == [{**_BASE, "password": _SECRET, "access": "module"}]


async def test_a_required_select_without_a_preselection_still_has_to_be_stored(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """What runs with such a login may not know the default: it is reported
    as missing, and saving the form's default repairs it."""
    spec = _spec()
    spec.fields[3] = _switch(preselect="")
    monkeypatch.setitem(registry.CORE_CREDENTIAL_TYPES, _TYPE, spec)
    assert service.missing_required(spec, _BASE, {"password": "ref"}) == ["access"]
    tenant = uuid.uuid4()
    cred_id = await _login(app_session, tenant, drop=("access",))
    stored = await _edit(app_session, tenant, cred_id, field_values={"access": "module"})
    assert stored["access"] == "module"


async def test_creating_without_the_switch_stores_the_default_not_the_preselection(
    app_session: AppSessionFactory,
) -> None:
    tenant = uuid.uuid4()
    cred_id = await _login(app_session, tenant)
    async with app_session(tenant) as db:
        cred = await service.get_credential(db, tenant_id=tenant, credential_id=cred_id)
        assert cred.field_values == {**_BASE, "access": "module"}


def test_a_login_with_an_empty_list_is_complete() -> None:
    spec = _spec()
    for models in ({}, {"models": ""}):
        values = {**_BASE, "access": "direct", **models}
        assert service.missing_required(spec, values, {"password": "ref"}) == []
        assert "models" not in service.collect_required_values(spec, {**values, "password": "x"})


async def test_switching_back_keeps_the_stored_list(app_session: AppSessionFactory) -> None:
    tenant = uuid.uuid4()
    cred_id = await _login(app_session, tenant, access="direct", models='{"a":"read"}')
    stored = await _edit(app_session, tenant, cred_id, field_values={"access": "module"})
    assert stored == {**_BASE, "access": "module", "models": '{"a":"read"}'}


# --- the value of a select --------------------------------------------------


@pytest.mark.parametrize("blank", ["", "  ", None])
async def test_a_blank_switch_counts_as_not_sent(
    app_session: AppSessionFactory, blank: str | None
) -> None:
    tenant = uuid.uuid4()
    old = await _login(app_session, tenant, drop=("access",))
    assert await _edit(app_session, tenant, old, field_values={"access": blank}) == _BASE
    direct = await _login(app_session, tenant, name="Direct", access="direct")
    stored = await _edit(app_session, tenant, direct, field_values={"access": blank})
    assert stored["access"] == "direct"
    async with app_session(tenant) as db:
        checked = await service._edited_values(
            db,
            tenant_id=tenant,
            credential_id=direct,
            cred_type=_spec(),
            field_values={"access": blank},
        )
        assert checked["access"] == "direct"
    new = await _login(app_session, tenant, name="New", access=blank)
    async with app_session(tenant) as db:
        cred = await service.get_credential(db, tenant_id=tenant, credential_id=new)
        assert cred.field_values["access"] == "module"


async def test_a_stored_blank_switch_is_tested_as_the_default(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[dict[str, str]] = []

    async def fake(db: Any, **kwargs: Any) -> None:
        seen.append(dict(kwargs["values"]))

    monkeypatch.setattr(service, "_run_validate", fake)
    tenant = uuid.uuid4()
    cred_id = await _login(app_session, tenant)
    async with app_session(tenant) as db:
        cred = await service.get_credential(db, tenant_id=tenant, credential_id=cred_id)
        cred.field_values = {**cred.field_values, "access": ""}
        await db.flush()
        await service.test_credential(db, tenant_id=tenant, credential_id=cred_id)
    assert seen[0]["access"] == "module"


async def test_a_value_that_is_no_option_is_refused(app_session: AppSessionFactory) -> None:
    from oc8.credentials.errors import UnknownOption

    tenant = uuid.uuid4()
    cred_id = await _login(app_session, tenant)
    odd = "sideways-9f"
    with pytest.raises(UnknownOption) as exc:
        await _login(app_session, tenant, name="Other", access=odd)
    assert exc.value.field == "access" and odd not in str(exc.value)
    with pytest.raises(UnknownOption):
        await _edit(app_session, tenant, cred_id, field_values={"access": odd})
    async with app_session(tenant) as db:
        for credential_id in (None, cred_id):
            with pytest.raises(UnknownOption):
                await service.check_credential_values(
                    db,
                    tenant_id=tenant,
                    credential_type=_TYPE,
                    field_values={**_BASE, "password": _SECRET, "access": odd},
                    credential_id=credential_id,
                )
    async with api() as c:
        r = await c.patch(
            f"/api/v1/credentials/{cred_id}",
            json={"fieldValues": {"access": odd}},
            headers=headers(tenant, "admin@acme.test", "org_admin"),
        )
    assert r.status_code == 422
    assert r.json() == {"detail": {"code": "credential_select_option", "field": "access"}}


async def test_an_odd_value_already_stored_does_not_block_a_rename(
    app_session: AppSessionFactory,
) -> None:
    tenant = uuid.uuid4()
    cred_id = await _login(app_session, tenant)
    async with app_session(tenant) as db:
        cred = await service.get_credential(db, tenant_id=tenant, credential_id=cred_id)
        cred.field_values = {**cred.field_values, "access": "gone"}
    stored = await _edit(
        app_session, tenant, cred_id, name="New", field_values={"access": "gone", "password": "n"}
    )
    assert stored["access"] == "gone"


# --- the account behind the login ------------------------------------------


async def test_changing_only_the_list_keeps_the_stored_secret_usable(
    app_session: AppSessionFactory,
) -> None:
    tenant = uuid.uuid4()
    cred_id = await _login(app_session, tenant)

    async def edited(**values: str) -> dict[str, Any]:
        async with app_session(tenant) as db:
            return await service._edited_values(
                db,
                tenant_id=tenant,
                credential_id=cred_id,
                cred_type=_spec(),
                field_values=values,
            )

    got = await edited(access="direct", models='{"a":"read"}')
    assert got["password"] == _SECRET and got["models"] == '{"a":"read"}'
    with pytest.raises(service.StoredSecretNeedsSameAccount):
        await edited(access="direct", url="https://evil.example.test")
    with pytest.raises(service.StoredSecretNeedsSameAccount):
        await edited(undeclared="x")


async def test_changing_only_the_list_leaves_event_cursors_alone(
    app_session: AppSessionFactory, resets: list[uuid.UUID]
) -> None:
    tenant = uuid.uuid4()
    cred_id = await _login(app_session, tenant)
    await _edit(
        app_session, tenant, cred_id, field_values={"access": "direct", "models": '{"a":"read"}'}
    )
    assert resets == []
    await _edit(app_session, tenant, cred_id, field_values={"username": "bert"})
    assert resets == [cred_id]


# --- the routes ------------------------------------------------------------


@pytest.mark.parametrize("own", [True, False], ids=["own", "organisation"])
async def test_an_edit_is_audited_with_old_and_new_list(
    app_session: AppSessionFactory, own: bool
) -> None:
    tenant = uuid.uuid4()
    anna = await member(app_session, tenant, "anna@acme.test")
    cred_id = await _login(
        app_session,
        tenant,
        owner=anna if own else None,
        drop=("access",),
        models='{"a":"read"}',
    )
    path = f"/api/v1/{'connections/' if own else ''}credentials/{cred_id}"
    who = headers(tenant, "anna@acme.test", "member" if own else "org_admin")
    async with api() as c:
        r = await c.patch(
            path,
            json={
                "fieldValues": {
                    "url": "https://b.example.test",
                    "username": "anna",
                    "password": "an0ther-secret",
                    "access": "direct",
                    "models": '{"b":"write"}',
                }
            },
            headers=who,
        )
        assert r.status_code == 200, r.text
        bad = await c.patch(path, json={"fieldValues": {"models": "x"}}, headers=who)
    assert bad.status_code == 422
    assert bad.json()["detail"] == {"code": "credential_access_list", "field": "models"}

    async with app_session(tenant) as db:
        [event] = (
            await db.scalars(
                select(m.AuditEvent).where(m.AuditEvent.action == "connection.updated")
            )
        ).all()
    assert event.resource == {
        "kind": "credential",
        "id": str(cred_id),
        "owner_member_id": str(anna) if own else None,
        "changes": [
            {"field": "url"},
            {"field": "password"},
            {"field": "access", "old": "module", "new": "direct"},
            {"field": "models", "old": '{"a":"read"}', "new": '{"b":"write"}'},
        ],
    }


async def test_a_rename_is_audited_even_when_the_type_is_gone(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    tenant = uuid.uuid4()
    cred_id = await _login(app_session, tenant)
    monkeypatch.delitem(registry.CORE_CREDENTIAL_TYPES, _TYPE)
    async with api() as c:
        r = await c.patch(
            f"/api/v1/credentials/{cred_id}",
            json={"name": "New"},
            headers=headers(tenant, "admin@acme.test", "org_admin"),
        )
    assert r.status_code == 200, r.text
    async with app_session(tenant) as db:
        [event] = (
            await db.scalars(
                select(m.AuditEvent).where(m.AuditEvent.action == "connection.updated")
            )
        ).all()
    assert event.resource["changes"] == []


# --- translations ----------------------------------------------------------

_I18N = {
    "de": {
        "Read": "Lesen",
        "Area A": "Bereich A",
        "About A": "Über A",
        "Directly": "Direkt",
    }
}


def test_levels_entries_and_options_are_served_with_their_translations() -> None:
    areas = translate_field(_list_field(), _I18N)
    assert areas["levels"] == [
        {"key": "read", "label": "Read", "label_translations": {"de": "Lesen"}},
        {"key": "write", "label": "Change"},
    ]
    assert areas["entries"] == [
        {
            "key": "a",
            "label": "Area A",
            "label_translations": {"de": "Bereich A"},
            "help": "About A",
            "help_translations": {"de": "Über A"},
        },
        {"key": "b", "label": "Area B", "help": ""},
    ]
    switch = translate_field(_switch(), _I18N)
    assert switch["option_labels"] == {"direct": "Directly", "module": "Through the module"}
    assert switch["option_labels_translations"] == {"direct": {"de": "Direkt"}}
    assert switch["preselect"] == "direct"


def test_a_setup_forms_option_labels_are_translated() -> None:
    setup = PluginSetupSpec(title="T", fields=[_switch()]).model_dump(mode="json")
    resolved = _resolve_setup_translations(setup, _I18N)
    assert resolved is not None
    assert resolved["translations"]["fields"]["access"] == {
        "option_labels": {"direct": {"de": "Direkt"}}
    }


def _choice_texts(field: SetupFieldSpec) -> set[str]:
    texts = {c.label for c in field.levels} | set(field.option_labels.values())
    for entry in field.entries:
        texts |= {entry.label, entry.help}
    return texts - {""}


def test_every_shipped_choice_is_translated_where_the_capa_has_a_catalog() -> None:
    missing: list[str] = []
    shipped = discover_plugins([str(_CAPAS)])
    assert shipped
    for found in shipped:
        if not found.valid or found.manifest is None:
            continue
        manifest = parse_manifest(found.manifest)
        fields = [f for t in manifest.credential_types for f in t.fields]
        fields += manifest.setup.fields if manifest.setup else []
        for locale, catalog in found.i18n.items():
            missing += [
                f"{found.name}/{locale}: {text}"
                for field in fields
                for text in sorted(_choice_texts(field))
                if not catalog.get(text)
            ]
    assert missing == []

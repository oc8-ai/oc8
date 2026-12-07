"""A login field that is shown only when a select field has a listed value."""

from __future__ import annotations

import base64
import uuid
from collections.abc import Iterator
from typing import Any

import pytest
from pydantic import ValidationError

from oc8.capas.manifest import (
    CredentialTypeSpec,
    PluginSetupSpec,
    SetupFieldSpec,
    ShownWhen,
    field_shown,
)
from oc8.credentials import registry, service
from oc8.credentials.service import (
    CredentialCheckFailed,
    collect_required_values,
    create_credential,
    missing_required,
)
from tests.conftest import AppSessionFactory

_TYPE = "test_shown_when_login"


def _spec() -> CredentialTypeSpec:
    return CredentialTypeSpec(
        name=_TYPE,
        display_name="Test login",
        validate_entry_point="x:y",
        fields=[
            SetupFieldSpec(
                key="mode", label="Mode", kind="select", options=["a", "b"], default="a"
            ),
            SetupFieldSpec(
                key="a_host",
                label="A host",
                kind="url",
                shown_when=ShownWhen(field="mode", any_of=["a"]),
            ),
            SetupFieldSpec(
                key="b_token",
                label="B token",
                kind="password",
                shown_when=ShownWhen(field="mode", any_of=["b"]),
            ),
            SetupFieldSpec(key="name", label="Name", kind="text"),
        ],
    )


def test_shown_when_must_name_an_earlier_select_field() -> None:
    mode = SetupFieldSpec(key="mode", label="Mode", kind="select", options=["a"])
    text = SetupFieldSpec(key="plain", label="Plain", kind="text")

    def hidden(of: str) -> SetupFieldSpec:
        return SetupFieldSpec(key="x", label="X", shown_when=ShownWhen(field=of, any_of=["a"]))

    with pytest.raises(ValidationError, match="missing"):
        CredentialTypeSpec(name="t", display_name="T", fields=[mode, hidden("missing")])
    with pytest.raises(ValidationError, match="select"):
        CredentialTypeSpec(name="t", display_name="T", fields=[text, hidden("plain")])
    with pytest.raises(ValidationError, match="earlier"):
        CredentialTypeSpec(name="t", display_name="T", fields=[hidden("mode"), mode])
    with pytest.raises(ValidationError, match="select"):
        PluginSetupSpec(title="T", fields=[text, hidden("plain")])
    CredentialTypeSpec(name="t", display_name="T", fields=[mode, hidden("mode")])


def test_shown_when_rejects_unknown_keys_and_an_empty_list() -> None:
    with pytest.raises(ValidationError):
        ShownWhen.model_validate({"field": "mode", "any_of": ["a"], "other": 1})
    with pytest.raises(ValidationError):
        ShownWhen(field="mode", any_of=[])


def test_field_shown_uses_the_value_else_the_default() -> None:
    fields = _spec().fields
    a_host, b_token = fields[1], fields[2]
    assert field_shown(a_host, {}, fields)
    assert not field_shown(b_token, {}, fields)
    assert field_shown(b_token, {"mode": "b"}, fields)
    assert not field_shown(a_host, {"mode": "b"}, fields)
    assert field_shown(fields[3], {"mode": "b"}, fields)


def test_collect_required_values_skips_a_hidden_field() -> None:
    spec = _spec()
    # the hidden required field is not demanded
    assert collect_required_values(spec, {"name": "n", "a_host": "https://a.test"}) == {
        "mode": "a",
        "a_host": "https://a.test",
        "name": "n",
    }
    # a hidden field's value is dropped
    got = collect_required_values(
        spec, {"mode": "b", "b_token": "t", "a_host": "https://a.test", "name": "n"}
    )
    assert got == {"mode": "b", "b_token": "t", "name": "n"}
    # a shown required field is still demanded
    with pytest.raises(CredentialCheckFailed):
        collect_required_values(spec, {"mode": "b", "name": "n"})


def test_missing_required_ignores_hidden_fields() -> None:
    spec = _spec()
    assert missing_required(spec, {"mode": "b", "name": "n"}, {}) == ["b_token"]
    assert missing_required(spec, {"mode": "b", "name": "n"}, {"b_token": "ref"}) == []
    assert missing_required(spec, {"mode": "a", "name": "n"}, {}) == ["a_host"]
    assert missing_required(spec, {"mode": "a", "a_host": "https://a.test", "name": "n"}, {}) == []


def test_a_hidden_url_field_is_not_guarded() -> None:
    spec = _spec()
    values = {"mode": "b", "a_host": "http://127.0.0.1:9", "b_token": "t", "name": "n"}
    service._guard_url_fields(spec, values)  # no raise: a_host is hidden
    with pytest.raises(CredentialCheckFailed):
        service._guard_url_fields(spec, {**values, "mode": "a"})


pytestmark_db = pytest.mark.asyncio


@pytest.fixture
def _login_type(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    from oc8 import config

    monkeypatch.setattr(
        config.get_settings(),
        "secret_kek",
        base64.b64encode(bytes(range(32))).decode(),
        raising=False,
    )
    registry.CORE_CREDENTIAL_TYPES[_TYPE] = _spec()
    try:
        yield
    finally:
        registry.CORE_CREDENTIAL_TYPES.pop(_TYPE, None)


@pytestmark_db
@pytest.mark.usefixtures("_login_type")
async def test_test_credential_resolves_only_shown_fields(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[dict[str, str]] = []

    async def _fake(db: Any, **kwargs: Any) -> None:
        seen.append(dict(kwargs["values"]))

    monkeypatch.setattr(service, "_run_validate", _fake)
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        cred = await create_credential(
            db,
            tenant_id=tenant,
            name="Tool",
            credential_type=_TYPE,
            field_values={"mode": "b", "b_token": "t", "a_host": "http://127.0.0.1:9", "name": "n"},
        )
        await service.test_credential(db, tenant_id=tenant, credential_id=cred.id)
    assert seen == [{"mode": "b", "b_token": "t", "name": "n"}]


def test_setup_validation_ignores_a_hidden_required_field() -> None:
    from oc8.capas.service import SetupValidationError, validate_setup_values

    setup = PluginSetupSpec(title="T", fields=_spec().fields)
    fields = {f.key: f for f in setup.fields}
    validate_setup_values(setup, fields, {"mode": "b", "b_token": "t", "name": "n"})
    with pytest.raises(SetupValidationError, match="b_token"):
        validate_setup_values(setup, fields, {"mode": "b", "name": "n"})


def test_a_controller_with_its_own_condition_is_refused() -> None:
    mode = SetupFieldSpec(key="mode", label="Mode", kind="select", options=["a"])
    inner = SetupFieldSpec(
        key="inner",
        label="Inner",
        kind="select",
        options=["x"],
        shown_when=ShownWhen(field="mode", any_of=["a"]),
    )
    leaf = SetupFieldSpec(
        key="leaf", label="Leaf", shown_when=ShownWhen(field="inner", any_of=["x"])
    )
    with pytest.raises(ValidationError, match="of its own"):
        CredentialTypeSpec(name="t", display_name="T", fields=[mode, inner, leaf])


def test_copied_missing_reads_the_controller_from_an_unmapped_env_key() -> None:
    from oc8.connections.credential_env import copied_missing

    spec = _spec()
    # `mode` is not mapped to an env name: it is read under its own key.
    cfg: dict[str, Any] = {"env": {"mode": "b", "name": "n"}, "secret_env": {}}
    assert copied_missing(cfg, spec, {"name": "name"}) == ["b_token"]
    cfg = {"env": {"mode": "a", "name": "n"}, "secret_env": {}}
    assert copied_missing(cfg, spec, {"name": "name"}) == ["a_host"]

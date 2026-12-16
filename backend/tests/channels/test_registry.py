"""channels/registry.py resolves one tenant's usable approval channels: a
plugin's static [plugin.config], its secret reference turned into a value, and
-- since the setup wizard learned to collect a value that varies per tenant
(§13, PluginInstallation.config) -- whichever of those the tenant actually
submitted, winning over the manifest's shared default.
"""

from __future__ import annotations

import base64
import uuid

import pytest

from oc8.channels.registry import _resolved_config
from oc8.secrets.service import store_secret
from tests.conftest import AppSessionFactory

pytestmark = pytest.mark.asyncio


@pytest.fixture(autouse=True)
def _kek(monkeypatch: pytest.MonkeyPatch) -> None:
    from oc8 import config

    monkeypatch.setattr(
        config.get_settings(),
        "secret_kek",
        base64.b64encode(bytes(range(32))).decode(),
        raising=False,
    )


async def test_a_tenant_supplied_value_wins_over_the_manifest_default(
    app_session: AppSessionFactory,
) -> None:
    tenant = uuid.uuid4()
    manifest = {
        "config": {
            "secret_ref": "whatsapp/access_token",
            "max_classification": "public",
            "phone_number_id": "",
        }
    }
    async with app_session(tenant) as db:
        # No commit here: app_session commits on its own exit, and committing
        # mid-block unbinds the RLS GUC (see [[tenant-guc-dies-at-commit]] --
        # the flush below is already visible to a SELECT in the same session).
        await store_secret(db, tenant_id=tenant, name="whatsapp/access_token", value="tok-123")

        resolved = await _resolved_config(
            db,
            tenant_id=tenant,
            manifest=manifest,
            installation_config={"phone_number_id": "48123456789"},
        )

    assert resolved["bot_token"] == "tok-123"
    assert resolved["phone_number_id"] == "48123456789"
    assert resolved["max_classification"] == "public"
    assert "secret_ref" not in resolved, "the reference itself must never leave this module"


async def test_no_installation_override_falls_back_to_the_manifest_default(
    app_session: AppSessionFactory,
) -> None:
    tenant = uuid.uuid4()
    manifest = {"config": {"phone_number_id": "", "max_classification": "public"}}
    async with app_session(tenant) as db:
        resolved = await _resolved_config(
            db, tenant_id=tenant, manifest=manifest, installation_config={}
        )
    assert resolved["phone_number_id"] == ""


def _setup(*fields: tuple[str, str, str]) -> dict[str, object]:
    """A stored manifest's `setup` with `(key, kind, secret_ref)` fields."""
    return {
        "fields": [
            {"key": key, "label": key, "kind": kind, "secret_ref": ref} for key, kind, ref in fields
        ]
    }


async def test_a_password_setup_fields_secret_resolves_into_its_key(
    app_session: AppSessionFactory,
) -> None:
    """A `kind = "password"` setup field that names its `secret_ref` is
    resolved into config `<key>`: one declaration says where the secret lives
    (WhatsApp's `app_secret` and `verify_token`), and no reference leaves
    this module."""
    tenant = uuid.uuid4()
    manifest = {
        "config": {"secret_ref": "whatsapp/access_token", "phone_number_id": ""},
        "setup": _setup(
            ("access_token", "credential", "whatsapp/access_token"),
            ("app_secret", "password", "whatsapp/app_secret"),
            ("verify_token", "password", "whatsapp/verify_token"),
        ),
    }
    async with app_session(tenant) as db:
        await store_secret(db, tenant_id=tenant, name="whatsapp/access_token", value="tok-123")
        await store_secret(db, tenant_id=tenant, name="whatsapp/app_secret", value="as-789")
        await store_secret(db, tenant_id=tenant, name="whatsapp/verify_token", value="vt-456")
        resolved = await _resolved_config(
            db, tenant_id=tenant, manifest=manifest, installation_config={}
        )

    assert resolved["bot_token"] == "tok-123"
    assert resolved["app_secret"] == "as-789"
    assert resolved["verify_token"] == "vt-456"
    assert "access_token" not in resolved, "a credential field is the bot_token, not a key"
    assert "whatsapp/app_secret" not in resolved.values()
    assert not any("secret_ref" in key for key in resolved)


async def test_an_unset_password_secret_is_left_absent(app_session: AppSessionFactory) -> None:
    tenant = uuid.uuid4()
    manifest = {"setup": _setup(("verify_token", "password", "whatsapp/verify_token"))}
    async with app_session(tenant) as db:
        resolved = await _resolved_config(
            db, tenant_id=tenant, manifest=manifest, installation_config={}
        )
    assert "verify_token" not in resolved


async def test_a_tenant_value_cannot_stand_in_for_a_password_secret(
    app_session: AppSessionFactory,
) -> None:
    """Only the stored secret counts: a plain value saved under the field's
    key is replaced by it, and dropped when none is stored."""
    tenant = uuid.uuid4()
    manifest = {
        "setup": _setup(
            ("app_secret", "password", "whatsapp/app_secret"),
            ("verify_token", "password", "whatsapp/verify_token"),
        )
    }
    async with app_session(tenant) as db:
        await store_secret(db, tenant_id=tenant, name="whatsapp/verify_token", value="vt-456")
        resolved = await _resolved_config(
            db,
            tenant_id=tenant,
            manifest=manifest,
            installation_config={"verify_token": "typed-plain", "app_secret": "typed-plain"},
        )
    assert resolved["verify_token"] == "vt-456"
    assert "app_secret" not in resolved

"""whatsapp_approvals' app secret, from the setup form's secret to a signed
delivery accepted over HTTP.

Meta signs every webhook call with the app secret. The setup form stores it
(a password field with its own `secret_ref`), core resolves it into the
channel's config (`channels/registry.py`), and the channel checks the
signature with it. Before, nothing ever wrote `app_secret`, so every real
delivery was refused. Here the real plugin is loaded from `capas/`, its
manifest is the one on disk, and only Meta is played by the test."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import uuid
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from asgi_lifespan import LifespanManager
from httpx import ASGITransport, AsyncClient

from oc8 import models as m
from oc8.capas import contributions, loader
from oc8.capas.discovery import find_plugin
from oc8.config import get_settings
from oc8.secrets.service import store_secret
from tests.conftest import AppSessionFactory

pytestmark = pytest.mark.asyncio

CAPAS = Path(__file__).resolve().parents[3] / "capas"
NUMBER = "106540352242922"
APP_SECRET = "meta-app-secret-0123456789abcdef"


@pytest.fixture(autouse=True)
def _real_capas(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("OC8_CAPAS_PATH", str(CAPAS))
    get_settings.cache_clear()
    monkeypatch.setattr(
        get_settings(),
        "secret_kek",
        base64.b64encode(bytes(range(32))).decode(),
        raising=False,
    )
    loader.reset_for_tests()
    contributions.reset_for_tests()
    yield
    loader.reset_for_tests()
    contributions.reset_for_tests()
    get_settings.cache_clear()


async def _installed(app_session: AppSessionFactory) -> uuid.UUID:
    """whatsapp_approvals installed and set up: its manifest as on disk, the
    number in the installation config, and each password setup field's value
    stored under the `secret_ref` it names -- what `configure_plugin` does."""
    found = find_plugin("whatsapp_approvals")
    assert found is not None and found.manifest is not None
    manifest = found.manifest
    refs = {
        f["key"]: f["secret_ref"]
        for f in manifest["setup"]["fields"]
        if f.get("kind") == "password" and f.get("secret_ref")
    }
    assert refs["app_secret"] == "whatsapp/app_secret"
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        capa = m.Capa(tenant_id=tenant, name="whatsapp_approvals", type="approval_channel")
        db.add(capa)
        await db.flush()
        version = m.CapaVersion(
            tenant_id=tenant,
            capa_id=capa.id,
            semver=str(manifest["version"]),
            manifest=manifest,
            artifact_hash=b"x",
        )
        db.add(version)
        await db.flush()
        capa.current_version_id = version.id
        db.add(
            m.CapaInstallation(
                tenant_id=tenant,
                capa_id=capa.id,
                version_id=version.id,
                status="enabled",
                config={"phone_number_id": NUMBER},
            )
        )
        await store_secret(db, tenant_id=tenant, name="whatsapp/access_token", value="tok")
        await store_secret(db, tenant_id=tenant, name=refs["app_secret"], value=APP_SECRET)
    return tenant


def _receipt() -> bytes:
    value = {"metadata": {"phone_number_id": NUMBER}, "statuses": [{"status": "read"}]}
    return json.dumps({"entry": [{"changes": [{"value": value}]}]}).encode()


def _signed(body: bytes, secret: str) -> str:
    return "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()


async def _post(tenant: uuid.UUID, body: bytes, signature: str | None) -> Any:
    from oc8.main import create_app

    headers = {"content-type": "application/json"}
    if signature is not None:
        headers["x-hub-signature-256"] = signature
    app = create_app()
    async with LifespanManager(app):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as http:
            return await http.post(
                f"/api/v1/channels/whatsapp/webhook/{tenant}", content=body, headers=headers
            )


async def test_a_delivery_signed_with_the_stored_app_secret_is_accepted(
    app_session: AppSessionFactory,
) -> None:
    tenant = await _installed(app_session)
    body = _receipt()

    signed = await _post(tenant, body, _signed(body, APP_SECRET))
    forged = await _post(tenant, body, _signed(body, "not-the-secret"))
    unsigned = await _post(tenant, body, None)

    assert signed.status_code == 200, signed.text
    assert forged.status_code == 401
    assert unsigned.status_code == 401

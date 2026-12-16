# backend/tests/api/test_whatsapp_capa_flow.py
"""The whatsapp capa's real install -> enable -> setup flow, using the ACTUAL
shipped manifest folder discovered off disk exactly as production would.
Setup chooses a stored `whatsapp_cloud` login: the connection row keeps none
of its values, and the bridge started with that login gets the phone number
id and WABA id in its env and the access token from a secret reference that
resolves at launch. The app secret and the verify token are secret
references too, never values in the connection config. Stops short of
starting the bridge: no live WhatsApp is part of this test."""

from __future__ import annotations

import base64
import json
import uuid
from pathlib import Path

import pytest
from asgi_lifespan import LifespanManager
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select

from oc8 import config
from oc8 import models as m
from oc8.agent.mcp_env import resolve_mcp_env
from oc8.auth import get_identity_provider
from oc8.config import get_settings
from oc8.connections.credential_env import with_login
from oc8.connections.integrations import integration_for_connection
from oc8.credentials.registry import get_credential_type
from oc8.credentials.service import create_credential
from oc8.main import create_app
from tests.conftest import AppSessionFactory

pytestmark = pytest.mark.asyncio

# tests/api/<this> -> tests -> backend -> repo root, where capas/ lives.
_PLUGINS_DIR = Path(__file__).resolve().parents[3] / "capas"
TOKEN = "EAAG-flow-access-token-0123456789"
APP_SECRET = "flow-app-secret-0123456789abcdef"
VERIFY_TOKEN = "flow-verify-token-0123456789"


@pytest.fixture(autouse=True)
def _real_capas_dir_with_kek(monkeypatch: pytest.MonkeyPatch) -> None:
    # Order matters: cache_clear() rebuilds Settings from the environment,
    # which would drop a secret_kek patch applied to the PREVIOUS instance --
    # so set the env var and clear the cache FIRST, then patch the kek onto
    # the instance that's actually still live afterwards.
    monkeypatch.setenv("OC8_CAPAS_PATH", str(_PLUGINS_DIR))
    get_settings.cache_clear()
    monkeypatch.setattr(
        config.get_settings(),
        "secret_kek",
        base64.b64encode(bytes(range(32))).decode(),
        raising=False,
    )


def _headers(tenant: uuid.UUID) -> dict[str, str]:
    token = get_identity_provider().mint(tenant_id=tenant, subject="op", role="org_admin")
    return {"Authorization": f"Bearer {token}"}


async def test_install_enable_and_configure_whatsapp_wires_the_login_into_the_bridge_env(
    app_session: AppSessionFactory,
) -> None:
    tenant = uuid.uuid4()
    headers = _headers(tenant)

    app = create_app()
    async with LifespanManager(app):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
            r = await c.post(
                "/api/v1/capas/install-from-disk", json={"pluginId": "whatsapp"}, headers=headers
            )
            assert r.status_code == 201, r.text
            capa_id = r.json()["pluginId"]

            r = await c.post(
                f"/api/v1/capas/{capa_id}/enable",
                json={"grantedPermissions": ["mcp:connect", "secrets:use"]},
                headers=headers,
            )
            assert r.status_code == 200, r.text

            async with app_session(tenant) as db:
                cred = await create_credential(
                    db,
                    tenant_id=tenant,
                    name="Kundenservice",
                    credential_type="whatsapp_cloud",
                    field_values={
                        "phone_number_id": "106540352242922",
                        "waba_id": "102290129340398",
                        "access_token": TOKEN,
                        "app_secret": APP_SECRET,
                        "verify_token": VERIFY_TOKEN,
                    },
                )
                cred_id = str(cred.id)

            r = await c.post(
                f"/api/v1/capas/{capa_id}/setup",
                json={"values": {"account": cred_id}},
                headers=headers,
            )
            assert r.status_code == 200, r.text
            connection_id = r.json()["connectionId"]
            assert r.json()["credentialId"] == cred_id

    async with app_session(tenant) as db:
        conn = await db.get(m.McpConnection, uuid.UUID(connection_id))
        assert conn is not None
        assert conn.transport == "stdio"
        cfg = conn.config or {}
        assert cfg["args"] == ["-m", "mcp_bridge"]
        for name in ("WA_PHONE_NUMBER_ID", "WA_WABA_ID", "WA_ACCESS_TOKEN"):
            assert name not in cfg.get("env", {}) and name not in cfg.get("secret_env", {})
        for secret in (TOKEN, APP_SECRET, VERIFY_TOKEN):
            assert secret not in json.dumps(cfg)
        # No department chosen: the login is enabled for all of them.
        login = await db.get(m.Credential, uuid.UUID(cred_id))
        assert login is not None and login.all_departments is True
        integration = integration_for_connection(conn)
        assert integration is not None
        cred_type = await get_credential_type(db, tenant_id=tenant, name="whatsapp_cloud")
        launch = with_login(cfg, login, cred_type, integration.credential_env_fields)
        env = await resolve_mcp_env(db, tenant_id=tenant, cfg=launch, connection_name=conn.name)
        assert launch["secret_env"]["WA_ACCESS_TOKEN"]
        assert TOKEN not in json.dumps(launch)
        assert env["WA_ACCESS_TOKEN"] == TOKEN
        assert env["WA_PHONE_NUMBER_ID"] == "106540352242922"
        assert env["WA_WABA_ID"] == "102290129340398"
        # The webhook's secrets ride along as references, never as values.
        assert APP_SECRET not in json.dumps(launch) and VERIFY_TOKEN not in json.dumps(launch)
        rows = (
            (await db.execute(select(m.Secret).where(m.Secret.tenant_id == tenant))).scalars().all()
        )
        assert rows
        for row in rows:
            for secret in (TOKEN, APP_SECRET, VERIFY_TOKEN):
                assert secret.encode() not in row.ciphertext

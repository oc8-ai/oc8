# backend/tests/api/test_wordpress_capa_flow.py
"""The wordpress capa's real install -> enable -> setup flow, using the ACTUAL
shipped manifest folder discovered off disk exactly as production would.
Setup chooses a stored `wordpress_site` credential: the connection row keeps
none of its values, and the bridge started with that login gets WP_URL and
WP_USERNAME in its env and WP_APP_PASSWORD from a secret reference that
resolves at launch -- the application password itself is stored encrypted,
never in the connection config or a secret row's ciphertext in clear. Stops
short of starting the bridge: no live WordPress is part of this test."""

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


async def test_install_enable_and_configure_wordpress_wires_the_site_login_into_the_bridge_env(
    app_session: AppSessionFactory,
) -> None:
    tenant = uuid.uuid4()
    headers = _headers(tenant)

    app = create_app()
    async with LifespanManager(app):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
            r = await c.post(
                "/api/v1/capas/install-from-disk", json={"pluginId": "wordpress"}, headers=headers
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
                    name="Firmenblog",
                    credential_type="wordpress_site",
                    field_values={
                        "url": "https://blog.example.org",
                        "username": "oc8-editor",
                        "application_password": "s3cr3t wp4p ass0 word",
                    },
                )
                cred_id = str(cred.id)

            r = await c.post(
                f"/api/v1/capas/{capa_id}/setup",
                json={"values": {"site": cred_id}},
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
        assert "WP_URL" not in cfg["env"] and "WP_USERNAME" not in cfg["env"]
        assert "WP_APP_PASSWORD" not in cfg.get("secret_env", {})
        assert "s3cr3t wp4p ass0 word" not in json.dumps(cfg)
        # No department chosen: the login is enabled for all of them.
        login = await db.get(m.Credential, uuid.UUID(cred_id))
        assert login is not None and login.all_departments is True
        integration = integration_for_connection(conn)
        assert integration is not None
        cred_type = await get_credential_type(db, tenant_id=tenant, name="wordpress_site")
        launch = with_login(cfg, login, cred_type, integration.credential_env_fields)
        env = await resolve_mcp_env(db, tenant_id=tenant, cfg=launch, connection_name=conn.name)
        assert launch["secret_env"]["WP_APP_PASSWORD"]
        assert "s3cr3t wp4p ass0 word" not in json.dumps(launch)
        assert env["WP_APP_PASSWORD"] == "s3cr3t wp4p ass0 word"
        assert env["WP_URL"] == "https://blog.example.org"
        assert env["WP_USERNAME"] == "oc8-editor"
        rows = (
            (await db.execute(select(m.Secret).where(m.Secret.tenant_id == tenant))).scalars().all()
        )
        assert rows
        for row in rows:
            assert b"s3cr3t wp4p ass0 word" not in row.ciphertext

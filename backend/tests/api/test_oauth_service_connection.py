from __future__ import annotations

import base64
import uuid

import httpx
import pytest
from asgi_lifespan import LifespanManager
from httpx import ASGITransport, AsyncClient

from oc8 import models as m
from oc8.auth import get_identity_provider
from oc8.constants import ACME_TENANT_ID
from oc8.main import create_app
from oc8.oauth import http as oauth_http
from oc8.oauth.provisioning import provision_oauth_connection
from oc8.secrets.service import resolve_secret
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


@pytest.fixture(autouse=True)
def _transport() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"access_token": "at1", "expires_in": 3600})

    oauth_http.set_transport_override(httpx.MockTransport(handler))
    yield
    oauth_http.set_transport_override(None)


def _token(role: str = "org_admin") -> str:
    return get_identity_provider().mint(
        tenant_id=uuid.UUID(str(ACME_TENANT_ID)), subject="admin-user", role=role
    )


async def test_creates_an_active_client_credentials_connection(
    app_session: AppSessionFactory,
) -> None:
    app = create_app()
    async with LifespanManager(app):
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://t") as client:
            headers = {"Authorization": f"Bearer {_token()}"}
            body = {
                "azureTenantId": "11111111-1111-1111-1111-111111111111",
                "clientId": "app-client-id",
                "clientSecret": "shh",
            }
            r = await client.post(
                "/api/v1/oauth/microsoft/service-connection", json=body, headers=headers
            )
            assert r.status_code == 200, r.text
            conn_id = r.json()["id"]

    tenant = uuid.UUID(str(ACME_TENANT_ID))
    async with app_session(tenant) as db:
        conn = await db.get(m.OAuthConnection, uuid.UUID(conn_id))
        assert conn is not None
        assert conn.grant_type == "client_credentials"
        assert conn.azure_tenant_id == "11111111-1111-1111-1111-111111111111"
        assert conn.account_label == "app-client-id"
        assert conn.status == "active"


async def test_a_bad_secret_is_rejected_at_creation(app_session: AppSessionFactory) -> None:
    def failing_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, json={"error": "invalid_client"})

    oauth_http.set_transport_override(httpx.MockTransport(failing_handler))
    app = create_app()
    async with LifespanManager(app):
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://t") as client:
            headers = {"Authorization": f"Bearer {_token()}"}
            body = {
                "azureTenantId": "11111111-1111-1111-1111-111111111111",
                # A distinct client_id from the other test in this module: both
                # share ACME_TENANT_ID (see app_session's tenant binding) and
                # OAuthConnection is unique on (tenant_id, provider,
                # account_label) -- reusing "app-client-id" here would collide
                # with the row the first test committed, independent of this
                # test's own bad-secret rejection.
                "clientId": "app-client-id-bad-secret",
                "clientSecret": "wrong",
            }
            r = await client.post(
                "/api/v1/oauth/microsoft/service-connection", json=body, headers=headers
            )
            assert r.status_code == 400


async def test_requires_integration_manage_permission() -> None:
    app = create_app()
    async with LifespanManager(app):
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://t") as client:
            headers = {"Authorization": f"Bearer {_token(role='member')}"}
            body = {"azureTenantId": "x", "clientId": "y", "clientSecret": "z"}
            r = await client.post(
                "/api/v1/oauth/microsoft/service-connection", json=body, headers=headers
            )
            assert r.status_code == 403


async def test_a_given_secret_switches_a_certificate_connection_to_that_secret(
    app_session: AppSessionFactory,
) -> None:
    """This endpoint only ever takes a client secret, so a secret posted for an
    app that signs in with a certificate must be used, not silently ignored in
    favour of the certificate the row already has."""
    tenant = uuid.UUID(str(ACME_TENANT_ID))
    client_id = f"app-client-id-cert-{uuid.uuid4()}"
    async with app_session(tenant) as db:
        cert_conn = await provision_oauth_connection(
            db,
            tenant_id=tenant,
            provider="microsoft",
            values={
                "azure_tenant_id": "11111111-1111-1111-1111-111111111111",
                "client_id": client_id,
                "auth_method": "certificate",
            },
        )
        assert cert_conn.grant_type == "client_certificate"
        conn_id = cert_conn.id
        await db.commit()

    posted: list[dict[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if "login.microsoftonline.com" in str(request.url):
            posted.append(dict(httpx.QueryParams(request.content.decode())))
        return httpx.Response(200, json={"access_token": "at", "expires_in": 3600})

    oauth_http.set_transport_override(httpx.MockTransport(handler))
    app = create_app()
    async with LifespanManager(app):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as client:
            r = await client.post(
                "/api/v1/oauth/microsoft/service-connection",
                json={
                    "azureTenantId": "11111111-1111-1111-1111-111111111111",
                    "clientId": client_id,
                    "clientSecret": "shh",
                },
                headers={"Authorization": f"Bearer {_token()}"},
            )
            assert r.status_code == 200, r.text
            assert r.json()["id"] == str(conn_id)
            assert r.json()["grantType"] == "client_credentials"
            assert r.json()["certificatePem"] is None

    assert [body["client_secret"] for body in posted] == ["shh"]
    async with app_session(tenant) as db:
        conn = await db.get(m.OAuthConnection, conn_id)
        assert conn is not None
        assert conn.grant_type == "client_credentials"
        assert "certificate_pem" not in conn.provider_metadata
        assert await resolve_secret(db, tenant_id=tenant, ref=str(conn.refresh_secret_ref)) == "shh"


async def test_an_empty_secret_is_refused(app_session: AppSessionFactory) -> None:
    """An empty secret is a mistake, not a request for a certificate: this
    endpoint has no way to show one."""
    app = create_app()
    async with LifespanManager(app):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as client:
            r = await client.post(
                "/api/v1/oauth/microsoft/service-connection",
                json={
                    "azureTenantId": "11111111-1111-1111-1111-111111111111",
                    "clientId": f"app-client-id-empty-{uuid.uuid4()}",
                    "clientSecret": "",
                },
                headers={"Authorization": f"Bearer {_token()}"},
            )
            assert r.status_code == 400, r.text

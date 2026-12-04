"""An app connection that signs in with a certificate (a JWT client assertion)
instead of a client secret.

Some resource APIs accept only certificate-issued app-only tokens, so a client
secret is not enough there. oc8 generates the key pair itself: the private key
lives only in the secret store, and only the public certificate is ever shown.
"""

from __future__ import annotations

import base64
import datetime as dt
import hashlib
import uuid
from collections.abc import Iterator

import httpx
import jwt
import pytest
from cryptography import x509
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m
from oc8.api.v1.oauth import _to_dto
from oc8.oauth import certificates
from oc8.oauth import http as oauth_http
from oc8.oauth.errors import OAuthError
from oc8.oauth.provisioning import provision_oauth_connection
from oc8.oauth.tokens import access_ref, get_access_token, refresh_ref
from oc8.secrets.service import resolve_secret, store_secret
from tests.conftest import AppSessionFactory

pytestmark = pytest.mark.asyncio

_TOKEN_URL = "https://login.microsoftonline.com/tenant-guid/oauth2/v2.0/token"
_ASSERTION_TYPE = "urn:ietf:params:oauth:client-assertion-type:jwt-bearer"


@pytest.fixture(autouse=True)
def _kek(monkeypatch: pytest.MonkeyPatch) -> None:
    from oc8 import config

    monkeypatch.setattr(
        config.get_settings(),
        "secret_kek",
        base64.b64encode(bytes(range(32))).decode(),
        raising=False,
    )


@pytest.fixture
def _transport() -> Iterator[None]:
    yield
    oauth_http.set_transport_override(None)


@pytest.fixture(scope="module")
def _pair() -> tuple[str, str]:
    return certificates.generate_key_pair("oc8 test app")


def _b64url(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def _der(cert_pem: str) -> bytes:
    return x509.load_pem_x509_certificate(cert_pem.encode()).public_bytes(
        serialization.Encoding.DER
    )


async def test_generated_certificate_matches_its_key(_pair: tuple[str, str]) -> None:
    key_pem, cert_pem = _pair
    key = serialization.load_pem_private_key(key_pem.encode(), password=None)
    cert = x509.load_pem_x509_certificate(cert_pem.encode())
    assert isinstance(key, rsa.RSAPrivateKey)
    assert key.key_size == 2048
    assert cert.public_key().public_numbers() == key.public_key().public_numbers()
    assert "PRIVATE KEY" not in cert_pem
    common_names = cert.subject.get_attributes_for_oid(x509.NameOID.COMMON_NAME)
    assert [attr.value for attr in common_names] == ["oc8 test app"]
    lifetime = cert.not_valid_after_utc - cert.not_valid_before_utc
    assert dt.timedelta(days=729) <= lifetime <= dt.timedelta(days=732)
    assert certificates.thumbprint_s256(cert_pem) == _b64url(
        hashlib.sha256(_der(cert_pem)).digest()
    )
    assert certificates.thumbprint_sha1(cert_pem) == _b64url(hashlib.sha1(_der(cert_pem)).digest())
    # What an admin portal lists next to an uploaded certificate.
    assert certificates.thumbprint_hex(cert_pem) == hashlib.sha1(_der(cert_pem)).hexdigest().upper()


async def _certificate_connection(
    db: AsyncSession, tenant: uuid.UUID, pair: tuple[str, str], *, expires_at: dt.datetime | None
) -> m.OAuthConnection:
    key_pem, cert_pem = pair
    cid = uuid.uuid4()
    conn = m.OAuthConnection(
        id=cid,
        tenant_id=tenant,
        provider="microsoft",
        account_label="app-client-id",
        access_secret_ref=access_ref(cid),
        refresh_secret_ref=refresh_ref(cid),  # holds the private key
        expires_at=expires_at,
        status="active",
        client_source="tenant",
        grant_type="client_certificate",
        azure_tenant_id="tenant-guid",
        provider_metadata={"certificate_pem": cert_pem},
    )
    db.add(conn)
    await db.flush()
    await store_secret(db, tenant_id=tenant, name=access_ref(cid), value="at0", kind="oauth_token")
    await store_secret(
        db, tenant_id=tenant, name=refresh_ref(cid), value=key_pem, kind="oauth_token"
    )
    await db.flush()
    return conn


async def test_client_certificate_mint_posts_a_signed_assertion(
    app_session: AppSessionFactory, _transport: None, _pair: tuple[str, str]
) -> None:
    _, cert_pem = _pair
    public_key = x509.load_pem_x509_certificate(cert_pem.encode()).public_key()
    seen: list[dict[str, str]] = []

    def token_endpoint(request: httpx.Request) -> httpx.Response:
        assert str(request.url) == _TOKEN_URL
        body = dict(httpx.QueryParams(request.content.decode()))
        seen.append(body)
        assert "client_secret" not in body
        assert body["grant_type"] == "client_credentials"
        assert body["client_id"] == "app-client-id"
        assert body["client_assertion_type"] == _ASSERTION_TYPE
        assert body["scope"] == "https://graph.microsoft.com/.default"
        assertion = body["client_assertion"]
        header = jwt.get_unverified_header(assertion)
        assert header["alg"] == "RS256"
        assert header["x5t#S256"] == certificates.thumbprint_s256(cert_pem)
        assert header["x5t"] == certificates.thumbprint_sha1(cert_pem)
        # Signed by the key that belongs to the certificate the app registration holds.
        claims = jwt.decode(assertion, public_key, algorithms=["RS256"], audience=_TOKEN_URL)
        assert claims["iss"] == claims["sub"] == "app-client-id"
        uuid.UUID(claims["jti"])
        assert 0 < claims["exp"] - claims["iat"] <= 600
        # Backdated like the certificate, for a token endpoint whose clock runs
        # slightly behind ours.
        assert claims["nbf"] <= claims["iat"] - 60
        return httpx.Response(200, json={"access_token": "at1", "expires_in": 3600})

    oauth_http.set_transport_override(httpx.MockTransport(token_endpoint))
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        conn = await _certificate_connection(
            db, tenant, _pair, expires_at=dt.datetime.now(tz=dt.UTC) - dt.timedelta(seconds=1)
        )
        first = await get_access_token(db, tenant_id=tenant, connection_id=conn.id)
        # Cached like a client-secret connection: no second round trip.
        second = await get_access_token(db, tenant_id=tenant, connection_id=conn.id)
    assert first == second == "at1"
    assert len(seen) == 1


async def test_a_certificate_connection_without_its_certificate_fails_closed(
    app_session: AppSessionFactory, _transport: None, _pair: tuple[str, str]
) -> None:
    from oc8.oauth.errors import OAuthError

    def token_endpoint(request: httpx.Request) -> httpx.Response:
        raise AssertionError("nothing may be posted without a certificate")

    oauth_http.set_transport_override(httpx.MockTransport(token_endpoint))
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        conn = await _certificate_connection(db, tenant, _pair, expires_at=None)
        conn.provider_metadata = {}
        await db.flush()
        with pytest.raises(OAuthError):
            await get_access_token(db, tenant_id=tenant, connection_id=conn.id)


_APP = {"azure_tenant_id": "tenant-guid", "client_id": "app-client-id"}


async def test_private_key_never_leaves_the_secret_store(
    app_session: AppSessionFactory, _transport: None
) -> None:
    def no_calls(request: httpx.Request) -> httpx.Response:
        raise AssertionError(f"unexpected request: {request.url}")

    oauth_http.set_transport_override(httpx.MockTransport(no_calls))
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        conn = await provision_oauth_connection(
            db,
            tenant_id=tenant,
            provider="microsoft",
            values={**_APP, "client_secret": "", "auth_method": "certificate"},
        )
        assert conn.grant_type == "client_certificate"
        stored_key = await resolve_secret(db, tenant_id=tenant, ref=str(conn.refresh_secret_ref))
        dto = _to_dto(conn)

    assert "PRIVATE KEY" in stored_key
    assert "PRIVATE KEY" not in str(conn.provider_metadata)
    serialized = dto.model_dump_json(by_alias=True)
    assert "PRIVATE KEY" not in serialized
    cert_pem = conn.provider_metadata["certificate_pem"]
    assert dto.grant_type == "client_certificate"
    assert dto.certificate_pem == cert_pem
    assert dto.certificate_thumbprint == certificates.thumbprint_hex(cert_pem)
    assert dto.certificate_thumbprint_s256 == certificates.thumbprint_s256(cert_pem)
    assert dto.certificate_expires_at is not None
    # The public certificate matches the stored key.
    key = serialization.load_pem_private_key(stored_key.encode(), password=None)
    cert = x509.load_pem_x509_certificate(cert_pem.encode())
    assert cert.public_key().public_numbers() == key.public_key().public_numbers()


async def test_a_new_certificate_waits_for_its_upload_and_is_proven_on_resubmit(
    app_session: AppSessionFactory, _transport: None
) -> None:
    """The far side cannot know a certificate generated a moment ago, so the
    first submission only creates it (and waits); the next one reuses the SAME
    key pair and proves it, instead of minting a new one the admin never saw."""
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(str(request.url))
        if "login.microsoftonline.com" in str(request.url):
            body = dict(httpx.QueryParams(request.content.decode()))
            assert "client_secret" not in body
            assert body["client_assertion_type"] == _ASSERTION_TYPE
            return httpx.Response(200, json={"access_token": "at1", "expires_in": 3600})
        return httpx.Response(200, json={"value": []})

    oauth_http.set_transport_override(httpx.MockTransport(handler))
    tenant = uuid.uuid4()
    values = {**_APP, "auth_method": "certificate"}
    async with app_session(tenant) as db:
        first = await provision_oauth_connection(
            db, tenant_id=tenant, provider="microsoft", values=values
        )
        assert first.status == "needs_reauth"
        assert calls == []
        cert_pem = first.provider_metadata["certificate_pem"]
        key_pem = await resolve_secret(db, tenant_id=tenant, ref=str(first.refresh_secret_ref))

        second = await provision_oauth_connection(
            db, tenant_id=tenant, provider="microsoft", values=values
        )
        assert second.id == first.id
        assert second.status == "active"
        assert second.provider_metadata["certificate_pem"] == cert_pem
        assert (
            await resolve_secret(db, tenant_id=tenant, ref=str(second.refresh_secret_ref))
            == key_pem
        )
    assert calls == [_TOKEN_URL, "https://graph.microsoft.com/v1.0/organization"]


async def test_a_resubmit_before_the_upload_keeps_the_pending_key_pair(
    app_session: AppSessionFactory, _transport: None
) -> None:
    """Submitting again before the certificate is uploaded fails the sign-in
    and changes nothing: the pending key pair -- the one the admin was shown
    and may be uploading -- stays, and the submit after the upload proves it."""
    uploaded = False

    def handler(request: httpx.Request) -> httpx.Response:
        if "login.microsoftonline.com" in str(request.url):
            if not uploaded:
                return httpx.Response(
                    401,
                    json={"error": "invalid_client", "error_description": "AADSTS700027"},
                )
            return httpx.Response(200, json={"access_token": "at1", "expires_in": 3600})
        return httpx.Response(200, json={"value": []})

    oauth_http.set_transport_override(httpx.MockTransport(handler))
    tenant = uuid.uuid4()
    values = {**_APP, "auth_method": "certificate"}

    async def pending_pair() -> tuple[str, str, str]:
        async with app_session(tenant) as db:
            conn = (
                await db.execute(
                    select(m.OAuthConnection).where(m.OAuthConnection.tenant_id == tenant)
                )
            ).scalar_one()
            key = await resolve_secret(db, tenant_id=tenant, ref=str(conn.refresh_secret_ref))
            return conn.status, conn.provider_metadata["certificate_pem"], key

    async with app_session(tenant) as db:
        await provision_oauth_connection(db, tenant_id=tenant, provider="microsoft", values=values)
    status, cert_pem, key_pem = await pending_pair()
    assert status == "needs_reauth"

    for _ in range(2):
        with pytest.raises(OAuthError, match="submit again"):
            async with app_session(tenant) as db:
                await provision_oauth_connection(
                    db, tenant_id=tenant, provider="microsoft", values=values
                )
        assert await pending_pair() == ("needs_reauth", cert_pem, key_pem)

    uploaded = True
    async with app_session(tenant) as db:
        conn = await provision_oauth_connection(
            db, tenant_id=tenant, provider="microsoft", values=values
        )
    assert conn.status == "active"
    assert await pending_pair() == ("active", cert_pem, key_pem)


async def test_an_existing_client_secret_connection_keeps_its_secret(
    app_session: AppSessionFactory, _transport: None
) -> None:
    """A resubmission that names no sign-in method leaves an existing
    client-secret connection exactly as it was."""

    def handler(request: httpx.Request) -> httpx.Response:
        if "login.microsoftonline.com" in str(request.url):
            body = dict(httpx.QueryParams(request.content.decode()))
            assert body["client_secret"] == "shh"
            return httpx.Response(200, json={"access_token": "at1", "expires_in": 3600})
        return httpx.Response(200, json={"value": []})

    oauth_http.set_transport_override(httpx.MockTransport(handler))
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        for _ in range(2):
            conn = await provision_oauth_connection(
                db, tenant_id=tenant, provider="microsoft", values={**_APP, "client_secret": "shh"}
            )
            assert conn.grant_type == "client_credentials"
            assert "certificate_pem" not in conn.provider_metadata
        assert _to_dto(conn).certificate_pem is None


async def test_switching_back_to_a_client_secret_drops_the_certificate(
    app_session: AppSessionFactory, _transport: None
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if "login.microsoftonline.com" in str(request.url):
            return httpx.Response(200, json={"access_token": "at1", "expires_in": 3600})
        return httpx.Response(200, json={"value": []})

    oauth_http.set_transport_override(httpx.MockTransport(handler))
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        await provision_oauth_connection(
            db,
            tenant_id=tenant,
            provider="microsoft",
            values={**_APP, "auth_method": "certificate"},
        )
        conn = await provision_oauth_connection(
            db,
            tenant_id=tenant,
            provider="microsoft",
            values={**_APP, "auth_method": "client_secret", "client_secret": "shh"},
        )
        assert conn.grant_type == "client_credentials"
        assert conn.status == "active"
        assert "certificate_pem" not in conn.provider_metadata
        assert await resolve_secret(db, tenant_id=tenant, ref=str(conn.refresh_secret_ref)) == "shh"


async def test_an_unknown_sign_in_method_is_refused(app_session: AppSessionFactory) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        with pytest.raises(ValueError, match="auth_method"):
            await provision_oauth_connection(
                db, tenant_id=tenant, provider="microsoft", values={**_APP, "auth_method": "magic"}
            )


async def test_a_malformed_certificate_does_not_break_the_connection_list() -> None:
    """One unreadable certificate must not take the whole connection list
    down: the row is still listed, just without certificate details."""
    conn = m.OAuthConnection(
        id=uuid.uuid4(),
        tenant_id=uuid.uuid4(),
        provider="microsoft",
        account_label="app-client-id",
        scopes=[],
        access_secret_ref="a",
        status="needs_reauth",
        client_source="tenant",
        grant_type="client_certificate",
        provider_metadata={"certificate_pem": "-----BEGIN CERTIFICATE-----\nnope\n"},
        created_at=dt.datetime.now(tz=dt.UTC),
    )
    dto = _to_dto(conn)
    assert dto.grant_type == "client_certificate"
    assert dto.certificate_pem is None
    assert dto.certificate_thumbprint is None
    assert dto.certificate_thumbprint_s256 is None
    assert dto.certificate_expires_at is None


_OTHER_RESOURCE = "https://contoso.sharepoint.com/.default"


async def test_a_certificate_connection_mints_a_token_for_another_resource(
    app_session: AppSessionFactory, _transport: None, _pair: tuple[str, str]
) -> None:
    """Some resource APIs want a token of their own audience. It is minted with
    the same signed assertion, cached per scope, and leaves the connection's
    stored default token alone."""
    scopes: list[str] = []

    def token_endpoint(request: httpx.Request) -> httpx.Response:
        body = dict(httpx.QueryParams(request.content.decode()))
        assert "client_secret" not in body
        assert body["client_assertion_type"] == _ASSERTION_TYPE
        scopes.append(body["scope"])
        return httpx.Response(200, json={"access_token": f"at-{len(scopes)}", "expires_in": 3600})

    oauth_http.set_transport_override(httpx.MockTransport(token_endpoint))
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        conn = await _certificate_connection(
            db, tenant, _pair, expires_at=dt.datetime.now(tz=dt.UTC) + dt.timedelta(hours=1)
        )
        first = await get_access_token(
            db, tenant_id=tenant, connection_id=conn.id, scope=_OTHER_RESOURCE
        )
        again = await get_access_token(
            db, tenant_id=tenant, connection_id=conn.id, scope=_OTHER_RESOURCE
        )
        default = await get_access_token(db, tenant_id=tenant, connection_id=conn.id)
        stored = await resolve_secret(db, tenant_id=tenant, ref=access_ref(conn.id))
    assert scopes == [_OTHER_RESOURCE]
    assert first == again == "at-1"
    assert default == stored == "at0"


async def test_a_scoped_token_is_not_served_once_the_connection_is_gone(
    app_session: AppSessionFactory, _transport: None, _pair: tuple[str, str]
) -> None:
    from oc8.oauth.errors import OAuthReauthRequired

    def token_endpoint(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"access_token": "scoped", "expires_in": 3600})

    oauth_http.set_transport_override(httpx.MockTransport(token_endpoint))
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        conn = await _certificate_connection(db, tenant, _pair, expires_at=None)
        await get_access_token(db, tenant_id=tenant, connection_id=conn.id, scope=_OTHER_RESOURCE)
        conn.status = "revoked"
        await db.flush()
        with pytest.raises(OAuthReauthRequired):
            await get_access_token(
                db, tenant_id=tenant, connection_id=conn.id, scope=_OTHER_RESOURCE
            )


async def test_another_resource_needs_a_certificate_connection(
    app_session: AppSessionFactory, _transport: None
) -> None:
    from oc8.oauth.errors import OAuthError

    def token_endpoint(request: httpx.Request) -> httpx.Response:
        raise AssertionError("a client-secret connection must not mint another resource")

    oauth_http.set_transport_override(httpx.MockTransport(token_endpoint))
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        cid = uuid.uuid4()
        db.add(
            m.OAuthConnection(
                id=cid,
                tenant_id=tenant,
                provider="microsoft",
                account_label="app-client-id",
                access_secret_ref=access_ref(cid),
                refresh_secret_ref=refresh_ref(cid),
                status="active",
                client_source="tenant",
                grant_type="client_credentials",
                azure_tenant_id="tenant-guid",
            )
        )
        await db.flush()
        with pytest.raises(OAuthError, match="certificate"):
            await get_access_token(db, tenant_id=tenant, connection_id=cid, scope=_OTHER_RESOURCE)

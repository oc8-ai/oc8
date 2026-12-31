"""Stay signed in: a rotating, httpOnly remember cookie (Community password
sessions).

The access token lives an hour and could only be renewed while still valid,
so closing the installed app for longer signed people out. Every full
sign-in now also sets a remember cookie that `POST /auth/session/refresh`
swaps for a fresh access token and a rotated cookie, for
`remember_session_days` (default 30, sliding).

Design: docs/superpowers/specs/2026-12-08-stay-signed-in-design.md (saas repo).
"""

from __future__ import annotations

import asyncio
import datetime as dt
import hashlib
import uuid
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from typing import Any

import jwt
import pyotp
import pytest
from asgi_lifespan import LifespanManager
from httpx import ASGITransport, AsyncClient, Response
from sqlalchemy import delete, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m
from oc8.auth.password import password_fingerprint
from oc8.auth.provider import InvalidToken, get_identity_provider, set_identity_provider
from oc8.authz.permissions import MEMBER_ROLE
from oc8.config import get_settings
from oc8.constants import ACME_TENANT_ID
from oc8.main import create_app
from tests.api.test_two_factor_email import Outbox, outbox  # noqa: F401 (fixture)
from tests.api.test_two_factor_email import _seed as _seed_email
from tests.api.test_two_factor_passkey import _register, _sign_in
from tests.api.test_two_factor_passkey import _seed as _seed_passkey
from tests.auth import test_password_auth as _password_auth
from tests.auth.soft_authenticator import SoftAuthenticator
from tests.conftest import AppSessionFactory

pytestmark = pytest.mark.asyncio

# The singleton-organisation fixtures `/auth/setup` and `/auth/login` need.
app_with_db = _password_auth.app_with_db
client = _password_auth.client
db_session = _password_auth.db_session
org_in_db = _password_auth.org_in_db

PASSWORD = "SecurePassword123!"
COOKIE = "oc8_remember"
COOKIE_PATH = "/api/v1/auth"
REFRESH = "/api/v1/auth/session/refresh"
SIGN_OUT = "/api/v1/auth/session/sign-out"
REVOKE_ALL = "/api/v1/auth/sessions/revoke-all"
CSRF = {"X-OC8-Auth": "1", "Origin": "http://test"}
THIRTY_DAYS = 30 * 24 * 3600


@pytest.fixture(autouse=True)
def _settings(monkeypatch: pytest.MonkeyPatch) -> None:
    import base64

    settings = get_settings()
    monkeypatch.setattr(
        settings, "secret_kek", base64.b64encode(bytes(range(32))).decode(), raising=False
    )
    monkeypatch.setattr(settings, "frontend_base_url", "http://localhost:8080")
    monkeypatch.setattr(settings, "remember_session_days", 30, raising=False)
    monkeypatch.setattr(settings, "trusted_proxies", "")


# --- helpers ------------------------------------------------------------------


def _auth(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def _remember_header(r: Response) -> str | None:
    for value in r.headers.get_list("set-cookie"):
        if value.startswith(f"{COOKIE}="):
            return value
    return None


def _attrs(header: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for part in header.split(";")[1:]:
        key, _, value = part.strip().partition("=")
        out[key.lower()] = value
    return out


def _remember(r: Response) -> str:
    header = _remember_header(r)
    assert header is not None, f"no remember cookie on {r.request.url.path} ({r.status_code})"
    value = header.split(";", 1)[0].split("=", 1)[1]
    assert value, "the cookie was cleared, not set"
    return value


def _cleared(r: Response) -> bool:
    header = _remember_header(r)
    if header is None:
        return False
    attrs = _attrs(header)
    return attrs.get("max-age") == "0" and attrs.get("path") == COOKIE_PATH


async def _post(
    c: AsyncClient, path: str, raw: str | None, headers: dict[str, str] | None = None
) -> Response:
    """Cookies are passed by hand: the client's own jar must not decide
    which cookie a request carries."""
    c.cookies.clear()
    sent = dict(CSRF if headers is None else headers)
    if raw is not None:
        sent["Cookie"] = f"{COOKIE}={raw}"
    r = await c.post(path, headers=sent)
    c.cookies.clear()
    return r


async def _refresh(c: AsyncClient, raw: str | None, **kw: Any) -> Response:
    return await _post(c, REFRESH, raw, **kw)


def _claims(token: str) -> dict[str, Any]:
    s = get_settings()
    return jwt.decode(token, s.jwt_secret, algorithms=[s.jwt_alg])


async def _setup_admin(c: AsyncClient, email: str = "admin@example.com") -> Response:
    r = await c.post(
        "/api/v1/auth/setup", json={"email": email, "password": PASSWORD, "displayName": "A"}
    )
    assert r.status_code == 201, r.text
    return r


async def _login(c: AsyncClient, email: str, password: str = PASSWORD, **kw: Any) -> Response:
    c.cookies.clear()
    r = await c.post("/api/v1/auth/login", json={"email": email, "password": password}, **kw)
    c.cookies.clear()
    assert r.status_code == 200, r.text
    return r


async def _add_member(db: AsyncSession, email: str) -> uuid.UUID:
    from oc8.auth.password import hash_password

    member = m.OrgMember(
        tenant_id=ACME_TENANT_ID,
        subject=email,
        subject_uuid=uuid.uuid5(uuid.NAMESPACE_URL, f"oc8:local:{email}"),
        email=email,
        display_name=email,
        password_hash=hash_password(PASSWORD),
        totp_grace_started_at=dt.datetime.now(tz=dt.UTC),
    )
    db.add(member)
    await db.commit()
    return member.id


async def _rows(
    app_session: AppSessionFactory, subject: str = "admin@example.com"
) -> list[m.MemberSession]:
    """The remember sessions of this test's member (the test database
    outlives a test, and so do other tests' rows)."""
    async with app_session(ACME_TENANT_ID) as db:
        member_id = (
            await db.execute(
                select(m.OrgMember.id).where(
                    m.OrgMember.subject == subject, m.OrgMember.deleted_at.is_(None)
                )
            )
        ).scalar_one()
        return list(
            (
                await db.execute(
                    select(m.MemberSession)
                    .where(m.MemberSession.member_id == member_id)
                    .order_by(m.MemberSession.created_at)
                )
            ).scalars()
        )


@asynccontextmanager
async def _https_client(app: Any) -> AsyncIterator[AsyncClient]:
    async with AsyncClient(transport=ASGITransport(app=app), base_url="https://test") as c:
        yield c


@pytest.fixture
def other_provider() -> Iterator[None]:
    """An edition with its own identity provider."""

    class _Other:
        def mint(self, **kw: Any) -> str:
            return "other-token"

        def verify(self, token: str) -> Any:
            raise InvalidToken("not ours")

        def logout_url(self) -> str | None:
            return None

    previous = get_identity_provider()
    set_identity_provider(_Other())
    try:
        yield
    finally:
        set_identity_provider(previous)


# --- issuing: every full sign-in, nothing else ---------------------------------


async def test_password_login_sets_the_remember_cookie(
    client: AsyncClient, org_in_db: m.Organization
) -> None:
    await _setup_admin(client)
    r = await _login(client, "admin@example.com")
    header = _remember_header(r)
    assert header is not None
    attrs = _attrs(header)
    assert "httponly" in attrs
    assert attrs["samesite"].lower() == "strict"
    assert attrs["path"] == COOKIE_PATH
    assert attrs["max-age"] == str(THIRTY_DAYS)
    # Plain-HTTP installs keep working: no Secure over http.
    assert "secure" not in attrs
    assert len(_remember(r)) >= 43  # 256 bits, url-safe base64


async def test_setup_sets_the_remember_cookie(
    client: AsyncClient, org_in_db: m.Organization
) -> None:
    assert _remember(await _setup_admin(client))


async def test_the_cookie_is_secure_over_https(app_with_db: Any, org_in_db: m.Organization) -> None:
    async with LifespanManager(app_with_db), _https_client(app_with_db) as c:
        await _setup_admin(c)
        r = await _login(c, "admin@example.com")
    assert "secure" in _attrs(_remember_header(r) or "")


async def test_a_forwarded_https_counts_only_from_a_trusted_proxy(
    client: AsyncClient, org_in_db: m.Organization, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _setup_admin(client)
    forwarded = {"X-Forwarded-Proto": "https"}
    untrusted = await _login(client, "admin@example.com", headers=forwarded)
    assert "secure" not in _attrs(_remember_header(untrusted) or "")

    # httpx's ASGI transport connects from 127.0.0.1.
    monkeypatch.setattr(get_settings(), "trusted_proxies", "127.0.0.1/32")
    trusted = await _login(client, "admin@example.com", headers=forwarded)
    assert "secure" in _attrs(_remember_header(trusted) or "")


@pytest.mark.parametrize(("hops", "secure"), [(1, False), (2, True)])
async def test_the_forwarded_scheme_is_read_past_the_trusted_hops(
    client: AsyncClient,
    org_in_db: m.Organization,
    monkeypatch: pytest.MonkeyPatch,
    hops: int,
    secure: bool,
) -> None:
    """Read like X-Forwarded-For: the client spoke https to the outer proxy,
    which spoke http to Caddy; Caddy appended its own entry."""
    await _setup_admin(client)
    monkeypatch.setattr(get_settings(), "trusted_proxies", "127.0.0.1/32")
    monkeypatch.setattr(get_settings(), "trusted_proxy_hops", hops)
    r = await _login(client, "admin@example.com", headers={"X-Forwarded-Proto": "https, http"})
    assert ("secure" in _attrs(_remember_header(r) or "")) is secure


async def test_only_the_hash_and_a_short_device_label_are_stored(
    client: AsyncClient, org_in_db: m.Organization, app_session: AppSessionFactory
) -> None:
    await _setup_admin(client)
    long_agent = "Mozilla/5.0 " + "x" * 400
    r = await _login(client, "admin@example.com", headers={"User-Agent": long_agent})
    raw = _remember(r)
    rows = await _rows(app_session)
    row = next(x for x in rows if x.token_hash == hashlib.sha256(raw.encode()).hexdigest())
    assert len(row.user_agent) <= 120 and row.user_agent.startswith("Mozilla/5.0")
    for x in rows:
        assert raw not in {x.token_hash, x.user_agent}
    assert row.expires_at - dt.datetime.now(tz=dt.UTC) > dt.timedelta(days=29)


async def _enrol_totp(c: AsyncClient, token: str) -> str:
    """Enrol from a client that carries no remember cookie (another device,
    or an API client): the enrolling device's own cookie is not marked."""
    c.cookies.clear()
    secret: str = (await c.post("/api/v1/auth/totp/enroll", headers=_auth(token))).json()["secret"]
    confirm = await c.post(
        "/api/v1/auth/totp/confirm",
        json={"secret": secret, "code": pyotp.TOTP(secret).now()},
        headers=_auth(token),
    )
    assert confirm.status_code == 200, confirm.text
    assert _remember_header(confirm) is None
    return secret


async def test_a_challenge_gets_no_cookie_and_the_totp_answer_does(
    client: AsyncClient, org_in_db: m.Organization
) -> None:
    setup = await _setup_admin(client)
    secret = await _enrol_totp(client, setup.json()["token"])

    challenge = await _login(client, "admin@example.com")
    assert challenge.json()["requiresTotpCode"] is True
    assert _remember_header(challenge) is None

    client.cookies.clear()
    verified = await client.post(
        "/api/v1/auth/totp/verify",
        json={"code": pyotp.TOTP(secret).now()},
        headers=_auth(challenge.json()["token"]),
    )
    assert verified.status_code == 200, verified.text
    assert _remember(verified)


async def test_a_recovery_code_answer_gets_the_cookie(
    client: AsyncClient, org_in_db: m.Organization
) -> None:
    setup = await _setup_admin(client)
    token = setup.json()["token"]
    secret: str = (await client.post("/api/v1/auth/totp/enroll", headers=_auth(token))).json()[
        "secret"
    ]
    confirm = await client.post(
        "/api/v1/auth/totp/confirm",
        json={"secret": secret, "code": pyotp.TOTP(secret).now()},
        headers=_auth(token),
    )
    backup = confirm.json()["backupCodes"][0]
    challenge = await _login(client, "admin@example.com")
    verified = await client.post(
        "/api/v1/auth/totp/verify",
        json={"code": backup},
        headers=_auth(challenge.json()["token"]),
    )
    assert verified.status_code == 200, verified.text
    assert _remember(verified)


async def test_an_enrolment_token_gets_no_cookie(
    client: AsyncClient, db_session: AsyncSession, org_in_db: m.Organization
) -> None:
    await _setup_admin(client)
    await db_session.execute(
        update(m.OrgMember)
        .where(m.OrgMember.subject == "admin@example.com")
        .values(totp_grace_started_at=dt.datetime.now(tz=dt.UTC) - dt.timedelta(days=30))
    )
    await db_session.commit()
    r = await _login(client, "admin@example.com")
    assert r.json()["requiresTotpEnrollment"] is True
    assert _remember_header(r) is None


async def test_a_wrong_password_gets_no_cookie(
    client: AsyncClient, org_in_db: m.Organization
) -> None:
    await _setup_admin(client)
    r = await client.post(
        "/api/v1/auth/login", json={"email": "admin@example.com", "password": "nope-nope"}
    )
    assert r.status_code == 401
    assert _remember_header(r) is None


async def test_an_email_code_answer_gets_the_cookie(
    app_session: AppSessionFactory,
    outbox: Outbox,  # noqa: F811
) -> None:
    s = await _seed_email(app_session, email_enrolled=True)
    challenge = s.token("totp:challenge")
    app = create_app()
    async with LifespanManager(app):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
            sent = await c.post("/api/v1/auth/two-factor/email/send", headers=challenge)
            assert _remember_header(sent) is None
            r = await c.post(
                "/api/v1/auth/two-factor/email/verify",
                json={"code": outbox.last_code()},
                headers=challenge,
            )
    assert r.status_code == 200, r.text
    assert _remember(r)


async def test_a_passkey_answer_gets_the_cookie(app_session: AppSessionFactory) -> None:
    s = await _seed_passkey(app_session)
    key = SoftAuthenticator()
    app = create_app()
    async with LifespanManager(app):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
            registered = await _register(c, s, key)
            assert registered.status_code == 200, registered.text
            assert _remember_header(registered) is None
            r = await _sign_in(c, s, key)
    assert r.status_code == 200, r.text
    assert _remember(r)


async def test_renewing_an_access_token_sets_no_cookie(
    client: AsyncClient, org_in_db: m.Organization
) -> None:
    setup = await _setup_admin(client)
    r = await client.post("/api/v1/auth/session/renew", headers=_auth(setup.json()["token"]))
    assert r.status_code == 200, r.text
    assert _remember_header(r) is None


async def test_an_agent_token_cannot_reach_a_minting_route(
    client: AsyncClient, org_in_db: m.Organization
) -> None:
    await _setup_admin(client)
    agent = get_identity_provider().mint(
        tenant_id=ACME_TENANT_ID,
        subject="admin@example.com",
        role=MEMBER_ROLE,
        kind="agent",
        scopes=["totp:challenge"],
    )
    r = await client.post("/api/v1/auth/totp/verify", json={"code": "123456"}, headers=_auth(agent))
    assert r.status_code in (401, 403)
    assert _remember_header(r) is None


# --- refresh: rotate -------------------------------------------------------------


async def test_refresh_rotates_and_mints_a_session_like_a_sign_in(
    client: AsyncClient, org_in_db: m.Organization, app_session: AppSessionFactory
) -> None:
    setup = await _setup_admin(client)
    raw = _remember(setup)

    r = await _refresh(client, raw)
    assert r.status_code == 200, r.text
    token = r.json()["token"]
    claims = _claims(token)
    assert claims["sub"] == "admin@example.com"
    assert claims["tenant_id"] == str(ACME_TENANT_ID)
    # The role claim is what a password login gets today, never one stored.
    assert claims["role"] == MEMBER_ROLE
    assert claims["kind"] == "operator" and claims["scopes"] == []
    async with app_session(ACME_TENANT_ID) as db:
        member = (
            await db.execute(select(m.OrgMember).where(m.OrgMember.subject == "admin@example.com"))
        ).scalar_one()
        assert claims["pwd"] == password_fingerprint(member.password_hash or "")

    rotated = _remember(r)
    assert rotated != raw
    assert _attrs(_remember_header(r) or "")["max-age"] == str(THIRTY_DAYS)
    # The token works as a session.
    me = await client.get("/api/v1/me", headers=_auth(token))
    assert me.status_code == 200, me.text

    # And the rotated cookie refreshes again (sliding).
    again = await _refresh(client, rotated)
    assert again.status_code == 200, again.text


async def test_a_setup_session_refreshes_to_the_member_floor_not_org_admin(
    client: AsyncClient, org_in_db: m.Organization
) -> None:
    """Setup mints its one token with `org_admin`; a remembered device must
    not keep that claim alive for weeks. It refreshes to MEMBER_ROLE."""
    setup = await _setup_admin(client)
    assert _claims(setup.json()["token"])["role"] == "org_admin"
    r = await _refresh(client, _remember(setup))
    assert r.status_code == 200, r.text
    assert _claims(r.json()["token"])["role"] == MEMBER_ROLE


async def test_an_admin_by_role_id_keeps_admin_rights_after_a_refresh(
    client: AsyncClient, org_in_db: m.Organization, app_session: AppSessionFactory
) -> None:
    """Admin rights come from the assigned `role_id`, which overrides the
    claim on every request -- so the floor claim costs the admin nothing."""
    setup = await _setup_admin(client)
    async with app_session(ACME_TENANT_ID) as db:
        role_id = (
            await db.execute(
                select(m.OrgMember.role_id).where(m.OrgMember.subject == "admin@example.com")
            )
        ).scalar_one()
    assert role_id is not None  # setup persists the admin's role
    r = await _refresh(client, _remember(setup))
    token = r.json()["token"]
    assert _claims(token)["role"] == MEMBER_ROLE
    client.cookies.clear()
    members = await client.get("/api/v1/members", headers=_auth(token))
    assert members.status_code == 200, members.text


async def test_a_member_without_a_role_id_refreshes_to_no_permissions(
    client: AsyncClient, org_in_db: m.Organization, db_session: AsyncSession
) -> None:
    await _setup_admin(client)
    await _add_member(db_session, "bea@example.com")
    r = await _refresh(client, _remember(await _login(client, "bea@example.com")))
    token = r.json()["token"]
    client.cookies.clear()
    assert (await client.get("/api/v1/members", headers=_auth(token))).status_code == 403


async def test_refresh_without_a_cookie_is_refused(
    client: AsyncClient, org_in_db: m.Organization
) -> None:
    r = await _refresh(client, None)
    assert r.status_code == 401


async def test_an_unknown_cookie_is_refused(client: AsyncClient, org_in_db: m.Organization) -> None:
    r = await _refresh(client, "not-a-real-token")
    assert r.status_code == 401
    assert _cleared(r)


async def test_a_bearer_alone_does_not_refresh(
    client: AsyncClient, org_in_db: m.Organization
) -> None:
    setup = await _setup_admin(client)
    r = await _post(client, REFRESH, None, {**CSRF, **_auth(setup.json()["token"])})
    assert r.status_code == 401


# --- refresh: reuse, concurrency, expiry -------------------------------------------


async def test_a_reused_cookie_revokes_the_whole_family(
    client: AsyncClient, org_in_db: m.Organization, app_session: AppSessionFactory
) -> None:
    raw = _remember(await _setup_admin(client))
    first = await _refresh(client, raw)
    successor = _remember(first)
    # Past the grace: the old cookie coming back means somebody copied it.
    async with app_session(ACME_TENANT_ID) as db:
        await db.execute(
            update(m.MemberSession)
            .where(m.MemberSession.rotated_at.is_not(None))
            .values(rotated_at=dt.datetime.now(tz=dt.UTC) - dt.timedelta(seconds=31))
        )
    stolen = await _refresh(client, raw)
    assert stolen.status_code == 401
    assert _cleared(stolen)
    # The real device is signed out too: the family is gone.
    assert (await _refresh(client, successor)).status_code == 401


async def test_two_tabs_refreshing_at_once_both_stay_signed_in(
    client: AsyncClient, org_in_db: m.Organization
) -> None:
    raw = _remember(await _setup_admin(client))
    a, b = await asyncio.gather(_refresh(client, raw), _refresh(client, raw))
    assert a.status_code == 200, a.text
    assert b.status_code == 200, b.text
    # Both get the same successor, so the browser keeps one valid cookie.
    assert _remember(a) == _remember(b)
    assert (await _refresh(client, _remember(a))).status_code == 200


async def test_the_predecessor_inside_the_grace_gets_the_same_successor(
    client: AsyncClient, org_in_db: m.Organization
) -> None:
    raw = _remember(await _setup_admin(client))
    first = await _refresh(client, raw)
    late = await _refresh(client, raw)
    assert late.status_code == 200, late.text
    assert _remember(late) == _remember(first)
    assert (await _refresh(client, _remember(first))).status_code == 200


async def test_a_family_with_any_revoked_link_is_refused(
    client: AsyncClient, org_in_db: m.Organization, app_session: AppSessionFactory
) -> None:
    """A successor minted beside a revocation must not keep the family alive:
    the presented token is live, but an older link was revoked."""
    raw = _remember(await _setup_admin(client))
    successor = _remember(await _refresh(client, raw))
    async with app_session(ACME_TENANT_ID) as db:
        await db.execute(
            update(m.MemberSession)
            .where(m.MemberSession.token_hash == hashlib.sha256(raw.encode()).hexdigest())
            .values(revoked_at=dt.datetime.now(tz=dt.UTC))
        )
    r = await _refresh(client, successor)
    assert r.status_code == 401
    assert _cleared(r)


async def test_refused_refreshes_and_sign_out_everywhere_at_once_do_not_deadlock(
    client: AsyncClient, org_in_db: m.Organization, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Each refresh is refused by the gate and revokes its own family while
    `revoke_all` revokes them all: every family has older (rotated) links,
    which is what deadlocked row-by-row locking."""
    import oc8.api.v1.auth as auth_api
    from oc8.auth.totp_gate import TotpGateOutcome
    from oc8.auth.totp_gate import second_factor_gate as real_gate

    await _setup_admin(client)
    for _ in range(3):
        cookies = []
        for _ in range(3):
            raw = _remember(await _login(client, "admin@example.com"))
            for _ in range(2):  # older links in every family
                raw = _remember(await _refresh(client, raw))
            cookies.append(raw)
        bearer = (await _login(client, "admin@example.com")).json()["token"]

        async def enrolment_due(db: object, *, member_id: uuid.UUID) -> TotpGateOutcome:
            return TotpGateOutcome(full_session_ok=False, requires_totp_enrollment=True)

        monkeypatch.setattr(auth_api, "second_factor_gate", enrolment_due)

        results = await asyncio.gather(
            *(_refresh(client, raw) for raw in cookies),
            client.post(REVOKE_ALL, headers=_auth(bearer)),
            client.post(REVOKE_ALL, headers=_auth(bearer)),
        )
        monkeypatch.setattr(auth_api, "second_factor_gate", real_gate)
        *refreshes, everywhere, again = results
        assert [r.status_code for r in refreshes] == [401, 401, 401]
        assert everywhere.status_code == 204, everywhere.text
        assert again.status_code == 204, again.text


async def test_an_expired_cookie_is_refused(
    client: AsyncClient, org_in_db: m.Organization, app_session: AppSessionFactory
) -> None:
    raw = _remember(await _setup_admin(client))
    async with app_session(ACME_TENANT_ID) as db:
        await db.execute(
            update(m.MemberSession).values(
                expires_at=dt.datetime.now(tz=dt.UTC) - dt.timedelta(seconds=1)
            )
        )
    r = await _refresh(client, raw)
    assert r.status_code == 401
    assert _cleared(r)


# --- refresh: the sign-in rules still apply ----------------------------------------


async def test_a_password_changed_behind_the_cookie_is_refused(
    client: AsyncClient, org_in_db: m.Organization, app_session: AppSessionFactory
) -> None:
    raw = _remember(await _setup_admin(client))
    async with app_session(ACME_TENANT_ID) as db:
        await db.execute(
            update(m.OrgMember)
            .where(m.OrgMember.subject == "admin@example.com")
            .values(password_hash="$argon2id$v=19$m=65536,t=3,p=4$c2FsdA$b3RoZXI")
        )
    r = await _refresh(client, raw)
    assert r.status_code == 401
    rows = await _rows(app_session)
    assert rows and all(x.revoked_at is not None for x in rows)


async def test_a_two_factor_enrolment_now_due_is_refused(
    client: AsyncClient, org_in_db: m.Organization, app_session: AppSessionFactory
) -> None:
    raw = _remember(await _setup_admin(client))
    async with app_session(ACME_TENANT_ID) as db:
        await db.execute(
            update(m.OrgMember)
            .where(m.OrgMember.subject == "admin@example.com")
            .values(totp_grace_started_at=dt.datetime.now(tz=dt.UTC) - dt.timedelta(days=30))
        )
    r = await _refresh(client, raw)
    assert r.status_code == 401
    assert all(x.revoked_at is not None for x in await _rows(app_session))


async def test_a_member_with_a_second_factor_still_refreshes_without_a_code(
    client: AsyncClient, org_in_db: m.Organization
) -> None:
    """The cookie came from a sign-in that passed the second factor; a
    refresh is that session continuing, as `renew` is."""
    setup = await _setup_admin(client)
    secret = await _enrol_totp(client, setup.json()["token"])
    challenge = await _login(client, "admin@example.com")
    verified = await client.post(
        "/api/v1/auth/totp/verify",
        json={"code": pyotp.TOTP(secret).now()},
        headers=_auth(challenge.json()["token"]),
    )
    r = await _refresh(client, _remember(verified))
    assert r.status_code == 200, r.text
    assert _claims(r.json()["token"])["scopes"] == []


async def _set_policy(app_session: AppSessionFactory, policy: dict[str, Any] | None) -> None:
    async with app_session(ACME_TENANT_ID) as db:
        org = await db.get(m.Organization, ACME_TENANT_ID)
        assert org is not None
        settings = {k: v for k, v in org.settings.items() if k != "two_factor"}
        if policy is not None:
            settings["two_factor"] = policy
        org.settings = settings


async def test_a_password_only_device_signs_in_again_once_the_member_enrols_a_factor(
    client: AsyncClient,
    org_in_db: m.Organization,
    db_session: AsyncSession,
    app_session: AppSessionFactory,
) -> None:
    await _setup_admin(client)
    await _add_member(db_session, "bea@example.com")
    login = await _login(client, "bea@example.com")
    raw = _remember(login)
    assert all(x.second_factor_at is None for x in await _rows(app_session, "bea@example.com"))
    await _enrol_totp(client, login.json()["token"])
    r = await _refresh(client, raw)
    assert r.status_code == 401
    assert _cleared(r)
    assert all(x.revoked_at is not None for x in await _rows(app_session, "bea@example.com"))


async def test_a_password_only_device_signs_in_again_once_the_policy_demands_a_code(
    client: AsyncClient, org_in_db: m.Organization, app_session: AppSessionFactory
) -> None:
    setup = await _setup_admin(client)
    await _enrol_totp(client, setup.json()["token"])
    await _set_policy(app_session, {"requirement": "off", "methods": ["totp"], "grace_days": 7})
    login = await _login(client, "admin@example.com")
    assert login.json()["principal"]["scopes"] == []  # policy off: no challenge
    still_off = await _refresh(client, _remember(login))
    assert still_off.status_code == 200, still_off.text
    await _set_policy(app_session, None)  # back to the default: an enrolled member owes a code
    r = await _refresh(client, _remember(still_off))
    assert r.status_code == 401


async def test_the_setup_cookie_signs_in_again_once_a_factor_is_enrolled(
    client: AsyncClient, org_in_db: m.Organization
) -> None:
    setup = await _setup_admin(client)
    raw = _remember(setup)
    await _enrol_totp(client, setup.json()["token"])
    assert (await _refresh(client, raw)).status_code == 401


async def test_a_device_that_gave_the_code_is_marked_and_keeps_refreshing(
    client: AsyncClient, org_in_db: m.Organization, app_session: AppSessionFactory
) -> None:
    setup = await _setup_admin(client)
    secret = await _enrol_totp(client, setup.json()["token"])
    challenge = await _login(client, "admin@example.com")
    verified = await client.post(
        "/api/v1/auth/totp/verify",
        json={"code": pyotp.TOTP(secret).now()},
        headers=_auth(challenge.json()["token"]),
    )
    raw = _remember(verified)
    first = await _refresh(client, raw)
    assert first.status_code == 200, first.text
    again = await _refresh(client, _remember(first))
    assert again.status_code == 200, again.text
    rows = await _rows(app_session)
    family = next(
        x.family_id for x in rows if x.token_hash == hashlib.sha256(raw.encode()).hexdigest()
    )
    chain = [x for x in rows if x.family_id == family]
    assert len(chain) == 3 and all(x.second_factor_at is not None for x in chain)


async def test_a_failed_cookie_issue_does_not_fail_a_second_factor_sign_in(
    client: AsyncClient, org_in_db: m.Organization, monkeypatch: pytest.MonkeyPatch
) -> None:
    from oc8.auth import remember

    setup = await _setup_admin(client)
    secret = await _enrol_totp(client, setup.json()["token"])
    challenge = await _login(client, "admin@example.com")

    async def broken(*args: Any, **kwargs: Any) -> str:
        raise RuntimeError("database went away")

    monkeypatch.setattr(remember, "issue", broken)
    client.cookies.clear()
    verified = await client.post(
        "/api/v1/auth/totp/verify",
        json={"code": pyotp.TOTP(secret).now()},
        headers=_auth(challenge.json()["token"]),
    )
    assert verified.status_code == 200, verified.text
    assert verified.json()["principal"]["scopes"] == []
    header = _remember_header(verified)
    assert header is None or _cleared(verified)


# --- refresh: CSRF ---------------------------------------------------------------


async def test_refresh_without_the_custom_header_is_refused(
    client: AsyncClient, org_in_db: m.Organization
) -> None:
    raw = _remember(await _setup_admin(client))
    r = await _refresh(client, raw, headers={"Origin": "http://test"})
    assert r.status_code == 403
    assert (await _refresh(client, raw)).status_code == 200  # not spent


async def test_refresh_from_a_foreign_origin_is_refused(
    client: AsyncClient, org_in_db: m.Organization
) -> None:
    raw = _remember(await _setup_admin(client))
    r = await _refresh(client, raw, headers={"X-OC8-Auth": "1", "Origin": "https://evil.example"})
    assert r.status_code == 403
    r = await _refresh(client, raw, headers={"X-OC8-Auth": "1"})
    assert r.status_code == 403
    assert (await _refresh(client, raw)).status_code == 200


async def test_a_malformed_allowed_origin_does_not_break_the_refresh(
    client: AsyncClient, org_in_db: m.Organization, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A configured origin `urlsplit` cannot read (an unclosed `[`) is
    skipped, not a 500 on every refresh, which signed every device out."""
    raw = _remember(await _setup_admin(client))
    monkeypatch.setattr(get_settings(), "cors_origins", "https://[oc8.example,http://ok.example")
    monkeypatch.setattr(get_settings(), "frontend_base_url", "http://[broken")
    r = await _refresh(client, raw)
    assert r.status_code == 200, r.text


async def test_a_malformed_origin_header_is_refused_not_a_server_error(
    client: AsyncClient, org_in_db: m.Organization
) -> None:
    raw = _remember(await _setup_admin(client))
    r = await _refresh(client, raw, headers={"X-OC8-Auth": "1", "Origin": "http://[test"})
    assert r.status_code == 403
    assert (await _refresh(client, raw)).status_code == 200  # not spent


async def test_sign_out_needs_the_csrf_proof_too(
    client: AsyncClient, org_in_db: m.Organization
) -> None:
    raw = _remember(await _setup_admin(client))
    r = await _post(client, SIGN_OUT, raw, {"X-OC8-Auth": "1", "Origin": "https://evil.example"})
    assert r.status_code == 403
    assert (await _refresh(client, raw)).status_code == 200


# --- revocation ----------------------------------------------------------------


async def test_sign_out_revokes_this_device(client: AsyncClient, org_in_db: m.Organization) -> None:
    await _setup_admin(client)
    this_device = _remember(await _login(client, "admin@example.com"))
    other_device = _remember(await _login(client, "admin@example.com"))
    r = await _post(client, SIGN_OUT, this_device)
    assert r.status_code == 204, r.text
    assert _cleared(r)
    assert (await _refresh(client, this_device)).status_code == 401
    assert (await _refresh(client, other_device)).status_code == 200


async def test_legacy_logout_revokes_this_device_and_clears_the_cookie(
    client: AsyncClient, org_in_db: m.Organization
) -> None:
    await _setup_admin(client)
    this_device = _remember(await _login(client, "admin@example.com"))
    other_device = _remember(await _login(client, "admin@example.com"))
    r = await _post(client, "/api/v1/auth/logout", this_device)
    assert r.status_code == 204, r.text
    assert _cleared(r)
    assert (await _refresh(client, this_device)).status_code == 401
    assert (await _refresh(client, other_device)).status_code == 200
    # Without a cookie it is still the no-op it was, and still clears.
    r = await _post(client, "/api/v1/auth/logout", None)
    assert r.status_code == 204
    assert _cleared(r)


async def test_sign_out_without_a_cookie_still_clears(
    client: AsyncClient, org_in_db: m.Organization
) -> None:
    r = await _post(client, SIGN_OUT, None)
    assert r.status_code == 204
    assert _cleared(r)


async def test_sign_out_everywhere_revokes_every_device(
    client: AsyncClient, org_in_db: m.Organization
) -> None:
    await _setup_admin(client)
    first = await _login(client, "admin@example.com")
    second = _remember(await _login(client, "admin@example.com"))
    client.cookies.clear()
    r = await client.post(REVOKE_ALL, headers=_auth(first.json()["token"]))
    assert r.status_code == 204, r.text
    assert _cleared(r)
    assert (await _refresh(client, _remember(first))).status_code == 401
    assert (await _refresh(client, second)).status_code == 401


async def test_sign_out_everywhere_needs_a_full_session(
    client: AsyncClient, org_in_db: m.Organization
) -> None:
    setup = await _setup_admin(client)
    await _enrol_totp(client, setup.json()["token"])
    challenge = await _login(client, "admin@example.com")
    client.cookies.clear()
    assert (await client.post(REVOKE_ALL)).status_code == 401
    r = await client.post(REVOKE_ALL, headers=_auth(challenge.json()["token"]))
    assert r.status_code == 403


async def test_sign_out_everywhere_leaves_other_members_signed_in(
    client: AsyncClient, org_in_db: m.Organization, db_session: AsyncSession
) -> None:
    setup = await _setup_admin(client)
    await _add_member(db_session, "bea@example.com")
    bea = _remember(await _login(client, "bea@example.com"))
    client.cookies.clear()
    await client.post(REVOKE_ALL, headers=_auth(setup.json()["token"]))
    assert (await _refresh(client, bea)).status_code == 200


async def test_changing_the_password_revokes_every_device(
    client: AsyncClient, org_in_db: m.Organization
) -> None:
    await _setup_admin(client)
    login = await _login(client, "admin@example.com")
    raw = _remember(login)
    r = await client.put(
        "/api/v1/auth/me/password",
        json={"currentPassword": PASSWORD, "newPassword": "AnotherPassword456!"},
        headers=_auth(login.json()["token"]),
    )
    assert r.status_code == 204, r.text
    assert (await _refresh(client, raw)).status_code == 401


async def test_resetting_the_password_by_link_revokes_every_device(
    client: AsyncClient, org_in_db: m.Organization, app_session: AppSessionFactory
) -> None:
    await _setup_admin(client)
    raw = _remember(await _login(client, "admin@example.com"))
    async with app_session(ACME_TENANT_ID) as db:
        member = (
            await db.execute(select(m.OrgMember).where(m.OrgMember.subject == "admin@example.com"))
        ).scalar_one()
        db.add(
            m.AccountVerificationToken(
                tenant_id=ACME_TENANT_ID,
                member_id=member.id,
                purpose="password_reset",
                token_hash=hashlib.sha256(b"reset-abc").hexdigest(),
                expires_at=dt.datetime.now(tz=dt.UTC) + dt.timedelta(hours=1),
            )
        )
    r = await client.post(
        "/api/v1/auth/password/reset",
        json={"token": "reset-abc", "newPassword": "brand-new-password"},
    )
    assert r.status_code == 204, r.text
    assert all(x.revoked_at is not None for x in await _rows(app_session))
    assert (await _refresh(client, raw)).status_code == 401


async def _member_and_admin(
    client: AsyncClient, db_session: AsyncSession
) -> tuple[str, uuid.UUID, str]:
    setup = await _setup_admin(client)
    member_id = await _add_member(db_session, "bea@example.com")
    raw = _remember(await _login(client, "bea@example.com"))
    return setup.json()["token"], member_id, raw


async def test_an_administrator_setting_the_password_revokes_every_device(
    client: AsyncClient, org_in_db: m.Organization, db_session: AsyncSession
) -> None:
    admin, member_id, raw = await _member_and_admin(client, db_session)
    r = await client.put(
        f"/api/v1/members/{member_id}/password",
        json={"password": "AnotherPassword456!"},
        headers=_auth(admin),
    )
    assert r.status_code == 204, r.text
    assert (await _refresh(client, raw)).status_code == 401


async def test_removing_a_member_revokes_every_device(
    client: AsyncClient,
    org_in_db: m.Organization,
    db_session: AsyncSession,
    app_session: AppSessionFactory,
) -> None:
    admin, member_id, raw = await _member_and_admin(client, db_session)
    r = await client.delete(f"/api/v1/members/{member_id}", headers=_auth(admin))
    assert r.status_code in (200, 204), r.text
    async with app_session(ACME_TENANT_ID) as db:
        rows = list(
            (
                await db.execute(
                    select(m.MemberSession).where(m.MemberSession.member_id == member_id)
                )
            ).scalars()
        )
    assert rows and all(x.revoked_at is not None for x in rows)
    assert (await _refresh(client, raw)).status_code == 401


async def test_a_removed_member_cannot_refresh_even_without_the_hook(
    client: AsyncClient,
    org_in_db: m.Organization,
    db_session: AsyncSession,
    app_session: AppSessionFactory,
) -> None:
    _, member_id, raw = await _member_and_admin(client, db_session)
    async with app_session(ACME_TENANT_ID) as db:
        await db.execute(
            update(m.OrgMember)
            .where(m.OrgMember.id == member_id)
            .values(deleted_at=dt.datetime.now(tz=dt.UTC))
        )
    assert (await _refresh(client, raw)).status_code == 401


async def test_resetting_a_members_second_factor_revokes_every_device(
    client: AsyncClient, org_in_db: m.Organization, db_session: AsyncSession
) -> None:
    admin, member_id, raw = await _member_and_admin(client, db_session)
    r = await client.post(f"/api/v1/members/{member_id}/two-factor/reset", headers=_auth(admin))
    assert r.status_code == 204, r.text
    assert (await _refresh(client, raw)).status_code == 401


# --- editions and the setting ---------------------------------------------------


async def test_zero_days_turns_the_feature_off(
    client: AsyncClient, org_in_db: m.Organization, monkeypatch: pytest.MonkeyPatch
) -> None:
    raw = _remember(await _setup_admin(client))
    monkeypatch.setattr(get_settings(), "remember_session_days", 0)
    login = await _login(client, "admin@example.com")
    assert _remember_header(login) is None
    assert (await _refresh(client, raw)).status_code == 404


async def test_another_identity_provider_gets_no_cookie_and_no_refresh(
    client: AsyncClient, org_in_db: m.Organization, other_provider: None
) -> None:
    r = await _refresh(client, "anything")
    assert r.status_code == 404
    client.cookies.clear()
    assert (await client.post(REVOKE_ALL, headers=_auth("x"))).status_code in (401, 404)


async def test_the_cookie_path_covers_the_session_routes() -> None:
    from oc8.api.v1.auth import router

    # The auth router is mounted under /api/v1 (oc8.main).
    paths = {"/api/v1" + getattr(route, "path", "") for route in router.routes}
    assert REFRESH in paths and SIGN_OUT in paths
    assert REFRESH.startswith(COOKIE_PATH + "/") and SIGN_OUT.startswith(COOKIE_PATH + "/")


# --- the revocation epoch: an open device ends too ------------------------------

RENEW = "/api/v1/auth/session/renew"


async def test_an_open_device_cannot_renew_after_sign_out_everywhere(
    client: AsyncClient, org_in_db: m.Organization
) -> None:
    await _setup_admin(client)
    device_a = await _login(client, "admin@example.com")
    device_b = await _login(client, "admin@example.com")
    assert (await client.post(RENEW, headers=_auth(device_b.json()["token"]))).status_code == 200
    r = await client.post(REVOKE_ALL, headers=_auth(device_a.json()["token"]))
    assert r.status_code == 204, r.text
    renewed = await client.post(RENEW, headers=_auth(device_b.json()["token"]))
    assert renewed.status_code == 401, renewed.text
    assert (await client.post(RENEW, headers=_auth(device_a.json()["token"]))).status_code == 401


async def test_a_refresh_is_refused_after_the_epoch_even_if_the_family_missed_the_revoke(
    client: AsyncClient, org_in_db: m.Organization, app_session: AppSessionFactory
) -> None:
    """Belt and braces: a family the revocation did not reach (here: the
    revoke is undone by hand) is still refused by the epoch."""
    await _setup_admin(client)
    login = await _login(client, "admin@example.com")
    raw = _remember(login)
    client.cookies.clear()
    await client.post(REVOKE_ALL, headers=_auth(login.json()["token"]))
    async with app_session(ACME_TENANT_ID) as db:
        await db.execute(update(m.MemberSession).values(revoked_at=None))
    r = await _refresh(client, raw)
    assert r.status_code == 401
    assert _cleared(r)
    # Its own family is revoked now (the refresh did it); the setup's was not touched.
    assert any(x.revoked_at is not None for x in await _rows(app_session))


async def test_a_refresh_is_refused_after_sign_out_everywhere(
    client: AsyncClient, org_in_db: m.Organization
) -> None:
    await _setup_admin(client)
    login = await _login(client, "admin@example.com")
    raw = _remember(login)
    client.cookies.clear()
    await client.post(REVOKE_ALL, headers=_auth(login.json()["token"]))
    assert (await _refresh(client, raw)).status_code == 401


async def test_a_new_sign_in_after_sign_out_everywhere_works(
    client: AsyncClient, org_in_db: m.Organization
) -> None:
    await _setup_admin(client)
    old = await _login(client, "admin@example.com")
    client.cookies.clear()
    await client.post(REVOKE_ALL, headers=_auth(old.json()["token"]))
    await asyncio.sleep(1.1)  # tokens carry whole seconds; the epoch has them in full
    fresh = await _login(client, "admin@example.com")
    token = fresh.json()["token"]
    assert (await client.post(RENEW, headers=_auth(token))).status_code == 200
    assert (await _refresh(client, _remember(fresh))).status_code == 200
    assert (await client.post(RENEW, headers=_auth(old.json()["token"]))).status_code == 401


async def test_a_password_change_on_one_device_ends_the_other_devices_renewal(
    client: AsyncClient, org_in_db: m.Organization, app_session: AppSessionFactory
) -> None:
    await _setup_admin(client)
    device_a = await _login(client, "admin@example.com")
    device_b = await _login(client, "admin@example.com")
    r = await client.put(
        "/api/v1/auth/me/password",
        json={"currentPassword": PASSWORD, "newPassword": "AnotherPassword456!"},
        headers=_auth(device_a.json()["token"]),
    )
    assert r.status_code == 204, r.text
    assert (await client.post(RENEW, headers=_auth(device_b.json()["token"]))).status_code == 401
    async with app_session(ACME_TENANT_ID) as db:
        epoch = (
            await db.execute(
                select(m.OrgMember.sessions_revoked_at).where(
                    m.OrgMember.subject == "admin@example.com"
                )
            )
        ).scalar_one()
    assert epoch is not None


async def test_an_existing_access_token_still_works_until_it_expires(
    client: AsyncClient, org_in_db: m.Organization
) -> None:
    """Pins the documented limit: the epoch is checked at renewal and refresh,
    not on every request, so a token already issued works until its expiry."""
    await _setup_admin(client)
    login = await _login(client, "admin@example.com")
    token = login.json()["token"]
    await client.post(REVOKE_ALL, headers=_auth(token))
    assert (await client.get("/api/v1/me", headers=_auth(token))).status_code == 200


# --- /auth/config: rememberSessions ----------------------------------------------


async def test_config_says_whether_sessions_are_remembered(
    client: AsyncClient, org_in_db: m.Organization, monkeypatch: pytest.MonkeyPatch
) -> None:
    on = await client.get("/api/v1/auth/config")
    assert on.json()["rememberSessions"] is True
    monkeypatch.setattr(get_settings(), "remember_session_days", 0)
    off = await client.get("/api/v1/auth/config")
    assert off.json()["rememberSessions"] is False


async def test_config_says_no_for_another_identity_provider(
    client: AsyncClient, org_in_db: m.Organization, other_provider: None
) -> None:
    r = await client.get("/api/v1/auth/config")
    assert r.json()["rememberSessions"] is False


# --- enrolling a factor keeps the enrolling device signed in ------------------------


async def test_the_enrolling_device_keeps_its_session_and_others_do_not(
    client: AsyncClient,
    org_in_db: m.Organization,
    db_session: AsyncSession,
    app_session: AppSessionFactory,
) -> None:
    await _setup_admin(client)
    await _add_member(db_session, "bea@example.com")
    device_a = await _login(client, "bea@example.com")
    device_b = await _login(client, "bea@example.com")
    raw_a, raw_b = _remember(device_a), _remember(device_b)
    token = device_a.json()["token"]
    secret = (await client.post("/api/v1/auth/totp/enroll", headers=_auth(token))).json()["secret"]
    client.cookies.clear()
    confirm = await client.post(
        "/api/v1/auth/totp/confirm",
        json={"secret": secret, "code": pyotp.TOTP(secret).now()},
        headers={**_auth(token), "Cookie": f"{COOKIE}={raw_a}"},
    )
    assert confirm.status_code == 200, confirm.text
    client.cookies.clear()
    kept = await _refresh(client, raw_a)
    assert kept.status_code == 200, kept.text
    assert (await _refresh(client, _remember(kept))).status_code == 200
    assert (await _refresh(client, raw_b)).status_code == 401


async def test_a_cookie_of_another_member_marks_nothing(
    client: AsyncClient, org_in_db: m.Organization, db_session: AsyncSession
) -> None:
    setup = await _setup_admin(client)
    admin_cookie = _remember(setup)
    await _add_member(db_session, "bea@example.com")
    bea = await _login(client, "bea@example.com")
    token = bea.json()["token"]
    secret = (await client.post("/api/v1/auth/totp/enroll", headers=_auth(token))).json()["secret"]
    client.cookies.clear()
    await client.post(
        "/api/v1/auth/totp/confirm",
        json={"secret": secret, "code": pyotp.TOTP(secret).now()},
        headers={**_auth(token), "Cookie": f"{COOKIE}={admin_cookie}"},
    )
    # The admin has no second factor: their device still refreshes, and it was
    # never marked as having proven one.
    assert (await _refresh(client, admin_cookie)).status_code == 200


# --- whose token it is ----------------------------------------------------------


async def test_every_token_of_a_sign_in_names_the_member_by_id(
    client: AsyncClient, app_session: AppSessionFactory, org_in_db: m.Organization
) -> None:
    setup = await _setup_admin(client)
    first = setup.json()["token"]
    renewed = await client.post("/api/v1/auth/session/renew", headers=_auth(first))
    refreshed = await _refresh(client, _remember(setup))
    login = await _login(client, "admin@example.com")
    secret = await _enrol_totp(client, first)
    challenge = await _login(client, "admin@example.com")
    verified = await client.post(
        "/api/v1/auth/totp/verify",
        json={"code": pyotp.TOTP(secret).now()},
        headers=_auth(challenge.json()["token"]),
    )
    member = setup.json()["memberId"]
    async with app_session(ACME_TENANT_ID) as db:
        await db.execute(delete(m.TotpCredential))
        await db.execute(
            update(m.OrgMember)
            .where(m.OrgMember.id == uuid.UUID(member))
            .values(totp_grace_started_at=dt.datetime.now(tz=dt.UTC) - dt.timedelta(days=30))
        )
    enrol = await _login(client, "admin@example.com")
    assert enrol.json()["requiresTotpEnrollment"] is True
    for answer in (setup, renewed, refreshed, login, challenge, verified, enrol):
        assert answer.is_success, answer.text
        assert _claims(answer.json()["token"])["member"] == member, answer.request.url.path


async def test_an_administrator_changing_the_address_ends_the_remembered_devices(
    client: AsyncClient, db_session: AsyncSession, org_in_db: m.Organization
) -> None:
    admin = (await _setup_admin(client)).json()["token"]
    ada = await _add_member(db_session, "ada@example.com")
    device = await _login(client, "ada@example.com")
    renamed = await client.put(
        f"/api/v1/members/{ada}/subject", json={"subject": "ada@new.io"}, headers=_auth(admin)
    )
    assert renamed.status_code == 200, renamed.text
    assert (await _refresh(client, _remember(device))).status_code == 401
    await asyncio.sleep(1.1)  # as in `test_a_new_sign_in_after_sign_out_everywhere_works`
    again = await _login(client, "ada@new.io")
    assert (await _refresh(client, _remember(again))).status_code == 200


@pytest.mark.parametrize("by", ["profile", "members"])
async def test_changing_the_own_address_keeps_the_remembered_devices(
    client: AsyncClient, org_in_db: m.Organization, by: str
) -> None:
    setup = await _setup_admin(client)
    old = _auth(setup.json()["token"])
    member = setup.json()["memberId"]
    if by == "profile":
        said = {"currentPassword": PASSWORD, "newEmail": "me@new.io"}
        changed = await client.put("/api/v1/auth/me/email", json=said, headers=old)
    else:
        path = f"/api/v1/members/{member}/subject"
        changed = await client.put(path, json={"subject": "me@new.io"}, headers=old)
    assert changed.status_code == 200, changed.text
    assert (await client.get("/api/v1/me", headers=old)).status_code == 401
    refreshed = await _refresh(client, _remember(setup))
    assert refreshed.status_code == 200, refreshed.text
    claims = _claims(refreshed.json()["token"])
    assert (claims["sub"], claims["member"]) == ("me@new.io", member)
    assert (await client.get("/api/v1/me", headers=_auth(refreshed.json()["token"]))).is_success

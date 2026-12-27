from __future__ import annotations

import asyncio
import base64
import contextlib
import json
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from typing import Any

import asyncpg
import httpx
import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from oc8 import models as m
from oc8.config import get_settings
from oc8.connections.revoke import revoke_oauth_connection
from oc8.db import engine as engine_module
from oc8.db.session import tenant_session
from oc8.oauth import http as oauth_http
from oc8.oauth.client import ResolvedClient
from oc8.oauth.errors import OAuthBusy, OAuthExchangeFailed, OAuthReauthRequired
from oc8.oauth.openai_chatgpt_params import TOKEN_URL as CHATGPT_TOKEN_URL
from oc8.oauth.provisioning import provision_oauth_connection
from oc8.oauth.tokens import (
    EXPIRY_SKEW_SECONDS,
    TokenResponse,
    access_ref,
    exchange_code,
    extract_chatgpt_account_id,
    get_access_token,
    persist_tokens,
    refresh_ref,
    wait_for_renewals,
)
from oc8.secrets.service import resolve_secret, store_secret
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
    monkeypatch.setattr(config.get_settings(), "google_oauth_client_id", "plat-id", raising=False)
    monkeypatch.setattr(
        config.get_settings(), "google_oauth_client_secret", "plat-sec", raising=False
    )


class _Recorder:
    """Counts token-endpoint hits and serves a scripted response."""

    def __init__(self, body: dict[str, object], status_code: int = 200) -> None:
        self.body = body
        self.status_code = status_code
        self.calls: list[dict[str, str]] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/token"):
            parsed = dict(httpx.QueryParams(request.content.decode()))
            self.calls.append(parsed)
            return httpx.Response(self.status_code, json=self.body)
        if "userinfo" in str(request.url):
            return httpx.Response(200, json={"email": "person@example.com"})
        return httpx.Response(404, json={"error": "unexpected"})


@pytest.fixture
def _transport() -> Iterator[None]:
    yield
    oauth_http.set_transport_override(None)


def _install(rec: _Recorder) -> None:
    oauth_http.set_transport_override(httpx.MockTransport(rec.handler))


async def _make_connection(
    db: AsyncSession, tenant: uuid.UUID, *, expires_in: int, refresh: str | None = "r0"
) -> m.OAuthConnection:
    cid = uuid.uuid4()
    conn = m.OAuthConnection(
        id=cid,
        tenant_id=tenant,
        provider="google",
        account_label=f"{cid}@example.com",
        scopes=["email"],
        access_secret_ref=access_ref(cid),
        refresh_secret_ref=refresh_ref(cid) if refresh else None,
        expires_at=datetime.now(tz=UTC) + timedelta(seconds=expires_in),
        status="active",
        client_source="platform",
    )
    db.add(conn)
    await db.flush()
    await store_secret(db, tenant_id=tenant, name=access_ref(cid), value="at0", kind="oauth_token")
    if refresh:
        await store_secret(
            db, tenant_id=tenant, name=refresh_ref(cid), value=refresh, kind="oauth_token"
        )
    await db.flush()
    return conn


async def test_exchange_code_parses_the_token_response(_transport: None) -> None:
    rec = _Recorder({"access_token": "at1", "refresh_token": "rt1", "expires_in": 3600})
    _install(rec)
    got = await exchange_code(
        provider_id="google",
        client=ResolvedClient(client_id="cid", client_secret="csec", source="platform"),
        code="the-code",
        verifier="the-verifier",
        redirect_uri="https://app.example.com/api/v1/oauth/google/callback",
    )
    assert got.access_token == "at1"
    assert got.refresh_token == "rt1"
    assert got.expires_in == 3600
    sent = rec.calls[0]
    assert sent["grant_type"] == "authorization_code"
    assert sent["code"] == "the-code"
    assert sent["code_verifier"] == "the-verifier"
    assert sent["client_id"] == "cid"


async def test_valid_token_is_returned_without_contacting_the_provider(
    app_session: AppSessionFactory, _transport: None
) -> None:
    rec = _Recorder({"access_token": "should-not-be-used"})
    _install(rec)
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        conn = await _make_connection(db, tenant, expires_in=3600)
        got = await get_access_token(db, tenant_id=tenant, connection_id=conn.id)
        assert got == "at0"
        assert rec.calls == []


async def test_expired_token_triggers_a_refresh_and_persists_the_rotation(
    app_session: AppSessionFactory, _transport: None
) -> None:
    rec = _Recorder({"access_token": "at9", "refresh_token": "rt9", "expires_in": 3600})
    _install(rec)
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        conn = await _make_connection(db, tenant, expires_in=-10)
        got = await get_access_token(db, tenant_id=tenant, connection_id=conn.id)
        assert got == "at9"
        assert rec.calls[0]["grant_type"] == "refresh_token"
        assert rec.calls[0]["refresh_token"] == "r0"
        # rotation persisted
        assert (await resolve_secret(db, tenant_id=tenant, ref=refresh_ref(conn.id))) == "rt9"
        assert (await resolve_secret(db, tenant_id=tenant, ref=access_ref(conn.id))) == "at9"


async def test_token_inside_the_skew_margin_is_refreshed(
    app_session: AppSessionFactory, _transport: None
) -> None:
    rec = _Recorder({"access_token": "atX", "expires_in": 3600})
    _install(rec)
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        conn = await _make_connection(db, tenant, expires_in=EXPIRY_SKEW_SECONDS - 5)
        got = await get_access_token(db, tenant_id=tenant, connection_id=conn.id)
        assert got == "atX"
        assert len(rec.calls) == 1


async def test_invalid_grant_marks_the_connection_needs_reauth(
    app_session: AppSessionFactory, _transport: None
) -> None:
    rec = _Recorder({"error": "invalid_grant"}, status_code=400)
    _install(rec)
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        conn = await _make_connection(db, tenant, expires_in=-10)
        with pytest.raises(OAuthReauthRequired):
            await get_access_token(db, tenant_id=tenant, connection_id=conn.id)
        await db.refresh(conn)
        assert conn.status == "needs_reauth"


async def test_non_active_connection_fails_without_a_provider_call(
    app_session: AppSessionFactory, _transport: None
) -> None:
    rec = _Recorder({"access_token": "nope"})
    _install(rec)
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        conn = await _make_connection(db, tenant, expires_in=-10)
        conn.status = "revoked"
        await db.flush()
        with pytest.raises(OAuthReauthRequired):
            await get_access_token(db, tenant_id=tenant, connection_id=conn.id)
        assert rec.calls == []


async def test_connection_without_a_refresh_token_needs_reauth(
    app_session: AppSessionFactory, _transport: None
) -> None:
    rec = _Recorder({"access_token": "nope"})
    _install(rec)
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        conn = await _make_connection(db, tenant, expires_in=-10, refresh=None)
        with pytest.raises(OAuthReauthRequired):
            await get_access_token(db, tenant_id=tenant, connection_id=conn.id)
        assert rec.calls == []


async def test_concurrent_refreshes_are_serialized(
    app_session: AppSessionFactory, _transport: None
) -> None:
    # The crux of the design: two syncs on one connection must not both
    # refresh, because the provider rotates the refresh token and the second
    # write would invalidate the first.
    rec = _Recorder({"access_token": "atC", "refresh_token": "rtC", "expires_in": 3600})
    _install(rec)
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        conn = await _make_connection(db, tenant, expires_in=-10)
        conn_id = conn.id
        await db.commit()

    async def _one() -> str:
        async with app_session(tenant) as db:
            token = await get_access_token(db, tenant_id=tenant, connection_id=conn_id)
            await db.commit()
            return token

    # asyncio.gather's typeshed overload for two fixed args returns
    # tuple[str, str]; the runtime object is a list. `list(...)` reconciles
    # the static type with the actual value being compared below.
    results = list(await asyncio.gather(_one(), _one()))
    assert results == ["atC", "atC"]
    assert len(rec.calls) == 1, f"expected one refresh, got {len(rec.calls)}"


# ------------------------------------------------- a refresh is stored on its own


_ROTATED: dict[str, object] = {
    "access_token": "at9",
    "refresh_token": "rt9",
    "expires_in": 3600,
}


async def _stored(app_session: AppSessionFactory, tenant: uuid.UUID, **fields: Any) -> uuid.UUID:
    async with app_session(tenant) as db:
        return (await _make_connection(db, tenant, **{"expires_in": -10, **fields})).id


async def test_a_rotated_refresh_token_outlives_the_callers_rollback(
    app_session: AppSessionFactory, _transport: None
) -> None:
    _install(_Recorder(_ROTATED))
    tenant = uuid.uuid4()
    conn_id = await _stored(app_session, tenant)
    async with app_session(tenant) as db:
        held = await db.get_one(m.OAuthConnection, conn_id)
        assert await get_access_token(db, tenant_id=tenant, connection_id=conn_id) == "at9"
        # The caller's object says what is stored now.
        assert held.expires_at is not None and held.expires_at > datetime.now(tz=UTC)
        await db.rollback()
    async with app_session(tenant) as db:
        assert await resolve_secret(db, tenant_id=tenant, ref=refresh_ref(conn_id)) == "rt9"
        assert await resolve_secret(db, tenant_id=tenant, ref=access_ref(conn_id)) == "at9"


async def test_needs_reauth_outlives_the_callers_rollback(
    app_session: AppSessionFactory, _transport: None
) -> None:
    _install(_Recorder({"error": "invalid_grant"}, status_code=400))
    tenant = uuid.uuid4()
    conn_id = await _stored(app_session, tenant)
    async with app_session(tenant) as db:
        held = await db.get_one(m.OAuthConnection, conn_id)
        with pytest.raises(OAuthReauthRequired):
            await get_access_token(db, tenant_id=tenant, connection_id=conn_id)
        assert held.status == "needs_reauth"
        await db.rollback()
    async with app_session(tenant) as db:
        assert (await db.get_one(m.OAuthConnection, conn_id)).status == "needs_reauth"


async def test_a_caller_given_up_does_not_lose_the_rotated_token(
    app_session: AppSessionFactory, _transport: None
) -> None:
    """The provider has already taken back the old one."""
    asked, answer, calls = asyncio.Event(), asyncio.Event(), 0

    async def slow(_: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        asked.set()
        await answer.wait()
        return httpx.Response(200, json=_ROTATED)

    oauth_http.set_transport_override(httpx.MockTransport(slow))
    tenant = uuid.uuid4()
    conn_id = await _stored(app_session, tenant)

    async def call() -> None:
        async with app_session(tenant) as db:
            await get_access_token(db, tenant_id=tenant, connection_id=conn_id)

    caller = asyncio.create_task(call())
    await asyncio.wait_for(asked.wait(), 10)
    caller.cancel()
    with pytest.raises(asyncio.CancelledError):
        await caller
    answer.set()
    # The next one waits for the row and finds the token there.
    async with app_session(tenant) as db:
        assert await get_access_token(db, tenant_id=tenant, connection_id=conn_id) == "at9"
        assert await resolve_secret(db, tenant_id=tenant, ref=refresh_ref(conn_id)) == "rt9"
    assert calls == 1


async def test_a_login_changed_in_the_same_transaction_is_refreshed_there(
    app_session: AppSessionFactory, _transport: None
) -> None:
    """As a setup form sent again does: only that transaction sees the new secret, and it
    has the row."""
    rec = _Recorder(_ROTATED)
    _install(rec)
    tenant = uuid.uuid4()
    conn_id = await _stored(app_session, tenant)
    for changed in ("row", "secret"):
        async with app_session(tenant) as db:
            held = await db.get_one(m.OAuthConnection, conn_id)
            held.expires_at = None
            if changed == "row":
                await db.flush()
            else:
                await db.commit()
                await db.execute(select(func.set_config("app.tenant_id", str(tenant), True)))
            await store_secret(
                db, tenant_id=tenant, name=refresh_ref(conn_id), value=changed, kind="oauth_token"
            )
            asked = get_access_token(db, tenant_id=tenant, connection_id=conn_id)
            assert await asyncio.wait_for(asked, 10) == "at9"
            assert rec.calls[-1]["refresh_token"] == changed
            await db.rollback()


async def test_a_caller_that_stored_something_naming_the_login_does_not_wait_for_itself(
    app_session: AppSessionFactory, _transport: None
) -> None:
    """A row that names another holds a lock on that one's key."""
    _install(_Recorder(_ROTATED))
    tenant = uuid.uuid4()
    conn_id = await _stored(app_session, tenant)
    async with app_session(tenant) as db:
        key = select(m.OAuthConnection.id).where(m.OAuthConnection.id == conn_id)
        await db.execute(key.with_for_update(read=True, key_share=True))
        asked = get_access_token(db, tenant_id=tenant, connection_id=conn_id)
        assert await asyncio.wait_for(asked, 10) == "at9"


async def test_a_login_somebody_else_keeps_locked_is_busy(
    app_session: AppSessionFactory, _transport: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("oc8.oauth.tokens.BUSY_AFTER_S", 0.5)
    rec = _Recorder(_ROTATED)
    _install(rec)
    tenant = uuid.uuid4()
    conn_id = await _stored(app_session, tenant)
    row = select(m.OAuthConnection).where(m.OAuthConnection.id == conn_id)
    async with app_session(tenant) as other, app_session(tenant) as db:
        await other.execute(row.with_for_update())
        with pytest.raises(OAuthBusy):
            asked = get_access_token(db, tenant_id=tenant, connection_id=conn_id)
            await asyncio.wait_for(asked, 10)
        # The caller goes on with its transaction, and the login is not marked.
        assert (await db.scalar(row)).status == "active"
    assert rec.calls == []


async def _with_a_pool_of(size: int, monkeypatch: pytest.MonkeyPatch) -> AsyncEngine:
    pool = create_async_engine(
        get_settings().database_url, pool_size=size, max_overflow=0, pool_timeout=3
    )
    makes = async_sessionmaker(pool, expire_on_commit=False, autoflush=False)
    monkeypatch.setattr(engine_module, "_sessionmaker", makes)
    return pool


async def test_callers_that_hold_the_whole_pool_all_renew(
    app_session: AppSessionFactory, _transport: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Each a login of their own. Had they to wait for one more of the pool, they would
    wait for each other."""
    tenant = uuid.uuid4()
    logins = [await _stored(app_session, tenant) for _ in range(4)]
    pool = await _with_a_pool_of(4, monkeypatch)
    at_once, most = 0, 0

    async def slow(_: httpx.Request) -> httpx.Response:
        nonlocal at_once, most
        at_once += 1
        most = max(most, at_once)
        await asyncio.sleep(0.3)
        at_once -= 1
        return httpx.Response(200, json=_ROTATED)

    oauth_http.set_transport_override(httpx.MockTransport(slow))
    everybody = asyncio.Barrier(4)

    async def call(login: uuid.UUID) -> str:
        async with tenant_session(tenant) as db:
            await db.get_one(m.OAuthConnection, login)
            await everybody.wait()
            return await get_access_token(db, tenant_id=tenant, connection_id=login)

    try:
        asked = asyncio.gather(*(call(login) for login in logins))
        assert await asyncio.wait_for(asked, 10) == ["at9"] * 4
    finally:
        await pool.dispose()
    assert most == engine_module.RENEWAL_CONNECTIONS


async def test_many_callers_of_one_login_leave_room_for_another(
    app_session: AppSessionFactory, _transport: None
) -> None:
    """They wait for one another, and not each with a connection for renewals."""
    tenant = uuid.uuid4()
    slow, other = [await _stored(app_session, tenant, refresh=name) for name in ("slow", "other")]
    asked, answer, calls = asyncio.Event(), asyncio.Event(), 0

    async def answers(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        if b"refresh_token=slow" in request.content:
            calls += 1
            asked.set()
            await answer.wait()
        return httpx.Response(200, json=_ROTATED)

    oauth_http.set_transport_override(httpx.MockTransport(answers))

    async def call(login: uuid.UUID) -> str:
        async with tenant_session(tenant) as db:
            return await get_access_token(db, tenant_id=tenant, connection_id=login)

    waiting = [asyncio.create_task(call(slow)) for _ in range(5)]
    await asyncio.wait_for(asked.wait(), 10)
    await asyncio.sleep(0.5)  # The others come to wait.
    try:
        assert await asyncio.wait_for(call(other), 5) == "at9"
    finally:
        answer.set()
    assert await asyncio.gather(*waiting) == ["at9"] * 5
    assert calls == 1


async def test_too_many_renewals_at_once_are_busy(
    app_session: AppSessionFactory, _transport: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("oc8.oauth.tokens.BUSY_AFTER_S", 0.5)
    rec = _Recorder(_ROTATED)
    _install(rec)
    tenant = uuid.uuid4()
    conn_id = await _stored(app_session, tenant)
    _, places = engine_module.renewal_sessions()
    for _ in range(engine_module.RENEWAL_CONNECTIONS):
        await places.acquire()
    async with app_session(tenant) as db:
        with pytest.raises(OAuthBusy):
            asked = get_access_token(db, tenant_id=tenant, connection_id=conn_id)
            await asyncio.wait_for(asked, 10)
        places.release()
        # Nobody's place was lost.
        assert await get_access_token(db, tenant_id=tenant, connection_id=conn_id) == "at9"
    assert not places.locked()
    assert len(rec.calls) == 1


async def test_a_database_without_connections_is_busy(
    app_session: AppSessionFactory, _transport: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Nothing wraps what is refused while a connection is opened."""

    async def refuses(*_: Any, **__: Any) -> Any:
        raise asyncpg.TooManyConnectionsError("sorry, too many clients already")

    rec = _Recorder(_ROTATED)
    _install(rec)
    tenant = uuid.uuid4()
    conn_id = await _stored(app_session, tenant)
    async with app_session(tenant) as db:
        await db.get_one(m.OAuthConnection, conn_id)
        with monkeypatch.context() as full:
            full.setattr(asyncpg, "connect", refuses)
            with pytest.raises(OAuthBusy):
                await get_access_token(db, tenant_id=tenant, connection_id=conn_id)
        assert await get_access_token(db, tenant_id=tenant, connection_id=conn_id) == "at9"
    assert len(rec.calls) == 1


async def test_what_the_caller_had_loaded_of_the_token_is_not_handed_out_again(
    app_session: AppSessionFactory, _transport: None
) -> None:
    _install(_Recorder(_ROTATED))
    tenant = uuid.uuid4()
    conn_id = await _stored(app_session, tenant)
    async with app_session(tenant) as db:
        held = await db.scalar(select(m.Secret).where(m.Secret.name == access_ref(conn_id)))
        for _ in range(2):
            assert await get_access_token(db, tenant_id=tenant, connection_id=conn_id) == "at9"
        assert held is not None


async def test_the_end_of_the_process_waits_for_a_renewal(
    app_session: AppSessionFactory, _transport: None
) -> None:
    asked = asyncio.Event()

    async def slow(_: httpx.Request) -> httpx.Response:
        asked.set()
        await asyncio.sleep(0.5)
        return httpx.Response(200, json=_ROTATED)

    oauth_http.set_transport_override(httpx.MockTransport(slow))
    tenant = uuid.uuid4()
    conn_id = await _stored(app_session, tenant)

    async def call() -> None:
        async with app_session(tenant) as db:
            await get_access_token(db, tenant_id=tenant, connection_id=conn_id)

    caller = asyncio.create_task(call())
    await asyncio.wait_for(asked.wait(), 10)
    caller.cancel()
    await wait_for_renewals(within_s=10)
    async with app_session(tenant) as db:
        assert await resolve_secret(db, tenant_id=tenant, ref=refresh_ref(conn_id)) == "rt9"


# ------------------------------------------- the row first, and then its tokens


async def test_a_login_removed_while_it_is_renewed_is_gone(
    app_session: AppSessionFactory, _transport: None
) -> None:
    """At every moment of the renewal, whoever comes first."""

    async def slow(request: httpx.Request) -> httpx.Response:
        if "revoke" not in request.url.path:
            await asyncio.sleep(0.3)
        return httpx.Response(200, json=_ROTATED)

    oauth_http.set_transport_override(httpx.MockTransport(slow))
    tenant = uuid.uuid4()

    async def renew(login: uuid.UUID) -> None:
        with contextlib.suppress(OAuthReauthRequired):
            async with tenant_session(tenant) as db:
                await get_access_token(db, tenant_id=tenant, connection_id=login)

    async def remove(login: uuid.UUID, after: float) -> None:
        await asyncio.sleep(after)
        async with tenant_session(tenant) as db:
            await revoke_oauth_connection(db, await db.get_one(m.OAuthConnection, login))

    for turn in range(12):
        login = await _stored(app_session, tenant)
        both = asyncio.gather(renew(login), remove(login, turn * 0.04))
        await asyncio.wait_for(both, 15)
        async with app_session(tenant) as db:
            assert await db.get(m.OAuthConnection, login) is None, turn
            assert list(await db.scalars(select(m.Secret.name))) == [], turn


async def _signs_in_again(db: AsyncSession, tenant: uuid.UUID, login: uuid.UUID) -> None:
    await persist_tokens(
        db, tenant_id=tenant, connection_id=login, tokens=TokenResponse("a", "r", 3600, None)
    )


async def _is_removed(db: AsyncSession, tenant: uuid.UUID, login: uuid.UUID) -> None:
    await revoke_oauth_connection(db, await db.get_one(m.OAuthConnection, login))


async def _gets_a_new_key(db: AsyncSession, tenant: uuid.UUID, login: uuid.UUID) -> None:
    conn = await db.get_one(m.OAuthConnection, login)
    key = {"client_email": conn.account_label, "private_key": "key"}
    await provision_oauth_connection(
        db, provider="google", tenant_id=tenant, values={"service_account_key": json.dumps(key)}
    )


async def _gets_a_new_secret(db: AsyncSession, tenant: uuid.UUID, login: uuid.UUID) -> None:
    conn = await db.get_one(m.OAuthConnection, login)
    conn.provider = "microsoft"
    await db.flush()
    values = {"azure_tenant_id": "t", "client_id": conn.account_label, "client_secret": "s"}
    await provision_oauth_connection(db, provider="microsoft", tenant_id=tenant, values=values)


@pytest.mark.parametrize(
    "change", [_signs_in_again, _is_removed, _gets_a_new_key, _gets_a_new_secret]
)
async def test_whoever_waits_for_the_row_has_no_secret_of_it_yet(
    app_session: AppSessionFactory, _transport: None, change: Any
) -> None:
    """A renewal has the row then and is about to write them."""
    _install(_Recorder(_ROTATED))
    tenant = uuid.uuid4()
    login = await _stored(app_session, tenant)

    async def waits() -> None:
        async with app_session(tenant) as db:
            await change(db, tenant, login)

    async with app_session(tenant) as renewal:
        row = select(m.OAuthConnection.id).where(m.OAuthConnection.id == login)
        await renewal.execute(row.with_for_update(key_share=True))
        waiting = asyncio.create_task(waits())
        await asyncio.sleep(0.5)
        assert not waiting.done()
        # An error if somebody else has one.
        await renewal.execute(select(m.Secret.id).with_for_update(nowait=True))
    waiting.cancel()
    await asyncio.wait({waiting})


def test_extract_chatgpt_account_id_reads_the_claim() -> None:
    # {"https://api.openai.com/auth": {"chatgpt_account_id": "acct_abc"}}, alg=none
    id_token = (
        "eyJhbGciOiJub25lIn0."
        "eyJodHRwczovL2FwaS5vcGVuYWkuY29tL2F1dGgiOnsiY2hhdGdwdF9hY2NvdW50X2lkIjoiYWNjdF9hYmMifX0."
    )
    assert extract_chatgpt_account_id(id_token) == "acct_abc"


def test_extract_chatgpt_account_id_returns_none_for_malformed_token() -> None:
    assert extract_chatgpt_account_id("not-a-jwt") is None


def test_extract_chatgpt_account_id_returns_none_when_claim_missing() -> None:
    # {"sub": "x"}, alg=none -- well-formed JWT, no relevant claim
    id_token = "eyJhbGciOiJub25lIn0.eyJzdWIiOiJ4In0."
    assert extract_chatgpt_account_id(id_token) is None


def test_extract_chatgpt_account_id_returns_none_when_auth_claim_is_not_a_dict() -> None:
    # {"https://api.openai.com/auth": "not-a-dict"}, alg=none -- well-formed JWT,
    # the namespace claim exists but has the wrong shape.
    id_token = "eyJhbGciOiJub25lIn0.eyJodHRwczovL2FwaS5vcGVuYWkuY29tL2F1dGgiOiJub3QtYS1kaWN0In0."
    assert extract_chatgpt_account_id(id_token) is None


def test_extract_chatgpt_account_id_returns_none_when_account_id_is_not_a_string() -> None:
    # {"https://api.openai.com/auth": {"chatgpt_account_id": 12345}}, alg=none --
    # the claim is a dict, but chatgpt_account_id inside it is the wrong type.
    id_token = (
        "eyJhbGciOiJub25lIn0."
        "eyJodHRwczovL2FwaS5vcGVuYWkuY29tL2F1dGgiOnsiY2hhdGdwdF9hY2NvdW50X2lkIjoxMjM0NX19."
    )
    assert extract_chatgpt_account_id(id_token) is None


async def test_get_access_token_refreshes_device_code_connection_and_updates_account_id(
    app_session: AppSessionFactory, _transport: None
) -> None:
    # {"https://api.openai.com/auth": {"chatgpt_account_id": "acct_new"}}, alg=none
    id_token = (
        "eyJhbGciOiJub25lIn0."
        "eyJodHRwczovL2FwaS5vcGVuYWkuY29tL2F1dGgiOnsiY2hhdGdwdF9hY2NvdW50X2lkIjoiYWNjdF9uZXcifX0."
    )
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        assert str(request.url) == CHATGPT_TOKEN_URL
        calls.append(request)
        return httpx.Response(
            200,
            json={
                "access_token": "at-new",
                "refresh_token": "rt-new",
                "expires_in": 3600,
                "id_token": id_token,
            },
        )

    oauth_http.set_transport_override(httpx.MockTransport(handler))
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        cid = uuid.uuid4()
        conn = m.OAuthConnection(
            id=cid,
            tenant_id=tenant,
            provider="openai_chatgpt",
            account_label="test@example.com",
            scopes=["openid"],
            access_secret_ref=access_ref(cid),
            refresh_secret_ref=refresh_ref(cid),
            grant_type="device_code",
            client_source="tenant",
            expires_at=datetime.now(tz=UTC) - timedelta(seconds=10),  # already stale
        )
        db.add(conn)
        await db.flush()
        await store_secret(
            db, tenant_id=tenant, name=refresh_ref(cid), value="rt-old", kind="oauth_token"
        )
        await db.flush()

        token = await get_access_token(db, tenant_id=tenant, connection_id=conn.id)

        assert token == "at-new"
        assert len(calls) == 1
        sent = calls[0]
        assert sent.headers["content-type"].startswith("application/json")  # refresh is JSON
        assert (await resolve_secret(db, tenant_id=tenant, ref=refresh_ref(cid))) == "rt-new"
        await db.refresh(conn)
        assert conn.provider_metadata["chatgpt_account_id"] == "acct_new"


async def _device_code_connection(db: AsyncSession, tenant: uuid.UUID) -> m.OAuthConnection:
    cid = uuid.uuid4()
    conn = m.OAuthConnection(
        id=cid,
        tenant_id=tenant,
        provider="openai_chatgpt",
        account_label=f"acct_{cid.hex[:8]}",
        scopes=["openid"],
        access_secret_ref=access_ref(cid),
        refresh_secret_ref=refresh_ref(cid),
        grant_type="device_code",
        client_source="tenant",
        expires_at=datetime.now(tz=UTC) - timedelta(seconds=10),  # already stale
    )
    db.add(conn)
    await db.flush()
    await store_secret(
        db, tenant_id=tenant, name=refresh_ref(cid), value="rt-old", kind="oauth_token"
    )
    await db.flush()
    return conn


async def test_device_code_refresh_marks_needs_reauth_on_invalid_grant(
    app_session: AppSessionFactory, _transport: None
) -> None:
    """`invalid_grant` is what a REVOKED or expired refresh token actually
    returns, and it is just as terminal as `refresh_token_reused`.

    Only the latter used to flip `status`; `invalid_grant` fell through to a
    generic `OAuthExchangeFailed` with the row left "active", so a
    permanently dead connection never surfaced as needing reconnection --
    it just failed identically forever. `_post_token` (the non-device-code
    refresh path in the same module) has always mapped it to
    `OAuthReauthRequired`; this mirrors that.
    """
    oauth_http.set_transport_override(
        httpx.MockTransport(lambda _r: httpx.Response(400, json={"error": "invalid_grant"}))
    )
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        conn = await _device_code_connection(db, tenant)
        with pytest.raises(OAuthReauthRequired):
            await get_access_token(db, tenant_id=tenant, connection_id=conn.id)
        await db.refresh(conn)
        assert conn.status == "needs_reauth"


async def test_device_code_refresh_still_marks_needs_reauth_on_reuse(
    app_session: AppSessionFactory, _transport: None
) -> None:
    """The already-handled case, kept alongside the new one so a future edit
    cannot fix one by breaking the other."""
    oauth_http.set_transport_override(
        httpx.MockTransport(lambda _r: httpx.Response(400, json={"error": "refresh_token_reused"}))
    )
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        conn = await _device_code_connection(db, tenant)
        with pytest.raises(OAuthReauthRequired):
            await get_access_token(db, tenant_id=tenant, connection_id=conn.id)
        await db.refresh(conn)
        assert conn.status == "needs_reauth"


async def test_device_code_refresh_leaves_status_active_on_a_transient_error(
    app_session: AppSessionFactory, _transport: None
) -> None:
    """A 500 is not proof the refresh token is dead -- flipping `status` on it
    would force a needless reconnect after a provider blip."""
    oauth_http.set_transport_override(
        httpx.MockTransport(lambda _r: httpx.Response(500, json={"error": "server_error"}))
    )
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        conn = await _device_code_connection(db, tenant)
        with pytest.raises(OAuthExchangeFailed):
            await get_access_token(db, tenant_id=tenant, connection_id=conn.id)
        await db.refresh(conn)
        assert conn.status == "active"


async def test_device_code_refresh_wraps_a_non_json_200(
    app_session: AppSessionFactory, _transport: None
) -> None:
    """Every other JSON-body read in this module wraps `resp.json()` in
    `OAuthExchangeFailed`; the device-code success path used to let a bare
    `ValueError` out of a non-JSON 200."""
    oauth_http.set_transport_override(
        httpx.MockTransport(lambda _r: httpx.Response(200, text="<html>not json</html>"))
    )
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        conn = await _device_code_connection(db, tenant)
        with pytest.raises(OAuthExchangeFailed):
            await get_access_token(db, tenant_id=tenant, connection_id=conn.id)

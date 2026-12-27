"""Provider token exchange, refresh, and fresh-token access (tech-spec §11.2).

Tokens live in the §12.3 secret store as two opaque secrets per connection --
the store holds strings only, so splitting access and refresh avoids inventing
a JSON-value convention. `expires_at` stays a plaintext column so expiry can be
checked without a decrypt.

add/flush only: the caller owns the transaction. The one exception is a token
that has run out: it is renewed in a short transaction of its own (`_renewed`).
"""

from __future__ import annotations

import asyncio
import datetime as dt
import time
import uuid
from collections.abc import AsyncIterator, Coroutine
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any, Final
from weakref import WeakValueDictionary

import jwt as _pyjwt
from sqlalchemy import func, select, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m
from oc8.db.engine import renewal_sessions
from oc8.db.session import tenant_session
from oc8.oauth import certificates
from oc8.oauth.client import ResolvedClient, resolve_client
from oc8.oauth.errors import (
    OAuthAccountUnresolved,
    OAuthBusy,
    OAuthConsentRequired,
    OAuthError,
    OAuthExchangeFailed,
    OAuthReauthRequired,
    OAuthTenantMismatch,
)
from oc8.oauth.http import get_client
from oc8.oauth.providers import get_provider
from oc8.secrets.service import SecretNotFound, delete_secret, resolve_secret, store_secret

EXPIRY_SKEW_SECONDS = 60
_TOKEN_KIND = "oauth_token"
#: How long a caller waits for somebody else who is renewing the same token: longer
#: than the provider may take to answer (`oauth.http`).
BUSY_AFTER_S: float = 20
#: SQLSTATEs of a lock not given within `lock_timeout`, and of a database that has no
#: connection left.
_BUSY: Final = frozenset({"55P03", "53300"})


def access_ref(connection_id: uuid.UUID) -> str:
    return f"oauth/{connection_id}/access"


def refresh_ref(connection_id: uuid.UUID) -> str:
    return f"oauth/{connection_id}/refresh"


def _token_url_for(conn: m.OAuthConnection) -> str:
    """The provider's token URL, with Microsoft's {tenant_id} placeholder filled
    in from the connection's own azure_tenant_id. Every other provider's
    token_url has no placeholder, so .format is a no-op for them."""
    provider = get_provider(conn.provider)
    template = provider.app_token_url or provider.token_url
    return template.format(tenant_id=conn.azure_tenant_id or "")


@dataclass(frozen=True)
class TokenResponse:
    access_token: str
    refresh_token: str | None
    expires_in: int | None
    scope: str | None
    id_token: str | None = None


def _parse(payload: dict[str, object]) -> TokenResponse:
    access = payload.get("access_token")
    if not isinstance(access, str) or not access:
        raise OAuthExchangeFailed("provider returned no access_token")
    refresh = payload.get("refresh_token")
    expires = payload.get("expires_in")
    scope = payload.get("scope")
    id_token = payload.get("id_token")
    return TokenResponse(
        access_token=access,
        refresh_token=refresh if isinstance(refresh, str) else None,
        expires_in=int(expires) if isinstance(expires, int | float | str) and expires else None,
        scope=scope if isinstance(scope, str) else None,
        id_token=id_token if isinstance(id_token, str) else None,
    )


def extract_chatgpt_account_id(id_token: str) -> str | None:
    """The chatgpt_account_id claim OpenAI's ChatGPT backend requires as the
    ChatGPT-Account-ID header (Task 7's adapter). Decoded WITHOUT signature
    verification -- this id_token is only ever echoed back to OpenAI as a
    header value, never used for an authorization decision inside oc8, and
    oc8 has no OpenAI signing key to verify against. Never raises: a
    malformed or claim-less token degrades to "no header sent," not a hard
    failure -- the caller decides whether that's fatal."""
    try:
        claims = _pyjwt.decode(id_token, options={"verify_signature": False})
    except _pyjwt.PyJWTError:
        return None
    auth_claims = claims.get("https://api.openai.com/auth")
    if not isinstance(auth_claims, dict):
        return None
    account_id = auth_claims.get("chatgpt_account_id")
    return account_id if isinstance(account_id, str) else None


def _unverified_claims(id_token: str | None) -> dict[str, object]:
    if not id_token:
        return {}
    try:
        return dict(_pyjwt.decode(id_token, options={"verify_signature": False}))
    except _pyjwt.PyJWTError:
        return {}


def tenant_from_id_token(id_token: str | None) -> str | None:
    """Microsoft's `tid` claim: the directory the person signed in from.
    Read without signature verification -- it labels the row, it authorises
    nothing (the access token itself is what Graph checks)."""
    tid = _unverified_claims(id_token).get("tid")
    return tid if isinstance(tid, str) and tid else None


async def _post_token(
    provider_id: str, data: dict[str, str], *, url: str | None = None
) -> dict[str, object]:
    token_url = url if url is not None else get_provider(provider_id).token_url
    async with get_client() as client:
        resp = await client.post(token_url, data=data)
    try:
        body: dict[str, object] = resp.json()
    except ValueError:
        raise OAuthExchangeFailed(f"provider returned non-JSON ({resp.status_code})") from None
    if resp.status_code >= 400:
        err = body.get("error")
        description = body.get("error_description")
        if isinstance(description, str) and (
            "AADSTS65001" in description or "AADSTS90094" in description
        ):
            raise OAuthConsentRequired(
                "an administrator of the account's organisation must consent first"
            )
        if isinstance(description, str) and "AADSTS50194" in description:
            raise OAuthTenantMismatch(
                "the app registration is single-tenant and cannot sign in on /organizations"
            )
        if err == "invalid_grant":
            raise OAuthReauthRequired("refresh token rejected by the provider")
        raise OAuthExchangeFailed(f"provider error {resp.status_code}: {err!r}")
    return body


async def exchange_code(
    *,
    provider_id: str,
    client: ResolvedClient,
    code: str,
    verifier: str,
    redirect_uri: str,
) -> TokenResponse:
    return _parse(
        await _post_token(
            provider_id,
            {
                "grant_type": "authorization_code",
                "code": code,
                "code_verifier": verifier,
                "redirect_uri": redirect_uri,
                "client_id": client.client_id,
                "client_secret": client.client_secret,
            },
        )
    )


@dataclass(frozen=True)
class AccountIdentity:
    """Who a connection belongs to: `subject` is stable and unique per
    provider (matching key); `label` is only for display."""

    subject: str
    label: str


async def fetch_account_identity(
    *, provider_id: str, access_token: str, id_token: str | None = None
) -> AccountIdentity:
    """Stable identity plus display label of the connected account.

    Microsoft: subject `{tid}:{oid}` (id token claims, Graph `id` as the oid
    fallback), label the userPrincipalName, else mail. Google: subject `sub`,
    label the e-mail, only when Google marks it verified. Raises
    OAuthAccountUnresolved rather than returning a guess."""
    provider = get_provider(provider_id)
    if provider.userinfo_url is None:
        raise OAuthAccountUnresolved("provider has no userinfo endpoint")
    url = provider.userinfo_url
    if provider_id == "microsoft":
        url += "?$select=id,userPrincipalName,mail"
    async with get_client() as http_client:
        resp = await http_client.get(url, headers={"Authorization": f"Bearer {access_token}"})
    if resp.status_code >= 400:
        raise OAuthAccountUnresolved(f"userinfo failed ({resp.status_code})")
    try:
        body: dict[str, object] = resp.json()
    except ValueError:
        raise OAuthAccountUnresolved("userinfo returned non-JSON") from None

    def _str(key: str) -> str | None:
        value = body.get(key)
        return value if isinstance(value, str) and value else None

    if provider_id == "microsoft":
        claims = _unverified_claims(id_token)
        tid = claims.get("tid")
        oid = claims.get("oid") or _str("id")
        label = _str("userPrincipalName") or _str("mail")
        if not (isinstance(tid, str) and tid and isinstance(oid, str) and oid and label):
            raise OAuthAccountUnresolved("microsoft identity is incomplete")
        return AccountIdentity(subject=f"{tid}:{oid}", label=label)
    subject, label = _str("sub"), _str("email")
    if not subject or not label or body.get("email_verified") is not True:
        raise OAuthAccountUnresolved("no verified e-mail on the account")
    return AccountIdentity(subject=subject, label=label)


def expiry_from(expires_in: int | None) -> dt.datetime | None:
    if expires_in is None:
        return None
    return dt.datetime.now(tz=dt.UTC) + dt.timedelta(seconds=expires_in)


async def hold_connection(db: AsyncSession, connection_id: uuid.UUID) -> None:
    """Lock the connection's row until the transaction ends. Before one of its secrets is
    written: whoever renews or removes it locks the row first too, and the other way
    round each would wait for the other."""
    await db.flush()
    row = select(m.OAuthConnection.id).where(m.OAuthConnection.id == connection_id)
    await db.execute(row.with_for_update(key_share=True))


async def persist_tokens(
    db: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    connection_id: uuid.UUID,
    tokens: TokenResponse,
) -> None:
    """Write access (and, when rotated, refresh) into the secret store."""
    await hold_connection(db, connection_id)
    await store_secret(
        db,
        tenant_id=tenant_id,
        name=access_ref(connection_id),
        value=tokens.access_token,
        kind=_TOKEN_KIND,
    )
    if tokens.refresh_token:
        await store_secret(
            db,
            tenant_id=tenant_id,
            name=refresh_ref(connection_id),
            value=tokens.refresh_token,
            kind=_TOKEN_KIND,
        )


async def delete_tokens(
    db: AsyncSession, *, tenant_id: uuid.UUID, connection_id: uuid.UUID
) -> None:
    for ref in (access_ref(connection_id), refresh_ref(connection_id)):
        try:
            await delete_secret(db, tenant_id=tenant_id, ref=ref)
        except SecretNotFound:
            continue


def _fresh_enough(conn: m.OAuthConnection) -> bool:
    """Is the stored access token good for at least `EXPIRY_SKEW_SECONDS` more?"""
    now = dt.datetime.now(tz=dt.UTC)
    return conn.expires_at is not None and conn.expires_at > now + dt.timedelta(
        seconds=EXPIRY_SKEW_SECONDS
    )


async def _live_connection(
    db: AsyncSession,
    tenant_id: uuid.UUID,
    connection_id: uuid.UUID,
    *,
    lock: bool = False,
    again: bool = False,
) -> m.OAuthConnection:
    """The connection, usable or not at all. `again` re-populates the loaded
    instance, so the caller sees what the row says NOW rather than what it said
    before it waited. `lock` does too, and keeps others from renewing the token:
    not `FOR UPDATE`, which would also wait for whoever has just stored a row
    that names this one -- the caller itself, perhaps."""
    stmt = select(m.OAuthConnection).where(m.OAuthConnection.id == connection_id)
    if lock or again:
        stmt = stmt.execution_options(populate_existing=True)
    if lock:
        stmt = stmt.with_for_update(key_share=True)
    conn = (await db.execute(stmt)).scalar_one_or_none()
    if conn is None or conn.tenant_id != tenant_id:
        raise OAuthReauthRequired("connection not found")
    if conn.status != "active":
        raise OAuthReauthRequired(f"connection is {conn.status}")
    return conn


async def get_access_token(
    db: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    connection_id: uuid.UUID,
    scope: str | None = None,
) -> str:
    """Return a token valid for at least `EXPIRY_SKEW_SECONDS`, refreshing (or,
    for a client_credentials/client_certificate/service_account row, re-minting
    from the stored long-lived credential) if needed.

    `scope` asks for a token of another resource than the provider's app-only
    default (see `_scoped_token`). Omitted, or equal to that default, it changes
    nothing.

    The refresh/re-mint path takes a row lock so two concurrent syncs on the same
    connection cannot both refresh: the provider may rotate the refresh token,
    and the loser's write would invalidate the winner's. It does so in a session
    of its own and stores the outcome before this returns (`_renewed`); `db` is
    not committed, and what it has loaded of the connection is read again.
    `OAuthBusy`: somebody else held the row for `BUSY_AFTER_S`.

    Only that path locks. The lock used to be taken unconditionally, before
    anything had even looked at the expiry -- which was cheap while the only
    caller was a scheduled sync, and stopped being cheap once every gateway
    tool call resolves a token: two agents working the same connection then
    serialised on one row for the length of a far-system round trip, on the
    common case where nothing needed refreshing at all. So: read unlocked,
    answer immediately if the token is still good, and only lock when there is
    a write to make -- re-reading under the lock, so a refresh that landed
    while we waited is used instead of repeated.
    """
    conn = await _live_connection(db, tenant_id, connection_id)
    if scope is not None and scope != get_provider(conn.provider).app_scope:
        return await _scoped_token(db, conn, scope)
    if _fresh_enough(conn):
        return await resolve_secret(db, tenant_id=tenant_id, ref=access_ref(connection_id))
    return await _renewed(db, tenant_id, connection_id)


async def get_access_token_apart(*, tenant_id: uuid.UUID, connection_id: uuid.UUID) -> str:
    """As `get_access_token`, for a caller that has no transaction open and wants none
    while the provider is asked. Only the renewal's own is, so that nobody else renews it
    too, and it holds no connection of the pool."""
    ends = time.monotonic() + BUSY_AFTER_S
    while True:
        token, seen = await _stored(tenant_id, connection_id)
        if token is not None:
            return token
        try:
            # Whoever has the turn waits for no connection of the pool: those who hold one
            # may be waiting for the turn.
            async with _its_turn(connection_id):
                return await _finished(_renew_apart(tenant_id, connection_id, seen, ends))
        except _OthersSeeItDifferently:
            continue  # Somebody stored it anew in between.


async def _stored(
    tenant_id: uuid.UUID, connection_id: uuid.UUID
) -> tuple[str | None, frozenset[str]]:
    """The token, if it is good for a while still, and what `_versions` says."""
    async with tenant_session(tenant_id) as db:
        conn = await _live_connection(db, tenant_id, connection_id)
        if _fresh_enough(conn):
            ref = access_ref(connection_id)
            return await resolve_secret(db, tenant_id=tenant_id, ref=ref), frozenset()
        return None, await _versions(db, tenant_id, connection_id)


#: One caller at a time in this process renews a connection's token. The others wait
#: here and not for the row: they would take the few connections there are for renewals
#: (`db.engine.renewal_sessions`) to wait with, and leave none for other sign-ins.
_renewing: WeakValueDictionary[uuid.UUID, asyncio.Lock] = WeakValueDictionary()
#: Renewals under way: the event loop itself does not keep a task alive.
_under_way: set[asyncio.Task[str]] = set()


class _OthersSeeItDifferently(Exception):
    """The connection as the caller sees it is not what is stored."""


@asynccontextmanager
async def _its_turn(connection_id: uuid.UUID) -> AsyncIterator[None]:
    turn = _renewing.setdefault(connection_id, asyncio.Lock())
    try:
        async with asyncio.timeout(BUSY_AFTER_S):
            await turn.acquire()
    except TimeoutError:
        raise OAuthBusy("the token is being renewed by somebody else") from None
    try:
        yield
    finally:
        turn.release()


async def _renewed(db: AsyncSession, tenant_id: uuid.UUID, connection_id: uuid.UUID) -> str:
    """Renew the token in a short transaction of its own.

    In the caller's the row would stay locked until that ends, which is the whole run
    in the in-process engine: whoever the run itself then waits for would wait for the
    row, without end and without Postgres seeing a deadlock. And a rollback would lose
    the refresh token the provider has just put in place of the last one.

    A connection the caller's transaction has created or changed is renewed there:
    nobody else sees it yet, and the row is locked by that transaction already.

    The caller holds a connection of the pool, so nothing here may wait for another one
    of these: whoever has it may be waiting for the same."""
    ends = time.monotonic() + BUSY_AFTER_S
    async with _its_turn(connection_id):
        while True:
            conn = await _live_connection(db, tenant_id, connection_id, again=True)
            if _fresh_enough(conn):
                return await resolve_secret(db, tenant_id=tenant_id, ref=access_ref(connection_id))
            seen = await _versions(db, tenant_id, connection_id)
            try:
                token = await _finished(_renew_apart(tenant_id, connection_id, seen, ends))
            except _OthersSeeItDifferently:
                if await _versions(db, tenant_id, connection_id) == seen:
                    return await _renew(db, tenant_id, connection_id)
                continue  # Somebody stored it anew in between.
            except OAuthReauthRequired:
                await _read_again(db, connection_id)
                raise
            await _read_again(db, connection_id)
            return token


async def _read_again(db: AsyncSession, connection_id: uuid.UUID) -> None:
    """What `db` has loaded of the connection and its tokens, as stored now."""
    stored = (
        select(m.OAuthConnection).where(m.OAuthConnection.id == connection_id),
        select(m.Secret).where(
            m.Secret.name.in_((access_ref(connection_id), refresh_ref(connection_id)))
        ),
    )
    for stmt in stored:
        await db.execute(stmt.execution_options(populate_existing=True))


async def _versions(
    db: AsyncSession, tenant_id: uuid.UUID, connection_id: uuid.UUID
) -> frozenset[str]:
    """Which versions of the connection and its secrets `db` sees: `xmin` is the
    transaction that wrote a row."""
    rows = await db.scalars(
        text(
            "SELECT xmin::text FROM oauth_connection WHERE id = :id UNION ALL "
            "SELECT name || ' ' || xmin::text FROM secret "
            "WHERE tenant_id = :tenant_id AND name IN (:access, :refresh)"
        ),
        {
            "id": connection_id,
            "tenant_id": tenant_id,
            "access": access_ref(connection_id),
            "refresh": refresh_ref(connection_id),
        },
    )
    return frozenset(rows)


async def _finished(work: Coroutine[Any, Any, str]) -> str:
    """`work`, which goes on when the caller is given up: once the provider has rotated
    the refresh token, the new one must be stored."""
    task = asyncio.create_task(work)
    _under_way.add(task)
    task.add_done_callback(_ended)
    return await asyncio.shield(task)


def _ended(task: asyncio.Task[str]) -> None:
    _under_way.discard(task)
    if not task.cancelled():
        task.exception()  # Looked at: the caller may be gone.


async def wait_for_renewals(*, within_s: float) -> None:
    """Before the process ends: a rotated refresh token that is not stored is lost."""
    if _under_way:
        await asyncio.wait(set(_under_way), timeout=within_s)


async def _renew_apart(
    tenant_id: uuid.UUID, connection_id: uuid.UUID, seen: frozenset[str], ends: float
) -> str:
    refused: OAuthReauthRequired | None = None
    token = ""
    sessions, places = renewal_sessions()
    try:
        async with asyncio.timeout(max(0, ends - time.monotonic())):
            await places.acquire()
    except TimeoutError:
        raise OAuthBusy("too many tokens are being renewed at once") from None
    try:
        async with tenant_session(tenant_id, sessions=sessions) as own:
            if await _versions(own, tenant_id, connection_id) != seen:
                raise _OthersSeeItDifferently
            await _wait_at_most(own, ends - time.monotonic())
            try:
                await _live_connection(own, tenant_id, connection_id, lock=True)
                # Anew: the token the provider is about to give must not be lost to a wait.
                await _wait_at_most(own, BUSY_AFTER_S)
                token = await _renew(own, tenant_id, connection_id)
            except OAuthReauthRequired as exc:
                refused = exc  # Raised once `needs_reauth` is stored.
    except Exception as exc:
        # The driver's own, unwrapped, if a connection cannot even be opened.
        said = exc.orig if isinstance(exc, DBAPIError) else exc
        if getattr(said, "sqlstate", None) not in _BUSY:
            raise
        raise OAuthBusy("the token cannot be renewed now") from None
    finally:
        places.release()
    if refused is not None:
        raise refused
    return token


async def _wait_at_most(db: AsyncSession, seconds: float) -> None:
    """For each lock of this transaction. Not 0, which is no limit."""
    wait_ms = max(1, int(seconds * 1000))
    await db.execute(select(func.set_config("lock_timeout", str(wait_ms), True)))


async def _renew(db: AsyncSession, tenant_id: uuid.UUID, connection_id: uuid.UUID) -> str:
    """Renew the token in the transaction of `db`, under a lock on the row."""
    conn = await _live_connection(db, tenant_id, connection_id, lock=True)
    if _fresh_enough(conn):
        return await resolve_secret(db, tenant_id=tenant_id, ref=access_ref(connection_id))

    if conn.grant_type == "service_account":
        return await _mint_service_account(db, conn)
    if conn.grant_type == "client_credentials":
        return await _mint_client_credentials(db, conn)
    if conn.grant_type == "client_certificate":
        return await _mint_client_certificate(db, conn)
    if conn.grant_type == "device_code":
        return await _refresh_device_code(db, conn)

    if conn.refresh_secret_ref is None:
        conn.status = "needs_reauth"
        await db.flush()
        raise OAuthReauthRequired("no refresh token stored for this connection")

    try:
        refresh_token = await resolve_secret(db, tenant_id=tenant_id, ref=conn.refresh_secret_ref)
    except SecretNotFound:
        conn.status = "needs_reauth"
        await db.flush()
        raise OAuthReauthRequired("refresh token secret missing") from None

    client = await resolve_client(
        db, tenant_id=tenant_id, provider_id=conn.provider, pinned_source=conn.client_source
    )
    try:
        tokens = _parse(
            await _post_token(
                conn.provider,
                {
                    "grant_type": "refresh_token",
                    "refresh_token": refresh_token,
                    "client_id": client.client_id,
                    "client_secret": client.client_secret,
                },
            )
        )
    except OAuthReauthRequired:
        conn.status = "needs_reauth"
        await db.flush()
        raise

    await persist_tokens(db, tenant_id=tenant_id, connection_id=connection_id, tokens=tokens)
    conn.expires_at = expiry_from(tokens.expires_in)
    await db.flush()
    return tokens.access_token


async def _mint_client_credentials(db: AsyncSession, conn: m.OAuthConnection) -> str:
    """Re-mint from the stored client secret. No refresh token exists for this
    grant type -- `refresh_secret_ref` holds the long-lived client secret
    itself (see the module docstring and Task 1's migration comment)."""
    assert conn.refresh_secret_ref is not None  # set at connection-creation time (Task 3)
    client_secret = await resolve_secret(db, tenant_id=conn.tenant_id, ref=conn.refresh_secret_ref)
    provider = get_provider(conn.provider)
    if not provider.app_scope:
        raise OAuthError(f"provider {conn.provider} has no app-only scope")
    tokens = _parse(
        await _post_token(
            conn.provider,
            {
                "grant_type": "client_credentials",
                "client_id": conn.account_label,  # Microsoft's client_id; see Task 3's note
                "client_secret": client_secret,
                "scope": provider.app_scope,
            },
            url=_token_url_for(conn),
        )
    )
    await persist_tokens(db, tenant_id=conn.tenant_id, connection_id=conn.id, tokens=tokens)
    conn.expires_at = expiry_from(tokens.expires_in)
    await db.flush()
    return tokens.access_token


async def _client_certificate_tokens(
    db: AsyncSession, conn: m.OAuthConnection, scope: str
) -> TokenResponse:
    """Mint with a client assertion signed by the connection's own key.

    The same client_credentials grant as `_mint_client_credentials`, but the
    app proves itself with an RS256 JWT instead of a shared secret: some
    resource APIs accept only tokens issued that way. `refresh_secret_ref`
    holds the private key, `provider_metadata["certificate_pem"]` the public
    certificate the identity provider knows it by. Either missing fails closed:
    nothing is posted without both halves."""
    if conn.refresh_secret_ref is None:
        raise OAuthError(f"connection {conn.id} has no private key stored")
    certificate_pem = (conn.provider_metadata or {}).get("certificate_pem")
    if not isinstance(certificate_pem, str) or not certificate_pem:
        raise OAuthError(f"connection {conn.id} has no certificate recorded")
    private_key_pem = await resolve_secret(
        db, tenant_id=conn.tenant_id, ref=conn.refresh_secret_ref
    )
    token_url = _token_url_for(conn)
    assertion = certificates.client_assertion(
        client_id=conn.account_label,
        token_url=token_url,
        private_key_pem=private_key_pem,
        certificate_pem=certificate_pem,
    )
    return _parse(
        await _post_token(
            conn.provider,
            {
                "grant_type": "client_credentials",
                "client_id": conn.account_label,
                "client_assertion_type": certificates.CLIENT_ASSERTION_TYPE,
                "client_assertion": assertion,
                "scope": scope,
            },
            url=token_url,
        )
    )


async def _mint_client_certificate(db: AsyncSession, conn: m.OAuthConnection) -> str:
    """Re-mint the connection's default (app-only scope) token with its
    certificate and store it like every other grant's."""
    provider = get_provider(conn.provider)
    if not provider.app_scope:
        raise OAuthError(f"provider {conn.provider} has no app-only scope")
    tokens = await _client_certificate_tokens(db, conn, provider.app_scope)
    await persist_tokens(db, tenant_id=conn.tenant_id, connection_id=conn.id, tokens=tokens)
    conn.expires_at = expiry_from(tokens.expires_in)
    await db.flush()
    return tokens.access_token


#: Tokens for a resource other than the provider's default, keyed on
#: (tenant_id, connection_id, scope). In process and not in the secret store:
#: the row has one `access_secret_ref`/`expires_at` pair, which caches the
#: default scope, and a second resource's token lives an hour and is cheap to
#: mint again after a restart, so it earns neither a column nor a secret per
#: scope. The row is re-validated before every hit (`_scoped_token`), and
#: `invalidate_delegated_tokens` clears it with the delegated cache.
_scoped_token_cache: dict[tuple[uuid.UUID, uuid.UUID, str], tuple[str, dt.datetime]] = {}


async def _scoped_token(db: AsyncSession, conn: m.OAuthConnection, scope: str) -> str:
    """A token for another resource, from a live connection the caller loaded.

    Only a certificate connection mints one: some resource APIs accept nothing
    else, and minting other grants for an arbitrary resource is not something
    any caller needs. Anything else is refused before a request is made."""
    if conn.grant_type != "client_certificate":
        raise OAuthError(
            f"connection {conn.id} is grant_type={conn.grant_type!r}: a token for another "
            "resource needs a certificate connection"
        )
    now = dt.datetime.now(tz=dt.UTC)
    key = (conn.tenant_id, conn.id, scope)
    cached = _scoped_token_cache.get(key)
    if cached is not None and cached[1] > now + dt.timedelta(seconds=EXPIRY_SKEW_SECONDS):
        return cached[0]
    tokens = await _client_certificate_tokens(db, conn, scope)
    expires_at = expiry_from(tokens.expires_in)
    if expires_at is not None:
        _scoped_token_cache[key] = (tokens.access_token, expires_at)
    return tokens.access_token


async def _refresh_device_code(db: AsyncSession, conn: m.OAuthConnection) -> str:
    """JSON refresh_token grant against OpenAI's token endpoint (quirk 6 of
    openai_chatgpt_params.py's docstring: JSON here, form-encoded for the
    code exchange, both against the same TOKEN_URL). Bypasses
    resolve_client()/get_provider() -- a device-code connection uses a
    public client_id (openai_chatgpt_params.CLIENT_ID) with no client_secret
    and no entry in oc8.oauth.providers (see that module's own docstring).
    Refresh tokens ROTATE on this provider -- persist_tokens below always
    writes whatever refresh_token this response returned, even though most
    other providers' refresh responses omit one (meaning "unchanged")."""
    from oc8.oauth.openai_chatgpt_params import CLIENT_ID, TOKEN_URL

    if conn.refresh_secret_ref is None:
        conn.status = "needs_reauth"
        await db.flush()
        raise OAuthReauthRequired("no refresh token stored for this connection")
    try:
        refresh_token = await resolve_secret(
            db, tenant_id=conn.tenant_id, ref=conn.refresh_secret_ref
        )
    except SecretNotFound:
        conn.status = "needs_reauth"
        await db.flush()
        raise OAuthReauthRequired("refresh token secret missing") from None
    async with get_client() as client:
        resp = await client.post(
            TOKEN_URL,
            json={
                "client_id": CLIENT_ID,
                "grant_type": "refresh_token",
                "refresh_token": refresh_token,
            },
        )
    if resp.status_code >= 400:
        body: dict[str, object] = {}
        try:
            body = resp.json()
        except ValueError:
            pass
        error = body.get("error")
        # Both of these mean the stored refresh token is permanently dead, so
        # the row has to say so -- otherwise nothing ever prompts the operator
        # to reconnect and the connection just fails identically forever.
        # `invalid_grant` is what a REVOKED or expired refresh token actually
        # returns and used to fall through to the generic OAuthExchangeFailed
        # below with `status` left "active"; `_post_token` (the non-device-code
        # refresh path in this same module) has always mapped it to
        # OAuthReauthRequired, and this mirrors it.
        if error in ("refresh_token_reused", "invalid_grant"):
            conn.status = "needs_reauth"
            await db.flush()
            raise OAuthReauthRequired(
                "refresh token was already rotated -- reauth required"
                if error == "refresh_token_reused"
                else "refresh token rejected by the provider"
            )
        raise OAuthExchangeFailed(f"refresh failed ({resp.status_code})")
    try:
        refreshed: dict[str, object] = resp.json()
    except ValueError:
        # Every other JSON-body read in this module wraps this; a non-JSON 200
        # was the one that escaped as a bare ValueError.
        raise OAuthExchangeFailed(f"provider returned non-JSON ({resp.status_code})") from None
    tokens = _parse(refreshed)
    await persist_tokens(db, tenant_id=conn.tenant_id, connection_id=conn.id, tokens=tokens)
    conn.expires_at = expiry_from(tokens.expires_in)
    if tokens.id_token:
        account_id = extract_chatgpt_account_id(tokens.id_token)
        if account_id:
            conn.provider_metadata = {**conn.provider_metadata, "chatgpt_account_id": account_id}
    await db.flush()
    return tokens.access_token


_JWT_LIFETIME_SECONDS = 3600

#: In-process cache for delegated (domain-wide-delegation) tokens, keyed on
#: (tenant_id, connection_id, subject) -- NOT persisted, and deliberately
#: separate from `access_secret_ref`/`expires_at`, which cache exactly one
#: identity per connection (the self-identity case `_mint_service_account`
#: already uses).
#: A connection with N delegated mailboxes re-resolves its environment PER TOOL
#: CALL (the run's access decision, `runtime_env.run_mcp_env`; the pool reuses
#: a session only while every minted token is unchanged), so without this cache
#: every tool call -- including ones that touch none of the delegated mailboxes
#: -- would pay one JWT-sign-plus-HTTP-round-trip per configured mailbox. A
#: cached token is also what keeps the pooled session's key stable.
#: `EXPIRY_SKEW_SECONDS` (already defined above) is the same freshness margin
#: `get_access_token`'s own cache uses.
#:
#: `tenant_id` is part of the key even though `connection_id` is already a UUID:
#: this dict is process-wide and shared by every tenant, and a cache that can be
#: read without the tenant ever being compared is exactly the kind of gap that
#: only stays theoretical until something else starts passing connection ids
#: around. `mint_delegated_token` ALSO validates the row before consulting the
#: cache, so `status`/ownership are re-checked on a hit -- see there.
_delegated_token_cache: dict[tuple[uuid.UUID, uuid.UUID, str], tuple[str, dt.datetime]] = {}


def invalidate_delegated_tokens(connection_id: uuid.UUID) -> None:
    """Forget every cached delegated token for one connection.

    Two callers, both cases where a cached token outlives the authority it was
    minted under:

    * `oauth/provisioning.py` when a service account's key material is stored
      again (`docs/GOOGLE_WORKSPACE.md` tells an admin to rotate a leaked key by
      resubmitting the setup form). Google access tokens outlive the key that
      minted them, so without this the setup probe would hit the cache and
      report success for a delegation configuration that was never re-verified
      against the NEW key -- a false green on the one flow whose entire purpose
      is to verify the new key.
    * `api/v1/oauth.py`'s disconnect, which deletes the row and its secrets; a
      still-cached delegated token would otherwise stay servable for up to an
      hour after the connection an operator believes they revoked is gone.
    """
    for key in [k for k in _delegated_token_cache if k[1] == connection_id]:
        del _delegated_token_cache[key]
    # The same holds for tokens minted for another resource.
    for scoped in [k for k in _scoped_token_cache if k[1] == connection_id]:
        del _scoped_token_cache[scoped]


def _build_service_account_jwt(
    *, client_email: str, private_key_pem: str, scope: str, token_url: str, subject: str | None
) -> str:
    now = dt.datetime.now(tz=dt.UTC)
    claims: dict[str, object] = {
        "iss": client_email,
        "scope": scope,
        "aud": token_url,
        "iat": int(now.timestamp()),
        "exp": int((now + dt.timedelta(seconds=_JWT_LIFETIME_SECONDS)).timestamp()),
    }
    if subject:
        claims["sub"] = subject
    return _pyjwt.encode(claims, private_key_pem, algorithm="RS256")


async def _post_service_account_assertion(conn: m.OAuthConnection, assertion: str) -> TokenResponse:
    """Posts to `conn.provider`'s own token URL -- never a literal `"google"`,
    matching `_mint_client_credentials`'s existing pattern (`_token_url_for`,
    `conn.provider`) rather than hardcoding a vendor string in this shared
    module."""
    return _parse(
        await _post_token(
            conn.provider,
            {"grant_type": "urn:ietf:params:oauth:grant-type:jwt-bearer", "assertion": assertion},
            url=_token_url_for(conn),
        )
    )


async def _mint_service_account(db: AsyncSession, conn: m.OAuthConnection) -> str:
    """Re-mint the connection's own (non-delegated) token, scoped to whatever
    the provisioner wrote onto `conn.scopes`. Cached normally via
    `access_secret_ref`/`expires_at`, exactly like `_mint_client_credentials`
    -- this is the single-identity case (Shared Drive access, the setup-time
    consent probe), not domain-wide delegation.

    The scope comes off the ROW, never from a constant here. A hardcoded
    `https://www.googleapis.com/auth/drive` used to live in this module, which
    `mint_delegated_token`'s docstring (just below) correctly calls out as the
    vendor-specific-logic-in-core this plan's Global Constraints forbid: the
    second `service_account` provider to arrive would silently be handed a
    Google Drive scope and discover it as an opaque runtime rejection. The
    per-provider value lives with the per-provider provisioner
    (`oauth/provisioning.py`), next to the delegated scope it already owns."""
    assert conn.refresh_secret_ref is not None  # holds the PEM private key
    scope = " ".join(conn.scopes or [])
    if not scope:
        raise OAuthError(
            f"connection {conn.id} has no scopes recorded, so there is nothing to mint a "
            "service-account token FOR -- re-submit this integration's setup form, which "
            "is what writes the provider's self-identity scope onto the connection"
        )
    private_key_pem = await resolve_secret(
        db, tenant_id=conn.tenant_id, ref=conn.refresh_secret_ref
    )
    assertion = _build_service_account_jwt(
        client_email=conn.account_label,
        private_key_pem=private_key_pem,
        scope=scope,
        token_url=get_provider(conn.provider).token_url,
        subject=None,
    )
    tokens = await _post_service_account_assertion(conn, assertion)
    await persist_tokens(db, tenant_id=conn.tenant_id, connection_id=conn.id, tokens=tokens)
    conn.expires_at = expiry_from(tokens.expires_in)
    await db.flush()
    return tokens.access_token


async def mint_delegated_token(
    db: AsyncSession, *, tenant_id: uuid.UUID, connection_id: uuid.UUID, subject: str, scope: str
) -> str:
    """Mint a token impersonating `subject` (domain-wide delegation) via this
    service account's stored private key, cached per
    `(tenant_id, connection_id, subject)` -- see `_delegated_token_cache`'s
    module-level docstring for why this must be cached, not re-minted per call.
    `scope` is always supplied by the caller (never a default baked in here):
    the manifest-declared `SetupOAuthProvision.delegated_scope` (Task 12) is
    what a plugin actually authorized in the Workspace Admin Console -- a
    hardcoded scope string in this shared module would be exactly the
    vendor-specific-logic-in-core this plan's Global Constraints forbid.

    The row is loaded and validated BEFORE the cache is consulted, matching
    `get_access_token`'s own discipline two screens up. Answering from the
    cache first (as this used to) skipped both the `tenant_id` ownership check
    and the `status == "active"` check for the entire life of a cached entry,
    so a connection revoked or re-keyed a minute ago kept serving tokens.
    `_live_connection` is one unlocked primary-key SELECT; the round trip the
    cache exists to avoid is the JWT-sign-plus-HTTPS mint below, not this."""
    conn = await _live_connection(db, tenant_id, connection_id)
    if conn.grant_type != "service_account":
        raise ValueError(
            f"connection {connection_id} is grant_type={conn.grant_type!r}, not "
            "service_account -- domain-wide delegation only applies to a Google "
            "service account"
        )

    now = dt.datetime.now(tz=dt.UTC)
    cache_key = (tenant_id, connection_id, subject)
    cached = _delegated_token_cache.get(cache_key)
    if cached is not None and cached[1] > now + dt.timedelta(seconds=EXPIRY_SKEW_SECONDS):
        return cached[0]

    assert conn.refresh_secret_ref is not None
    private_key_pem = await resolve_secret(db, tenant_id=tenant_id, ref=conn.refresh_secret_ref)
    assertion = _build_service_account_jwt(
        client_email=conn.account_label,
        private_key_pem=private_key_pem,
        scope=scope,
        token_url=get_provider(conn.provider).token_url,
        subject=subject,
    )
    tokens = await _post_service_account_assertion(conn, assertion)
    expires_at = now + dt.timedelta(seconds=_JWT_LIFETIME_SECONDS)
    _delegated_token_cache[cache_key] = (tokens.access_token, expires_at)
    return tokens.access_token

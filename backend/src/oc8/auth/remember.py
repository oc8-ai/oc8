"""Stay signed in: a rotating remember token in an httpOnly cookie.

The access token lives `jwt_ttl_seconds` and can only be renewed while it is
still valid, so somebody who closed the installed app for over an hour had to
sign in again. Every full Community password sign-in now also hands the
browser a remember token: 256 random bits in an httpOnly, `SameSite=Strict`
cookie scoped to the session routes, never readable by the page. Only its
SHA-256 is stored (`member_session`). `POST /auth/session/refresh` swaps it
for a fresh access token and the next token of the same family, valid for
another `remember_session_days` (sliding).

Rotation and reuse. The next token is derived from the presented one
(`HMAC(key, token)`), so two tabs that refresh with the same cookie at once
both get the SAME successor: the refreshes take the family lock in turn
(`_lock_family`), and the later one, finding the token rotated less
than `REUSE_GRACE` ago, answers with that successor instead of treating the
race as theft. A rotated token presented after the grace was copied: the
whole family (the device's sign-in) is revoked, so the real device is signed
out too and the thief's copy is worthless.

Locking. One lock per family -- a transaction-scoped advisory lock on a hash
of `family_id` -- is the only lock anything takes before touching a family:
rotate, sign-out, a refused refresh, reuse, and `revoke_all` (which takes
the member's family locks in ascending key order). A family with any revoked
link refuses to rotate, so a successor written beside a revocation dies too.

Design: docs/superpowers/specs/2026-12-08-stay-signed-in-design.md (saas repo).
No token is ever logged here.
"""

from __future__ import annotations

import base64
import datetime as dt
import hashlib
import hmac
import logging
import math
import secrets
import uuid
from ipaddress import IPv6Address, ip_address
from urllib.parse import urlsplit

from fastapi import HTTPException, Request, Response, status
from sqlalchemy import delete, func, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m
from oc8.auth.password import password_fingerprint
from oc8.auth.provider import DevIdentityProvider, get_identity_provider
from oc8.config import get_settings
from oc8.db.base import uuid7
from oc8.db.session import tenant_session

logger = logging.getLogger(__name__)

COOKIE_NAME = "oc8_remember"
#: The auth routes: `/auth/session/refresh` and `/auth/session/sign-out`
#: read the cookie, and so do `/auth/logout` and the second-factor enrolment
#: routes (`mark_second_factor`), which sit beside the session routes, not
#: under them. Deliberately not the refresh route itself (as the design first
#: said): a cookie scoped to `/session/refresh` never reaches sign-out, which
#: must revoke this device. The cookie is httpOnly (no script reads it) and
#: `SameSite=Strict`; every route that reads it either checks the same-origin
#: header or is bearer-authenticated and only reads it to confirm the same
#: member.
COOKIE_PATH = "/api/v1/auth"
#: The header a refresh or sign-out must carry, with a same-origin `Origin`.
#: A cross-site page cannot set it without a CORS preflight; the same name
#: the SaaS session routes use.
CSRF_HEADER = "X-OC8-Auth"
#: How long after a rotation the old token still yields its successor.
REUSE_GRACE = dt.timedelta(seconds=30)
#: The stored user-agent label is cut to this many characters.
DEVICE_LABEL_MAX = 120


class RememberRefused(Exception):
    """The token is unknown, expired, revoked, or was reused."""


def enabled() -> bool:
    """Only the Community provider remembers devices; `0` days turns it off."""
    return get_settings().remember_session_days > 0 and isinstance(
        get_identity_provider(), DevIdentityProvider
    )


def _lifetime() -> dt.timedelta:
    return dt.timedelta(days=get_settings().remember_session_days)


def _hash(raw: str) -> str:
    return hashlib.sha256(raw.encode()).hexdigest()


def _successor_of(raw: str) -> str:
    """The next token of the chain. Unpredictable without the server key,
    and the same every time for the same token (see the module docstring)."""
    key = hashlib.sha256(b"oc8-remember-rotation\0" + get_settings().jwt_secret.encode()).digest()
    digest = hmac.new(key, raw.encode(), hashlib.sha256).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode()


def device_label(user_agent: str | None) -> str:
    """A short, printable label of the browser, never more."""
    label = "".join(ch for ch in (user_agent or "") if ch.isprintable())
    return label.strip()[:DEVICE_LABEL_MAX]


async def _prune(db: AsyncSession, member_id: uuid.UUID, now: dt.datetime) -> None:
    """Delete the member's expired rows, best effort: rows another
    transaction holds are skipped (`SKIP LOCKED`), so pruning never waits
    and can never be part of a deadlock. The next sign-in prunes them."""
    expired = (
        select(m.MemberSession.id)
        .where(m.MemberSession.member_id == member_id, m.MemberSession.expires_at < now)
        .with_for_update(skip_locked=True)
    )
    await db.execute(delete(m.MemberSession).where(m.MemberSession.id.in_(expired)))


def _family_lock_key(family_id: uuid.UUID) -> int:
    """A signed 64-bit advisory-lock key for one family, namespaced so it
    meets no other user of advisory locks."""
    digest = hashlib.sha256(b"oc8-member-session-family\0" + family_id.bytes).digest()
    return int.from_bytes(digest[:8], "big", signed=True)


async def _lock_family(db: AsyncSession, family_id: uuid.UUID) -> None:
    """THE lock of a family, held to the end of the transaction. Every
    operation on a family takes it first -- rotate, revoke_family (sign-out,
    a refused refresh, reuse) and revoke_all -- so they are serialised per
    family and no other lock is taken before it. Re-entrant: a refresh that
    revokes its own family takes it again for free."""
    await db.execute(
        text("SELECT pg_advisory_xact_lock(CAST(:key AS bigint))"),
        {"key": _family_lock_key(family_id)},
    )


async def _family_revoked(db: AsyncSession, family_id: uuid.UUID) -> bool:
    found = await db.execute(
        select(m.MemberSession.id)
        .where(m.MemberSession.family_id == family_id, m.MemberSession.revoked_at.is_not(None))
        .limit(1)
    )
    return found.first() is not None


async def issue(
    db: AsyncSession, member_id: uuid.UUID, user_agent: str | None, *, second_factor: bool = False
) -> str:
    """Start a new device sign-in for the member; returns the raw token.

    `second_factor` says the sign-in proved one (a TOTP, passkey, mailed or
    recovery code): a refresh refuses a family without it once the member
    owes a code. No role is stored: a refresh mints the role claim a password
    sign-in gets today (`password_login_role`), never one a sign-in carried."""
    member = await db.get(m.OrgMember, member_id)
    if member is None or member.deleted_at is not None or member.password_hash is None:
        raise RememberRefused()
    now = dt.datetime.now(tz=dt.UTC)
    await _prune(db, member_id, now)
    raw = secrets.token_urlsafe(32)
    db.add(
        m.MemberSession(
            tenant_id=member.tenant_id,
            member_id=member_id,
            family_id=uuid7(),
            token_hash=_hash(raw),
            password_fp=password_fingerprint(member.password_hash),
            second_factor_at=now if second_factor else None,
            user_agent=device_label(user_agent),
            expires_at=now + _lifetime(),
            last_used_at=now,
        )
    )
    await db.flush()
    return raw


async def _fresh(db: AsyncSession, **where: object) -> m.MemberSession | None:
    """The row as committed now (read after the family lock is held)."""
    query = select(m.MemberSession).filter_by(**where).execution_options(populate_existing=True)
    return (await db.execute(query)).scalar_one_or_none()


async def rotate(db: AsyncSession, raw: str) -> tuple[m.MemberSession, str]:
    """Spend `raw` for the next token of its family.

    Returns the successor's row and raw token. Raises `RememberRefused` for
    an unknown, expired or revoked token, and for a reused one -- after
    revoking its family, which the caller commits."""
    now = dt.datetime.now(tz=dt.UTC)
    token_hash = _hash(raw)
    family_id = (
        await db.execute(
            select(m.MemberSession.family_id).where(m.MemberSession.token_hash == token_hash)
        )
    ).scalar_one_or_none()
    if family_id is None:
        raise RememberRefused()
    await _lock_family(db, family_id)
    row = await _fresh(db, token_hash=token_hash)
    # Any revoked link revokes the family: a successor minted while a
    # revocation ran must not keep it alive.
    if row is None or row.revoked_at is not None or await _family_revoked(db, family_id):
        raise RememberRefused()
    successor_raw = _successor_of(raw)
    if row.rotated_at is not None:
        if now - row.rotated_at <= REUSE_GRACE and row.replaced_by is not None:
            successor = await _fresh(db, id=row.replaced_by)
            if (
                successor is not None
                and successor.revoked_at is None
                and successor.rotated_at is None
                and successor.expires_at > now
                and hmac.compare_digest(successor.token_hash, _hash(successor_raw))
            ):
                successor.last_used_at = now
                return successor, successor_raw
        await revoke_family(db, row.family_id)
        raise RememberRefused()
    if row.expires_at <= now:
        raise RememberRefused()
    successor = m.MemberSession(
        id=uuid7(),
        tenant_id=row.tenant_id,
        member_id=row.member_id,
        family_id=row.family_id,
        token_hash=_hash(successor_raw),
        password_fp=row.password_fp,
        second_factor_at=row.second_factor_at,
        user_agent=row.user_agent,
        expires_at=now + _lifetime(),
        last_used_at=now,
    )
    db.add(successor)
    row.rotated_at = now
    row.replaced_by = successor.id
    row.last_used_at = now
    await _prune(db, row.member_id, now)
    await db.flush()
    return successor, successor_raw


async def revoke_family(db: AsyncSession, family_id: uuid.UUID) -> None:
    """Revoke every link of one device's sign-in, under the family lock."""
    await _lock_family(db, family_id)
    await db.execute(
        update(m.MemberSession)
        .where(m.MemberSession.family_id == family_id, m.MemberSession.revoked_at.is_(None))
        .values(revoked_at=dt.datetime.now(tz=dt.UTC))
    )


async def revoke_current(db: AsyncSession, raw: str) -> None:
    """Sign this device out: its whole family, not only the presented link."""
    row = (
        await db.execute(select(m.MemberSession).where(m.MemberSession.token_hash == _hash(raw)))
    ).scalar_one_or_none()
    if row is not None:
        await revoke_family(db, row.family_id)


async def revoke_all(db: AsyncSession, member_id: uuid.UUID) -> None:
    """Sign the member out on every device.

    Also sets the member's revocation epoch (`org_member.sessions_revoked_at`):
    a renewal or refresh of a session that started before it is refused, so a
    device that is open right now cannot keep itself alive (see
    `session_predates_revocation`). Call this BEFORE writing the member row
    (a new password hash, `lock_member`, a soft delete): it takes the family
    locks first, and the member-row write comes last, so the lock order is the
    same as a refresh's (family lock, then member row).

    Takes each family's lock, in one stable order (ascending lock key), then
    revokes in one UPDATE. A refresh holds exactly one family lock and takes
    nothing before it, so it cannot deadlock with this. A family this missed
    (signed in after the first SELECT) is caught by the UPDATE, which runs on
    a fresh snapshot; a successor written after the UPDATE is refused anyway,
    because `rotate` refuses a family with any revoked link."""
    families = (
        await db.execute(
            select(m.MemberSession.family_id)
            .where(m.MemberSession.member_id == member_id, m.MemberSession.revoked_at.is_(None))
            .distinct()
        )
    ).scalars()
    for family_id in sorted(families, key=_family_lock_key):
        await _lock_family(db, family_id)
    await db.execute(
        update(m.MemberSession)
        .where(m.MemberSession.member_id == member_id, m.MemberSession.revoked_at.is_(None))
        .values(revoked_at=dt.datetime.now(tz=dt.UTC))
    )
    await db.execute(
        update(m.OrgMember)
        .where(m.OrgMember.id == member_id)
        .values(sessions_revoked_at=dt.datetime.now(tz=dt.UTC))
        .execution_options(synchronize_session=False)
    )


async def mark_second_factor(request: Request, tenant_id: uuid.UUID, member_id: uuid.UUID) -> None:
    """A member just enrolled a second factor on this device: record on its
    remember family that it has one, so its next refresh is not refused for
    lacking a code. Other password-only devices of the member stay refused.

    Only when the request carries a remember cookie that belongs to
    `member_id` (the cookie is `COOKIE_PATH`-scoped, so it arrives on the
    enrolment routes). Best effort in its own transaction: the enrolment has
    already committed, a failure here only costs this device a sign-in later.
    Never logs the token."""
    raw = request.cookies.get(COOKIE_NAME)
    if not raw or not enabled():
        return
    try:
        async with tenant_session(tenant_id) as db:
            family_id = (
                await db.execute(
                    select(m.MemberSession.family_id).where(
                        m.MemberSession.token_hash == _hash(raw),
                        m.MemberSession.member_id == member_id,
                    )
                )
            ).scalar_one_or_none()
            if family_id is None:
                return
            await _lock_family(db, family_id)
            await db.execute(
                update(m.MemberSession)
                .where(
                    m.MemberSession.family_id == family_id,
                    m.MemberSession.revoked_at.is_(None),
                    m.MemberSession.second_factor_at.is_(None),
                )
                .values(second_factor_at=dt.datetime.now(tz=dt.UTC))
            )
    except Exception:
        logger.exception("could not record the second factor on the device's session")


def session_predates_revocation(
    revoked_at: dt.datetime | None, started_at: int | dt.datetime
) -> bool:
    """True when a session that started at `started_at` is ended by the
    member's revocation epoch.

    A token's `auth_time` is whole seconds, the epoch has microseconds, so the
    epoch is rounded DOWN to the second and a session is ended when it started
    in that second or earlier: a token minted in the same second as the
    revocation might predate it, and being wrong that way only asks a person to
    sign in again. A session of a later second is never ended."""
    if revoked_at is None:
        return False
    if isinstance(started_at, dt.datetime):
        return started_at <= revoked_at
    return started_at <= int(revoked_at.timestamp())


async def family_predates_revocation(
    db: AsyncSession, family_id: uuid.UUID, revoked_at: dt.datetime | None
) -> bool:
    """True when the device's sign-in (the family's oldest link) is no later
    than the member's revocation epoch."""
    if revoked_at is None:
        return False
    started = (
        await db.execute(
            select(func.min(m.MemberSession.created_at)).where(
                m.MemberSession.family_id == family_id
            )
        )
    ).scalar_one_or_none()
    return started is not None and session_predates_revocation(revoked_at, started)


# --- HTTP ---------------------------------------------------------------------


def _forwarded_proto(request: Request) -> str | None:
    """`X-Forwarded-Proto`, believed only from a trusted proxy (the same
    `trusted_proxies` the rate limits use), and read like `X-Forwarded-For`
    in `oc8.api.deps.client_address`: from the right, past the entries the
    other `trusted_proxy_hops - 1` proxies appended, so the value is the one
    the outermost trusted proxy wrote for the client's own connection."""
    try:
        peer = ip_address(request.client.host) if request.client is not None else None
    except ValueError:
        return None
    if isinstance(peer, IPv6Address) and peer.ipv4_mapped is not None:
        peer = peer.ipv4_mapped
    trusted = get_settings().trusted_proxy_networks
    if peer is None or not any(peer in network for network in trusted):
        return None
    lines = request.headers.getlist("x-forwarded-proto")
    entries = [e.strip().lower() for line in lines for e in line.split(",") if e.strip()]
    if not entries:
        return None
    skip = max(get_settings().trusted_proxy_hops, 1) - 1
    chain = entries[: len(entries) - skip] if skip < len(entries) else entries[:1]
    value = chain[-1]
    return value if value in ("http", "https") else None


def request_scheme(request: Request) -> str:
    return _forwarded_proto(request) or request.url.scheme


def _origin(scheme: str, host: str) -> str:
    host = host.strip().lower()
    default = {"http": ":80", "https": ":443"}.get(scheme)
    if default and host.endswith(default):
        host = host[: -len(default)]
    return f"{scheme}://{host}"


def _origin_of(url: str) -> str | None:
    """The origin of `url`, or None when it is no http(s) URL. A value
    `urlsplit` cannot read (an unclosed `[`) is None too: a malformed
    configured origin must not turn every refresh into a 500, and a
    malformed `Origin` header is simply not an allowed one."""
    try:
        parts = urlsplit(url.strip())
    except ValueError:
        return None
    if parts.scheme not in ("http", "https") or not parts.netloc:
        return None
    return _origin(parts.scheme, parts.netloc)


def require_same_origin(request: Request) -> None:
    """CSRF: the custom header, and an `Origin` that is this site's own (or
    one the operator already allows, `cors_origins` / `frontend_base_url`)."""
    origin = _origin_of(request.headers.get("origin") or "")
    allowed = {_origin(request_scheme(request), request.headers.get("host", ""))}
    settings = get_settings()
    for url in [*settings.cors_origin_list, settings.frontend_base_url]:
        known = _origin_of(url)
        if known is not None:
            allowed.add(known)
    if request.headers.get(CSRF_HEADER) != "1" or origin is None or origin not in allowed:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "cross-site request refused")


def set_cookie(response: Response, request: Request, raw: str, expires_at: dt.datetime) -> None:
    remaining = (expires_at - dt.datetime.now(tz=dt.UTC)).total_seconds()
    max_age = max(0, min(math.ceil(remaining), int(_lifetime().total_seconds())))
    response.set_cookie(
        COOKIE_NAME,
        raw,
        max_age=max_age,
        path=COOKIE_PATH,
        secure=request_scheme(request) == "https",
        httponly=True,
        samesite="strict",
    )


def clear_cookie(response: Response, request: Request) -> None:
    response.delete_cookie(
        COOKIE_NAME,
        path=COOKIE_PATH,
        secure=request_scheme(request) == "https",
        httponly=True,
        samesite="strict",
    )


async def remember_device(
    db: AsyncSession,
    request: Request,
    response: Response,
    *,
    member_id: uuid.UUID,
    second_factor: bool = False,
) -> None:
    """At a full sign-in: start a device session and set its cookie. Does
    nothing when the feature is off or another identity provider signs in.
    `second_factor` when the sign-in answered a second-factor challenge.
    The caller commits."""
    if not enabled():
        return
    try:
        raw = await issue(
            db, member_id, request.headers.get("user-agent"), second_factor=second_factor
        )
    except RememberRefused:
        return  # no member with a password: nothing a refresh could ever accept
    set_cookie(response, request, raw, dt.datetime.now(tz=dt.UTC) + _lifetime())

"""Who a person is for a SharePoint source: the principals of `access.py` they hold.

Core asks the resolver once per search and source (`oc8.knowledge.access`):

* **Nobody** (`member_id=None`) holds ``ms:tenant:<tid>`` only, the tenant read
  from the source's own app token -- and nothing at all when core asks
  `verified_only` (the source's `org_wide_without_sign_in` is off).
* **A person** is known only through their own active Microsoft sign-in in the
  source's tenant: its subject ``{tid}:{oid}`` names their Entra object id.
  E-mail is not an identity, and an organisation sign-in or another member's
  never stands in for theirs. Without one they hold the tenant principal only,
  or nothing when `verified_only`: oc8 cannot tell them from a B2B guest.
* With one, Graph is read with the **source's** app login (never the person's
  token): ``/users/{oid}`` for the user type and ``/users/{oid}/transitiveMemberOf``
  for every group, every page. A member holds ``ms:user:<oid>``, each
  ``ms:group:<id>`` and ``ms:tenant:<tid>``. A guest -- or a user whose type
  Graph does not say -- holds no tenant principal: "everyone in the
  organisation" never reaches a B2B guest.
* Fail closed: a user Graph no longer has, a Graph error, a member offboarded
  in oc8, an app token without a tenant -- the empty set. An error is logged
  and not remembered.

`verified_only` changes nothing for a person with their own sign-in: Graph's
``userType`` already decides whether they hold the tenant principal.

Graph answers are cached in process for `CACHE_TTL` seconds per (oc8 tenant,
member, source tenant, oid), at most `CACHE_MAX` entries. The sign-in is looked
up on every call, so a disconnected or revoked sign-in drops its groups at
once; group changes in Entra reach oc8 within the TTL.
"""

from __future__ import annotations

import logging
import time
import uuid
from collections import OrderedDict
from typing import Any
from urllib.parse import quote

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m
from oc8.knowledge.connectors.context import SourceAuthContext

from .access import _GUID, API, GraphSession, tenant_of_token

logger = logging.getLogger("oc8.plugin.microsoft365.connector")

FAMILY = "microsoft365_files"
CACHE_TTL = 600.0
CACHE_MAX = 10_000
_GROUP_TYPE = "#microsoft.graph.group"

_clock = time.monotonic
_cache: OrderedDict[Any, tuple[float, frozenset[str]]] = OrderedDict()


#: How often the same source's failed sign-in is warned about: every search
#: hits it, and one line per search buries the log.
WARN_EVERY = 600.0
_warned: dict[object, float] = {}


def clear_cache() -> None:
    _cache.clear()
    _warned.clear()


def _warn_no_token(source_id: uuid.UUID, exc: Exception) -> None:
    """One warning per source and `WARN_EVERY`, without the traceback (that is
    at debug level): a login that cannot sign in is a setup state, not a bug."""
    now = _clock()
    last = _warned.get(source_id)
    if last is None or now - last >= WARN_EVERY:
        _warned[source_id] = now
        logger.warning(
            "microsoft365: no app token for source %s (%s: %s); it shows nothing",
            source_id,
            type(exc).__name__,
            exc,
        )
    logger.debug("microsoft365: no app token for source %s", source_id, exc_info=True)


def _warn_unreadable_groups(member_id: uuid.UUID, source_id: uuid.UUID, exc: Exception) -> None:
    """Like `_warn_no_token`, per (member, source): every search of that person
    hits it until Graph answers again."""
    now = _clock()
    key = (member_id, source_id)
    last = _warned.get(key)
    if last is None or now - last >= WARN_EVERY:
        _warned[key] = now
        logger.warning(
            "microsoft365: groups of member %s unreadable for source %s (%s: %s); "
            "they see none of its restricted documents",
            member_id,
            source_id,
            type(exc).__name__,
            exc,
        )
    logger.debug(
        "microsoft365: groups of member %s unreadable for source %s",
        member_id,
        source_id,
        exc_info=True,
    )


def _cache_get(key: Any) -> frozenset[str] | None:
    entry = _cache.get(key)
    if entry is None:
        return None
    expires, value = entry
    if _clock() >= expires:
        del _cache[key]
        return None
    _cache.move_to_end(key)
    return value


def _cache_put(key: Any, value: frozenset[str]) -> None:
    _cache[key] = (_clock() + CACHE_TTL, value)
    _cache.move_to_end(key)
    while len(_cache) > CACHE_MAX:
        _cache.popitem(last=False)


async def own_connection(
    db: AsyncSession, *, tenant_id: uuid.UUID, member_id: uuid.UUID, tid: str
) -> tuple[m.OAuthConnection, str] | None:
    """The member's own active Microsoft sign-in in directory `tid` and the
    Entra object id it names, newest first; None when they have none there.
    Shared, organisation and other members' sign-ins never count."""
    rows = await db.scalars(
        select(m.OAuthConnection)
        .where(
            m.OAuthConnection.tenant_id == tenant_id,
            m.OAuthConnection.provider == "microsoft",
            m.OAuthConnection.owner_member_id == member_id,
            m.OAuthConnection.grant_type == "authorization_code",
            m.OAuthConnection.status == "active",
        )
        .order_by(m.OAuthConnection.created_at.desc())
    )
    for conn in rows:
        subject = (conn.provider_metadata or {}).get("subject")
        if not isinstance(subject, str):
            continue
        sub_tid, _, oid = subject.partition(":")
        if sub_tid.lower() == tid and _GUID.match(oid):
            return conn, oid
    return None


async def _own_object_id(
    db: AsyncSession, *, tenant_id: uuid.UUID, member_id: uuid.UUID, tid: str
) -> str | None:
    """The Entra object id of `own_connection`, or None."""
    own = await own_connection(db, tenant_id=tenant_id, member_id=member_id, tid=tid)
    return own[1] if own is not None else None


class _Unreadable(Exception):
    """Graph did not answer as expected; the person maps to nothing."""


async def _directory_principals(graph: GraphSession, *, oid: str, tid: str) -> frozenset[str]:
    """The person's principals as Graph knows them; empty for a user Graph does
    not have. Raises `_Unreadable` on any other failure."""
    user_url = f"{API}/users/{quote(oid, safe='')}"
    resp = await graph.get(f"{user_url}?$select=id,userType")
    if resp.status_code == 404:
        return frozenset()
    if resp.status_code != 200:
        raise _Unreadable(f"user lookup answered {resp.status_code}")
    user = resp.json()
    user_id = user.get("id") if isinstance(user, dict) else None
    principals = {f"ms:user:{user_id if isinstance(user_id, str) and user_id else oid}"}
    # Only a confirmed member of the directory is "everyone in the organisation".
    if isinstance(user, dict) and user.get("userType") == "Member":
        principals.add(f"ms:tenant:{tid}")

    url: str | None = f"{user_url}/transitiveMemberOf?$select=id"
    while url is not None:
        if not url.startswith(f"{API}/"):
            # Never carry the app token off Graph.
            raise _Unreadable("membership link is not a Graph link")
        resp = await graph.get(url)
        if resp.status_code != 200:
            raise _Unreadable(f"membership read answered {resp.status_code}")
        payload = resp.json()
        for entry in payload.get("value") or []:
            if not isinstance(entry, dict) or entry.get("@odata.type") != _GROUP_TYPE:
                continue  # directory roles and administrative units are no groups
            gid = entry.get("id")
            if isinstance(gid, str) and gid:
                principals.add(f"ms:group:{gid}")
        next_link = payload.get("@odata.nextLink")
        url = next_link if isinstance(next_link, str) and next_link else None
    return frozenset(principals)


class MicrosoftPrincipalResolver:
    family = FAMILY

    async def principals_for(
        self,
        db: AsyncSession,
        *,
        tenant_id: uuid.UUID,
        member_id: uuid.UUID | None,
        data_source: m.DataSource,
        verified_only: bool,
    ) -> frozenset[str]:
        auth = SourceAuthContext(
            db, tenant_id=tenant_id, connection_id=data_source.oauth_connection_id
        )
        try:
            tid = tenant_of_token(await auth.token())
        except Exception as exc:
            _warn_no_token(data_source.id, exc)
            return frozenset()
        if tid is None:
            logger.warning(
                "microsoft365: the app token of source %s names no tenant; it shows nothing",
                data_source.id,
            )
            return frozenset()
        tid = tid.lower()
        # Unconfirmed: nobody in particular, or a person without their own
        # sign-in, who may as well be a guest. `verified_only` grants them
        # nothing; otherwise "everyone in the organisation".
        tenant_wide = frozenset() if verified_only else frozenset({f"ms:tenant:{tid}"})
        if member_id is None:
            return tenant_wide

        member = await db.get(m.OrgMember, member_id)
        if member is None or member.deleted_at is not None or member.tenant_id != tenant_id:
            return frozenset()
        oid = await _own_object_id(db, tenant_id=tenant_id, member_id=member_id, tid=tid)
        if oid is None:
            return tenant_wide

        key = (tenant_id, member_id, tid, oid)
        cached = _cache_get(key)
        if cached is not None:
            return cached
        try:
            principals = await _directory_principals(GraphSession(auth), oid=oid, tid=tid)
        except Exception as exc:
            # The person may be a guest: a failure must not hand them the
            # organisation's documents. Not cached, the next search asks again.
            _warn_unreadable_groups(member_id, data_source.id, exc)
            return frozenset()
        _cache_put(key, principals)
        return principals

    async def connect_hint(
        self,
        db: AsyncSession,
        *,
        tenant_id: uuid.UUID,
        member_id: uuid.UUID,
        data_source: m.DataSource,
    ) -> str | None:
        """`microsoft` when the member has no own active Microsoft sign-in in
        the source's directory, so they see its organisation-wide documents
        only; None when they have one, or when the source's directory cannot be
        told (then connecting would show them nothing more either)."""
        signed_in = await db.scalar(
            select(m.OAuthConnection.id)
            .where(
                m.OAuthConnection.tenant_id == tenant_id,
                m.OAuthConnection.provider == "microsoft",
                m.OAuthConnection.owner_member_id == member_id,
                m.OAuthConnection.grant_type == "authorization_code",
                m.OAuthConnection.status == "active",
            )
            .limit(1)
        )
        if signed_in is None:
            return "microsoft"
        auth = SourceAuthContext(
            db, tenant_id=tenant_id, connection_id=data_source.oauth_connection_id
        )
        try:
            tid = tenant_of_token(await auth.token())
        except Exception:
            return None
        if tid is None:
            return None
        own = await own_connection(db, tenant_id=tenant_id, member_id=member_id, tid=tid.lower())
        return "microsoft" if own is None else None

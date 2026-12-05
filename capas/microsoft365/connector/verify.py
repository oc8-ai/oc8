"""Can this person still open the file? Asked live, with their own login.

The stored access lists lag a revoke by up to one permission sweep. Right
before answering a person, core (`oc8.knowledge.access.live_check`) asks
this verifier about the top documents of a SharePoint source, and it asks
Graph with the person's OWN delegated token -- never the source's app token,
never a shared sign-in, never another member's:

* `prepare` (database work, outside core's time budget): the sign-in is the
  member's own active Microsoft connection whose subject names the source
  app's tenant (`principals.own_connection`). A guest or foreign-tenant
  sign-in is no sign-in. Without one, nothing is checked (None) and the
  stored decision stands; without any own sign-in the app token is not even
  fetched. A sign-in whose token cannot be had gives a check that answers
  nothing (core drops the hits; the token store's `needs_reauth` stays). An
  app token that fails or names no tenant raises: the check failed.
* `readable` (network only, timed by core): ``GET
  /drives/{d}/items/{i}?$select=id`` per document, in parallel. 200 --
  readable; 403 or 404 -- no longer readable; anything else (401, 429, 5xx,
  a network error) and a URI that is not one of this connector's file URIs
  -- no answer. Core keeps only what is readable. No retries: the check has
  two seconds.

Nothing here writes to the stored lists; the sweep owns them.
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from urllib.parse import quote

import httpx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m
from oc8.knowledge.connectors.context import SourceAuthContext
from oc8.oauth.http import get_client

from .access import API, _parse_file_uri, tenant_of_token
from .principals import FAMILY, own_connection

logger = logging.getLogger("oc8.plugin.microsoft365.connector")

#: Graph answers meaning "this person cannot open the item".
_DENIED = frozenset({403, 404})


async def _readable(client: httpx.AsyncClient, token: str, uri: str) -> bool | None:
    """True / False as Graph answers for `uri`; None when it cannot tell."""
    parsed = _parse_file_uri(uri)
    if parsed is None:
        return None
    drive_id, item_id = parsed
    url = f"{API}/drives/{quote(drive_id, safe='')}/items/{quote(item_id, safe='')}?$select=id"
    try:
        resp = await client.get(url, headers={"Authorization": f"Bearer {token}"})
    except httpx.HTTPError:
        return None
    if resp.status_code == 200:
        return True
    if resp.status_code in _DENIED:
        return False
    return None


async def _has_own_sign_in(db: AsyncSession, *, tenant_id: uuid.UUID, member_id: uuid.UUID) -> bool:
    """Whether the member has any active own Microsoft sign-in, in any
    directory (`own_connection` then picks the one in the source's)."""
    found = await db.scalar(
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
    return found is not None


class _GraphCheck:
    """A prepared check: the person's token, and nothing else. `readable`
    holds no database session, so core may cancel it at any time."""

    def __init__(self, token: str) -> None:
        self._token = token

    async def readable(self, source_uris: list[str]) -> dict[str, bool]:
        async with get_client() as client:
            answers = await asyncio.gather(
                *(_readable(client, self._token, uri) for uri in source_uris)
            )
        return {uri: ok for uri, ok in zip(source_uris, answers, strict=True) if ok is not None}


class _Unconfirmable:
    """The person's own sign-in exists but gave no token (a refused refresh,
    say). Answering nothing makes core drop the hits with its note -- without
    raising, so the sign-in's `needs_reauth`, already flushed by the token
    store, is not rolled back with core's savepoint."""

    async def readable(self, source_uris: list[str]) -> dict[str, bool]:
        return {}


class _NoUsableLogin(Exception):
    """The person has a sign-in, or may have one, that cannot be used now."""


class MicrosoftAccessVerifier:
    family = FAMILY

    async def prepare(
        self,
        db: AsyncSession,
        *,
        tenant_id: uuid.UUID,
        member_id: uuid.UUID,
        data_source: m.DataSource,
    ) -> _GraphCheck | _Unconfirmable | None:
        # No own sign-in at all: nothing to check, and no app token to fetch.
        if not await _has_own_sign_in(db, tenant_id=tenant_id, member_id=member_id):
            return None
        # The source app's tenant: only a sign-in in that directory speaks
        # for this person here. Without it, whether they have one is unknown,
        # so the check fails rather than being skipped.
        app = SourceAuthContext(
            db, tenant_id=tenant_id, connection_id=data_source.oauth_connection_id
        )
        tid = tenant_of_token(await app.token())
        if tid is None:
            raise _NoUsableLogin(f"the app token of source {data_source.id} names no tenant")
        member = await db.get(m.OrgMember, member_id)
        if member is None or member.deleted_at is not None or member.tenant_id != tenant_id:
            return None
        own = await own_connection(db, tenant_id=tenant_id, member_id=member_id, tid=tid.lower())
        if own is None:
            return None
        conn, _oid = own
        # Fetched (and refreshed) here, outside core's time budget.
        try:
            token = await SourceAuthContext(db, tenant_id=tenant_id, connection_id=conn.id).token()
        except Exception:
            logger.warning(
                "microsoft365: the sign-in of member %s gave no token; their checked "
                "documents are left out",
                member_id,
                exc_info=True,
            )
            return _Unconfirmable()
        return _GraphCheck(token)

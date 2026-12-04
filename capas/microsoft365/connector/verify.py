"""Can this person still open the file? Asked live, with their own login.

The stored access lists lag a revoke by up to one permission sweep. Right
before answering a person, core (`oc8.knowledge.access.live_denied`) hands
this verifier the top documents of a SharePoint source, and it asks Graph
with the person's OWN delegated token -- never the source's app token, never
a shared sign-in, never another member's:

* The sign-in is the member's own active Microsoft connection whose subject
  names the source app's tenant (`principals.own_connection`). A guest or
  foreign-tenant sign-in is no sign-in. Without one, nothing can be checked
  (None).
* ``GET /drives/{d}/items/{i}?$select=id`` per document, in parallel:
  200 -- readable; 403 or 404 -- no longer readable, the hit is dropped;
  anything else (401, 429, 5xx, a network error) -- unknown, the stored
  decision stands. No retries: the whole check has two seconds.
* A URI that is not one of this connector's file URIs is not asked about.

Nothing here writes to the stored lists; the sweep owns them.
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from urllib.parse import quote

import httpx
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


class MicrosoftAccessVerifier:
    family = FAMILY

    async def verify(
        self,
        db: AsyncSession,
        *,
        tenant_id: uuid.UUID,
        member_id: uuid.UUID,
        data_source: m.DataSource,
        source_uris: list[str],
    ) -> dict[str, bool] | None:
        # The source app's tenant: only a sign-in in that directory speaks
        # for this person here. Read before any network call to Graph, like
        # every database step (core may cancel this mid-way).
        app = SourceAuthContext(
            db, tenant_id=tenant_id, connection_id=data_source.oauth_connection_id
        )
        try:
            tid = tenant_of_token(await app.token())
        except Exception:
            logger.warning(
                "microsoft365: no app token for source %s; live check skipped",
                data_source.id,
                exc_info=True,
            )
            return None
        if tid is None:
            return None
        member = await db.get(m.OrgMember, member_id)
        if member is None or member.deleted_at is not None or member.tenant_id != tenant_id:
            return None
        own = await own_connection(db, tenant_id=tenant_id, member_id=member_id, tid=tid.lower())
        if own is None:
            return None
        conn, _oid = own
        try:
            token = await SourceAuthContext(db, tenant_id=tenant_id, connection_id=conn.id).token()
        except Exception:
            logger.warning(
                "microsoft365: the sign-in of member %s has no usable token; live check skipped",
                member_id,
                exc_info=True,
            )
            return None

        async with get_client() as client:
            answers = await asyncio.gather(*(_readable(client, token, uri) for uri in source_uris))
        return {uri: ok for uri, ok in zip(source_uris, answers, strict=True) if ok is not None}

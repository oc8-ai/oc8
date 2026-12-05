"""Who SharePoint lets read a file, as the opaque principals core compares.

The vocabulary, all chosen here and only compared by core:

* ``ms:user:<entra object id>`` -- a person;
* ``ms:group:<entra object id>`` -- a Microsoft 365 or security group, expanded
  to its members when a person is resolved, not here;
* ``ms:tenant:<tenant id>`` -- everyone in the organisation.

A grant this module cannot turn into one of them is *unresolved*. Unresolved
grants never widen access: they only make the list incomplete (and so the
document hidden), unless another grant already opens it to the whole tenant.

Grants to an application or a device are ignored too: they give no person
access. Sharing links of scope ``organization`` and ``anonymous`` are ignored. SharePoint
does not show them to people who do not hold the link, so they are not
organisation-wide visibility, and an anonymous link is no right of any person.

Classic SharePoint groups (Owners, Members, Visitors, ...) are expanded through
SharePoint REST, which accepts only a certificate-issued app token for the
site's own host -- `SiteGroupResolver`.
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import re
import weakref
from collections.abc import Iterable
from typing import Any
from urllib.parse import quote, urlsplit

import httpx

from oc8.knowledge.connectors.base import AuthContext, ConnectorError, DocumentAccess
from oc8.oauth.http import get_client

logger = logging.getLogger("oc8.plugin.microsoft365.connector")

API = "https://graph.microsoft.com/v1.0"

#: Why a document ended up hidden, counted per run (`AccessRun.report`).
SITE_GROUP = "site_group"
SITE_USER_WITHOUT_ID = "site_user_without_id"
PERMISSION_READ_FAILED = "permission_read_failed"
OTHER = "other"

_GUID = re.compile(r"^[0-9a-fA-F]{8}-(?:[0-9a-fA-F]{4}-){3}[0-9a-fA-F]{12}$")
_MEMBERSHIP = "i:0#.f|membership|"
_ALL_USERS = "c:0-.f|rolemanager|spo-grid-all-users/"
_EVERYONE = "c:0(.s|true"
_M365_GROUP = "c:0o.c|federateddirectoryclaimprovider|"
_SECURITY_GROUP = "c:0t.c|tenant|"
_OWNERS_SUFFIX = "_o"
_SYSTEM_ACCOUNT = "sharepoint\\system"
# SharePoint REST `PrincipalType` of a SharePoint group nested in another.
_SP_GROUP_PRINCIPAL = 8


def tenant_of_token(token: str) -> str | None:
    """The `tid` claim of our own app token, decoded without verification.

    It labels the tenant principal and authorises nothing: the token is the one
    the identity provider just handed us, and Graph checks it, not this."""
    try:
        payload = token.split(".")[1]
        claims = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
    except (IndexError, ValueError):
        return None
    tid = claims.get("tid") if isinstance(claims, dict) else None
    return tid if isinstance(tid, str) and _GUID.match(tid) else None


def _file_uri(drive_id: str, item_id: str) -> str:
    """One function, listing and fetch must agree byte-for-byte -- same
    discipline as gdrive_source's own `_file_uri` (its docstring explains why
    a mismatch here silently wipes a source)."""
    return f"{API}/drives/{drive_id}/items/{item_id}"


def _parse_file_uri(uri: str) -> tuple[str, str] | None:
    """(drive id, item id) of a `_file_uri`, or None for any other string."""
    prefix = f"{API}/drives/"
    if not uri.startswith(prefix):
        return None
    parts = uri[len(prefix) :].split("/")
    if len(parts) != 3 or parts[1] != "items" or not parts[0] or not parts[2]:
        return None
    return parts[0], parts[2]


#: Throttled (429) or busy (503) answers a retrying session waits out: at most
#: this many attempts per request, each wait capped, all waits together capped.
RETRY_STATUSES = frozenset({429, 503})
RETRY_ATTEMPTS = 3
RETRY_WAIT_CAP = 30.0
RETRY_TOTAL_CAP = 45.0
_sleep = asyncio.sleep


def _retry_after(resp: httpx.Response, attempt: int) -> float:
    """Seconds the answer asks to wait (`Retry-After` in seconds), else a
    doubling default; never more than `RETRY_WAIT_CAP`."""
    value = resp.headers.get("retry-after")
    try:
        wait = float(value) if value is not None else 2.0**attempt
    except ValueError:
        wait = 2.0**attempt
    return max(0.0, min(wait, RETRY_WAIT_CAP))


class GraphSession:
    """GETs with a fresh token per request, so a long sync outlives no token.

    `url` must be on the host the token is for: a Graph token goes to Graph
    only, a SharePoint token to the SharePoint host it was minted for.

    With `retry`, a 429 or 503 is waited out as its `Retry-After` asks, up to
    `RETRY_ATTEMPTS` attempts and `RETRY_TOTAL_CAP` seconds of waiting per
    request; the last answer is returned as it is."""

    def __init__(self, auth: AuthContext, *, retry: bool = False) -> None:
        # Weak: the connector keys each run on its `auth` in a
        # WeakKeyDictionary, and a value holding its own key strongly would
        # never let the entry go.
        self._auth_ref = weakref.ref(auth)
        self._retry = retry

    @property
    def auth(self) -> AuthContext:
        auth = self._auth_ref()
        if auth is None:
            raise ConnectorError("the sync this request belongs to has ended")
        return auth

    async def get(
        self,
        url: str,
        *,
        scope: str | None = None,
        accept: str | None = None,
        follow_redirects: bool = False,
    ) -> httpx.Response:
        waited = 0.0
        attempt = 1
        while True:
            resp = await self._get(
                url, scope=scope, accept=accept, follow_redirects=follow_redirects
            )
            if not self._retry or resp.status_code not in RETRY_STATUSES:
                return resp
            wait = _retry_after(resp, attempt)
            if attempt >= RETRY_ATTEMPTS or waited + wait > RETRY_TOTAL_CAP:
                return resp
            await _sleep(wait)
            waited += wait
            attempt += 1

    async def _get(
        self,
        url: str,
        *,
        scope: str | None,
        accept: str | None,
        follow_redirects: bool,
    ) -> httpx.Response:
        auth = self.auth
        token = await auth.token(scope=scope) if scope else await auth.token()
        headers = {"Authorization": f"Bearer {token}"}
        if accept:
            headers["Accept"] = accept
        async with get_client(follow_redirects=follow_redirects) as client:
            return await client.get(url, headers=headers)


class AccessRun:
    """What one sync run learns about access, and what it could not resolve.

    Created per run (keyed on the run's `AuthContext` by the connector), never
    on the connector itself: that is one object per process, shared by every
    tenant. `report()` counts the documents hidden for each reason; a document
    counts once per reason, however often the run sees it."""

    def __init__(self, auth: AuthContext, *, retry: bool = False) -> None:
        self.graph = GraphSession(auth, retry=retry)
        self._site_groups: SiteGroupResolver | None = None
        self._gaps: dict[str, set[str]] = {}

    async def site_groups(self) -> SiteGroupResolver:
        """The run's resolver, made on first use with the tenant id read from
        the app token. Without one, organisation-wide grants stay unresolved."""
        if self._site_groups is None:
            tenant_id = tenant_of_token(await self.graph.auth.token())
            if tenant_id is None:
                logger.warning(
                    "microsoft365: the app token carries no tenant id; "
                    "organisation-wide grants stay unresolved"
                )
            self._site_groups = SiteGroupResolver(self.graph, tenant_id=tenant_id)
        return self._site_groups

    async def access(self, *, drive_id: str, item_id: str, source_uri: str) -> DocumentAccess:
        reasons: set[str] = set()
        site_groups = await self.site_groups()
        result = await map_permissions(
            self.graph,
            drive_id=drive_id,
            item_id=item_id,
            tenant_id=site_groups.tenant_id,
            site_groups=site_groups,
            reasons=reasons,
        )
        for reason in reasons:
            self._gaps.setdefault(reason, set()).add(source_uri)
        return result

    def note_gap(self, reason: str, source_uri: str) -> None:
        """Count a document left hidden for `reason` outside a permission read."""
        self._gaps.setdefault(reason, set()).add(source_uri)

    def report(self) -> dict[str, int]:
        return {reason: len(uris) for reason, uris in sorted(self._gaps.items())}


class SiteGroupResolver:
    """Members of classic SharePoint groups, resolved once per (site, group).

    One per sync run, so a membership change reaches the next run. SharePoint
    REST is called with a token for the site's own host; a connection that
    cannot mint one (a client secret, say) leaves every site group unresolved.
    Users come back as SharePoint logins and are mapped like `siteUser` grants;
    a SharePoint group inside a group stays unresolved."""

    def __init__(self, graph: GraphSession, *, tenant_id: str | None) -> None:
        self._graph = graph
        self.tenant_id = tenant_id
        self._site_urls: dict[str, str | None] = {}
        self._members: dict[tuple[str, str], tuple[frozenset[str], bool]] = {}
        self._user_ids: dict[str, str | None] = {}
        self._owners: dict[str, frozenset[str] | None] = {}

    async def site_url(self, drive_id: str) -> str | None:
        if drive_id not in self._site_urls:
            url: str | None = None
            try:
                resp = await self._graph.get(
                    f"{API}/drives/{quote(drive_id, safe='')}?$select=id,webUrl,sharePointIds"
                )
                if resp.status_code == 200:
                    site = (resp.json().get("sharePointIds") or {}).get("siteUrl")
                    if isinstance(site, str) and urlsplit(site).scheme == "https":
                        url = site.rstrip("/")
            except (httpx.HTTPError, ValueError):
                logger.warning("microsoft365: site of drive %s unreadable", drive_id, exc_info=True)
            self._site_urls[drive_id] = url
        return self._site_urls[drive_id]

    async def user_id(self, upn: str) -> str | None:
        """The Entra object id behind a sign-in name, or None."""
        if upn not in self._user_ids:
            oid: str | None = None
            try:
                resp = await self._graph.get(f"{API}/users/{quote(upn, safe='@')}?$select=id")
                if resp.status_code == 200:
                    value = resp.json().get("id")
                    oid = value if isinstance(value, str) and _GUID.match(value) else None
            except (httpx.HTTPError, ValueError):
                logger.warning("microsoft365: user lookup failed", exc_info=True)
            self._user_ids[upn] = oid
        return self._user_ids[upn]

    async def group_owners(self, group_id: str) -> frozenset[str] | None:
        """`ms:user:<id>` for each owner of an Entra group (every page), or None
        when they cannot be read in full. Owners that are not users (a service
        principal) grant no person anything and are left out."""
        if group_id not in self._owners:
            owners: set[str] | None = set()
            url: str | None = f"{API}/groups/{group_id}/owners?$select=id"
            try:
                while url and owners is not None:
                    if not url.startswith(f"{API}/"):
                        owners = None
                        break
                    resp = await self._graph.get(url)
                    if resp.status_code != 200:
                        logger.warning(
                            "microsoft365: owners of group %s unreadable (HTTP %s)",
                            group_id,
                            resp.status_code,
                        )
                        owners = None
                        break
                    payload = resp.json()
                    for owner in payload.get("value") or []:
                        oid = owner.get("id") if isinstance(owner, dict) else None
                        kind = owner.get("@odata.type") if isinstance(owner, dict) else None
                        if kind not in (None, "#microsoft.graph.user"):
                            continue
                        if not isinstance(oid, str) or not _GUID.match(oid):
                            owners = None
                            break
                        owners.add(f"ms:user:{oid}")
                    next_link = payload.get("@odata.nextLink")
                    url = next_link if isinstance(next_link, str) else None
            except (httpx.HTTPError, ValueError, AttributeError):
                logger.warning(
                    "microsoft365: owners of group %s unreadable", group_id, exc_info=True
                )
                owners = None
            self._owners[group_id] = frozenset(owners) if owners is not None else None
        return self._owners[group_id]

    async def members(self, drive_id: str, group_id: str) -> tuple[frozenset[str], bool]:
        """(principals, every member resolved). Unresolvable as a whole when the
        group cannot be read: an unread membership must never grant anything."""
        site = await self.site_url(drive_id)
        if site is None or not group_id.isdigit():
            return frozenset(), False
        key = (site, group_id)
        if key not in self._members:
            self._members[key] = await self._read_members(site, group_id)
        return self._members[key]

    async def _read_members(self, site: str, group_id: str) -> tuple[frozenset[str], bool]:
        host = urlsplit(site).netloc
        scope = f"https://{host}/.default"
        url: str | None = f"{site}/_api/web/sitegroups/getbyid({group_id})/users"
        principals: set[str] = set()
        complete = True
        try:
            while url:
                parts = urlsplit(url)
                if parts.scheme != "https" or parts.netloc != host:
                    # The SharePoint token never leaves the host it is for,
                    # nor travels in the clear.
                    return frozenset(), False
                resp = await self._graph.get(
                    url, scope=scope, accept="application/json;odata=nometadata"
                )
                if resp.status_code != 200:
                    logger.warning(
                        "microsoft365: site group %s unreadable (HTTP %s)",
                        group_id,
                        resp.status_code,
                    )
                    return frozenset(), False
                payload = resp.json()
                for member in payload.get("value") or []:
                    if member.get("PrincipalType") == _SP_GROUP_PRINCIPAL:
                        complete = False
                        continue
                    mapped = await _map_login(
                        str(member.get("LoginName") or ""), self.tenant_id, self
                    )
                    if mapped is None:
                        complete = False
                    else:
                        principals.update(mapped)
                next_link = payload.get("odata.nextLink") or payload.get("@odata.nextLink")
                url = next_link if isinstance(next_link, str) else None
        except Exception:
            # A token the connection cannot mint, a network error, a body that
            # is not JSON: the group stays unresolved, the sync goes on.
            logger.warning("microsoft365: site group %s unreadable", group_id, exc_info=True)
            return frozenset(), False
        return frozenset(principals), complete


async def _map_login(
    login: str, tenant_id: str | None, users: SiteGroupResolver
) -> frozenset[str] | None:
    """A SharePoint claims login as principals, or None when unresolved."""
    if login.lower() == _SYSTEM_ACCOUNT:
        # SharePoint's own system account is no person: it neither widens
        # access nor leaves the list incomplete.
        return frozenset()
    if login == _EVERYONE:
        return frozenset({f"ms:tenant:{tenant_id.lower()}"}) if tenant_id else None
    if login.startswith(_ALL_USERS):
        tid = login[len(_ALL_USERS) :]
        if tenant_id and tid.lower() == tenant_id.lower():
            return frozenset({f"ms:tenant:{tenant_id.lower()}"})
        return None
    if login.startswith(_MEMBERSHIP):
        upn = login[len(_MEMBERSHIP) :]
        if not upn:
            return None
        oid = await users.user_id(upn)
        return frozenset({f"ms:user:{oid}"}) if oid else None
    if login.startswith(_M365_GROUP) and login.endswith(_OWNERS_SUFFIX):
        # `<id>_o` is the group's OWNERS, never the group: every team site's
        # Owners site group holds it, so it is expanded to those people.
        gid = login[len(_M365_GROUP) : -len(_OWNERS_SUFFIX)]
        return await users.group_owners(gid) if _GUID.match(gid) else None
    for prefix in (_M365_GROUP, _SECURITY_GROUP):
        if login.startswith(prefix):
            gid = login[len(prefix) :]
            return frozenset({f"ms:group:{gid}"}) if _GUID.match(gid) else None
    return None


async def _identity(
    identity: dict[str, Any],
    *,
    drive_id: str,
    tenant_id: str | None,
    site_groups: SiteGroupResolver,
    principals: set[str],
    reasons: set[str],
) -> None:
    """Map one `sharePointIdentitySet` into `principals`; what does not map is
    recorded in `reasons`."""
    user = identity.get("user")
    group = identity.get("group")
    site_user = identity.get("siteUser")
    site_group = identity.get("siteGroup")
    if not any(k in identity for k in ("user", "group", "siteUser", "siteGroup")) and (
        "application" in identity or "device" in identity
    ):
        # Only an app or a device: no person, so it neither widens access nor
        # leaves the list incomplete.
        return
    if isinstance(user, dict) and _GUID.match(str(user.get("id") or "")):
        principals.add(f"ms:user:{user['id']}")
    elif isinstance(group, dict) and _GUID.match(str(group.get("id") or "")):
        principals.add(f"ms:group:{group['id']}")
    elif isinstance(site_user, dict):
        mapped = await _map_login(str(site_user.get("loginName") or ""), tenant_id, site_groups)
        if mapped is None:
            reasons.add(SITE_USER_WITHOUT_ID)
        else:
            principals.update(mapped)
    elif isinstance(site_group, dict):
        members, complete = await site_groups.members(drive_id, str(site_group.get("id") or ""))
        principals.update(members)
        if not complete:
            reasons.add(SITE_GROUP)
    else:
        reasons.add(OTHER)


async def _read_permissions(
    graph: GraphSession, drive_id: str, item_id: str
) -> list[dict[str, Any]] | None:
    """Every permission of the item, every page -- or None when any read failed."""
    url: str | None = (
        f"{API}/drives/{quote(drive_id, safe='')}/items/{quote(item_id, safe='')}/permissions"
    )
    out: list[dict[str, Any]] = []
    try:
        while url:
            if not url.startswith(f"{API}/"):
                return None
            resp = await graph.get(url)
            if resp.status_code != 200:
                logger.warning(
                    "microsoft365: permissions of item %s unreadable (HTTP %s)",
                    item_id,
                    resp.status_code,
                )
                return None
            payload = resp.json()
            out.extend(p for p in payload.get("value") or [] if isinstance(p, dict))
            next_link = payload.get("@odata.nextLink")
            url = next_link if isinstance(next_link, str) else None
    except (httpx.HTTPError, ValueError, AttributeError):
        logger.warning("microsoft365: permissions of item %s unreadable", item_id, exc_info=True)
        return None
    return out


def _identities(permission: dict[str, Any]) -> Iterable[dict[str, Any]]:
    single = permission.get("grantedToV2")
    if isinstance(single, dict) and single:
        yield single
    for identity in permission.get("grantedToIdentitiesV2") or []:
        if isinstance(identity, dict) and identity:
            yield identity


async def map_permissions(
    graph: GraphSession,
    *,
    drive_id: str,
    item_id: str,
    tenant_id: str | None,
    site_groups: SiteGroupResolver,
    reasons: set[str] | None = None,
) -> DocumentAccess:
    """The item's access list from `/drives/{d}/items/{i}/permissions`.

    Complete unless a grant stayed unresolved and none opened the item to the
    tenant. A permission read that failed hides the item rather than leaving
    its access out. When the result is incomplete, why goes into `reasons`."""
    permissions = await _read_permissions(graph, drive_id, item_id)
    if permissions is None:
        if reasons is not None:
            reasons.add(PERMISSION_READ_FAILED)
        return DocumentAccess(frozenset(), complete=False)
    principals: set[str] = set()
    unresolved: set[str] = set()
    for permission in permissions:
        link = permission.get("link")
        if isinstance(link, dict):
            scope = link.get("scope")
            if scope in ("organization", "anonymous", "existingAccess"):
                # No right of anyone who does not hold the link (or, for
                # existingAccess, no right beyond those already listed).
                continue
            if scope != "users":
                unresolved.add(OTHER)
                continue
            identities = list(permission.get("grantedToIdentitiesV2") or [])
            if not identities:
                unresolved.add(OTHER)
        else:
            identities = list(_identities(permission))
            if not identities:
                unresolved.add(OTHER)
        for identity in identities:
            if not isinstance(identity, dict):
                unresolved.add(OTHER)
                continue
            await _identity(
                identity,
                drive_id=drive_id,
                tenant_id=tenant_id,
                site_groups=site_groups,
                principals=principals,
                reasons=unresolved,
            )
    tenant_wide = any(p.startswith("ms:tenant:") for p in principals)
    complete = not unresolved or tenant_wide
    if not complete and reasons is not None:
        reasons.update(unresolved)
    return DocumentAccess(frozenset(principals), complete=complete)

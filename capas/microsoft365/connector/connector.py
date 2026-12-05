"""Microsoft 365 knowledge connector: SharePoint sites and OneDrive for
Business drives, shipped as a plugin.

Scope, stated plainly (mirrors gdrive_source's own docstring discipline):

* **Text is extracted, binaries are skipped.** Plain text/Markdown/CSV/JSON/
  HTML download and ingest as-is (Task 5). Word/Excel/PowerPoint are parsed
  with pure-Python libraries after download, since Graph -- unlike Google
  Drive -- has no server-side "export this as text" endpoint (Task 6).
  Everything else is skipped and counted, never silently dropped.
* **Read-only.** Only GETs; the app registration is scoped by whatever Graph
  application permissions the tenant admin granted (see the design doc §4.1).
* **Synced by its changes.** `changes` reads each configured drive's
  `/root/delta`, which is recursive, and keeps the `deltaLink` per drive in the
  sync token core stores. Without a token it enumerates everything; an expired
  token (HTTP 410) makes core fall back to the full `fetch`, which walks the same
  delta from the start. A file's `content_hash` is Graph's own content hash
  (`qx:<quickXorHash>`, else `ctag:<cTag>`), identical in both paths, so core can
  tell the version an access list was read for.
* **It carries access.** Every file's SharePoint permissions are mapped to an
  access list (`access.py`); a list that cannot be read hides the file. The
  delta carries no sharing change, so `sweep_access` reads every item's
  permissions again on the source's access schedule (nightly by default).
* **It attests what it holds.** `attest_listing` enumerates every configured
  drive to the end of its pagination and swears the result is complete -- see
  gdrive_source's own `attest_listing` docstring for why that's what lets core
  conclude a document missing from it was deleted upstream. The `maxFiles`
  config key bounds what is *ingested* (Task 5), never this listing.

The connector never sees a token store: it asks the `AuthContext` for a token
and gets a fresh one, refresh (or, for this connection's client_credentials
grant, re-mint) included -- `AuthContext` doesn't care which.
"""

from __future__ import annotations

import functools
import hashlib
import io
import logging
import weakref
from collections.abc import AsyncIterator
from typing import Any
from urllib.parse import quote

from oc8.knowledge.connectors.base import (
    Attestation,
    AuthContext,
    ConnectorError,
    DocumentAccess,
    RawDocument,
    ResyncRequired,
    SourceChange,
    SourceItemMeta,
    SourceListing,
    SyncToken,
    ValidationResult,
)
from oc8.oauth.http import get_client

from .access import (
    PERMISSION_READ_FAILED,
    RETRY_STATUSES,
    AccessRun,
    GraphSession,
    _file_uri,
    _parse_file_uri,
)
from .principals import MicrosoftPrincipalResolver
from .verify import MicrosoftAccessVerifier

# Pinned to an explicit name, NOT `__name__`: after the package restructure this
# module's `__name__` is the generic `connector.connector`, which every other
# connector plugin (google_workspace, gdrive_source, ...) shares exactly. A
# shared logger name makes per-plugin log filtering and `caplog`-by-logger
# impossible and attributes one plugin's warnings to another.
logger = logging.getLogger("oc8.plugin.microsoft365.connector")

API = "https://graph.microsoft.com/v1.0"
_MAX_BYTES = 5 * 1024 * 1024

# Types we can ingest byte-for-byte as text -- same set gdrive_source downloads
# as-is, since these need no export/parsing step on either platform.
DOWNLOAD_AS_TEXT = {
    "text/plain",
    "text/markdown",
    "text/csv",
    "text/html",
    "application/json",
}

# Office-native formats: Graph's /content returns raw OOXML bytes, unlike
# Google's server-side export -- these three pure-Python libraries do the
# parsing after download. One entry per format; the value is which parser
# function handles it (defined below, after the imports that need them).
_OFFICE_MIME_TYPES = {
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    "application/vnd.openxmlformats-officedocument.presentationml.presentation",
}


def _extract_docx_text(raw: bytes) -> str:
    import docx

    doc = docx.Document(io.BytesIO(raw))
    return "\n".join(p.text for p in doc.paragraphs if p.text)


def _extract_xlsx_text(raw: bytes) -> str:
    import openpyxl

    wb = openpyxl.load_workbook(io.BytesIO(raw), read_only=True, data_only=True)
    lines: list[str] = []
    for ws in wb.worksheets:
        for row in ws.iter_rows(values_only=True):
            cells = [str(v) for v in row if v is not None]
            if cells:
                lines.append("\t".join(cells))
    return "\n".join(lines)


def _extract_pptx_text(raw: bytes) -> str:
    from pptx import Presentation

    prs = Presentation(io.BytesIO(raw))
    lines: list[str] = []
    for slide in prs.slides:
        for shape in slide.shapes:
            if shape.has_text_frame and shape.text_frame.text:
                lines.append(shape.text_frame.text)
    return "\n".join(lines)


_OFFICE_EXTRACTORS = {
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document": _extract_docx_text,
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet": _extract_xlsx_text,
    "application/vnd.openxmlformats-officedocument.presentationml.presentation": _extract_pptx_text,
}


def _api_error(status: int, body: str) -> ConnectorError:
    if status in (401, 403):
        return ConnectorError(
            f"Microsoft Graph rejected the credentials (HTTP {status}) — check the app "
            "registration's Graph permissions and admin consent"
        )
    if status == 404:
        return ConnectorError(
            "Microsoft Graph drive/item not found — check the configured IDs"
        )
    return ConnectorError(f"Microsoft Graph API error (HTTP {status}): {body[:200]}")


async def _auth_header(auth: AuthContext | None) -> dict[str, str]:
    if auth is None:
        raise ConnectorError(
            "microsoft365 requires an Azure AD app registration connection"
        )
    return {"Authorization": f"Bearer {await auth.token()}"}


async def _list_drive_children(
    headers: dict[str, str], drive_id: str
) -> list[dict[str, Any]]:
    """Every non-folder item under a drive's root -- however many pages. Not
    bounded by any max-files config, for the same reason gdrive_source's own
    `_list_every_file` isn't: a listing that stopped early is indistinguishable
    from "the rest were deleted."""
    items: list[dict[str, Any]] = []
    url = f"{API}/drives/{drive_id}/root/children"
    async with get_client() as client:
        while url:
            resp = await client.get(url, headers=headers)
            if resp.status_code != 200:
                raise _api_error(resp.status_code, resp.text)
            payload = resp.json()
            items.extend(
                item for item in payload.get("value", []) if "folder" not in item
            )
            url = payload.get("@odata.nextLink", "")
    return items


def _content_hash(item: dict[str, Any]) -> str | None:
    """Graph's hash of this version of the file: the same item version always
    gives the same string, whichever path read it."""
    hashes = (item.get("file") or {}).get("hashes") or {}
    qx = hashes.get("quickXorHash") if isinstance(hashes, dict) else None
    if isinstance(qx, str) and qx:
        return f"qx:{qx}"
    ctag = item.get("cTag")
    if isinstance(ctag, str) and ctag:
        return f"ctag:{ctag}"
    return None


def _ingestible(item: dict[str, Any]) -> bool:
    """Whether the file's type is one this connector reads text from."""
    mime = str((item.get("file") or {}).get("mimeType", ""))
    return mime in DOWNLOAD_AS_TEXT or mime in _OFFICE_MIME_TYPES


def _in_drive(item: dict[str, Any], drive_id: str) -> bool:
    """False for an item that belongs to another drive (a shortcut, a shared
    item): only the configured drives are this source."""
    if "remoteItem" in item:
        return False
    other = (item.get("parentReference") or {}).get("driveId")
    return not isinstance(other, str) or not other or other.lower() == drive_id.lower()


def _is_file(item: dict[str, Any]) -> bool:
    return (
        "file" in item
        and "folder" not in item
        and "package" not in item
        and "root" not in item
        and "deleted" not in item
    )


def _resync(resp: Any) -> bool:
    if resp.status_code == 410:
        return True
    try:
        code = (resp.json().get("error") or {}).get("code")
    except (ValueError, AttributeError):
        return False
    return isinstance(code, str) and code.lower().startswith("resync")


async def _walk_delta(
    graph: GraphSession, drive_id: str, start: str | None
) -> AsyncIterator[tuple[list[dict[str, Any]], str | None]]:
    """(items, deltaLink) per page of the drive's delta, from `start` or from
    the beginning; the deltaLink comes with the last page only. A link that is
    not Graph's is never followed: it would carry the Graph token elsewhere.
    The source cannot continue (HTTP 410, a `resync*` code) -> ResyncRequired."""
    url: str = start or f"{API}/drives/{drive_id}/root/delta"
    while True:
        if not url.startswith(f"{API}/"):
            raise ResyncRequired(f"delta link of drive {drive_id} is not a Graph link")
        resp = await graph.get(url)
        if resp.status_code != 200:
            if _resync(resp):
                raise ResyncRequired(f"delta of drive {drive_id} must start again")
            raise _api_error(resp.status_code, resp.text)
        payload = resp.json()
        items = [i for i in payload.get("value") or [] if isinstance(i, dict)]
        next_link = payload.get("@odata.nextLink")
        if isinstance(next_link, str) and next_link:
            yield items, None
            url = next_link
            continue
        delta_link = payload.get("@odata.deltaLink")
        if not isinstance(delta_link, str) or not delta_link:
            raise ConnectorError(f"delta of drive {drive_id} ended without a delta link")
        yield items, delta_link
        return


#: The access run of each sync, keyed on the sync's own `AuthContext`: core
#: builds one per run, and the connector itself is shared by every tenant.
_RUNS: weakref.WeakKeyDictionary[Any, AccessRun] = weakref.WeakKeyDictionary()


def _run_for(auth: AuthContext) -> AccessRun:
    run = _RUNS.get(auth)
    if run is None:
        run = _RUNS[auth] = AccessRun(auth)
    return run


class Microsoft365FilesConnector:
    type_id = "microsoft365_files"
    label = "Microsoft 365 (SharePoint/OneDrive)"
    description = (
        "SharePoint sites and OneDrive for Business drives via one Azure AD app"
    )
    requires_oauth: str | None = "microsoft"
    carries_access = True
    config_schema: dict[str, Any] = {
        "type": "object",
        "properties": {
            "siteIds": {
                "type": "array",
                "items": {"type": "string"},
                "title": "SharePoint site IDs",
                "description": "The specific site IDs to index. Leave empty to index none.",
            },
            "driveIds": {
                "type": "array",
                "items": {"type": "string"},
                "title": "OneDrive drive IDs",
                "description": "The specific OneDrive-for-Business drive IDs to index.",
            },
            "maxFiles": {
                "type": "integer",
                "default": 100,
                "minimum": 1,
                "maximum": 1000,
            },
        },
    }

    async def validate(
        self, config: dict[str, Any], auth: AuthContext | None = None
    ) -> ValidationResult:
        site_ids = config.get("siteIds") or []
        drive_ids = config.get("driveIds") or []
        if not site_ids and not drive_ids:
            return ValidationResult(
                ok=False, error="configure at least one site or drive ID"
            )
        if auth is None:
            return ValidationResult(
                ok=False, error="connect a Microsoft 365 app registration first"
            )
        try:
            headers = await _auth_header(auth)
            async with get_client() as client:
                resp = await client.get(f"{API}/organization", headers=headers)
            if resp.status_code != 200:
                raise _api_error(resp.status_code, resp.text)
        except ConnectorError as exc:
            return ValidationResult(ok=False, error=str(exc))
        return ValidationResult(ok=True)

    async def _resolve_drive_ids(
        self, headers: dict[str, str], config: dict[str, Any]
    ) -> list[str]:
        """Site IDs are convenience config -- Graph addresses content by drive
        ID, so a site's own document library drive is resolved once per call
        rather than asking every caller to know Graph's site->drive mapping."""
        drive_ids = list(config.get("driveIds") or [])
        async with get_client() as client:
            for site_id in config.get("siteIds") or []:
                resp = await client.get(f"{API}/sites/{site_id}/drive", headers=headers)
                if resp.status_code != 200:
                    raise _api_error(resp.status_code, resp.text)
                drive_ids.append(resp.json()["id"])
        return drive_ids

    async def discover(
        self, config: dict[str, Any], auth: AuthContext | None = None
    ) -> list[SourceItemMeta]:
        headers = await _auth_header(auth)
        drive_ids = await self._resolve_drive_ids(headers, config)
        out: list[SourceItemMeta] = []
        for drive_id in drive_ids:
            items = await _list_drive_children(headers, drive_id)
            out.extend(
                SourceItemMeta(
                    uri=_file_uri(drive_id, i["id"]), title=str(i.get("name", ""))
                )
                for i in items
            )
        return out

    async def attest_listing(
        self, config: dict[str, Any], auth: AuthContext | None = None
    ) -> SourceListing:
        headers = await _auth_header(auth)
        assert auth is not None
        graph = GraphSession(auth)
        drive_ids = await self._resolve_drive_ids(headers, config)
        present: set[str] = set()
        for drive_id in drive_ids:
            # The delta from the beginning lists every file in every folder.
            async for items, _ in _walk_delta(graph, drive_id, None):
                present.update(
                    _file_uri(drive_id, str(i["id"]))
                    for i in items
                    if _is_file(i) and _in_drive(i, drive_id)
                )
        return SourceListing(
            attestation=Attestation.AUTHORITATIVE, present_uris=frozenset(present)
        )

    def content_limit(self, config: dict[str, Any]) -> int | None:
        return int(config.get("maxFiles", 100))

    def access_gaps(self, auth: AuthContext | None) -> dict[str, int]:
        """Documents this sync run left hidden, counted per reason
        (`site_group`, `site_user_without_id`, `permission_read_failed`,
        `other`). `auth` is the run's own context: that is what tells runs
        apart on a connector every tenant shares."""
        run = _RUNS.get(auth) if auth is not None else None
        return run.report() if run is not None else {}

    async def fetch(
        self,
        config: dict[str, Any],
        cursor: dict[str, Any] | None,
        auth: AuthContext | None = None,
    ) -> AsyncIterator[RawDocument]:
        headers = await _auth_header(auth)
        assert auth is not None
        run = _run_for(auth)
        seen = set((cursor or {}).get("hashes", []))
        drive_ids = await self._resolve_drive_ids(headers, config)
        max_files = int(config.get("maxFiles", 100))
        yielded = 0
        for drive_id in drive_ids:
            if yielded >= max_files:
                break
            async for items, _ in _walk_delta(run.graph, drive_id, None):
                for meta in items:
                    if yielded >= max_files:
                        break
                    if not (_is_file(meta) and _in_drive(meta, drive_id)):
                        continue
                    digest = _content_hash(meta)
                    if digest is not None and digest in seen:
                        continue
                    # Unreadable or empty still comes, as no text: core keeps
                    # the held version but narrows its access to this one's.
                    doc = await self._document(run, drive_id, meta, digest)
                    if doc is None or doc.content_hash in seen:
                        continue
                    yielded += 1
                    yield doc
                if yielded >= max_files:
                    break

    async def changes(
        self,
        config: dict[str, Any],
        cursor: dict[str, Any] | None,
        auth: AuthContext | None = None,
    ) -> AsyncIterator[SourceChange | SyncToken]:
        """Every change since the stored token, for every configured drive,
        then the token to continue from. A file whose type is never ingested
        is passed over; one that is read to no text still comes, so its new
        version's access reaches what the base holds.

        A file comes as its content hash and a `load` core calls only for a
        version it will ingest: without a token (and after a deferral, which
        holds it) the stream walks the whole drive again, and downloading and
        reading the permissions of every unchanged file each time would cost
        a sync per file the drive holds."""
        headers = await _auth_header(auth)
        assert auth is not None
        run = _run_for(auth)
        sync = (cursor or {}).get("sync")
        stored = sync.get("deltaLinks") if isinstance(sync, dict) else None
        if sync is not None and not isinstance(stored, dict):
            raise ResyncRequired("sync token has no delta links")
        stored = stored or {}
        drive_ids = await self._resolve_drive_ids(headers, config)
        if set(stored) - set(drive_ids):
            # A drive left the source: only a full pass, whose listing no
            # longer holds it, removes its documents. A drive that was added
            # just starts without a link -- the base holds nothing of it yet,
            # so there is nothing a listing could remove.
            raise ResyncRequired("a drive left the source")
        links: dict[str, str] = {}
        for drive_id in drive_ids:
            start = stored.get(drive_id)
            if start is not None and not isinstance(start, str):
                raise ResyncRequired(f"delta link of drive {drive_id} is unreadable")
            async for items, delta_link in _walk_delta(run.graph, drive_id, start):
                for item in items:
                    if not _in_drive(item, drive_id) or "id" not in item:
                        continue
                    uri = _file_uri(drive_id, str(item["id"]))
                    if "deleted" in item:
                        if "folder" not in item and "package" not in item:
                            yield SourceChange(kind="deleted", source_uri=uri)
                        continue
                    if not _is_file(item) or not _ingestible(item):
                        continue
                    # Read only when core asks: it skips a version a base
                    # already holds, and one past `content_limit`, before
                    # anything is downloaded or its permissions are read.
                    digest = _content_hash(item)
                    yield SourceChange(
                        kind="content",
                        source_uri=uri,
                        content_hash=digest,
                        load=functools.partial(self._document, run, drive_id, item, digest),
                    )
                if delta_link is not None:
                    links[drive_id] = delta_link
        yield SyncToken({"deltaLinks": links})

    async def sweep_access(
        self, config: dict[str, Any], auth: AuthContext | None, uris: list[str]
    ) -> AsyncIterator[tuple[str, DocumentAccess | None, str | None]]:
        """Each item's permissions read again, with the version they are read
        against: the drive delta carries no sharing change, so this is how a
        revoke reaches people without a live check.

        A fresh `AccessRun` per sweep, so every site group and group owner list
        is read again, once per sweep. Every item's `/permissions` is read,
        whatever its content hash. An item that is gone, on a drive the source
        does not configure, or not one of this connector's URIs is not yielded
        (core hides it). So is one whose own read fails otherwise (a server
        error on that item, an unreadable answer): counted as
        `permission_read_failed`, and the sweep goes on. A 429 or 503 is
        retried as `Retry-After` asks (at most three attempts per request); one
        that persists, or an expired token, raises, since it says nothing about
        the item."""
        if auth is None:
            raise ConnectorError("microsoft365 requires an Azure AD app registration connection")
        headers = await _auth_header(auth)
        # Throttling is likely over a whole library: waited out, not failed.
        run = _RUNS[auth] = AccessRun(auth, retry=True)
        drives = {d.lower(): d for d in await self._resolve_drive_ids(headers, config)}
        for uri in uris:
            parsed = _parse_file_uri(uri)
            if parsed is None or parsed[0].lower() not in drives:
                continue
            drive_id, item_id = drives[parsed[0].lower()], parsed[1]
            resp = await run.graph.get(
                f"{API}/drives/{quote(drive_id, safe='')}/items/{quote(item_id, safe='')}"
                "?$select=id,file,folder,package,deleted,cTag"
            )
            if resp.status_code in (403, 404, 410):
                continue
            if resp.status_code == 401 or resp.status_code in RETRY_STATUSES:
                # The token or the whole library, not this item: the sweep fails.
                raise _api_error(resp.status_code, resp.text)
            try:
                meta = resp.json() if resp.status_code == 200 else None
            except ValueError:
                meta = None
            if meta is None:
                # This one item could not be read: not yielded, so core hides
                # it, and counted; the sweep goes on to the items after it.
                logger.warning(
                    "microsoft365: access sweep could not read item %s in drive %s (HTTP %s)",
                    item_id,
                    drive_id,
                    resp.status_code,
                )
                run.note_gap(PERMISSION_READ_FAILED, uri)
                continue
            if not isinstance(meta, dict) or not _is_file(meta):
                continue
            access = await run.access(drive_id=drive_id, item_id=item_id, source_uri=uri)
            yield uri, access, _content_hash(meta)

    async def _document(
        self,
        run: AccessRun,
        drive_id: str,
        meta: dict[str, Any],
        digest: str | None,
    ) -> RawDocument | None:
        """The file as a RawDocument with its access list, or None when its
        type is never ingested. Unreadable, undownloadable or too large: an
        empty document (no text) of that version, so its access still reaches
        what the base holds."""
        mime = str(meta.get("file", {}).get("mimeType", ""))
        if mime not in DOWNLOAD_AS_TEXT and mime not in _OFFICE_MIME_TYPES:
            return None
        result = await self._read_text(run.graph, drive_id, meta)
        text, content_type = result if result is not None else ("", mime)
        if content_type in _OFFICE_MIME_TYPES or content_type == "application/json":
            # Already text: the Office parsers ran here, and JSON is read as
            # it is. Core would try to unzip the one and refuses the other.
            content_type = "text/plain"
        if not text.strip():
            # No text at all: core's parsers would refuse it for good, and a
            # refused version is one whose access may never narrow.
            content_type = "text/plain"
        uri = _file_uri(drive_id, str(meta["id"]))
        return RawDocument(
            source_uri=uri,
            title=str(meta.get("name", "")),
            content=text,
            content_type=content_type,
            content_hash=digest or "sha256:" + hashlib.sha256(text.encode()).hexdigest(),
            metadata={
                "driveId": drive_id,
                "itemId": str(meta.get("id", "")),
                "mimeType": mime,
            },
            access=await run.access(drive_id=drive_id, item_id=str(meta["id"]), source_uri=uri),
        )

    async def _read_text(
        self, graph: GraphSession, drive_id: str, meta: dict[str, Any]
    ) -> tuple[str, str] | None:
        """(text, content_type), or None if this file isn't ingestible.
        Extended in Task 6 to also handle Word/Excel/PowerPoint."""
        mime = str(meta.get("file", {}).get("mimeType", ""))
        if mime not in DOWNLOAD_AS_TEXT and mime not in _OFFICE_MIME_TYPES:
            return None
        item_id = str(meta["id"])
        # follow_redirects: /content does not return the bytes, it returns 302
        # + Location pointing at a short-lived pre-authenticated download URL on
        # a *.sharepoint.com (or blob-storage) host. Without this the very first
        # ingestible file answered 302, `_api_error` turned that into "HTTP 302"
        # and the whole sync aborted -- this connector never ingested one
        # document against the real API. httpx drops the Authorization header on
        # the cross-host hop, which is what we want: the target URL is already
        # authenticated and has no business holding a Graph token.
        resp = await graph.get(
            f"{API}/drives/{drive_id}/items/{item_id}/content", follow_redirects=True
        )
        if resp.status_code != 200:
            if 400 <= resp.status_code < 500 and resp.status_code not in (401, 429):
                # This one file cannot be downloaded (gone, refused, too
                # large): unreadable, like a corrupt one, and the sync goes on.
                # One such file must not hold the whole stream. An expired
                # token, throttling and server errors may pass: they abort.
                logger.warning(
                    "microsoft365: skipping undownloadable file in drive %s (item %s, HTTP %s)",
                    drive_id,
                    item_id,
                    resp.status_code,
                )
                return None
            raise _api_error(resp.status_code, resp.text)
        if len(resp.content) > _MAX_BYTES:
            return None
        if mime in _OFFICE_MIME_TYPES:
            # Skip, never abort: a corrupt or password-protected .docx/.xlsx/
            # .pptx raises out of the parser, and letting that escape took the
            # ENTIRE sync down over one bad file -- the same all-or-nothing
            # shape as the redirect bug above. This file's own docstring states
            # the policy: "everything else is skipped ... never silently
            # dropped", so an unreadable Office file joins the binaries --
            # skipped, and said out loud in the log. NOT counted on `self`: the
            # connector is registered once per process and shared by every
            # tenant, so an instance attribute would mix all of them.
            try:
                return _OFFICE_EXTRACTORS[mime](resp.content), mime
            except Exception:
                logger.warning(
                    "microsoft365: skipping unreadable %s in drive %s (item %s)",
                    mime,
                    drive_id,
                    item_id,
                    exc_info=True,
                )
                return None
        return resp.text, mime


def register(contrib: Any) -> None:
    contrib.add_connector(Microsoft365FilesConnector())
    # Who a person is for these sources: their Entra user, groups and tenant.
    contrib.add_principal_resolver(MicrosoftPrincipalResolver())
    # Whether a person can still open a file, asked live with their own login.
    contrib.add_access_verifier(MicrosoftAccessVerifier())

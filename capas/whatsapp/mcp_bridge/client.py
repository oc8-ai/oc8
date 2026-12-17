"""WhatsApp Cloud API client for the bridge process.

Runs inside the stdio bridge (`python -m mcp_bridge`), a separate process
with no database and no secret store: core resolves the connection's
credential before launch and passes it in as WA_PHONE_NUMBER_ID /
WA_WABA_ID / WA_ACCESS_TOKEN.

The access token travels only in the `Authorization: Bearer` header. Every
failure becomes a `WhatsAppError` with one of a fixed set of codes, each
worded here: Meta's own `message` / `error_user_msg`, a redirect target and
the token never reach a tool result or a log line.
"""

from __future__ import annotations

import os
import re
from collections.abc import Mapping
from typing import Any
from urllib.parse import urlsplit

import httpx

#: The one place the Graph API version is named.
GRAPH_VERSION = "v21.0"
API = f"https://graph.facebook.com/{GRAPH_VERSION}"

PHONE_NUMBER_ID_ENV = "WA_PHONE_NUMBER_ID"
WABA_ID_ENV = "WA_WABA_ID"
ACCESS_TOKEN_ENV = "WA_ACCESS_TOKEN"

TIMEOUT = httpx.Timeout(60.0, connect=10.0)
#: WhatsApp's largest media file (a document); also the download cap.
MAX_MEDIA_BYTES = 25 * 1024 * 1024
#: Where Meta serves media from (`lookaside.fbsbx.com` today), mirroring
#: `whatsapp_approvals`. The download carries the token, so a URL anywhere
#: else is never fetched.
_MEDIA_HOST_SUFFIXES = ("fbsbx.com", "fbcdn.net", "whatsapp.net")
#: A Cloud API media id is a plain token (digits today); nothing else is put
#: into a Graph API path.
_MEDIA_ID = re.compile(r"[0-9A-Za-z_-]{1,128}")
#: A phone number id or WABA id from the environment: digits only.
GRAPH_ID = re.compile(r"[0-9]{1,32}")
#: A customer's WhatsApp number (`wa_id`): E.164 digits, no '+'.
WA_ID = re.compile(r"[1-9][0-9]{6,14}")
#: What the connection test reads of the login's phone number.
PHONE_NUMBER_FIELDS = "display_phone_number,verified_name,quality_rating"
#: The template list is read page by page, by cursor, up to this many pages.
_TEMPLATE_PAGES = 10
_TEMPLATE_PAGE_SIZE = 100

MESSAGES: dict[str, str] = {
    "window_closed": (
        "The 24-hour window with this customer is closed. Send an approved template "
        "instead (whatsapp_send_template)."
    ),
    "auth": (
        "WhatsApp refused the access token, or the connection is not set up. "
        "Check the WhatsApp connection in oc8."
    ),
    "not_found": "WhatsApp does not know that number, message or media id.",
    "rate_limited": "WhatsApp is limiting requests right now. Try again later.",
    "bad_request": "WhatsApp rejected the request as invalid.",
    "unreachable": "WhatsApp could not be reached. Try again later.",
    "too_large": "The media is larger than WhatsApp's limit of 25 MiB.",
}

#: Meta's `error.code` -> our code. Anything else falls back to the HTTP status.
_META_CODES: dict[int, str] = {
    131047: "window_closed",
    190: "auth",
    10: "auth",
    200: "auth",
    4: "rate_limited",
    80007: "rate_limited",
    130429: "rate_limited",
    100: "bad_request",
    131009: "bad_request",
    131026: "bad_request",
}

#: Swapped for an `httpx.MockTransport` by the tests; None means the real network.
transport: httpx.AsyncBaseTransport | None = None


class WhatsAppError(RuntimeError):
    """A failure worded for the agent. `__main__` turns it into an
    `is_error=True` tool result, so this text is what the agent reads; it
    never carries Meta's text or the token."""

    def __init__(self, message: str, *, code: str) -> None:
        super().__init__(message)
        self.code = code


def fail(code: str) -> WhatsAppError:
    """The error for `code`, with its fixed message."""
    return WhatsAppError(MESSAGES[code], code=code)


def is_meta_media_url(url: str) -> bool:
    """An https URL on one of Meta's media hosts (the host or a subdomain)."""
    parts = urlsplit(url)
    host = (parts.hostname or "").lower()
    return (
        parts.scheme == "https"
        and parts.username is None
        and parts.password is None
        and any(host == suffix or host.endswith("." + suffix) for suffix in _MEDIA_HOST_SUFFIXES)
    )


def _code_for(response: httpx.Response) -> str:
    """Our code for a Graph API error answer (already read): Meta's
    `error.code` when we know it, else the HTTP status."""
    try:
        body = response.json()
    except ValueError:
        body = None
    error = body.get("error") if isinstance(body, Mapping) else None
    meta_code = error.get("code") if isinstance(error, Mapping) else None
    if isinstance(meta_code, int) and not isinstance(meta_code, bool):
        found = _META_CODES.get(meta_code)
        if found:
            return found
    return _code_for_status(response.status_code)


def _code_for_status(status: int) -> str:
    if status in (401, 403):
        return "auth"
    if status == 404:
        return "not_found"
    if status == 413:
        return "too_large"
    if status == 429:
        return "rate_limited"
    if 400 <= status < 500:
        return "bad_request"
    # 5xx, and a redirect: Meta's API never redirects, and its target is not shown.
    return "unreachable"


class Client:
    """One login's Cloud API client. The login comes from the arguments or,
    when left out, the bridge's environment; it is checked on first use, so
    building a client never fails. `aclose()` closes the pooled connection."""

    def __init__(
        self,
        transport: httpx.AsyncBaseTransport | None = None,
        *,
        phone_number_id: str | None = None,
        waba_id: str | None = None,
        access_token: str | None = None,
    ) -> None:
        self._transport = transport
        self._phone_number_id = (
            phone_number_id
            if phone_number_id is not None
            else os.environ.get(PHONE_NUMBER_ID_ENV, "")
        ).strip()
        self._waba_id = (
            waba_id if waba_id is not None else os.environ.get(WABA_ID_ENV, "")
        ).strip()
        self._token = (
            access_token if access_token is not None else os.environ.get(ACCESS_TOKEN_ENV, "")
        ).strip()
        self._http: httpx.AsyncClient | None = None

    # --- plumbing -------------------------------------------------------------

    def _client(self) -> httpx.AsyncClient:
        if not self._token:
            raise fail("auth")
        if self._http is None:
            through = self._transport if self._transport is not None else transport
            self._http = httpx.AsyncClient(
                timeout=TIMEOUT,
                transport=through,
                follow_redirects=False,
            )
        return self._http

    def _auth(self) -> dict[str, str]:
        """The token, per request: it goes only with Graph API calls and the
        download from an allowlisted media host, never as a client default."""
        return {"Authorization": f"Bearer {self._token}"}

    def _graph_id(self, value: str) -> str:
        if not GRAPH_ID.fullmatch(value):
            raise fail("auth")
        return value

    async def aclose(self) -> None:
        if self._http is not None:
            await self._http.aclose()
            self._http = None

    async def _request(self, method: str, url: str, **kwargs: Any) -> dict[str, Any]:
        http = self._client()
        try:
            response = await http.request(method, url, headers=self._auth(), **kwargs)
        except httpx.HTTPError:
            # `from None`: the httpx exception may name the URL or a header.
            raise fail("unreachable") from None
        if response.status_code != 200:
            raise fail(_code_for(response))
        try:
            data = response.json()
        except ValueError:
            raise fail("unreachable") from None
        return data if isinstance(data, dict) else {}

    # --- the API --------------------------------------------------------------

    async def post_message(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        """`POST /{phone_number_id}/messages`: a message, reaction or read receipt."""
        pnid = self._graph_id(self._phone_number_id)
        return await self._request("POST", f"{API}/{pnid}/messages", json=dict(payload))

    async def phone_number(self) -> dict[str, Any]:
        """`GET /{phone_number_id}`: the number's display form, verified name
        and quality rating. Reads only; the connection test's one call."""
        pnid = self._graph_id(self._phone_number_id)
        return await self._request("GET", f"{API}/{pnid}", params={"fields": PHONE_NUMBER_FIELDS})

    async def upload_media(self, data: bytes, mime: str, name: str) -> str:
        """Upload `data` for sending; returns Meta's media id."""
        if len(data) > MAX_MEDIA_BYTES:
            raise fail("too_large")
        pnid = self._graph_id(self._phone_number_id)
        answer = await self._request(
            "POST",
            f"{API}/{pnid}/media",
            data={"messaging_product": "whatsapp", "type": mime},
            files={"file": (name, data, mime)},
        )
        media_id = answer.get("id")
        if not isinstance(media_id, str | int) or not _MEDIA_ID.fullmatch(str(media_id)):
            raise fail("unreachable")
        return str(media_id)

    async def media_info(self, media_id: str) -> dict[str, Any]:
        """`GET /{media_id}`: its download URL, type and size."""
        if not isinstance(media_id, str) or not _MEDIA_ID.fullmatch(media_id):
            raise WhatsAppError(
                "`media_id` must be a WhatsApp media id (letters, digits, '_' and '-').",
                code="bad_request",
            )
        params = {"phone_number_id": self._phone_number_id} if self._phone_number_id else None
        return await self._request("GET", f"{API}/{media_id}", params=params)

    async def download(self, url: str) -> bytes:
        """GET a media URL from `media_info` into memory, only from Meta's media
        hosts, without following redirects, and refusing past 25 MiB -- by the
        stated length before reading and by counting while reading."""
        if not isinstance(url, str) or not is_meta_media_url(url):
            raise WhatsAppError(
                "WhatsApp named a media address outside Meta's media hosts; it was not fetched.",
                code="bad_request",
            )
        http = self._client()
        try:
            async with http.stream("GET", url, headers=self._auth()) as response:
                if response.status_code != 200:
                    # The body is unread (and not Graph's error shape): map by
                    # status alone, without reading what may be a large answer.
                    raise fail(_code_for_status(response.status_code))
                stated = response.headers.get("content-length", "")
                if stated.isdigit() and int(stated) > MAX_MEDIA_BYTES:
                    raise fail("too_large")
                received = bytearray()
                async for chunk in response.aiter_bytes():
                    received += chunk
                    if len(received) > MAX_MEDIA_BYTES:
                        raise fail("too_large")
        except httpx.HTTPError:
            # `from None`: the httpx exception may name the URL or a header.
            raise fail("unreachable") from None
        return bytes(received)

    async def templates(self) -> list[dict[str, Any]]:
        """Every message template of the WABA, read by cursor. Meta's `next`
        link is never followed: only the cursor is taken from it."""
        waba = self._graph_id(self._waba_id)
        found: list[dict[str, Any]] = []
        after: str | None = None
        for _ in range(_TEMPLATE_PAGES):
            params: dict[str, Any] = {
                "fields": "name,language,category,status,components",
                "limit": _TEMPLATE_PAGE_SIZE,
            }
            if after:
                params["after"] = after
            page = await self._request("GET", f"{API}/{waba}/message_templates", params=params)
            data = page.get("data")
            found.extend(t for t in (data if isinstance(data, list) else []) if isinstance(t, dict))
            paging = page.get("paging")
            cursors = paging.get("cursors") if isinstance(paging, dict) else None
            nxt = cursors.get("after") if isinstance(cursors, dict) else None
            if not isinstance(paging, dict) or not paging.get("next") or not isinstance(nxt, str):
                break
            after = nxt
        return found

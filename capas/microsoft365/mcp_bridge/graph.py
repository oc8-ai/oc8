"""Thin async Microsoft Graph client for the MCP bridge process.

Deliberately NOT reusing `oc8.oauth`'s `AuthContext`: this module runs in a
SEPARATE process (the stdio bridge, launched by `oc8.agent.mcp_client` — see
plugin.toml's `command`/`args`), with no database session and no access to
oc8's secret store. The core process is what holds an `OAuthConnection` and
calls `get_access_token`; it resolves a fresh token BEFORE launching this
bridge and passes it via the `GRAPH_ACCESS_TOKEN` env var (see plugin.toml's
`[plugin.tool_pack.connections.config.secret_env]` in Task 13, which is the
existing mechanism odoo_mcp already uses for its own password -- nothing new
here). A token bound this way is valid for the lifetime of one bridge process
(started fresh per tool-calling session), which matches an access token's own
~1 hour lifetime closely enough that no in-bridge refresh logic is needed.
"""

from __future__ import annotations

import os
from typing import Any

import httpx

from ._user import is_personal

API = "https://graph.microsoft.com/v1.0"

#: `GET /drives/{id}/items/{id}/content` does NOT return the bytes. It answers
#: 302 with a `Location` pointing at a short-lived, already-pre-authenticated
#: download URL on a different host (`*.sharepoint.com`, or a blob-storage
#: host). Without following it, `resp.content` is empty and `resp.status_code`
#: is neither 200 nor >= 400 -- so every download silently returned nothing.
#:
#: httpx strips the `Authorization` header itself when a redirect leaves the
#: origin (verified against the installed 0.28.1: `_redirect_headers` pops it
#: for any non-same-origin hop that is not a plain http->https upgrade), which
#: is what must happen here -- the redirect target carries its own credential
#: in the URL and has no business seeing a live Graph bearer token.
_FOLLOW_DOWNLOAD_REDIRECT = True

#: Same limit the knowledge-base half already applies to a downloaded file
#: (`microsoft365/connector/connector.py:_MAX_BYTES`) -- one number for "a file this
#: plugin will pull into memory", so an operator does not have to learn two.
#: Without it a multi-megabyte SharePoint document goes straight into a run's
#: context (the connector skips such a file; here we say so out loud instead,
#: because a tool call asked for this specific item by id).
_MAX_BYTES = 5 * 1024 * 1024
#: A file fetched whole (`files_download`) never reaches the model: core keeps
#: it as a run file and puts it in the run's workspace. So its cap is the one
#: every run file has (oc8 core's `MAX_ATTACHMENT_BYTES`), not the text cap.
MAX_DOWNLOAD_BYTES = 25 * 1024 * 1024
#: A 25 MB download may take longer than a JSON call.
_DOWNLOAD_TIMEOUT_S = 120.0


def _headers() -> dict[str, str]:
    token = os.environ.get("GRAPH_ACCESS_TOKEN", "")
    if not token:
        raise RuntimeError("GRAPH_ACCESS_TOKEN is not set")
    return {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}


async def get(
    path: str, params: dict[str, Any] | None = None, headers: dict[str, str] | None = None
) -> dict[str, Any]:
    async with httpx.AsyncClient(timeout=30.0) as client:
        resp = await client.get(
            f"{API}{path}", headers={**_headers(), **(headers or {})}, params=params
        )
    return _unwrap(resp)


async def find(path: str, params: dict[str, Any] | None = None) -> dict[str, Any] | None:
    """`get`, but None when Graph answers 404: for checking that a chat,
    channel or message exists before writing to it."""
    async with httpx.AsyncClient(timeout=30.0) as client:
        resp = await client.get(f"{API}{path}", headers=_headers(), params=params)
    if resp.status_code == 404:
        return None
    return _unwrap(resp)


async def get_bytes(path: str, *, max_bytes: int = _MAX_BYTES) -> bytes:
    """A file's raw bytes. Only ever called for `/content`, hence the redirect.

    Streamed, and refused the moment it goes over `max_bytes` (or announces
    it will): a file too large is never held in memory whole first. The text
    tools keep the default; `files_download` passes `MAX_DOWNLOAD_BYTES`."""
    what = f"GET {path}"
    timeout = 30.0 if max_bytes <= _MAX_BYTES else _DOWNLOAD_TIMEOUT_S
    async with httpx.AsyncClient(
        timeout=timeout, follow_redirects=_FOLLOW_DOWNLOAD_REDIRECT
    ) as client:
        async with client.stream("GET", f"{API}{path}", headers=_headers()) as resp:
            if resp.status_code >= 400:
                await resp.aread()
                _raise_for_status(resp, what)
            declared = resp.headers.get("content-length", "")
            if declared.isdigit() and int(declared) > max_bytes:
                raise _too_large(int(declared), max_bytes, what)
            body = bytearray()
            async for chunk in resp.aiter_bytes():
                body.extend(chunk)
                if len(body) > max_bytes:
                    raise _too_large(len(body), max_bytes, what, at_least=True)
    return bytes(body)


async def get_text(path: str) -> str:
    """A file's content decoded as text.

    Separate from `get` deliberately: `/content` answers with the file itself,
    not JSON, so putting it through `_unwrap`'s `resp.json()` would raise on
    every plain-text file the moment the redirect above is actually followed.
    """
    async with httpx.AsyncClient(
        timeout=30.0, follow_redirects=_FOLLOW_DOWNLOAD_REDIRECT
    ) as client:
        resp = await client.get(f"{API}{path}", headers=_headers())
    _raise_for_status(resp, f"GET {path}")
    _raise_if_too_large(resp, f"GET {path}")
    return resp.text


async def post(path: str, json: dict[str, Any] | None = None) -> dict[str, Any]:
    """`json=None` posts no body at all, which an action such as a draft's
    `/send` expects."""
    async with httpx.AsyncClient(timeout=30.0) as client:
        resp = await client.post(f"{API}{path}", headers=_headers(), json=json)
    return _unwrap(resp)


async def patch(path: str, json: dict[str, Any]) -> dict[str, Any]:
    async with httpx.AsyncClient(timeout=30.0) as client:
        resp = await client.patch(f"{API}{path}", headers=_headers(), json=json)
    return _unwrap(resp)


async def put_bytes(path: str, content: bytes) -> dict[str, Any]:
    headers = _headers()
    headers["Content-Type"] = "application/octet-stream"
    async with httpx.AsyncClient(timeout=60.0) as client:
        resp = await client.put(f"{API}{path}", headers=headers, content=content)
    return _unwrap(resp)


#: Graph takes a file in one PUT up to 4 MiB; a larger one goes through an
#: upload session (`upload_bytes`).
SIMPLE_UPLOAD_MAX_BYTES = 4 * 1024 * 1024
#: An upload session takes its file in ranges that are multiples of 320 KiB
#: (all but the last); ten of them is 3.125 MiB a request.
UPLOAD_CHUNK_UNIT = 320 * 1024
UPLOAD_CHUNK_BYTES = 10 * UPLOAD_CHUNK_UNIT


async def upload_bytes(
    content_path: str, session_path: str, content: bytes, *, session_body: dict[str, Any]
) -> dict[str, Any]:
    """Put `content` as a file's bytes: one PUT to `content_path` up to
    `SIMPLE_UPLOAD_MAX_BYTES`, otherwise an upload session opened at
    `session_path` (`.../createUploadSession`) and filled range by range.

    The session's `uploadUrl` is pre-authenticated: it never gets the Graph
    token, and it is cancelled when a range fails, so no half-written upload
    is left open."""
    if len(content) <= SIMPLE_UPLOAD_MAX_BYTES:
        return await put_bytes(content_path, content)
    session = await post(session_path, json=session_body)
    upload_url = session.get("uploadUrl")
    if not isinstance(upload_url, str) or not upload_url.startswith("https://"):
        raise RuntimeError("Microsoft Graph opened no upload session [createUploadSession]")
    total = len(content)
    result: dict[str, Any] | None = None
    async with httpx.AsyncClient(timeout=_DOWNLOAD_TIMEOUT_S) as client:
        try:
            for start in range(0, total, UPLOAD_CHUNK_BYTES):
                chunk = content[start : start + UPLOAD_CHUNK_BYTES]
                end = start + len(chunk) - 1
                resp = await client.put(
                    upload_url,
                    headers={
                        "Content-Length": str(len(chunk)),
                        "Content-Range": f"bytes {start}-{end}/{total}",
                    },
                    content=chunk,
                )
                _raise_for_status(resp, f"upload session bytes {start}-{end}/{total}")
                if resp.status_code in (200, 201):
                    result = without_download_links(resp.json()) if resp.content else {}
            if result is None:
                raise RuntimeError("Microsoft Graph did not confirm the upload [upload session]")
        except BaseException:
            try:
                await client.delete(upload_url)
            except httpx.HTTPError:
                pass
            raise
    return result if result is not None else {}


async def delete(path: str) -> None:
    async with httpx.AsyncClient(timeout=30.0) as client:
        resp = await client.delete(f"{API}{path}", headers=_headers())
    _raise_for_status(resp, f"DELETE {path}")


def _raise_for_status(resp: httpx.Response, what: str) -> None:
    """One wording for a Graph failure, matching the connector's own
    `_api_error` (microsoft365/connector/connector.py) -- 401/403/404 are the same
    failures on both halves of this plugin and an operator should not have to
    learn two vocabularies for them.

    Raised, not returned: `__main__._on_call_tool` turns any exception here
    into a real `is_error=True` tool result, so the text below is what the
    model and the run transcript actually see.
    """
    status = resp.status_code
    if status < 400:
        return
    if status in (401, 403) and is_personal():
        # A person's own sign-in: their token holds only the permissions they
        # consented to when they connected; newer ones need a new sign-in.
        raise RuntimeError(
            f"Microsoft refused this for the signed-in person (HTTP {status}) — they may "
            f"have no access to it, or need to connect their Microsoft account again to "
            f"grant newer permissions [{what}]"
        )
    if status in (401, 403):
        raise RuntimeError(
            f"Microsoft Graph rejected the credentials (HTTP {status}) — check the app "
            f"registration's Graph permissions and admin consent [{what}]"
        )
    if status == 404:
        raise RuntimeError(
            f"Microsoft Graph item not found (HTTP 404) — check the configured IDs [{what}]"
        )
    raise RuntimeError(f"Microsoft Graph API error (HTTP {status}): {resp.text[:200]} [{what}]")


def _raise_if_too_large(resp: httpx.Response, what: str) -> None:
    """Refuse a download bigger than `_MAX_BYTES`, loudly.

    Only the `/content` helpers call this: a JSON Graph response is paged by
    the API itself, a file is not. Raised rather than truncated -- half a
    `.docx` is not a smaller `.docx`, it is an unparseable one, and half a
    text file read as though it were whole is worse than an error.
    """
    size = len(resp.content)
    if size > _MAX_BYTES:
        raise _too_large(size, _MAX_BYTES, what)


def _too_large(size: int, limit: int, what: str, *, at_least: bool = False) -> RuntimeError:
    over = "more than " if at_least else ""
    return RuntimeError(
        f"File is too large to read ({over}{size} bytes, limit {limit} bytes = "
        f"{limit // (1024 * 1024)} MB) [{what}]"
    )


#: Item annotations that carry a download link (`@microsoft.graph.downloadUrl`,
#: `@content.downloadUrl`, and the `...NoAuth` variants SharePoint adds): a
#: short-lived token in the URL, or a link that needs none. Nothing here needs
#: them -- downloads go through `/content` -- so they are dropped from every
#: result and never reach the model, the transcript or a log.
def _is_download_link(key: str) -> bool:
    return key.startswith("@") and "downloadurl" in key.lower()


def without_download_links(value: Any) -> Any:
    """`value` with every pre-authenticated download link removed, at any depth."""
    if isinstance(value, dict):
        return {
            k: without_download_links(v)
            for k, v in value.items()
            if not _is_download_link(k)
        }
    if isinstance(value, list):
        return [without_download_links(v) for v in value]
    return value


def _unwrap(resp: httpx.Response) -> dict[str, Any]:
    _raise_for_status(resp, "call")
    if not resp.content:
        return {}
    body: dict[str, Any] = without_download_links(resp.json())
    return body

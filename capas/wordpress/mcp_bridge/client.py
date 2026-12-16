"""WordPress REST API client for the bridge process.

Runs inside the stdio bridge (`python -m mcp_bridge`), a separate process
with no database and no secret store: the core resolves the connection's
credential before launch and passes it in as WP_URL / WP_USERNAME /
WP_APP_PASSWORD.

The application password travels only in the `Authorization: Basic` header.
It is scrubbed from every error text, so it never lands in a tool result, a
log line or a URL. Every path is checked by `safe_path` before anything is
sent, and every answer passes through `redact` before it leaves this module.
"""

from __future__ import annotations

import base64
import html
import os
import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any
from urllib.parse import unquote, urlsplit

import httpx

URL_ENV = "WP_URL"
USER_ENV = "WP_USERNAME"
PASSWORD_ENV = "WP_APP_PASSWORD"
TIMEOUT = 20.0
REDACTED = "[redacted]"
#: Plain http is refused except on hosts that only exist on a developer's
#: machine: a password sent in clear text to a real site is a leaked password.
_PLAIN_HTTP_HOSTS = frozenset({"localhost", "127.0.0.1", "host.docker.internal"})
_SECRET_KEYS = (
    "password",
    "secret",
    "token",
    "consumer_key",
    "consumer_secret",
    "api_key",
    "private_key",
)
#: Routes no tool may reach: minting application passwords would hand out new
#: credentials, and the file editors would let an agent run arbitrary PHP.
_BLOCKED = (
    re.compile(r"^/wp/v2/users/[^/]+/application-passwords(?:/|$)"),
    re.compile(r"/(?:plugin|theme)-editor(?:/|$)"),
    re.compile(r"^/wp/v2/(?:plugins|themes)/.+/files(?:/|$)"),
)
_REST_ROUTE = "?rest_route="
_TAGS = re.compile(r"<[^>]+>")

#: Swapped for an `httpx.MockTransport` by the tests; None means the real network.
transport: httpx.AsyncBaseTransport | None = None
#: The API root, discovered once per process: `<url>/wp-json` when pretty
#: permalinks are on, `<url>/?rest_route=` when they are not.
_root: str | None = None


class WordPressError(RuntimeError):
    """A failure worded for the agent and the operator. `__main__` turns it
    into an `is_error=True` tool result, so this text is what they read."""

    def __init__(self, message: str, *, code: str | None = None, status: int | None = None):
        super().__init__(message)
        self.code = code
        self.status = status


@dataclass
class Page:
    data: Any
    total: int | None
    total_pages: int | None


def redact(value: Any) -> Any:
    """Replace the value of every secret-looking key, at any depth."""
    if isinstance(value, Mapping):
        return {key: REDACTED if _is_secret(key) else redact(item) for key, item in value.items()}
    if isinstance(value, list | tuple):
        return [redact(item) for item in value]
    return value


def _is_secret(key: Any) -> bool:
    lowered = str(key).lower()
    return any(marker in lowered for marker in _SECRET_KEYS)


def safe_path(path: str) -> str:
    """Return `path` if a tool may send it to the API root, else raise."""
    if not isinstance(path, str) or not path.startswith("/") or path.startswith("//"):
        raise WordPressError(f"The path must start with a single '/': {path!r}", code="bad_path")
    decoded = unquote(path)
    for candidate in (path, decoded):
        if ".." in candidate or "://" in candidate or "\\" in candidate:
            raise WordPressError(
                f"The path may not contain '..', '://' or '\\': {path!r}", code="bad_path"
            )
        if any(ch in candidate for ch in "?#") or any(ord(ch) < 0x20 for ch in candidate):
            raise WordPressError(
                f"Pass query values as params, not in the path: {path!r}", code="bad_path"
            )
    normalised = re.sub(r"/{2,}", "/", path)
    lowered = re.sub(r"/{2,}", "/", decoded).lower()
    if any(rule.search(lowered) for rule in _BLOCKED):
        raise WordPressError(
            f"The route {path} is blocked: oc8 never manages application passwords or "
            "edits plugin and theme files.",
            code="blocked_route",
        )
    return normalised


def site_url() -> str:
    raw = os.environ.get(URL_ENV, "").strip().rstrip("/")
    if not raw:
        raise WordPressError(
            f"{URL_ENV} is not set. Complete the WordPress connection setup in oc8."
        )
    parts = urlsplit(raw)
    if parts.scheme not in ("http", "https") or not parts.netloc:
        raise WordPressError(f"{URL_ENV} is not a valid site address: {raw}")
    if parts.scheme == "http" and parts.hostname not in _PLAIN_HTTP_HOSTS:
        raise WordPressError(f"WordPress must be reached over https, not {raw}.")
    return raw


def _credentials() -> tuple[str, str]:
    user = os.environ.get(USER_ENV, "").strip()
    password = os.environ.get(PASSWORD_ENV, "").strip()
    for name, value in ((USER_ENV, user), (PASSWORD_ENV, password)):
        if not value:
            raise WordPressError(
                f"{name} is not set. Complete the WordPress connection setup in oc8."
            )
    return user, password


def _scrub(text: str, secrets: tuple[str, ...]) -> str:
    for secret in secrets:
        if secret:
            text = text.replace(secret, "***")
    return text


async def _discover(http: httpx.AsyncClient, url: str) -> str:
    global _root
    if _root is not None:
        return _root
    response = await http.get(f"{url}/wp-json/")
    if 300 <= response.status_code < 400:
        raise WordPressError(_redirect_text(url, response))
    pretty = response.status_code != 404
    if pretty:
        try:
            response.json()
        except ValueError:
            pretty = False
    _root = f"{url}/wp-json" if pretty else f"{url}/{_REST_ROUTE}"
    return _root


async def request(
    method: str,
    path: str,
    *,
    params: Mapping[str, Any] | None = None,
    json: Any = None,
    files: Mapping[str, tuple[str, bytes, str]] | None = None,
    headers: Mapping[str, str] | None = None,
) -> Page:
    """Send one REST call and return its redacted answer with the page totals."""
    route = safe_path(path)
    url = site_url()
    user, password = _credentials()
    token = base64.b64encode(f"{user}:{password}".encode()).decode()
    secrets = (token, password)
    sent_headers = {k: v for k, v in (headers or {}).items() if k.lower() != "authorization"}
    sent_headers["Authorization"] = f"Basic {token}"
    query = dict(params or {})
    body: dict[str, Any] = {}
    if files:
        body["files"] = dict(files)
        if isinstance(json, Mapping):
            body["data"] = dict(json)
    elif json is not None:
        body["json"] = json
    try:
        async with httpx.AsyncClient(timeout=TIMEOUT, transport=transport) as http:
            root = await _discover(http, url)
            if root.endswith(_REST_ROUTE):
                target = root[: -len(_REST_ROUTE)]
                query = {"rest_route": route, **query}
            else:
                target = f"{root}{route}"
            response = await http.request(
                method.upper(), target, params=query, headers=sent_headers, **body
            )
    except httpx.TimeoutException:
        raise WordPressError(
            f"WordPress at {url} is not reachable (timed out after {TIMEOUT:g} s)."
        ) from None
    except httpx.HTTPError as exc:
        reason = _scrub(f"{type(exc).__name__}: {exc}", secrets)
        raise WordPressError(f"WordPress at {url} is not reachable ({reason}).") from None
    if 300 <= response.status_code < 400:
        raise WordPressError(_scrub(_redirect_text(url, response), secrets))
    if response.status_code >= 400:
        raise _error(response, secrets)
    data: Any = None
    if response.content:
        try:
            data = response.json()
        except ValueError:
            raise WordPressError(
                f"WordPress at {url} did not answer {route} with JSON. Check the site address."
            ) from None
    return Page(
        data=redact(data),
        total=_int_header(response, "X-WP-Total"),
        total_pages=_int_header(response, "X-WP-TotalPages"),
    )


def _int_header(response: httpx.Response, name: str) -> int | None:
    try:
        return int(response.headers[name])
    except (KeyError, ValueError):
        return None


def _redirect_text(url: str, response: httpx.Response) -> str:
    location = response.headers.get("location", "").strip().split("?", 1)[0]
    target = f" to {location}" if location else ""
    return (
        f"WordPress at {url} redirected the request{target}. Use the site's own address "
        "(Settings → General → Site Address) as the URL."
    )


_HINTS = {
    401: "Check the username and application password of the WordPress connection.",
    403: "The WordPress user of the connection lacks the capability for this.",
}


def _error(response: httpx.Response, secrets: tuple[str, ...]) -> WordPressError:
    status = response.status_code
    code: str | None = None
    message = ""
    try:
        body = response.json()
    except ValueError:
        body = None
    if isinstance(body, Mapping):
        code = str(body.get("code") or "") or None
        message = html.unescape(_TAGS.sub("", str(body.get("message") or ""))).strip()
    label = f"HTTP {status}, {code}" if code else f"HTTP {status}"
    text = f"WordPress rejected the request ({label})"
    if message:
        text += f": {message}"
    hint = _HINTS.get(status)
    if hint:
        text += f" {hint}"
    return WordPressError(_scrub(text, secrets), code=code, status=status)

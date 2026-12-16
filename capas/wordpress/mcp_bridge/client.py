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
import posixpath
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
#: A key is secret when one of its words (split on `_`, `-`, `.`, space and
#: camelCase) is one of these, or a plural of one.
_SECRET_WORDS = frozenset(
    {
        "password",
        "passwd",
        "pass",
        "pwd",
        "passphrase",
        "secret",
        "token",
        "signature",
        "credential",
        "credentials",
        "salt",
    }
)
#: ... or when it is a `<word>_key` compound with one of these words: a bare
#: `key`, `meta_key` or `sort_key` names no secret.
_KEY_QUALIFIERS = frozenset(
    {
        "api",
        "license",
        "licence",
        "private",
        "secret",
        "consumer",
        "access",
        "auth",
        "encryption",
        "client",
    }
)
#: The fields a name/value entry (WooCommerce settings, options) names
#: itself by; its `value` is redacted when that name is secret.
_NAME_FIELDS = ("id", "key", "name", "slug")
#: For a key written as one word ("clientsecret", "apikey"): its lowercased
#: form without separators is secret when it contains one of these ...
_JOINED_PARTS = ("password", "passwd", "passphrase", "secret")
#: ... ends with one of these ...
_JOINED_ENDS = ("token", "tokens")
#: ... or contains one of these compound key names.
_JOINED_KEYS = (
    "apikey",
    "privatekey",
    "secretkey",
    "accesskey",
    "authkey",
    "licensekey",
    "licencekey",
    "consumerkey",
    "clientkey",
    "encryptionkey",
)
_WORDS = re.compile(r"[A-Z]+(?=[A-Z][a-z])|[A-Z]?[a-z]+|[A-Z]+|\d+")
#: Routes no tool may reach: minting application passwords would hand out new
#: credentials, the file editors would let an agent run arbitrary PHP, and the
#: batch route (`/batch/v1`) dispatches nested requests whose path and verb come
#: from the body, past `safe_path` and past the verb each tool fixes.
_BLOCKED = (
    re.compile(r"^/wp/v2/users/[^/]+/application-passwords(?:/|$)"),
    re.compile(r"^/batch(?:/|$)"),
    re.compile(r"/(?:plugin|theme)-editor(?:/|$)"),
    re.compile(r"^/wp/v2/(?:plugins|themes)/.+/files(?:/|$)"),
)
_REST_ROUTE = "?rest_route="
#: Request fields WordPress reads to pick the route (`rest_route`) or the verb
#: (`_method`): a caller could use them to steer around `safe_path` or turn a
#: GET into a DELETE, so the client refuses them in params and form data.
_FORBIDDEN_FIELDS = ("rest_route", "_method")
#: The only headers a caller may set (compared case-insensitively). Everything
#: else is refused: CGI maps `_` to `-` in header names, so a denylist of
#: verb-override headers is easy to slip past, and the client sets
#: `Authorization` itself.
_ALLOWED_HEADERS = frozenset({"content-disposition", "content-type"})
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


@dataclass(frozen=True)
class Login:
    """A site login passed in directly instead of read from the environment:
    the core process's connection test, which must not touch os.environ."""

    url: str
    username: str
    password: str


@dataclass
class Page:
    data: Any
    total: int | None
    total_pages: int | None
    #: The HTTP status of the answer; None when the page was not built from one.
    status: int | None = None


def redact(value: Any) -> Any:
    """Replace the value of every secret-looking key, at any depth, and the
    `value` of a name/value entry whose name is secret-looking."""
    if isinstance(value, Mapping):
        hidden = "value" in value and any(
            isinstance(value.get(field), str) and _is_secret(value[field]) for field in _NAME_FIELDS
        )
        return {
            key: REDACTED if _is_secret(key) or (hidden and key == "value") else redact(item)
            for key, item in value.items()
        }
    if isinstance(value, list | tuple):
        return [redact(item) for item in value]
    return value


def _words(key: str) -> list[str]:
    return [w.lower() for part in re.split(r"[_\-.\s]+", key) for w in _WORDS.findall(part)]


def _is_secret(key: Any) -> bool:
    joined = re.sub(r"[_\-.\s]+", "", str(key)).lower()
    if (
        any(part in joined for part in _JOINED_PARTS)
        or joined.endswith(_JOINED_ENDS)
        or any(name in joined for name in _JOINED_KEYS)
    ):
        return True
    words = _words(str(key))
    for word in words:
        if word in _SECRET_WORDS or (word.endswith("s") and word[:-1] in _SECRET_WORDS):
            return True
    return any(
        word == "key" and index > 0 and words[index - 1] in _KEY_QUALIFIERS
        for index, word in enumerate(words)
    )


def _layers(path: str) -> list[str]:
    """Every percent-decoding layer of `path`, the original first, down to the
    stable form, so a double-encoded path is judged by what it finally means.
    Raises when it is still changing after five rounds."""
    layers = [path]
    for _ in range(5):
        decoded = unquote(layers[-1])
        if decoded == layers[-1]:
            return layers
        layers.append(decoded)
    raise _bad_path(path, "The path is percent-encoded too many times")


def _bad_path(path: str, why: str) -> WordPressError:
    return WordPressError(f"{why}: {path!r}", code="bad_path")


def safe_path(path: str) -> str:
    """Return `path` if a tool may send it to the API root, else raise.

    A path must already be in normal form (no `.` or `..` segment, no empty
    segment) both as written and percent-decoded, so the blocked-route rules
    below see the same route WordPress will dispatch to."""
    if not isinstance(path, str) or not path.startswith("/") or path.startswith("//"):
        raise _bad_path(path, "The path must start with a single '/'")
    layers = _layers(path)
    decoded = layers[-1]
    if any("%2f" in layer.lower() for layer in layers):
        raise _bad_path(path, "The path may not contain an encoded '/' (%2F)")
    for candidate in (path, decoded):
        if "//" in candidate:
            raise _bad_path(path, "The path must not contain empty segments ('//')")
        if ".." in candidate or "://" in candidate or "\\" in candidate:
            raise _bad_path(path, "The path may not contain '..', '://' or '\\'")
        if any(ch in candidate for ch in "?#") or any(ord(ch) < 0x20 for ch in candidate):
            raise _bad_path(path, "Pass query values as params, not in the path")
        trimmed = candidate[:-1] if len(candidate) > 1 and candidate.endswith("/") else candidate
        if "." in trimmed.split("/") or posixpath.normpath(trimmed) != trimmed:
            raise _bad_path(path, "The path must not contain '.' segments or empty segments")
    route = re.sub(r"/{2,}", "/", posixpath.normpath(decoded)).lower()
    if any(rule.search(route) for rule in _BLOCKED):
        raise WordPressError(
            f"The route {path} is blocked: oc8 never manages application passwords, "
            "edits plugin and theme files or sends batch requests.",
            code="blocked_route",
        )
    return path


def _has_control(text: str) -> bool:
    return any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in text)


def _php_name(key: str) -> str:
    """A request field name as PHP files it into $_GET/$_POST: cut at the first
    NUL, leading spaces dropped, `.`, space and `[` read as `_`; lowercased to
    be safe."""
    name = key.split("\x00", 1)[0].lstrip(" ").lower()
    for ch in ". [":
        name = name.replace(ch, "_")
    return name


def check_fields(fields: Mapping[str, Any] | None, where: str) -> None:
    for key in fields or {}:
        raw = str(key)
        name = _php_name(raw)
        if _has_control(raw) or name.startswith(_FORBIDDEN_FIELDS):
            raise WordPressError(
                f"The {where} field {key!r} is not allowed: the route comes from the "
                "path and the verb from the tool.",
                code="forbidden_param",
            )


def _query(params: Mapping[str, Any] | None) -> list[tuple[str, Any]]:
    """The query as pairs, a list value sent as repeated `key[]=`: PHP keeps
    only the last of repeated `key=` values, but reads `key[]=` as an array."""
    pairs: list[tuple[str, Any]] = []
    for key, value in (params or {}).items():
        if isinstance(value, list | tuple):
            name = key if key.endswith("[]") else f"{key}[]"
            pairs.extend((name, item) for item in value)
        else:
            pairs.append((key, value))
    return pairs


def _check_headers(headers: Mapping[str, str] | None) -> dict[str, str]:
    sent: dict[str, str] = {}
    for key, value in (headers or {}).items():
        if key.lower() not in _ALLOWED_HEADERS:
            raise WordPressError(
                f"The header {key!r} is not allowed; only Content-Type and "
                "Content-Disposition may be set.",
                code="forbidden_header",
            )
        sent[key] = value
    return sent


def _is_form_type(content_type: str) -> bool:
    """True for the media types PHP parses into $_POST, where WordPress would
    read a `rest_route` or `_method` field."""
    media = content_type.split(";", 1)[0].strip().lower()
    return media == "application/x-www-form-urlencoded" or media.startswith("multipart/")


def _check_body(
    json: Any,
    files: Mapping[str, tuple[str, bytes, str]] | None,
    content: bytes | None,
    headers: Mapping[str, str],
) -> None:
    """Allow exactly one body shape and only the Content-Type that fits it, so
    no caller can hand WordPress a form body it would read route or verb
    fields from."""
    if content is not None and (json is not None or files):
        raise WordPressError(
            "Send either a raw upload (content), JSON or files, not several.", code="bad_body"
        )
    if files and json is not None and not isinstance(json, Mapping):
        raise WordPressError(
            "With a file upload the other fields must be a mapping of form fields.",
            code="bad_body",
        )
    if isinstance(json, Mapping):
        check_fields(json, "form" if files else "body")
    for name, (_filename, _data, mime) in (files or {}).items():
        check_fields({name: None}, "form")
        if _is_form_type(mime):
            raise WordPressError(
                f"The file {name!r} may not be sent as {mime}.", code="forbidden_header"
            )
    for key, value in headers.items():
        if key.lower() != "content-type":
            continue
        if content is None:
            raise WordPressError(
                "Content-Type may only be set for a raw upload (content=); the client "
                "sets it for JSON and file uploads itself.",
                code="forbidden_header",
            )
        if _is_form_type(value):
            raise WordPressError(
                f"A raw upload may not be sent as {value}.", code="forbidden_header"
            )


def site_url() -> str:
    return _checked_url(os.environ.get(URL_ENV, ""), URL_ENV)


def _checked_url(value: str, name: str) -> str:
    raw = value.strip().rstrip("/")
    if not raw:
        raise WordPressError(
            f"{name} is not set. Complete the WordPress connection setup in oc8.",
            code="no_url",
        )
    parts = urlsplit(raw)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise WordPressError(f"{name} is not a valid site address.", code="bad_url")
    shown = f"{parts.scheme}://{parts.hostname}" + (f":{parts.port}" if parts.port else "")
    if parts.username is not None or parts.password is not None:
        raise WordPressError(
            f"{name} must not carry a username or password ({shown}). Put them in the "
            "connection's username and application password fields.",
            code="bad_url",
        )
    if parts.scheme == "http" and parts.hostname not in _PLAIN_HTTP_HOSTS:
        raise WordPressError(f"WordPress must be reached over https, not {shown}.", code="bad_url")
    return raw


def _credentials() -> tuple[str, str]:
    return _checked_credentials(
        (USER_ENV, os.environ.get(USER_ENV, "")),
        (PASSWORD_ENV, os.environ.get(PASSWORD_ENV, "")),
    )


def _checked_credentials(user: tuple[str, str], password: tuple[str, str]) -> tuple[str, str]:
    for name, value in (user, password):
        if not value.strip():
            raise WordPressError(
                f"{name} is not set. Complete the WordPress connection setup in oc8.",
                code="not_configured",
            )
    return user[1].strip(), password[1].strip()


def checked_login(login: Login) -> Login:
    """`login` with its address and credentials checked and trimmed, or a
    `WordPressError` (`no_url`, `bad_url`, `not_configured`)."""
    url, user, password = _login(login)
    return Login(url=url, username=user, password=password)


def _login(login: Login | None) -> tuple[str, str, str]:
    """The site address, username and password: from `login` when given,
    else from the bridge's environment."""
    if login is None:
        user, password = _credentials()
        return site_url(), user, password
    url = _checked_url(login.url, "The site address")
    user, password = _checked_credentials(
        ("The username", login.username), ("The application password", login.password)
    )
    return url, user, password


def _scrub(text: str, secrets: tuple[str, ...]) -> str:
    for secret in secrets:
        if secret:
            text = text.replace(secret, "***")
    return text


async def _discover(http: httpx.AsyncClient, url: str, *, cache: bool = True) -> str:
    global _root
    if cache and _root is not None:
        return _root
    response = await http.get(f"{url}/wp-json/")
    if 300 <= response.status_code < 400:
        raise WordPressError(_redirect_text(url, response), code="redirect")
    pretty = response.status_code != 404
    if pretty:
        try:
            response.json()
        except ValueError:
            pretty = False
    root = f"{url}/wp-json" if pretty else f"{url}/{_REST_ROUTE}"
    # A server error (a 503 maintenance page, say) says nothing about the
    # permalink setting: use the fallback, which works on every site, for this
    # call only and look again next time.
    if cache and response.status_code < 500:
        _root = root
    return root


async def request(
    method: str,
    path: str,
    *,
    params: Mapping[str, Any] | None = None,
    json: Any = None,
    files: Mapping[str, tuple[str, bytes, str]] | None = None,
    content: bytes | None = None,
    headers: Mapping[str, str] | None = None,
    login: Login | None = None,
    http_transport: httpx.AsyncBaseTransport | None = None,
) -> Page:
    """Send one REST call and return its redacted answer with the page totals.

    The body is one of: `json` (sent as application/json), `files` (multipart
    built by httpx, with a mapping `json` as its form fields), or `content`, a
    raw upload whose `Content-Type` and `Content-Disposition` the caller sets
    in `headers`. A caller `Content-Type` is accepted only with `content`, and
    never a form type.

    `login` replaces the environment's site and credentials for this one call
    (the connection test); the API root it finds is then not cached, and the
    call goes only through `http_transport`, the caller's guarded transport
    (core's `PinnedTransport`): a login check runs in the core process, so it
    must never reach an address core's outbound rule has not checked."""
    if login is not None and http_transport is None:
        raise WordPressError("A login check must go through a guarded transport.", code="unguarded")
    route = safe_path(path)
    check_fields(params, "query")
    sent_headers = _check_headers(headers)
    _check_body(json, files, content, sent_headers)
    url, user, password = _login(login)
    token = base64.b64encode(f"{user}:{password}".encode()).decode()
    secrets = (token, password)
    sent_headers["Authorization"] = f"Basic {token}"
    query = _query(params)
    body: dict[str, Any] = {}
    if files:
        body["files"] = dict(files)
        if isinstance(json, Mapping):
            body["data"] = dict(json)
    elif content is not None:
        body["content"] = content
    elif json is not None:
        body["json"] = json
    try:
        through = http_transport if http_transport is not None else transport
        async with httpx.AsyncClient(timeout=TIMEOUT, transport=through) as http:
            root = await _discover(http, url, cache=login is None)
            if root.endswith(_REST_ROUTE):
                target = root[: -len(_REST_ROUTE)]
                query = [*query, ("rest_route", route)]
            else:
                target = f"{root}{route}"
            response = await http.request(
                method.upper(), target, params=query, headers=sent_headers, **body
            )
    except httpx.TimeoutException:
        raise WordPressError(
            f"WordPress at {url} is not reachable (timed out after {TIMEOUT:g} s).",
            code="unreachable",
        ) from None
    except httpx.HTTPError as exc:
        reason = _scrub(f"{type(exc).__name__}: {exc}", secrets)
        raise WordPressError(
            f"WordPress at {url} is not reachable ({reason}).", code="unreachable"
        ) from None
    if 300 <= response.status_code < 400:
        raise WordPressError(_scrub(_redirect_text(url, response), secrets), code="redirect")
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
        status=response.status_code,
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


async def check_login(
    login: Login, *, http_transport: httpx.AsyncBaseTransport | None = None
) -> dict[str, Any]:
    """Who `login` signs in as: one read of `/wp/v2/users/me` in the edit
    context, so the answer carries the user's roles. It checks the address,
    the REST API and the application password in one call."""
    page = await request(
        "GET",
        "/wp/v2/users/me",
        params={"context": "edit"},
        login=login,
        http_transport=http_transport,
    )
    if not isinstance(page.data, Mapping):
        raise WordPressError(
            "WordPress did not answer /wp/v2/users/me with a user.", code="bad_answer"
        )
    return dict(page.data)

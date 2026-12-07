"""HTTPS for JMAP, CalDAV and CardDAV, on the standard library.

The same rules as `mailbox.py` hold, applied to HTTP:

* **https only.** A plain `http:` URL is refused, and so is a redirect to one.
  Certificates are verified against the system trust store plus the login's
  own CA certificate (`mailbox.tls_context`), host name included.
* **Resolved once.** Each host is resolved and checked once per client
  (`mailbox._vet` with the client's guard). The socket goes to an address
  that was checked, while TLS still checks the certificate against the name,
  so a second DNS answer is never used. Every redirect hop is checked the
  same way.
* **Credentials stay in scope.** `Authorization` goes only to the exact
  origins (host and port) in the client's scope: the configured one, and
  those an authenticated answer named (`WebClient.extend_scope`). A redirect
  elsewhere loses it, and a redirect that leaves for another origin out of
  scope also loses the caller's headers, for the rest of the request. A
  request with a body, or with a method other than GET, HEAD or PROPFIND, is
  not redirected out of scope at all.
* **Bounded.** A body is read up to `max_bytes`; more is an error. We never
  ask for a compressed answer (`Accept-Encoding: identity`), and a
  `Content-Encoding` other than identity is refused. Each socket operation
  times out after `TIMEOUT_SECONDS`, and a whole request, redirects
  included, after its `deadline`: connecting, the TLS handshake, sending
  and reading all count. Resolving a host (the guard's DNS lookup) does
  not: `getaddrinfo` cannot be interrupted, so it is bounded only by the
  resolver's own timeouts.
* **No secret in any error.** Errors are `MailError`s in our own wording,
  raised with neither cause nor context. A host is named only when it is in
  the client's scope ("another server" otherwise). Every message goes
  through `WebClient.scrub` (the secrets, also JSON-escaped and URL-encoded,
  are removed, ignoring case) and server text is cut to 300 characters.

A `WebClient` lives for one tool call, one poll or one connection test, never
longer: its resolved addresses and its scope are only that fresh.
"""

from __future__ import annotations

import base64
import http.client
import ipaddress
import json
import re
import socket
import ssl
import threading
import time
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from urllib.parse import quote, quote_plus, urljoin, urlsplit, urlunsplit

from . import mailbox, text_clean
from .mailbox import Guard, MailError

TIMEOUT_SECONDS = mailbox.TIMEOUT_SECONDS
#: The most redirects one request follows.
MAX_REDIRECTS = 5
#: The most server text an error carries.
MAX_ERROR_TEXT = 300
#: The longest one request may take, redirects included, unless the caller
#: says otherwise.
DEFAULT_DEADLINE_SECONDS = 60.0
#: Methods that may follow a redirect out of scope (without a body).
_SAFE_METHODS = {"GET", "HEAD", "PROPFIND"}

_REDIRECTS = {301, 302, 303, 307, 308}
#: Headers we set ourselves; a caller's value for them is ignored.
_OWN_HEADERS = {
    "authorization",
    "host",
    "accept-encoding",
    "content-length",
    "transfer-encoding",
    "connection",
    "cookie",
    "proxy-authorization",
}
_UNSAFE_URL = re.compile(r"[\x00-\x20\x7f\\]")
_TOKEN = re.compile(r"[!#$%&'*+.^_`|~0-9A-Za-z-]+")
_CONTROL = re.compile(r"[\x00-\x08\x0a-\x1f\x7f]")


class TooLarge(MailError):
    """An answer bigger than the caller allows (bytes, or XML elements):
    a caller reading several sources may leave this one out."""


@dataclass(frozen=True)
class Response:
    status: int
    #: Lower-cased names; repeated headers joined with ", ".
    headers: Mapping[str, str]
    body: bytes
    #: The final URL, after redirects.
    url: str


def https_url(url: str, base: str | None = None) -> str:
    """`url` (resolved against `base` when relative) as a normalised https
    URL: lower-case host in its ASCII form, no user info, no fragment.
    Raises `MailError` for anything else, without repeating the URL."""
    if not isinstance(url, str) or _UNSAFE_URL.search(url):
        raise MailError("The address is not a valid https URL.")
    if base is not None:
        url = urljoin(https_url(base), url)
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError:
        raise MailError("The address is not a valid https URL.") from None
    if parts.scheme.lower() != "https":
        raise MailError("Only https addresses are allowed.")
    if "@" in parts.netloc or not parts.hostname:
        raise MailError("The address is not a valid https URL.")
    host = _ascii_host(parts.hostname)
    if port == 0:
        raise MailError("The address is not a valid https URL.")
    netloc = f"[{host}]" if ":" in host else host
    if port is not None and port != 443:
        netloc += f":{port}"
    return urlunsplit(("https", netloc, parts.path or "/", parts.query, ""))


def _ascii_host(hostname: str) -> str:
    host = hostname.rstrip(".").lower()
    try:
        ipaddress.ip_address(host)
        return host
    except ValueError:
        pass
    try:
        host = host.encode("idna").decode("ascii")
    except UnicodeError:
        raise MailError("The address is not a valid https URL.") from None
    if not host or not re.fullmatch(r"[a-z0-9.-]+", host):
        raise MailError("The address is not a valid https URL.")
    # A last label of digits (or 0x...) is a number the resolver may read as
    # an address (`2130706433`, `0x7f000001`, `0177.0.0.1`): not a host name.
    if re.fullmatch(r"[0-9]+|0x[0-9a-f]*", host.rsplit(".", 1)[-1]):
        raise MailError("The address is not a valid https URL.")
    return host


def scope_host(url: str) -> str:
    """The host of `url`, as the credential scope compares hosts."""
    return _ascii_host(urlsplit(https_url(url)).hostname or "")


def _origin(url: str) -> tuple[str, int]:
    """The (host, port) of `url`, as the credential scope compares them."""
    url = https_url(url)
    return scope_host(url), urlsplit(url).port or 443


class _PinnedHttps(http.client.HTTPSConnection):
    """An HTTPS connection to `host` that opens its socket to the checked
    `addresses` and verifies the certificate against `host`."""

    def __init__(
        self,
        host: str,
        port: int,
        addresses: Sequence[str],
        context: ssl.SSLContext,
        deadline: _Deadline,
    ) -> None:
        timeout = max(min(TIMEOUT_SECONDS, deadline.remaining()), 0.001)
        super().__init__(host, port, timeout=timeout, context=context)
        self._addresses, self._pinned_context = addresses, context
        self._deadline = deadline

    def connect(self) -> None:
        # As `mailbox._connect`, but each address only gets what is left of
        # the deadline, and the raw socket is handed to the deadline before
        # the TLS handshake, so the timer can shut it down mid-handshake.
        sock: socket.socket | None = None
        error: OSError | None = None
        for address in self._addresses:
            left = min(TIMEOUT_SECONDS, self._deadline.remaining())
            if left <= 0:
                raise TimeoutError
            try:
                sock = socket.create_connection((address, self.port), left)
                break
            except OSError as exc:
                error = exc
        if sock is None:
            raise error or OSError("no address")
        # `wrap_socket` detaches `sock`, so the deadline holds a duplicate:
        # shutting that down ends the one connection both share.
        handle = sock.dup()
        try:
            self._deadline.hold(handle)
            self.sock = self._pinned_context.wrap_socket(sock, server_hostname=self.host)
        except BaseException:
            sock.close()
            raise
        finally:
            self._deadline.hold(None)
            handle.close()


class _Deadline:
    """The end of one request. When it passes, the connection in use is shut
    down (so a blocked read returns at once) and `expired` is set; whatever
    the request got by then is thrown away."""

    def __init__(self, seconds: float) -> None:
        self.end = time.monotonic() + seconds
        self.expired = False
        self.conn: _PinnedHttps | None = None
        #: A duplicate of the plain socket while its TLS handshake runs
        #: (`conn.sock` is only set once the handshake is done).
        self.raw: socket.socket | None = None
        self._lock = threading.Lock()
        self._timer = threading.Timer(max(seconds, 0.0), self._expire)
        self._timer.daemon = True
        self._timer.start()

    def remaining(self) -> float:
        return self.end - time.monotonic()

    def use(self, conn: _PinnedHttps | None) -> None:
        with self._lock:
            self.conn = conn

    def hold(self, raw: socket.socket | None) -> None:
        with self._lock:
            self.raw = raw
            if raw is not None and self.expired:
                self._shut(raw)

    def _expire(self) -> None:
        with self._lock:
            self.expired = True
            for sock in (self.raw, self.conn.sock if self.conn is not None else None):
                if sock is not None:
                    self._shut(sock)

    @staticmethod
    def _shut(sock: socket.socket) -> None:
        try:
            # The plain socket's shutdown: the TLS layer is left as it is for
            # the thread blocked in it, which sees the end.
            socket.socket.shutdown(sock, socket.SHUT_RDWR)
        except OSError:
            pass

    def cancel(self) -> None:
        self._timer.cancel()


@dataclass
class _Hop:
    method: str
    url: str
    body: bytes | None
    auth: bool
    headers: dict[str, str]


class WebClient:
    """HTTPS with the rules above.

    `scope` is the configured server's URL (or host): credentials go to that
    exact origin (host and port, 443 by default) and to the origins added
    with `extend_scope`, nowhere else. With no scope, credentials go nowhere.

    One client serves one tool call, one poll or one connection test and is
    dropped after it: never keep one longer."""

    def __init__(
        self,
        *,
        auth: tuple[str, str] | None,
        bearer: str | None,
        ca_certificate: str = "",
        guard: Guard | None = None,
        secrets: Sequence[str] = (),
        scope: str = "",
        end_time: float | None = None,
    ) -> None:
        self._ca_certificate = mailbox.ca_certificate_pem(ca_certificate)
        self._guard = guard
        self._vetted: dict[str, list[str]] = {}
        self._origins: set[tuple[str, int]] = set()
        self._scope = ""
        #: When set (a `time.monotonic()` value), no request runs past it:
        #: each one's deadline is cut to what is left, so a caller with a
        #: budget of its own (a poll) is never held beyond it.
        self._end_time = end_time
        if scope:
            url = https_url(scope if "//" in scope else f"https://{scope}")
            self._origins.add(_origin(url))
            self._scope = urlsplit(url).netloc
        raw = [s for s in secrets if s]
        self._authorization: str | None = None
        if bearer:
            self._authorization = f"Bearer {bearer}"
            raw.append(bearer)
        elif auth is not None:
            token = base64.b64encode(f"{auth[0]}:{auth[1]}".encode()).decode("ascii")
            self._authorization = f"Basic {token}"
            raw += [auth[1], token]
        forms: list[str] = []
        for secret in raw:
            forms += [secret, json.dumps(secret)[1:-1], quote(secret, safe=""), quote_plus(secret)]
        self._secrets = tuple(dict.fromkeys(f for f in forms if f))

    def __repr__(self) -> str:
        return f"WebClient(scope={self._scope!r})"

    # --- credential scope -------------------------------------------------------

    def extend_scope(self, urls: Iterable[str]) -> None:
        """Let credentials go to the origins of `urls` too. Only for origins
        an authenticated answer from an in-scope origin named: the JMAP
        session's `apiUrl`, `downloadUrl` and `uploadUrl`, or the DAV
        principal and home-set hrefs from an authenticated PROPFIND."""
        for url in urls:
            self._origins.add(_origin(url))

    def vet(self, url: str, who: str = "") -> None:
        """Resolve and guard the host of the https `url` now, as a request
        to it would; the answer is kept for this client, so a later request
        connects to what was checked here. Raises `MailError` (worded with
        `who`, else as for a request) when it is not reachable from here."""
        url = https_url(url)
        try:
            self._addresses(scope_host(url), who or self._who(url))
        except MailError as exc:
            failure = MailError(self.scrub(str(exc)), reason=exc.reason)
        else:
            return
        raise failure from None

    def allows_credentials_for(self, url: str) -> bool:
        """Whether `Authorization` may go to `url`: only when its exact
        origin (host and port) is the configured one or was added with
        `extend_scope`. No subdomain, sibling or parent domain counts."""
        try:
            return _origin(url) in self._origins
        except MailError:
            return False

    # --- requests -------------------------------------------------------------

    def scrub(self, text: str) -> str:
        """`text` with this client's secrets removed (ignoring case: a host
        name comes back lower-cased), cut for an error."""
        for secret in sorted(self._secrets, key=len, reverse=True):
            text = re.sub(re.escape(secret), "***", text, flags=re.IGNORECASE)
        return text.strip()[:MAX_ERROR_TEXT]

    def _who(self, url: str) -> str:
        """How an error names the server of `url`: by its host only when it
        is in scope, since any other host came from a server's answer."""
        if self.allows_credentials_for(url):
            return f"The server {scope_host(url)}"
        return "Another server"

    def server_error(self, response: Response, what: str) -> MailError:
        """A `MailError` for a failed `what` ("The calendar request"), with
        the server's status and some of its text, secrets removed and then
        cleaned (`text_clean.line`); the whole message is scrubbed again, so
        a secret split by a hidden character is removed too."""
        text = text_clean.line(self.scrub(response.body.decode("utf-8", "replace")))
        detail = f" (HTTP {response.status}): {text}" if text else f" (HTTP {response.status})."
        reason = "auth" if response.status in (401, 403) else "invalid"
        return MailError(self.scrub(f"{what} failed{detail}"), reason=reason)

    def request(
        self,
        method: str,
        url: str,
        *,
        body: bytes | None = None,
        headers: Mapping[str, str] | None = None,
        max_bytes: int,
        follow: int = 0,
        send_auth: bool = True,
        deadline: float = DEFAULT_DEADLINE_SECONDS,
    ) -> Response:
        """Send one request, following up to `follow` redirects (at most
        `MAX_REDIRECTS`), all within `deadline` seconds. Returns the final
        answer, whatever its status; a redirect is only returned when
        `follow` is 0. Raises `MailError`, its message scrubbed."""
        try:
            return self._request(method, url, body, headers, max_bytes, follow, send_auth, deadline)
        except MailError as exc:
            kind = TooLarge if isinstance(exc, TooLarge) else MailError
            failure = kind(self.scrub(str(exc)), reason=exc.reason)
        # Raised outside the handler: no cause and no context to log.
        raise failure from None

    def _request(
        self,
        method: str,
        url: str,
        body: bytes | None,
        headers: Mapping[str, str] | None,
        max_bytes: int,
        follow: int,
        send_auth: bool,
        seconds: float,
    ) -> Response:
        if not isinstance(method, str) or not re.fullmatch(r"[A-Z]{1,20}", method):
            raise MailError("The request method is not valid.")
        follow = max(0, min(follow, MAX_REDIRECTS))
        extra: dict[str, str] = {}
        for name, value in (headers or {}).items():
            if not isinstance(name, str) or not isinstance(value, str):
                raise MailError("A request header is not valid.")
            if not _TOKEN.fullmatch(name) or _CONTROL.search(value):
                raise MailError("A request header is not valid.")
            if name.lower() not in _OWN_HEADERS:
                extra[name] = value
        auth = send_auth and self._authorization is not None
        hop = _Hop(method, https_url(url), body, auth, extra)
        if self._end_time is not None:
            seconds = min(seconds, self._end_time - time.monotonic())
        deadline = _Deadline(seconds)
        try:
            for hops in range(follow + 1):
                if not self.allows_credentials_for(hop.url):
                    hop.auth = False
                response = self._send(hop, max_bytes, deadline)
                if response.status not in _REDIRECTS or follow == 0:
                    return response
                if hops == follow:
                    break
                self._redirect(hop, response)
            raise MailError("The server redirected too many times.")
        finally:
            deadline.cancel()

    def _redirect(self, hop: _Hop, response: Response) -> None:
        """Point `hop` at the target of the redirect `response`, or refuse."""
        who = self._who(hop.url)
        location = response.headers.get("location", "")
        if not location:
            raise MailError(f"{who} sent a redirect without a target.")
        try:
            target = https_url(location, base=hop.url)
        except MailError:
            raise MailError(f"{who} redirected to an address that is not https.") from None
        if response.status == 303 or (response.status in (301, 302) and hop.method == "POST"):
            hop.method, hop.body = "GET", None
        leaves = not self.allows_credentials_for(target) and _origin(target) != _origin(hop.url)
        if leaves and (hop.body is not None or hop.method not in _SAFE_METHODS):
            raise MailError(f"{who} redirected the request to another server.")
        if leaves:
            hop.headers = {}
        hop.url = target

    def _addresses(self, host: str, who: str) -> list[str]:
        if host not in self._vetted:
            try:
                self._vetted[host] = mailbox._vet(host, self._guard)
            except MailError as exc:
                # The guards word it for mail servers, naming the host; this
                # may be any server, named only when in scope.
                found = "could not be found" in str(exc)
                failure = MailError(
                    f"{who} could not be found." if found else f"{who} is not reachable from here.",
                    reason=exc.reason,
                )
            else:
                return self._vetted[host]
            raise failure from None
        return self._vetted[host]

    def _send(self, hop: _Hop, max_bytes: int, deadline: _Deadline) -> Response:
        parts = urlsplit(hop.url)
        host = _ascii_host(parts.hostname or "")
        path = parts.path or "/"
        if parts.query:
            path += "?" + parts.query
        send_headers = dict(hop.headers)
        send_headers["Accept-Encoding"] = "identity"
        if hop.auth and self._authorization is not None:
            send_headers["Authorization"] = self._authorization
        if hop.body is not None:
            send_headers["Content-Length"] = str(len(hop.body))
        who = self._who(hop.url)
        late = MailError(f"{who} did not answer in time.", reason="unreachable")
        if deadline.remaining() <= 0 or deadline.expired:
            raise late
        conn: _PinnedHttps | None = None
        try:
            addresses = self._addresses(host, who)
            context = mailbox.tls_context(host, self._ca_certificate)
            conn = _PinnedHttps(host, urlsplit(hop.url).port or 443, addresses, context, deadline)
            deadline.use(conn)
            conn.connect()
            if deadline.expired:
                raise late
            conn.request(hop.method, path, body=hop.body, headers=send_headers)
            answer = conn.getresponse()
            got: dict[str, str] = {}
            for name, value in answer.getheaders():
                key = name.lower()
                got[key] = f"{got[key]}, {value}" if key in got else value
            if answer.status in _REDIRECTS:
                result = Response(answer.status, got, b"", hop.url)
            else:
                encoding = got.get("content-encoding", "").strip().lower()
                if encoding not in ("", "identity"):
                    raise MailError(f"{who} sent a compressed answer, which is refused.")
                length = got.get("content-length", "").strip()
                if length.isdigit() and int(length) > max_bytes:
                    raise TooLarge(f"The answer from {who.lower()} is too large.")
                data = answer.read(max_bytes + 1)
                if len(data) > max_bytes:
                    raise TooLarge(f"The answer from {who.lower()} is too large.")
                result = Response(answer.status, got, data, hop.url)
            if deadline.expired:
                raise late
            return result
        except MailError:
            raise
        except Exception as exc:
            failure = late if deadline.expired else _fail(who, exc)
        finally:
            deadline.use(None)
            if conn is not None:
                conn.close()
        raise failure from None


def _fail(who: str, exc: Exception) -> MailError:
    """Our wording for a failed request to `who` ("The server x" or "Another
    server"); none of the server's text."""
    if isinstance(exc, ssl.SSLCertVerificationError):
        return MailError(f"{who}: its certificate could not be verified.", reason="unreachable")
    if isinstance(exc, ssl.SSLError):
        return MailError(f"{who}: the TLS connection failed.", reason="unreachable")
    if isinstance(exc, TimeoutError | socket.timeout):
        return MailError(f"{who} did not answer in time.", reason="unreachable")
    if isinstance(exc, socket.gaierror):
        return MailError(f"{who} could not be found.", reason="unreachable")
    if isinstance(exc, OSError):
        return MailError(f"{who} could not be reached.", reason="unreachable")
    if isinstance(exc, http.client.HTTPException | ValueError | UnicodeError):
        return MailError(f"{who} sent an answer that could not be read.")
    return MailError(f"{who}: the request failed.")

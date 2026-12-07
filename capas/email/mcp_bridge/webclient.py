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
* **Credentials stay in scope.** `Authorization` goes only to the hosts
  `WebClient.allows_credentials_for` names. A redirect elsewhere loses it,
  for the rest of that request.
* **Bounded.** A body is read up to `max_bytes`; more is an error. We never
  ask for a compressed answer (`Accept-Encoding: identity`), and a
  `Content-Encoding` other than identity is refused. Each socket operation
  times out after `TIMEOUT_SECONDS`.
* **No secret in any error.** Errors are `MailError`s in our own wording,
  raised without a chained cause. Server text goes through `mailbox.scrub`
  and is cut to 300 characters.
"""

from __future__ import annotations

import base64
import http.client
import ipaddress
import re
import socket
import ssl
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from urllib.parse import urljoin, urlsplit, urlunsplit

from . import mailbox
from .mailbox import Guard, MailError

TIMEOUT_SECONDS = mailbox.TIMEOUT_SECONDS
#: The most redirects one request follows.
MAX_REDIRECTS = 5
#: The most server text an error carries.
MAX_ERROR_TEXT = 300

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
    return host


def scope_host(url: str) -> str:
    """The host of `url`, as the credential scope compares hosts."""
    return _ascii_host(urlsplit(https_url(url)).hostname or "")


def _port(url: str) -> int:
    return urlsplit(url).port or 443


def _is_ip(host: str) -> bool:
    try:
        ipaddress.ip_address(host)
    except ValueError:
        return False
    return True


class _PinnedHttps(http.client.HTTPSConnection):
    """An HTTPS connection to `host` that opens its socket to the checked
    `addresses` and verifies the certificate against `host`."""

    def __init__(
        self, host: str, port: int, addresses: Sequence[str], context: ssl.SSLContext
    ) -> None:
        super().__init__(host, port, timeout=TIMEOUT_SECONDS, context=context)
        self._addresses, self._pinned_context = addresses, context

    def connect(self) -> None:
        sock = mailbox._connect(self._addresses, self.port, self.timeout)
        try:
            self.sock = self._pinned_context.wrap_socket(sock, server_hostname=self.host)
        except BaseException:
            sock.close()
            raise


@dataclass
class _Hop:
    method: str
    url: str
    body: bytes | None
    auth: bool
    headers: dict[str, str] = field(default_factory=dict)


class WebClient:
    """HTTPS with the rules above. `scope` is the configured server's URL
    (or host): credentials go to it, to its sibling hosts (see
    `allows_credentials_for`) and to hosts added with `extend_scope`."""

    def __init__(
        self,
        *,
        auth: tuple[str, str] | None,
        bearer: str | None,
        ca_certificate: str = "",
        guard: Guard | None = None,
        secrets: Sequence[str] = (),
        scope: str = "",
    ) -> None:
        self._ca_certificate = ca_certificate
        self._guard = guard
        self._vetted: dict[str, list[str]] = {}
        self._hosts: set[str] = set()
        self._scope = scope_host(scope if "//" in scope else f"https://{scope}") if scope else ""
        if self._scope:
            self._hosts.add(self._scope)
        secret_list = [s for s in secrets if s]
        self._authorization: str | None = None
        if bearer:
            self._authorization = f"Bearer {bearer}"
            secret_list.append(bearer)
        elif auth is not None:
            token = base64.b64encode(f"{auth[0]}:{auth[1]}".encode()).decode("ascii")
            self._authorization = f"Basic {token}"
            secret_list += [auth[1], token]
        self._secrets = tuple(secret_list)

    def __repr__(self) -> str:
        return f"WebClient(scope={self._scope!r})"

    # --- credential scope -------------------------------------------------------

    def extend_scope(self, urls: Iterable[str]) -> None:
        """Let credentials go to the hosts of `urls` too (for JMAP: the URLs
        the authenticated session resource names)."""
        for url in urls:
            self._hosts.add(scope_host(url))

    def allows_credentials_for(self, url: str) -> bool:
        """Whether `Authorization` may go to `url`'s host: the configured
        host, a host added with `extend_scope`, or a host under the
        configured host's parent domain when that parent has at least two
        labels (`p52-caldav.icloud.com` for `caldav.icloud.com`)."""
        try:
            host = scope_host(url)
        except MailError:
            return False
        if host in self._hosts:
            return True
        if not self._scope or _is_ip(self._scope):
            return False
        parent = self._scope.split(".", 1)[1] if "." in self._scope else ""
        if parent.count(".") < 1:
            return False
        return host.endswith("." + parent)

    # --- requests -------------------------------------------------------------

    def scrub(self, text: str) -> str:
        """`text` with this client's secrets removed, cut for an error."""
        return mailbox.scrub(text, self._secrets).strip()[:MAX_ERROR_TEXT]

    def server_error(self, response: Response, what: str) -> MailError:
        """A `MailError` for a failed `what` ("The calendar request"), with
        the server's status and some of its text, secrets removed."""
        text = self.scrub(response.body.decode("utf-8", "replace"))
        detail = f" (HTTP {response.status}): {text}" if text else f" (HTTP {response.status})."
        reason = "auth" if response.status in (401, 403) else "invalid"
        return MailError(f"{what} failed{detail}", reason=reason)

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
    ) -> Response:
        """Send one request, following up to `follow` redirects (at most
        `MAX_REDIRECTS`). Returns the final answer, whatever its status; a
        redirect is only returned when `follow` is 0."""
        if not re.fullmatch(r"[A-Z]{1,20}", method):
            raise MailError("The request method is not valid.")
        follow = max(0, min(follow, MAX_REDIRECTS))
        extra: dict[str, str] = {}
        for name, value in (headers or {}).items():
            if not _TOKEN.fullmatch(name) or _CONTROL.search(value):
                raise MailError("A request header is not valid.")
            if name.lower() not in _OWN_HEADERS:
                extra[name] = value
        hop = _Hop(method, https_url(url), body, send_auth and self._authorization is not None)
        for hops in range(follow + 1):
            if hop.auth and not self.allows_credentials_for(hop.url):
                hop.auth = False
            response = self._send(hop, extra, max_bytes)
            if response.status not in _REDIRECTS or follow == 0:
                return response
            if hops == follow:
                break
            location = response.headers.get("location", "")
            if not location:
                raise MailError("The server sent a redirect without a target.")
            try:
                target = https_url(location, base=hop.url)
            except MailError:
                raise MailError(
                    f"The server {scope_host(hop.url)} redirected to an address that is not https."
                ) from None
            if response.status == 303 or (response.status in (301, 302) and hop.method == "POST"):
                hop.method, hop.body = "GET", None
            hop.url = target
        raise MailError("The server redirected too many times.")

    def _addresses(self, host: str) -> list[str]:
        if host not in self._vetted:
            self._vetted[host] = mailbox._vet(host, self._guard)
        return self._vetted[host]

    def _send(self, hop: _Hop, extra: Mapping[str, str], max_bytes: int) -> Response:
        parts = urlsplit(hop.url)
        host = _ascii_host(parts.hostname or "")
        path = parts.path or "/"
        if parts.query:
            path += "?" + parts.query
        send_headers = dict(extra)
        send_headers["Accept-Encoding"] = "identity"
        if hop.auth and self._authorization is not None:
            send_headers["Authorization"] = self._authorization
        if hop.body is not None:
            send_headers["Content-Length"] = str(len(hop.body))
        conn: _PinnedHttps | None = None
        try:
            addresses = self._addresses(host)
            context = mailbox.tls_context(host, self._ca_certificate)
            conn = _PinnedHttps(host, _port(hop.url), addresses, context)
            conn.request(hop.method, path, body=hop.body, headers=send_headers)
            answer = conn.getresponse()
            got: dict[str, str] = {}
            for name, value in answer.getheaders():
                key = name.lower()
                got[key] = f"{got[key]}, {value}" if key in got else value
            if answer.status in _REDIRECTS:
                return Response(answer.status, got, b"", hop.url)
            encoding = got.get("content-encoding", "").strip().lower()
            if encoding not in ("", "identity"):
                raise MailError(f"The server {host} sent a compressed answer, which is refused.")
            length = got.get("content-length", "").strip()
            if length.isdigit() and int(length) > max_bytes:
                raise MailError(f"The answer from {host} is too large.")
            data = answer.read(max_bytes + 1)
            if len(data) > max_bytes:
                raise MailError(f"The answer from {host} is too large.")
            return Response(answer.status, got, data, hop.url)
        except MailError:
            raise
        except Exception as exc:
            raise _fail(host, exc) from None
        finally:
            if conn is not None:
                conn.close()


def _fail(host: str, exc: Exception) -> MailError:
    """Our wording for a failed request; none of the server's text."""
    if isinstance(exc, ssl.SSLCertVerificationError):
        return MailError(
            f"The server's certificate could not be verified ({host}).", reason="unreachable"
        )
    if isinstance(exc, ssl.SSLError):
        return MailError(f"The TLS connection to {host} failed.", reason="unreachable")
    if isinstance(exc, TimeoutError | socket.timeout):
        return MailError(f"The server {host} did not answer in time.", reason="unreachable")
    if isinstance(exc, socket.gaierror):
        return MailError(f"The server {host} could not be found.", reason="unreachable")
    if isinstance(exc, OSError):
        return MailError(f"The server {host} could not be reached.", reason="unreachable")
    if isinstance(exc, http.client.HTTPException | ValueError | UnicodeError):
        return MailError(f"The server {host} sent an answer that could not be read.")
    return MailError(f"The request to {host} failed.")

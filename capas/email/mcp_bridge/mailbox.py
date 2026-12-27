"""Mailbox access over IMAP or POP3 (incoming) and SMTP (outgoing).

One module serves three callers: the MCP bridge's tools (`tools.py`), the
`mail.received` poller (`events/source.py`) and the connection test
(`credential.py`). The latter two run in the core process and load this
package by path under a name of its own, so it imports nothing but the
standard library and its sibling modules (relatively). A JMAP login is
checked and read by `jmap.py`; IMAP, POP3 and SMTP are this module's own.

Every function here is blocking and meant to run in a thread
(`asyncio.to_thread`). Each socket operation has a timeout below the 60
seconds core gives a poll, so a dead server never holds a thread for long.

Rules that hold everywhere:

* **Encrypted only.** `ssl` (implicit TLS) or `starttls`. A server that does
  not offer STARTTLS is refused before any login is sent. Certificates are
  verified against the system trust store (which `SSL_CERT_FILE` and
  `SSL_CERT_DIR` may point elsewhere) plus the login's own CA certificate,
  if it has one, host name included (`tls_context`). Never skipped.
* **Only where it may go.** A server's name is resolved once and checked
  (`Guard`); the socket then goes only to the addresses checked, while TLS
  still checks the certificate against the name, so a second DNS answer
  cannot redirect it. The bridge refuses internal addresses (`default_guard`).
* **No secret in any error.** Every failure is a `MailError` with wording of
  our own; a login failure never carries the server's reply, server text
  from before the login is never shown, and later server text has the
  passwords removed. Errors are raised without a chained cause, so a logged
  traceback carries nothing more.
* **Limits.** An attachment, read or sent, is at most 25 MB (sent attachments
  together too); a mail goes to at most 50 recipients; the text handed to
  the model is cut at 20,000 characters, with a note saying so.

Mail ids are stable for the mailbox: `<folder>:<UIDVALIDITY>:<UID>` on IMAP,
the UIDL on POP3. Attachment ids are their position in the mail, from 1.
"""

from __future__ import annotations

import base64
import binascii
import codecs
import email
import email.policy
import imaplib
import ipaddress
import logging
import mimetypes
import os
import poplib
import quopri
import re
import smtplib
import socket
import ssl
import time
import unicodedata
import zoneinfo
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from datetime import date
from email.header import decode_header, make_header
from email.message import EmailMessage, Message
from email.parser import BytesParser
from email.utils import (
    collapse_rfc2231_value,
    decode_rfc2231,
    formataddr,
    formatdate,
    getaddresses,
    make_msgid,
    parseaddr,
    parsedate_to_datetime,
)
from html.parser import HTMLParser
from typing import Any
from urllib.parse import urlsplit

#: Seconds for any one socket operation; well below core's 60-second poll.
TIMEOUT_SECONDS = 20.0
MAX_ATTACHMENT_BYTES = 25 * 1024 * 1024
MAX_RECIPIENTS = 50
MAX_TEXT_CHARS = 20_000
#: A mail larger than this is not downloaded by the tools; only its headers
#: are read.
MAX_MESSAGE_BYTES = 60 * 1024 * 1024
#: The most the poller reads of one mail for its event. A larger mail is read
#: as its headers, its structure (BODYSTRUCTURE) and the start of its text.
MAX_EVENT_FETCH_BYTES = 2 * 1024 * 1024
#: How long one poll works before it hands back what it has, well inside the
#: 60 seconds core gives it. The next poll continues where it stopped.
POLL_BUDGET_SECONDS = 40.0
DEFAULT_SEARCH_LIMIT = 20
MAX_SEARCH_LIMIT = 100
#: POP3 has no search: this many of the newest mails are searched locally.
POP3_SEARCH_WINDOW = 200
#: How many UIDLs a POP3 cursor remembers.
POP3_SEEN_CAP = 5_000
PROTOCOLS = ("imap", "pop3", "jmap")
#: How a JMAP login signs in: username and password, or an API token (in
#: the password field) as a bearer token.
JMAP_AUTH = ("basic", "bearer")
SECURITY = ("ssl", "starttls")
#: Marks everything this capa sends, so other systems' loop protection (and
#: ours) recognises it (RFC 3834): a reply answers a mail, a new mail or a
#: forward is generated.
AUTO_REPLIED = "auto-replied"
AUTO_GENERATED = "auto-generated"
#: The bridge's allowlist for mail servers on internal addresses: networks
#: (CIDR) and exact host names, comma-separated. Core also hands over its own
#: OC8_OUTBOUND_ALLOWED_PRIVATE, which is not read here yet (a follow-up).
ALLOWLIST_ENV = "OC8_MCP_EMAIL_ALLOWED_PRIVATE"
#: The deepest MIME nesting looked into; deeper parts are ignored.
MAX_MIME_DEPTH = 50

#: Bridge environment variable -> `mail_account` field (tool_pack.toml's
#: `credential_env_fields` must say the same; a test holds them together).
ENV_FIELDS: dict[str, str] = {
    "MAIL_INCOMING_PROTOCOL": "incoming_protocol",
    "MAIL_INCOMING_HOST": "incoming_host",
    "MAIL_INCOMING_PORT": "incoming_port",
    "MAIL_INCOMING_SECURITY": "incoming_security",
    "MAIL_SMTP_HOST": "smtp_host",
    "MAIL_SMTP_PORT": "smtp_port",
    "MAIL_SMTP_SECURITY": "smtp_security",
    "MAIL_USERNAME": "username",
    "MAIL_PASSWORD": "password",
    "MAIL_SMTP_USERNAME": "smtp_username",
    "MAIL_SMTP_PASSWORD": "smtp_password",
    "MAIL_FROM_ADDRESS": "from_address",
    "MAIL_FROM_NAME": "from_name",
    "MAIL_SENT_FOLDER": "sent_folder",
    "MAIL_JMAP_URL": "jmap_url",
    "MAIL_JMAP_AUTH": "jmap_auth",
    "MAIL_CALDAV_URL": "caldav_url",
    "MAIL_CARDDAV_URL": "carddav_url",
    "MAIL_DAV_USERNAME": "dav_username",
    "MAIL_DAV_PASSWORD": "dav_password",
    "MAIL_TIME_ZONE": "time_zone",
    "MAIL_CA_CERTIFICATE": "ca_certificate",
}

logger = logging.getLogger(__name__)

_POLICY = email.policy.default
_HEADER_FIELDS = "(FROM TO CC SUBJECT DATE MESSAGE-ID)"
_TEXT_TYPES = {
    "application/json",
    "application/xml",
    "application/csv",
    "application/x-yaml",
    "application/yaml",
    "application/javascript",
}


class MailError(Exception):
    """A failure whose message is safe to show anyone: our own wording, no
    secret. `reason` is "auth", "unreachable" or "invalid". `may_pass`: an "auth"
    whose server did not say that it is the password."""

    def __init__(self, message: str, *, reason: str = "invalid", may_pass: bool = False) -> None:
        super().__init__(message)
        self.reason, self.may_pass = reason, may_pass


class NotOnPop3(MailError):
    """POP3 has no folders, search, flags or move."""


#: Checks a host before we connect to it: resolves it once and returns the
#: addresses it checked (or one of them), which are the only ones connected
#: to; raises `MailError` to refuse.
Guard = Callable[[str], "str | Sequence[str]"]


def tls_context(host: str, ca_certificate: str = "") -> ssl.SSLContext:
    """The TLS policy for every connection: the system trust store (its
    default paths, so `SSL_CERT_FILE`/`SSL_CERT_DIR` are honoured), plus the
    login's own CA certificate (PEM) when it has one; host name checked, TLS
    1.2 at least. `host` is the server we are about to verify."""
    context = ssl.create_default_context()
    if ca_certificate:
        context.load_verify_locations(cadata=ca_certificate)
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    return context


_PEM_CERT = re.compile(r"-----BEGIN CERTIFICATE-----(.*?)-----END CERTIFICATE-----", re.S)
#: The most a login's CA certificate field may hold (a short chain).
MAX_CA_CERTIFICATE = 64 * 1024


def ca_certificate_pem(value: str) -> str:
    """The login's CA certificate field as PEM, its line breaks restored (a
    one-line form field drops them), checked to load. Empty for empty.
    Raises `MailError` for anything that is not one or more certificates."""
    value = value.strip()
    if not value:
        return ""
    bodies = _PEM_CERT.findall(value) if len(value) <= MAX_CA_CERTIFICATE else []
    pem = ""
    for body in bodies:
        b64 = "".join(body.split())
        lines = "\n".join(b64[i : i + 64] for i in range(0, len(b64), 64))
        pem += f"-----BEGIN CERTIFICATE-----\n{lines}\n-----END CERTIFICATE-----\n"
    try:
        if not pem:
            raise ValueError
        ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT).load_verify_locations(cadata=pem)
    except (ValueError, ssl.SSLError):
        raise MailError(
            "The CA certificate must be one or more PEM certificates "
            "(-----BEGIN CERTIFICATE----- ...)."
        ) from None
    return pem


_NAT64 = ipaddress.ip_network("64:ff9b::/96")
_SIX_TO_FOUR = ipaddress.ip_network("2002::/16")


def _real_address(ip: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    """The address a connection would really reach: an IPv4 address hidden in
    an IPv6 form (v4-mapped, NAT64, 6to4) is unwrapped, as core does."""
    try:
        addr = ipaddress.ip_address(ip.split("%", 1)[0])
    except ValueError:
        return None
    if isinstance(addr, ipaddress.IPv6Address):
        if addr.ipv4_mapped is not None:
            return addr.ipv4_mapped
        if addr in _NAT64:
            return ipaddress.IPv4Address(int(addr) & 0xFFFFFFFF)
        if addr in _SIX_TO_FOUR:
            return ipaddress.IPv4Address((int(addr) >> 80) & 0xFFFFFFFF)
    return addr


def _allowlist() -> tuple[list[ipaddress.IPv4Network | ipaddress.IPv6Network], set[str]]:
    nets: list[ipaddress.IPv4Network | ipaddress.IPv6Network] = []
    hosts: set[str] = set()
    for raw in os.environ.get(ALLOWLIST_ENV, "").split(","):
        entry = raw.strip().lower()
        if not entry:
            continue
        try:
            nets.append(ipaddress.ip_network(entry, strict=False))
        except ValueError:
            hosts.add(entry)
    return nets, hosts


def default_guard(host: str) -> list[str]:
    """The bridge's own check, as core's default: only public addresses.
    Loopback, private, link-local (cloud metadata), multicast, unspecified and
    other non-global addresses are refused, unless the operator's allowlist
    (`ALLOWLIST_ENV`) names the network or the host; link-local, multicast and
    unspecified addresses never pass. Every address the name resolves to must
    pass; they are returned, in order, to connect to."""
    unreachable = MailError(
        f"The mail server {host} is not reachable from here.", reason="unreachable"
    )
    try:
        infos = socket.getaddrinfo(host, None, type=socket.SOCK_STREAM)
    except (OSError, UnicodeError):
        raise MailError(
            f"The mail server {host} could not be found.", reason="unreachable"
        ) from None
    ips = list(dict.fromkeys(str(info[4][0]) for info in infos))
    if not ips:
        raise MailError(f"The mail server {host} could not be found.", reason="unreachable")
    nets, hosts = _allowlist()
    for ip in ips:
        addr = _real_address(ip)
        if addr is None or addr.is_link_local or addr.is_multicast or addr.is_unspecified:
            raise unreachable
        if addr.is_global or host.lower() in hosts:
            continue
        if not any(addr in net for net in nets if net.version == addr.version):
            raise unreachable
    return ips


def _vet(host: str, guard: Guard | None) -> list[str]:
    """The addresses to connect to for `host`, as `guard` checked them."""
    found = (guard or default_guard)(host)
    addresses = [found] if isinstance(found, str) else [a for a in found if isinstance(a, str)]
    if not addresses or not all(addresses):
        raise MailError(f"The mail server {host} is not reachable from here.", reason="unreachable")
    return addresses


def _connect(
    addresses: Sequence[str], port: int, timeout: float | None, source: Any = None
) -> socket.socket:
    """A socket to the first of `addresses` that answers (like
    `socket.create_connection` over a name's addresses, minus the lookup)."""
    error: OSError | None = None
    for address in addresses:
        try:
            return socket.create_connection((address, port), timeout, source)
        except OSError as exc:
            error = exc
    assert error is not None
    raise error


# --- clients that connect to the vetted address -------------------------------
#
# Each keeps the server's name for TLS (`server_hostname`, so the certificate
# is checked against the name) but opens its socket to the address `_vet`
# returned, so the name is never looked up a second time.


class _Greeted(imaplib.IMAP4):
    """Until the login is taken a server has little to say, and whatever it is, no more
    than this is held of it."""

    _MOST = 1_000_000
    _said = 0
    #: Set by `imap_session`. Not `state`, which a server chooses with its greeting.
    has_logged_in = False

    def _connect(self) -> None:
        super()._connect()  # type: ignore[misc]
        if self.state != "NONAUTH":
            # PREAUTH: no STARTTLS is possible after it, and nobody has said who we are.
            raise self.abort("signed in before the login")

    def _hold(self, size: int) -> None:
        if not self.has_logged_in:
            self._said += size + 200
            if self._said > self._MOST:
                raise self.abort("too much before the login")

    def read(self, size: int) -> bytes:
        self._hold(size)
        return super().read(size)

    def readline(self) -> bytes:
        line = super().readline()
        self._hold(len(line))
        return line


class _PinnedImap(_Greeted):
    def __init__(self, host: str, port: int, addresses: Sequence[str]) -> None:
        self._addresses = addresses
        super().__init__(host, port, timeout=TIMEOUT_SECONDS)

    def _create_socket(self, timeout: float | None) -> socket.socket:
        return _connect(self._addresses, self.port, timeout)


class _PinnedImapSsl(_Greeted, imaplib.IMAP4_SSL):
    def __init__(
        self, host: str, port: int, addresses: Sequence[str], context: ssl.SSLContext
    ) -> None:
        self._addresses, self._context = addresses, context
        super().__init__(host, port, ssl_context=context, timeout=TIMEOUT_SECONDS)

    def _create_socket(self, timeout: float | None) -> socket.socket:
        sock = _connect(self._addresses, self.port, timeout)
        return self._context.wrap_socket(sock, server_hostname=self.host)


class _PinnedPop3(poplib.POP3):
    def __init__(self, host: str, port: int, addresses: Sequence[str]) -> None:
        self._addresses = addresses
        super().__init__(host, port, timeout=TIMEOUT_SECONDS)

    def _create_socket(self, timeout: float) -> socket.socket:
        return _connect(self._addresses, self.port, timeout)


class _PinnedPop3Ssl(poplib.POP3_SSL):
    def __init__(
        self, host: str, port: int, addresses: Sequence[str], context: ssl.SSLContext
    ) -> None:
        self._addresses, self._context = addresses, context
        super().__init__(host, port, timeout=TIMEOUT_SECONDS, context=context)

    def _create_socket(self, timeout: float) -> socket.socket:
        sock = _connect(self._addresses, self.port, timeout)
        return self._context.wrap_socket(sock, server_hostname=self.host)


class _PinnedSmtp(smtplib.SMTP):
    def __init__(self, host: str, port: int, addresses: Sequence[str]) -> None:
        self._addresses = addresses
        super().__init__(host, port, timeout=TIMEOUT_SECONDS)

    def _get_socket(self, host: str, port: int, timeout: float) -> socket.socket:
        return _connect(self._addresses, port, timeout, self.source_address)


class _PinnedSmtpSsl(smtplib.SMTP_SSL):
    def __init__(
        self, host: str, port: int, addresses: Sequence[str], context: ssl.SSLContext
    ) -> None:
        self._addresses, self._context, self._name = addresses, context, host
        super().__init__(host, port, timeout=TIMEOUT_SECONDS, context=context)

    def _get_socket(self, host: str, port: int, timeout: float) -> socket.socket:
        sock = _connect(self._addresses, port, timeout, self.source_address)
        return self._context.wrap_socket(sock, server_hostname=self._name)


# --- the login ----------------------------------------------------------------


@dataclass(frozen=True, repr=False)
class Account:
    incoming_protocol: str
    incoming_host: str
    incoming_port: int
    incoming_security: str
    smtp_host: str
    smtp_port: int
    smtp_security: str
    username: str
    password: str
    smtp_username: str
    smtp_password: str
    from_address: str
    from_name: str
    #: Where sent mail is kept (IMAP); empty means found by SPECIAL-USE or name.
    sent_folder: str = ""
    #: The organisation's own CA (PEM) the servers' certificates come from,
    #: trusted besides the system trust store; empty for none.
    ca_certificate: str = ""
    #: JMAP: the session URL; empty means found from the sender's domain.
    jmap_url: str = ""
    #: JMAP: "basic" (username and password) or "bearer" (the password is
    #: an API token).
    jmap_auth: str = "basic"
    #: The CalDAV and CardDAV servers the person named; empty for none (then
    #: JMAP Calendars and Contacts are used when the JMAP server offers them).
    caldav_url: str = ""
    carddav_url: str = ""
    #: The calendar and contacts login; the mailbox's own when none was given.
    dav_username: str = ""
    dav_password: str = ""
    #: The owner's IANA time zone.
    time_zone: str = "UTC"

    def __repr__(self) -> str:
        where = self.incoming_host if self.incoming_protocol != "jmap" else "jmap"
        return f"Account({self.username!r} at {where!r})"

    @property
    def secrets(self) -> list[str]:
        return [s for s in (self.password, self.smtp_password, self.dav_password) if s]

    @property
    def own_addresses(self) -> set[str]:
        own = {self.from_address.lower()}
        if "@" in self.username:
            own.add(self.username.lower())
        return own

    @classmethod
    def from_env(cls, env: Mapping[str, str]) -> Account:
        return cls.from_fields({field: env.get(name, "") for name, field in ENV_FIELDS.items()})

    @classmethod
    def from_fields(cls, values: Mapping[str, Any]) -> Account:
        """The login's fields, checked. Raises `MailError` naming the first
        bad setting (never its value when it is a password).

        A login stored before JMAP, calendars and contacts existed has none
        of their fields: no protocol means imap, no time zone UTC, and no
        DAV address no calendar or contacts server. IMAP and POP3 need the
        incoming and SMTP servers; JMAP needs neither (it also sends)."""

        def get(key: str) -> str:
            return str(values.get(key) or "").strip()

        protocol = get("incoming_protocol").lower() or "imap"
        if protocol not in PROTOCOLS:
            raise MailError("The protocol must be imap, pop3 or jmap.")
        jmap = protocol == "jmap"
        if not jmap:
            for key in ("incoming_security", "smtp_security"):
                if get(key).lower() not in SECURITY:
                    raise MailError(
                        f"{key.replace('_', ' ').capitalize()} must be ssl or starttls; "
                        "unencrypted connections are not supported."
                    )
        required = ("username", "from_address")
        for key in required if jmap else ("incoming_host", "smtp_host", *required):
            if not get(key):
                raise MailError(f"{key.replace('_', ' ').capitalize()} is required.")
        jmap_auth = get("jmap_auth").lower() or "basic"
        if jmap and jmap_auth not in JMAP_AUTH:
            raise MailError("The JMAP sign-in must be basic or bearer.")
        password = str(values.get("password") or "")
        if not password:
            if jmap and jmap_auth == "bearer":
                raise MailError("Password is required: for bearer, enter the API token there.")
            raise MailError("Password is required.")
        from_address = get("from_address")
        if not _is_address(from_address):
            raise MailError("The sender address is not a valid email address.")
        dav_password = str(values.get("dav_password") or "")
        bearer = jmap and jmap_auth == "bearer"
        if bearer and not dav_password and (get("caldav_url") or get("carddav_url")):
            # An API token does not open a CalDAV/CardDAV server, and must
            # not be sent to one as a password.
            raise MailError(
                "Calendar and contacts password is required for a CalDAV or CardDAV URL "
                "when JMAP signs in with bearer."
            )
        return cls(
            incoming_protocol=protocol,
            incoming_host="" if jmap else get("incoming_host"),
            incoming_port=0 if jmap else _port(get("incoming_port"), "incoming port"),
            incoming_security="" if jmap else get("incoming_security").lower(),
            smtp_host="" if jmap else get("smtp_host"),
            smtp_port=0 if jmap else _port(get("smtp_port"), "SMTP port"),
            smtp_security="" if jmap else get("smtp_security").lower(),
            username=get("username"),
            password=password,
            smtp_username=get("smtp_username") or get("username"),
            smtp_password=str(values.get("smtp_password") or "") or password,
            from_address=from_address,
            from_name=_one_line(get("from_name")),
            sent_folder=_one_line(get("sent_folder"), 200),
            ca_certificate=ca_certificate_pem(get("ca_certificate")),
            jmap_url=_https_field(get("jmap_url"), "JMAP session URL") if jmap else "",
            jmap_auth=jmap_auth if jmap else "basic",
            caldav_url=_https_field(get("caldav_url"), "CalDAV URL"),
            carddav_url=_https_field(get("carddav_url"), "CardDAV URL"),
            dav_username=get("dav_username") or get("username"),
            dav_password=dav_password or ("" if bearer else password),
            time_zone=time_zone(get("time_zone")),
        )


_UNSAFE_URL = re.compile(r"[\x00-\x20\x7f\\]")


def _https_field(value: str, label: str) -> str:
    """`value`, a URL setting (a bare host gets `https://`); empty stays
    empty. Refuses anything but a plain https URL, naming the setting, not
    the value. `webclient.https_url` checks it again before any request."""
    if not value:
        return ""
    url = value if "//" in value else f"https://{value}"
    try:
        parts = urlsplit(url)
        _ = parts.port  # raises for a bad port
    except ValueError:
        parts = None
    if (
        parts is None
        or _UNSAFE_URL.search(url)
        or parts.scheme.lower() != "https"
        or not parts.hostname
        or "@" in parts.netloc
        or parts.fragment
    ):
        raise MailError(f"The {label} must be an https address.")
    return url


_TIME_ZONE = re.compile(r"[A-Za-z0-9_+-]+(?:/[A-Za-z0-9_+-]+)*")


def time_zone(value: str) -> str:
    """`value` as a known IANA time zone name; empty means UTC."""
    name = value.strip() or "UTC"
    if len(name) <= 64 and _TIME_ZONE.fullmatch(name):
        try:
            zoneinfo.ZoneInfo(name)
        except (zoneinfo.ZoneInfoNotFoundError, ValueError, OSError):
            pass
        else:
            return name
    raise MailError("The time zone must be an IANA name such as Europe/Berlin or UTC.")


def _port(value: str, label: str) -> int:
    try:
        port = int(value)
    except ValueError:
        raise MailError(f"The {label} must be a number.") from None
    if not 0 < port < 65536:
        raise MailError(f"The {label} must be between 1 and 65535.")
    return port


def scrub(text: str, account: Account | Sequence[str] | None) -> str:
    """`text` with every password of the login (or every one of the secrets
    given) removed."""
    secrets = account.secrets if isinstance(account, Account) else account or ()
    for secret in sorted((s for s in secrets if s), key=len, reverse=True):
        text = text.replace(secret, "***")
    return text


def _fail(
    side: str, host: str, exc: BaseException, account: Account, *, before_login: bool = False
) -> MailError:
    """Our wording for a connection failure on the `side` ("incoming" or
    "outgoing") server. Before the login, the server is not yet known to be
    the right one, so none of its text is passed on."""
    if isinstance(exc, MailError):
        return exc
    if isinstance(exc, ssl.SSLCertVerificationError):
        return MailError(
            f"The {side} server's certificate could not be verified ({host}).",
            reason="unreachable",
        )
    if isinstance(exc, ssl.SSLError):
        return MailError(f"The TLS connection to the {side} server failed.", reason="unreachable")
    if isinstance(exc, TimeoutError | socket.timeout):
        return MailError(f"The {side} server did not answer in time.", reason="unreachable")
    if isinstance(exc, socket.gaierror):
        return MailError(f"The {side} server {host} could not be found.", reason="unreachable")
    if isinstance(exc, OSError):
        return MailError(f"The {side} server could not be reached.", reason="unreachable")
    if before_login:
        return MailError(f"The {side} server did not accept the connection.", reason="unreachable")
    detail = scrub(str(exc), account).strip()[:200]
    return MailError(
        f"The {side} server refused: {detail}" if detail else f"The {side} server refused."
    )


def _rejected(side: str, *, may_pass: bool = False) -> MailError:
    said = f"The {side} server rejected the username or password."
    return MailError(said, reason="auth", may_pass=may_pass)


# --- addresses and text -------------------------------------------------------

_ADDRESS = re.compile(r"^[^@\s<>()\[\],;:\"]+@[^@\s<>()\[\],;:\"]+\.[^@\s<>()\[\],;:\"]+$")
_CONTROL = re.compile(r"[\x00-\x1f\x7f\u2028\u2029]+")


def _is_address(value: str) -> bool:
    return bool(_ADDRESS.match(value))


def is_plain_address(value: str) -> bool:
    """Whether `value`, an address a server gave, is a plain mail address:
    printable ASCII without spaces, exactly one `@`, and all of it `_ADDRESS`."""
    return (
        0 < len(value) <= 254
        and value.isascii()
        and value.isprintable()
        and value.count("@") == 1
        and _ADDRESS.fullmatch(value) is not None
    )


def plain_address(value: str) -> str:
    """`value` lower-cased when it is a plain mail address (`is_plain_address`);
    "" otherwise. Checked before lower-casing: some non-ASCII letters (the
    Kelvin sign) lower-case to ASCII ones."""
    return value.lower() if is_plain_address(value) else ""


def mailto_address(value: Any) -> str:
    """The address of a `mailto:` URI (a calendar user), lower-cased, when it
    is a plain mail address (`plain_address`); "" otherwise."""
    if not isinstance(value, str) or value[:7].lower() != "mailto:":
        return ""
    return plain_address(value[7:].strip())


def bad_mailto(value: Any) -> bool:
    """Whether `value` is a `mailto:` URI whose address is not a plain one."""
    return isinstance(value, str) and value[:7].lower() == "mailto:" and not mailto_address(value)


def _one_line(value: str, limit: int = 500) -> str:
    """A header value as one line: control characters (line breaks above all)
    become spaces, so a header cannot add lines to what the model reads."""
    return " ".join(_CONTROL.sub(" ", value).split())[:limit]


def _addresses(values: Sequence[str] | None, label: str) -> list[str]:
    out: list[str] = []
    for raw in values or []:
        text = str(raw)
        if "\r" in text or "\n" in text:
            raise MailError(f"A {label} address contains a line break.")
        for name, addr in getaddresses([text]):
            if not _is_address(addr):
                raise MailError(f"{text!r} is not a valid address.")
            out.append(formataddr((name, addr)) if name else addr)
    return out


def _header(msg: Message, name: str, limit: int = 500) -> str:
    try:
        value = msg.get(name)
    except Exception:  # a malformed header: fall back to its raw bytes
        raw = msg.get_all(name, failobj=[])
        value = str(raw[0]) if raw else ""
    return _one_line(str(value or ""), limit)


def _headers(msg: Message, name: str) -> list[str]:
    """Every value of a header that may appear more than once."""
    try:
        values = msg.get_all(name, failobj=[])
    except Exception:
        return ["(unreadable)"]
    return [_one_line(str(value or "")) for value in values]


class _Html(HTMLParser):
    _BLOCKS = {"p", "div", "br", "li", "tr", "h1", "h2", "h3", "h4", "h5", "h6", "table", "hr"}

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self._skip = 0

    def handle_starttag(self, tag: str, attrs: Any) -> None:
        if tag in ("script", "style", "head"):
            self._skip += 1
        elif tag in self._BLOCKS:
            self.parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        if tag in ("script", "style", "head"):
            self._skip = max(0, self._skip - 1)
        elif tag in self._BLOCKS:
            self.parts.append("\n")

    def handle_data(self, data: str) -> None:
        if not self._skip:
            self.parts.append(data)


def html_to_text(html: str) -> str:
    parser = _Html()
    parser.feed(html)
    parser.close()
    lines = [" ".join(line.split()) for line in "".join(parser.parts).splitlines()]
    text = "\n".join(lines)
    return re.sub(r"\n{3,}", "\n\n", text).strip()


def truncate(text: str) -> tuple[str, bool]:
    if len(text) <= MAX_TEXT_CHARS:
        return text, False
    return (
        text[:MAX_TEXT_CHARS]
        + f"\n\n[Text truncated: showing the first 20,000 of {len(text):,} characters.]",
        True,
    )


#: The most bytes of one text part ever decoded: far more than the
#: MAX_TEXT_CHARS shown, far less than a mail can carry.
MAX_DECODE_BYTES = 4 * MAX_TEXT_CHARS
#: The charsets mail text is decoded with, matched on the codec's own name
#: (`codecs.lookup(charset).name`, so every alias counts). The sender picks
#: the charset; anything else (escape codecs, punycode, idna, `undefined`,
#: rare stateful encodings) is read as utf-8.
_TEXT_CODECS = re.compile(
    r"utf-(?:7|8|8-sig|16(?:-be|-le)?|32(?:-be|-le)?)|ascii|iso8859-\d{1,2}"
    r"|cp125\d|cp(?:437|850|852|866|874|949)|koi8-[a-z]+|mac-[a-z0-9-]+"
    r"|gb2312|gbk|gb18030|big5|shift_jis|euc_jp|iso2022_jp|euc_kr"
)
#: Common labels Python's codec registry does not know.
_CHARSET_ALIASES = {"windows-874": "cp874"}


def _codec(charset: str | None) -> str:
    """The codec to decode a part with: its charset when that is one of the
    real text charsets in `_TEXT_CODECS`, else utf-8."""
    label = (charset or "utf-8").strip().lower()
    try:
        name = codecs.lookup(_CHARSET_ALIASES.get(label, label)).name
    except (LookupError, TypeError, ValueError):
        return "utf-8"
    return name if _TEXT_CODECS.fullmatch(name) else "utf-8"


def _decode(data: bytes, charset: str | None) -> str:
    """At most MAX_DECODE_BYTES of `data`, decoded with a safe codec; when
    even that fails, as utf-8."""
    data = data[:MAX_DECODE_BYTES]
    try:
        return data.decode(_codec(charset), "replace")
    except (UnicodeError, LookupError, ValueError):
        return data.decode("utf-8", "replace")


def _part_text(part: EmailMessage) -> str:
    payload = part.get_payload(decode=True)
    if not isinstance(payload, bytes):
        return ""
    return _decode(payload, part.get_content_charset())


# The walks below take a parsed mail (`EmailMessage`) or its structure as the
# server describes it (`_Structure`), the same way, so attachment ids agree
# whichever was read. They walk without recursion and stop at
# MAX_MIME_DEPTH, so a mail nested thousands deep costs nothing.


def _find_body(root: Any) -> Any:
    """The part that holds the text: the first text/plain, else the first
    text/html, not counting attachments, looking only into the first part of
    a multipart/related (as `EmailMessage.get_body` does)."""
    best: Any = None
    best_rank = 2
    stack: list[tuple[Any, int]] = [(root, 0)]
    while stack:
        part, depth = stack.pop()
        if part.is_attachment():
            continue
        maintype, _, subtype = part.get_content_type().partition("/")
        if maintype == "text":
            rank = {"plain": 0, "html": 1}.get(subtype, 2)
            if rank < best_rank:
                best, best_rank = part, rank
            continue
        if maintype != "multipart" or depth >= MAX_MIME_DEPTH:
            continue
        children = list(part.iter_parts())
        if subtype == "related":
            children = children[:1]
        stack.extend((child, depth + 1) for child in reversed(children))
    return best


def body_text(msg: EmailMessage) -> str:
    part = _find_body(msg)
    if part is None:
        return ""
    text = _part_text(part)
    if part.get_content_type() == "text/html":
        text = html_to_text(text)
    return text.strip()


def _leaves(root: Any) -> Iterator[Any]:
    stack: list[tuple[Any, int]] = [(root, 0)]
    while stack:
        part, depth = stack.pop()
        if part.get_content_maintype() != "multipart":
            yield part
        elif depth < MAX_MIME_DEPTH:
            stack.extend((child, depth + 1) for child in reversed(list(part.iter_parts())))


def _attachment_parts(msg: Any) -> list[Any]:
    body = _find_body(msg)
    out: list[Any] = []
    for leaf in _leaves(msg):
        if leaf is body:
            continue
        named = bool(leaf.get_filename())
        if (
            leaf.get_content_type() in ("text/plain", "text/html")
            and not named
            and leaf.get_content_disposition() != "attachment"
        ):
            continue  # the other half of a text/html alternative
        out.append(leaf)
    return out


def _part_bytes(part: EmailMessage) -> bytes:
    if part.get_content_maintype() == "message":
        inner = part.get_payload()
        first = inner[0] if isinstance(inner, list) and inner else None
        if isinstance(first, Message):
            return first.as_bytes(policy=_POLICY)
        if isinstance(inner, str):
            return inner.encode("utf-8", "replace")
        return b""
    payload = part.get_payload(decode=True)
    return payload if isinstance(payload, bytes) else b""


def _attachment_name(part: Any, index: int) -> str:
    name = _one_line(part.get_filename() or "", 200).replace("/", "_").replace("\\", "_")
    if name:
        return name
    if part.get_content_type() == "message/rfc822":
        return f"message-{index}.eml"
    return f"attachment-{index}{mimetypes.guess_extension(part.get_content_type()) or '.bin'}"


def attachments(msg: EmailMessage) -> list[dict[str, Any]]:
    return _listing(msg, lambda part: len(_part_bytes(part)))


def _listing(root: Any, size_of: Callable[[Any], int]) -> list[dict[str, Any]]:
    return [
        {
            "id": str(index),
            "name": _attachment_name(part, index),
            "type": part.get_content_type(),
            "size": size_of(part),
        }
        for index, part in enumerate(_attachment_parts(root), start=1)
    ]


class _Structure:
    """One part of a mail as IMAP's BODYSTRUCTURE describes it, answering
    the few questions the walks above ask of an `EmailMessage` part."""

    def __init__(
        self,
        content_type: str,
        params: dict[str, str],
        disposition: str | None,
        disposition_params: dict[str, str],
        encoding: str,
        size: int,
        section: str,
        children: list[_Structure],
    ) -> None:
        self.content_type = content_type
        self.params = params
        self.disposition = disposition
        self.disposition_params = disposition_params
        self.encoding = encoding
        self.size = size
        self.section = section
        self.children = children

    def get_content_type(self) -> str:
        return self.content_type

    def get_content_maintype(self) -> str:
        return self.content_type.partition("/")[0]

    def get_content_disposition(self) -> str | None:
        return self.disposition

    def get_content_charset(self) -> str | None:
        return self.params.get("charset")

    def is_attachment(self) -> bool:
        return self.disposition == "attachment"

    def iter_parts(self) -> Iterator[_Structure]:
        return iter(self.children)

    def get_filename(self) -> str | None:
        for params, key in ((self.disposition_params, "filename"), (self.params, "name")):
            if params.get(key):
                return _decoded_words(params[key])
            if params.get(key + "*"):
                try:
                    value = collapse_rfc2231_value(decode_rfc2231(params[key + "*"]))
                except Exception:
                    value = params[key + "*"]
                return str(value)
        return None

    @property
    def decoded_size(self) -> int:
        """About the size once decoded: base64 carries 57 bytes per 78."""
        return self.size * 57 // 78 if self.encoding == "base64" else self.size


def _decoded_words(value: str) -> str:
    try:
        return str(make_header(decode_header(value)))
    except Exception:
        return value


_LITERAL = re.compile(rb"\{(\d+)\+?\}\r\n")


def _sexp(data: bytes, start: int, *, cut: bool = False) -> Any:
    """The parenthesised list that starts at `data[start]` ("("), as nested
    Python lists of strings and None (NIL). Literals ({n}) are read whole.
    Iterative, so deep nesting cannot exhaust the stack. `cut`: the data may end
    in the middle, and what there is of the list is returned."""
    root: list[Any] = []
    stack: list[list[Any]] = [root]
    pos = start
    while pos < len(data):
        char = data[pos : pos + 1]
        if char == b"(":
            item: list[Any] = []
            stack[-1].append(item)
            stack.append(item)
            pos += 1
        elif char == b")":
            stack.pop()
            pos += 1
            if len(stack) == 1:
                return root[0]
        elif char in (b" ", b"\r", b"\n"):
            pos += 1
        elif char == b'"':
            out = bytearray()
            pos += 1
            while pos < len(data) and data[pos : pos + 1] != b'"':
                if data[pos : pos + 1] == b"\\":
                    pos += 1
                out += data[pos : pos + 1]
                pos += 1
            stack[-1].append(out.decode("utf-8", "replace"))
            pos += 1
        elif char == b"{":
            match = _LITERAL.match(data, pos)
            if not match:
                raise ValueError("bad literal")
            begin = match.end()
            length = int(match.group(1))
            stack[-1].append(data[begin : begin + length].decode("utf-8", "replace"))
            pos = begin + length
        else:
            end = pos
            while end < len(data) and data[end : end + 1] not in (b" ", b"(", b")", b"\r", b"\n"):
                end += 1
            atom = data[pos:end].decode("ascii", "replace")
            stack[-1].append(None if atom.upper() == "NIL" else atom)
            pos = end
    if cut:
        return root[0]
    raise ValueError("unbalanced BODYSTRUCTURE")


def _params(value: Any) -> dict[str, str]:
    if not isinstance(value, list):
        return {}
    items = [str(v) if v is not None else "" for v in value]
    return {items[i].lower(): items[i + 1] for i in range(0, len(items) - 1, 2)}


def _disposition(value: Any) -> tuple[str | None, dict[str, str]]:
    if isinstance(value, list) and value and isinstance(value[0], str):
        return value[0].lower(), _params(value[1] if len(value) > 1 else None)
    return None, {}


#: One half of a media type (RFC 6838 restricted-name).
_TOKEN = re.compile(r"[a-z0-9][a-z0-9!#$&^_.+-]{0,126}")


def _structure(item: Any, section: str = "", depth: int = 0) -> _Structure:
    """A `_Structure` from a parsed BODYSTRUCTURE list. Sections are IMAP part
    numbers ("1", "2.1"); a single-part mail's text is section TEXT."""
    if not isinstance(item, list) or not item:
        raise ValueError("bad BODYSTRUCTURE")
    if isinstance(item[0], list):
        count = 0
        while count < len(item) and isinstance(item[count], list):
            count += 1
        subtype = str(item[count] or "mixed").lower() if count < len(item) else "mixed"
        if not _TOKEN.fullmatch(subtype):
            subtype = "mixed"
        extension = item[count + 1 :]
        disposition, disposition_params = _disposition(extension[1] if len(extension) > 1 else None)
        children = []
        if depth < MAX_MIME_DEPTH:
            children = [
                _structure(child, f"{section}.{n}" if section else str(n), depth + 1)
                for n, child in enumerate(item[:count], start=1)
            ]
        return _Structure(
            f"multipart/{subtype}",
            _params(extension[0] if extension else None),
            disposition,
            disposition_params,
            "",
            0,
            section,
            children,
        )
    maintype = str(item[0] or "text").lower()
    subtype = str(item[1] or "plain").lower() if len(item) > 1 else "plain"
    content_type = f"{maintype}/{subtype}"
    if not (_TOKEN.fullmatch(maintype) and _TOKEN.fullmatch(subtype)):
        # The server's strings reach the agent; only a real media type does.
        content_type = "application/octet-stream"
    try:
        size = int(item[6])
    except (IndexError, TypeError, ValueError):
        size = 0
    md5_at = 8 if maintype == "text" else 10 if content_type == "message/rfc822" else 7
    disposition, disposition_params = _disposition(
        item[md5_at + 1] if len(item) > md5_at + 1 else None
    )
    return _Structure(
        content_type,
        _params(item[2] if len(item) > 2 else None),
        disposition,
        disposition_params,
        str(item[5] or "7bit").lower() if len(item) > 5 else "7bit",
        size,
        section or "TEXT",
        [],
    )


def parse(raw: bytes) -> EmailMessage:
    msg = email.message_from_bytes(raw, policy=_POLICY)
    assert isinstance(msg, EmailMessage)
    return msg


def parse_headers(raw: bytes) -> EmailMessage:
    """Only the header block of `raw`; the body is not looked at."""
    end = min((i for i in (raw.find(b"\r\n\r\n"), raw.find(b"\n\n")) if i >= 0), default=-1)
    head = raw if end < 0 else raw[:end]
    msg = BytesParser(policy=_POLICY).parsebytes(head + b"\r\n\r\n", headersonly=True)
    assert isinstance(msg, EmailMessage)
    return msg


#: `skip_reason` -> what the trigger shows for it (`PollResult.skipped`).
SKIP_TEXT: dict[str, str] = {
    "own address": "mail sent from this mailbox",
    "auto-submitted": "automatic mail (Auto-Submitted)",
    "bulk": "bulk or list mail",
    "delivery report": "delivery report",
}


def skip_reason(msg: EmailMessage, account: Account) -> str | None:
    """Why the poller must not start the agent for this mail (loop
    protection), or None. Mail from the mailbox itself, automatic mail
    (`Auto-Submitted` other than "no"), bulk and list mail, delivery reports."""
    sender = parseaddr(_header(msg, "From"))[1].lower()
    if sender and sender in account.own_addresses:
        return "own address"
    for auto in _headers(msg, "Auto-Submitted"):
        if auto.split(";", 1)[0].strip().lower() != "no":
            return "auto-submitted"
    if _header(msg, "Precedence").strip().lower() in ("bulk", "junk", "list"):
        return "bulk"
    if msg.get_content_type() == "multipart/report":
        return "delivery report"
    return None


def _size(n: int) -> str:
    if n < 1024:
        return f"{n} B"
    value, unit = (n / 1024, "KB") if n < 1024 * 1024 else (n / (1024 * 1024), "MB")
    return f"{value:.1f}".removesuffix(".0") + f" {unit}"


# --- mail ids -----------------------------------------------------------------


@dataclass(frozen=True)
class ImapId:
    folder: str
    uidvalidity: int
    uid: int

    def __post_init__(self) -> None:
        object.__setattr__(self, "folder", canonical_folder(self.folder))

    def __str__(self) -> str:
        return f"{self.folder}:{self.uidvalidity}:{self.uid}"

    @classmethod
    def parse(cls, value: str) -> ImapId:
        """Only the canonical form: the folder (which may contain ":"), then
        UIDVALIDITY and UID as plain ASCII numbers without leading zeros. An
        id is taken only when it reads back exactly as given, so one mail has
        one id ("inbox:5:7" is refused; it is "INBOX:5:7"), which keeps core's
        one-message-per-mail rule from being sidestepped by spelling."""
        text = str(value)
        if _IMAP_ID.fullmatch(text) and text == text.strip():
            folder, uidvalidity, uid = text.rsplit(":", 2)
            parsed = cls(folder, int(uidvalidity), int(uid))
            if str(parsed) == text:
                return parsed
        raise MailError(
            f"{value!r} is not a valid mail id; take the id from mail_search or mail_get."
        )


def canonical_folder(folder: str) -> str:
    """INBOX is case-insensitive in IMAP (RFC 3501, 5.1): any spelling of it,
    alone or as the first level of a folder path ("inbox/Sub", "Inbox.Sub"),
    is written INBOX. Every other folder name is case-sensitive and kept."""
    head, rest = folder[:5], folder[5:]
    if head.upper() == "INBOX" and (not rest or rest[0] in "/."):
        return "INBOX" + rest
    return folder


_IMAP_ID = re.compile(r"[^\x00-\x1f\x7f:]+(?::[^\x00-\x1f\x7f:]+)*:[1-9][0-9]*:[1-9][0-9]*")
#: A POP3 UIDL (RFC 1939): 1 to 70 printable ASCII characters, no spaces.
_UIDL = re.compile(r"[\x21-\x7e]{1,70}")


def _uidl(value: str) -> str:
    text = str(value)
    if not _UIDL.fullmatch(text):
        raise MailError(
            f"{value!r} is not a valid mail id; take the id from mail_search or mail_get."
        )
    return text


# --- IMAP ---------------------------------------------------------------------


def _mutf7_encode(name: str) -> str:
    """A folder name in IMAP's modified UTF-7 (RFC 3501, 5.1.3)."""
    out: list[str] = []
    pending: list[str] = []

    def flush() -> None:
        if pending:
            encoded = base64.b64encode("".join(pending).encode("utf-16-be")).decode()
            out.append("&" + encoded.rstrip("=").replace("/", ",") + "-")
            pending.clear()

    for ch in name:
        if 0x20 <= ord(ch) <= 0x7E:
            flush()
            out.append("&-" if ch == "&" else ch)
        else:
            pending.append(ch)
    flush()
    return "".join(out)


def _mutf7_decode(name: str) -> str:
    def repl(match: re.Match[str]) -> str:
        chunk = match.group(1)
        if not chunk:
            return "&"
        padded = chunk.replace(",", "/") + "=" * (-len(chunk) % 4)
        try:
            return base64.b64decode(padded).decode("utf-16-be")
        except (binascii.Error, UnicodeDecodeError):
            return match.group(0)

    return re.sub(r"&([^-]*)-", repl, name)


def _quote(value: str) -> str:
    if any(ord(c) < 0x20 or ord(c) == 0x7F for c in value):
        raise MailError("A value contains a control character.")
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _folder_arg(folder: str) -> str:
    return _quote(_mutf7_encode(folder))


def _is_for_now(exc: imaplib.IMAP4.error) -> bool:
    """Whether a login failed for what passes: the connection broke, or the server says it
    is not the login (RFC 5530). A new password would not help."""
    return isinstance(exc, imaplib.IMAP4.abort) or bool(_FOR_NOW.search(str(exc)))


_FOR_NOW = re.compile(r"\[(?:UNAVAILABLE|INUSE|LIMIT|SERVERBUG)\]", re.I)
_WRONG_PASSWORD = re.compile(r"\[(?:AUTHENTICATIONFAILED|EXPIRED)\]", re.I)


@contextmanager
def imap_session(account: Account, guard: Guard | None = None) -> Iterator[imaplib.IMAP4]:
    host, port = account.incoming_host, account.incoming_port
    addresses = _vet(host, guard)
    try:
        context = tls_context(host, account.ca_certificate)
        conn: _Greeted
        if account.incoming_security == "ssl":
            conn = _PinnedImapSsl(host, port, addresses, context)
        else:
            conn = _PinnedImap(host, port, addresses)
            if "STARTTLS" not in conn.capabilities:
                with suppress(Exception):
                    conn.shutdown()
                raise MailError(
                    "The incoming server does not offer STARTTLS, so the password "
                    "would travel unencrypted. Use ssl or another port.",
                    reason="unreachable",
                )
            conn.starttls(ssl_context=context)
    except Exception as exc:
        raise _fail("incoming", host, exc, account, before_login=True) from None
    try:
        try:
            conn.login(account.username, account.password)
        except UnicodeEncodeError:
            user, secret = account.username.encode(), account.password.encode()
            conn.authenticate("PLAIN", lambda _: b"\0" + user + b"\0" + secret)
        conn.has_logged_in = True
    except Exception as exc:
        with suppress(Exception):
            conn.shutdown()
        if isinstance(exc, imaplib.IMAP4.error) and not _is_for_now(exc):
            may_pass = _WRONG_PASSWORD.search(str(exc)) is None
            raise _rejected("incoming", may_pass=may_pass) from None
        raise _fail("incoming", host, exc, account, before_login=True) from None
    try:
        yield conn
    except MailError:
        raise
    except Exception as exc:
        raise _fail("incoming", host, exc, account) from None
    finally:
        with suppress(Exception):
            conn.logout()


def _ok(typ: str, data: Any, message: str) -> Any:
    if typ != "OK":
        raise MailError(message)
    return data


def _select(conn: imaplib.IMAP4, folder: str, *, readonly: bool = True) -> int:
    typ, _ = conn.select(_folder_arg(folder), readonly=readonly)
    if typ != "OK":
        raise MailError(f"The folder {folder!r} does not exist.")
    _, data = conn.response("UIDVALIDITY")
    try:
        return int(data[0])
    except (TypeError, ValueError, IndexError):
        raise MailError("The server did not report the folder's UIDVALIDITY.") from None


def _select_id(conn: imaplib.IMAP4, mail_id: ImapId, *, readonly: bool = True) -> None:
    if _select(conn, mail_id.folder, readonly=readonly) != mail_id.uidvalidity:
        raise MailError(
            "This mail id is no longer valid: the folder was reset on the server. "
            "Search again for a current id."
        )


def _fetch_items(data: list[Any]) -> list[tuple[bytes, bytes]]:
    return [(item[0], item[1]) for item in data if isinstance(item, tuple)]


_UID = re.compile(rb"UID (\d+)")
_SIZE = re.compile(rb"RFC822\.SIZE (\d+)")
_FLAGS = re.compile(rb"FLAGS \(([^)]*)\)")


def _imap_size(conn: imaplib.IMAP4, uid: int) -> int:
    _, data = conn.uid("FETCH", str(uid), "(RFC822.SIZE)")
    for line in data or []:
        raw = line[0] if isinstance(line, tuple) else line
        if isinstance(raw, bytes) and (m := _SIZE.search(raw)):
            return int(m.group(1))
    raise MailError("Mail not found; it may have been moved or deleted.")


def _imap_raw(
    conn: imaplib.IMAP4, uid: int, *, section: str = "", partial: int | None = None
) -> bytes:
    """The mail, or one section of it, unread (PEEK); with `partial`, at most
    that many bytes of it."""
    window = f"<0.{partial}>" if partial is not None else ""
    typ, data = conn.uid("FETCH", str(uid), f"(BODY.PEEK[{section}]{window})")
    items = _fetch_items(data or []) if typ == "OK" else []
    if not items:
        raise MailError("Mail not found; it may have been moved or deleted.")
    return items[0][1]


def _readable_size(size: int) -> None:
    """Refuse a whole mail larger than `MAX_MESSAGE_BYTES` before reading it."""
    if size > MAX_MESSAGE_BYTES:
        raise MailError(f"This mail is too large to read here ({_size(size)}).")


def _imap_message(conn: imaplib.IMAP4, mail_id: ImapId) -> bytes:
    _readable_size(_imap_size(conn, mail_id.uid))
    return _imap_raw(conn, mail_id.uid)


def _search_criteria(
    conn: imaplib.IMAP4,
    *,
    sender: str,
    to: str,
    subject: str,
    text: str,
    since: str,
    before: str,
    unread_only: bool,
) -> list[str]:
    plain: list[str] = []
    wide: list[tuple[str, str]] = []
    for key, value in (("FROM", sender), ("TO", to), ("SUBJECT", subject), ("TEXT", text)):
        if not value:
            continue
        if value.isascii():
            plain += [key, _quote(value)]
        else:
            wide.append((key, value))
    for key, value in (("SINCE", since), ("BEFORE", before)):
        if value:
            plain += [key, _imap_date(value)]
    if unread_only:
        plain.append("UNSEEN")
    if len(wide) > 1:
        raise MailError("Search with at most one value containing non-ASCII characters at a time.")
    if wide:
        # imaplib sends one literal, at the end of the command.
        key, value = wide[0]
        conn.literal = value.encode()  # type: ignore[assignment]  # imaplib sends bytes as-is
        return ["CHARSET", "UTF-8", *plain, key]
    return plain or ["ALL"]


def _imap_date(value: str) -> str:
    try:
        day = date.fromisoformat(value[:10])
    except ValueError:
        raise MailError(f"{value!r} is not a date; use YYYY-MM-DD.") from None
    months = "Jan Feb Mar Apr May Jun Jul Aug Sep Oct Nov Dec".split()
    return f"{day.day:02d}-{months[day.month - 1]}-{day.year}"


def _imap_search(
    account: Account, guard: Guard | None, folder: str, limit: int, criteria: dict[str, Any]
) -> list[dict[str, Any]]:
    with imap_session(account, guard) as conn:
        uidvalidity = _select(conn, folder)
        args = _search_criteria(conn, **criteria)
        data = _ok(*conn.uid("SEARCH", *args), "The server refused the search.")
        uids = sorted({int(u) for u in b" ".join(data or [b""]).split()}, reverse=True)[:limit]
        if not uids:
            return []
        uid_set = ",".join(str(u) for u in uids)
        meta: dict[int, dict[str, Any]] = {}
        _, flags = conn.uid("FETCH", uid_set, "(UID FLAGS RFC822.SIZE)")
        for line in flags or []:
            raw = line[0] if isinstance(line, tuple) else line
            if not isinstance(raw, bytes) or not (m := _UID.search(raw)):
                continue
            f = _FLAGS.search(raw)
            s = _SIZE.search(raw)
            meta[int(m.group(1))] = {
                "unread": b"\\Seen" not in (f.group(1) if f else b""),
                "answered": b"\\Answered" in (f.group(1) if f else b""),
                "size": int(s.group(1)) if s else 0,
            }
        _, headers = conn.uid("FETCH", uid_set, f"(UID BODY.PEEK[HEADER.FIELDS {_HEADER_FIELDS}])")
        found: dict[int, dict[str, Any]] = {}
        for prefix, raw in _fetch_items(headers or []):
            if not (m := _UID.search(prefix)):
                continue
            uid = int(m.group(1))
            msg = parse(raw)
            found[uid] = {
                "id": str(ImapId(folder, uidvalidity, uid)),
                "from": _header(msg, "From"),
                "to": _header(msg, "To"),
                "subject": _header(msg, "Subject"),
                "date": _header(msg, "Date"),
                "message_id": _header(msg, "Message-ID"),
                **meta.get(uid, {"unread": False, "answered": False, "size": 0}),
            }
        return [found[u] for u in uids if u in found]


def _list_folders(account: Account, guard: Guard | None) -> list[dict[str, Any]]:
    with imap_session(account, guard) as conn:
        return _folders(conn)


#: A folder as the server lists it: name, flags, hierarchy delimiter.
Listed = tuple[str, Sequence[str], str | None]


def _listed(conn: imaplib.IMAP4) -> list[Listed]:
    """Every folder, those that hold no mail themselves too."""
    data = _ok(*conn.list(), "The server refused to list folders.")
    out: list[Listed] = []
    pattern = re.compile(r'^\((?P<flags>[^)]*)\) (?P<delim>"(?:[^"\\]|\\.)*"|NIL) (?P<name>.*)$')
    pending: str | None = None
    for item in data or []:
        if isinstance(item, tuple):
            line = item[0].decode("utf-8", "replace")
            pending = item[1].decode("utf-8", "replace")
        elif isinstance(item, bytes):
            line, pending = item.decode("utf-8", "replace"), None
        else:
            continue
        m = pattern.match(line)
        if not m:
            continue
        name = pending if pending is not None else m.group("name").strip()
        if name.startswith('"') and name.endswith('"'):
            name = name[1:-1].replace('\\"', '"').replace("\\\\", "\\")
        delimiter = None if m.group("delim") == "NIL" else m.group("delim")[1:-1][-1:]
        out.append((_mutf7_decode(name), m.group("flags").split(), delimiter or None))
    return out


def _folders(conn: imaplib.IMAP4) -> list[dict[str, Any]]:
    return [
        {"name": name, "special_use": [f for f in flags if f.lower() in _SPECIAL_USE]}
        for name, flags, _ in _listed(conn)
        if "\\Noselect" not in flags and "\\NonExistent" not in flags
    ]


_SPECIAL_USE = {"\\all", "\\archive", "\\drafts", "\\flagged", "\\junk", "\\sent", "\\trash"}

#: What a Sent folder is called where the server does not mark it (RFC 6154
#: SPECIAL-USE), compared without case: the common English names, Dovecot's
#: and Courier's INBOX-prefixed ones, and the German ones.
_SENT_NAMES = (
    "sent",
    "sent items",
    "sent messages",
    "sent mail",
    "inbox.sent",
    "inbox/sent",
    "inbox.sent items",
    "inbox.sent messages",
    "gesendet",
    "gesendete elemente",
    "gesendete objekte",
)


def sent_folder_of(folders: Sequence[Mapping[str, Any]]) -> str | None:
    """The mailbox's Sent folder: the one marked \\Sent, else the first with
    a common Sent name, else None."""
    for folder in folders:
        if any(str(f).lower() == "\\sent" for f in folder.get("special_use") or []):
            return str(folder["name"])
    by_name = {str(f["name"]).lower(): str(f["name"]) for f in folders}
    for name in _SENT_NAMES:
        if name in by_name:
            return by_name[name]
    return None


#: What a Drafts folder is called where the server does not mark it, as for
#: Sent: the common English names, the INBOX-prefixed ones, the German ones.
_DRAFTS_NAMES = (
    "drafts",
    "draft",
    "inbox.drafts",
    "inbox/drafts",
    "entwürfe",
    "entwurf",
    "inbox.entwürfe",
)


def drafts_folder_of(folders: Sequence[Mapping[str, Any]]) -> str | None:
    """The mailbox's Drafts folder: the one marked \\Drafts, else the first
    with a common Drafts name, else None."""
    for folder in folders:
        if any(str(f).lower() == "\\drafts" for f in folder.get("special_use") or []):
            return str(folder["name"])
    by_name = {str(f["name"]).lower(): str(f["name"]) for f in folders}
    for name in _DRAFTS_NAMES:
        if name in by_name:
            return by_name[name]
    return None


#: What a trash is called where the server marks none, in the languages mail
#: servers and programs name it in. Compared as `_same_spelling` writes it.
_TRASH_NAMES = frozenset(
    {
        *("trash", "bin", "deleted", "deleted items", "deleted messages", "deleted mail"),
        *("wastebasket", "recycle bin", "papierkorb", "gelöscht", "gelöschte elemente"),
        *("gelöschte objekte", "gelöschte nachrichten", "gelöschte e-mails", "corbeille"),
        *("éléments supprimés", "messages supprimés", "papelera", "papelera de reciclaje"),
        *("elementos eliminados", "mensajes eliminados", "cestino", "posta eliminata"),
        *("elementi eliminati", "messaggi eliminati", "prullenbak", "verwijderde items"),
        *("verwijderde berichten", "lixeira", "itens excluídos", "itens eliminados", "kosz"),
        *("elementy usunięte", "usunięte", "papperskorg", "papperskorgen", "borttaget"),
        *("borttagna objekt", "papirkurv", "slettet post", "slettede elementer", "roskakori"),
        *("poistetut", "koš", "odstraněná pošta", "odstránená pošta", "lomtár", "çöp kutusu"),
        *("silinmiş öğeler", "корзина", "удаленные", "удалённые", "удаленные элементы"),
        *("видалені", "кошик", "ごみ箱", "已删除邮件", "已删除", "휴지통"),
    }
)

TRASH_REFUSED = (
    "The mail was not moved: moving it to the trash is deleting it, which is done with mail_delete."
)


def _same_spelling(name: str) -> str:
    return unicodedata.normalize("NFKC", name).casefold().strip()


def is_trash_name(name: str) -> bool:
    """One level of a folder's path, called as a trash usually is."""
    return _same_spelling(name) in _TRASH_NAMES


def listed_folder(folders: Sequence[Listed], folder: str) -> Listed | None:
    """The one folder of the server's list that `folder` names: INBOX in any
    case, others exactly, else a single one that differs only in spelling. A
    server also opens names it does not list (another prefix, an alias), and
    nothing says what those are."""
    name = "INBOX" if folder.upper() == "INBOX" else folder
    for entry in folders:
        if entry[0] == name:
            return entry
    alike = [entry for entry in folders if _same_spelling(entry[0]) == _same_spelling(name)]
    return alike[0] if len(alike) == 1 else None


def in_trash(folders: Sequence[Listed], entry: Listed) -> bool:
    """Whether `entry`, one of the listed `folders`, is the mailbox's trash or
    lies in it: the one marked \\Trash, else any called like one."""
    name, _, delimiter = entry

    def path(of: str) -> list[str]:
        levels = of.split(delimiter) if delimiter else [of]
        return [level for level in map(_same_spelling, levels) if level]

    target = path(name)
    marked = [path(of) for of, flags, _ in folders if "\\trash" in map(str.lower, flags)]
    if marked:
        return any(target[: len(trash)] == trash for trash in marked)
    return any(level in _TRASH_NAMES for level in target)


# --- POP3 ---------------------------------------------------------------------


@contextmanager
def pop3_session(account: Account, guard: Guard | None = None) -> Iterator[poplib.POP3]:
    """A logged-in POP3 session. Deletions are committed when the block ends
    normally (QUIT); on an error the connection is dropped and nothing is
    deleted."""
    host, port = account.incoming_host, account.incoming_port
    addresses = _vet(host, guard)
    try:
        context = tls_context(host, account.ca_certificate)
        conn: poplib.POP3
        if account.incoming_security == "ssl":
            conn = _PinnedPop3Ssl(host, port, addresses, context)
        else:
            conn = _PinnedPop3(host, port, addresses)
            try:
                capabilities = conn.capa()
            except poplib.error_proto:
                capabilities = {}
            if "STLS" not in capabilities:
                with suppress(Exception):
                    conn.close()
                raise MailError(
                    "The incoming server does not offer STARTTLS (STLS), so the password "
                    "would travel unencrypted. Use ssl or another port.",
                    reason="unreachable",
                )
            conn.stls(context=context)
    except Exception as exc:
        raise _fail("incoming", host, exc, account, before_login=True) from None
    try:
        conn.user(account.username)
        conn.pass_(account.password)
    except poplib.error_proto:
        with suppress(Exception):
            conn.close()
        raise _rejected("incoming") from None
    except Exception as exc:
        with suppress(Exception):
            conn.close()
        raise _fail("incoming", host, exc, account, before_login=True) from None
    try:
        yield conn
    except MailError:
        with suppress(Exception):
            conn.close()
        raise
    except Exception as exc:
        with suppress(Exception):
            conn.close()
        raise _fail("incoming", host, exc, account) from None
    else:
        with suppress(Exception):
            conn.quit()


def _pop3_listing(conn: poplib.POP3) -> list[tuple[int, str, int]]:
    """`(number, uidl, size)` for every mail, oldest first."""
    _, uidl_lines, _ = conn.uidl()
    _, size_lines, _ = conn.list()
    sizes: dict[int, int] = {}
    for line in size_lines:
        number, _, size = line.decode("ascii", "replace").partition(" ")
        with suppress(ValueError):
            sizes[int(number)] = int(size.split()[0])
    out: list[tuple[int, str, int]] = []
    for line in uidl_lines:
        number, _, uidl = line.decode("ascii", "replace").partition(" ")
        with suppress(ValueError):
            out.append((int(number), uidl.strip(), sizes.get(int(number), 0)))
    return out


def _pop3_find(conn: poplib.POP3, uidl: str) -> tuple[int, int]:
    for number, found, size in _pop3_listing(conn):
        if found == uidl:
            return number, size
    raise MailError("Mail not found; it may have been deleted.")


def _pop3_raw(conn: poplib.POP3, number: int, *, headers_only: bool = False) -> bytes:
    if headers_only:
        _, lines, _ = conn.top(number, 0)
    else:
        _, lines, _ = conn.retr(number)
    return b"\r\n".join(lines) + b"\r\n"


def _pop3_message(conn: poplib.POP3, uidl: str) -> bytes:
    number, size = _pop3_find(conn, uidl)
    if size > MAX_MESSAGE_BYTES:
        raise MailError(f"This mail is too large to read here ({_size(size)}).")
    return _pop3_raw(conn, number)


def _pop3_unsupported(what: str) -> NotOnPop3:
    return NotOnPop3(
        f"This mailbox uses POP3, which has no {what}. POP3 only lists, reads and "
        "deletes the mail in the inbox."
    )


def _contains(haystack: str, needle: str) -> bool:
    return needle.casefold() in haystack.casefold()


def _pop3_search(
    account: Account, guard: Guard | None, limit: int, criteria: dict[str, Any]
) -> list[dict[str, Any]]:
    since = date.fromisoformat(criteria["since"][:10]) if criteria["since"] else None
    before = date.fromisoformat(criteria["before"][:10]) if criteria["before"] else None
    found: list[dict[str, Any]] = []
    with pop3_session(account, guard) as conn:
        listing = _pop3_listing(conn)[-POP3_SEARCH_WINDOW:]
        for number, uidl, size in reversed(listing):
            needs_body = bool(criteria["text"])
            if needs_body and size > MAX_MESSAGE_BYTES:
                continue
            msg = parse(_pop3_raw(conn, number, headers_only=not needs_body))
            if not _matches(msg, criteria, since, before):
                continue
            found.append(
                {
                    "id": uidl,
                    "from": _header(msg, "From"),
                    "to": _header(msg, "To"),
                    "subject": _header(msg, "Subject"),
                    "date": _header(msg, "Date"),
                    "message_id": _header(msg, "Message-ID"),
                    "size": size,
                }
            )
            if len(found) >= limit:
                break
    return found


def _matches(
    msg: EmailMessage, criteria: dict[str, Any], since: date | None, before: date | None
) -> bool:
    for key, header in (("sender", "From"), ("subject", "Subject")):
        if criteria[key] and not _contains(_header(msg, header), criteria[key]):
            return False
    if criteria["to"] and not (
        _contains(_header(msg, "To"), criteria["to"])
        or _contains(_header(msg, "Cc"), criteria["to"])
    ):
        return False
    if criteria["text"] and not (
        _contains(body_text(msg), criteria["text"])
        or _contains(_header(msg, "Subject"), criteria["text"])
    ):
        return False
    if since or before:
        try:
            sent = msg["Date"].datetime.date()
        except Exception:
            return False
        if since and sent < since:
            return False
        if before and sent >= before:
            return False
    return True


def pop3_new_uidls(
    listing: Sequence[str], cursor: Mapping[str, Any] | None, *, limit: int
) -> tuple[dict[str, Any], list[str]]:
    """The POP3 cursor arithmetic: `(next_cursor, new UIDLs to process)`.

    No usable cursor is a baseline: everything present is seen. Otherwise a
    UIDL is new when it is not in the seen list and does not come before the
    oldest seen one still on the server (so mail that fell out of the capped
    list stays old). At most `limit` are taken; the rest come next time."""
    seen_list = cursor.get("seen") if isinstance(cursor, Mapping) else None
    if not isinstance(seen_list, list):
        return {"seen": list(listing)[-POP3_SEEN_CAP:]}, []
    seen = {str(u) for u in seen_list}
    start = next((i for i, u in enumerate(listing) if u in seen), 0)
    new = [u for u in listing[start:] if u not in seen][:limit]
    taken = set(new)
    kept = [u for u in listing if u in seen or u in taken]
    return {"seen": kept[-POP3_SEEN_CAP:]}, new


# --- one mail, either protocol ------------------------------------------------


def _with_message(
    account: Account, guard: Guard | None, mail_id: str
) -> tuple[bytes, str | None, bool | None]:
    """The raw mail, its folder and whether it is unread (both None on POP3),
    in one session. Fetched with PEEK: reading it does not mark it read."""
    if account.incoming_protocol == "pop3":
        uidl = _uidl(mail_id)
        with pop3_session(account, guard) as conn:
            return _pop3_message(conn, uidl), None, None
    parsed_id = ImapId.parse(mail_id)
    with imap_session(account, guard) as conn:
        _select_id(conn, parsed_id)
        raw = _imap_message(conn, parsed_id)
        _, data = conn.uid("FETCH", str(parsed_id.uid), "(FLAGS)")
    unread: bool | None = None
    for line in data or []:
        flags = line[0] if isinstance(line, tuple) else line
        if isinstance(flags, bytes) and (f := _FLAGS.search(flags)):
            unread = b"\\Seen" not in f.group(1)
    return raw, parsed_id.folder, unread


# --- the tools ----------------------------------------------------------------


def list_folders(account: Account, *, guard: Guard | None = None) -> list[dict[str, Any]]:
    if account.incoming_protocol == "pop3":
        raise _pop3_unsupported("folders")
    return _list_folders(account, guard)


def search(
    account: Account,
    *,
    folder: str = "INBOX",
    sender: str = "",
    to: str = "",
    subject: str = "",
    text: str = "",
    since: str = "",
    before: str = "",
    unread_only: bool = False,
    limit: int = DEFAULT_SEARCH_LIMIT,
    guard: Guard | None = None,
) -> list[dict[str, Any]]:
    """Newest first, at most `limit` (1 to 100)."""
    limit = max(1, min(int(limit or DEFAULT_SEARCH_LIMIT), MAX_SEARCH_LIMIT))
    for value in (since, before):
        if value:
            _imap_date(value)
    criteria = {
        "sender": sender,
        "to": to,
        "subject": subject,
        "text": text,
        "since": since,
        "before": before,
    }
    if account.incoming_protocol == "pop3":
        if folder and folder.upper() != "INBOX":
            raise _pop3_unsupported("folders")
        if unread_only:
            raise _pop3_unsupported("read or unread flags")
        return _pop3_search(account, guard, limit, criteria)
    return _imap_search(
        account, guard, folder or "INBOX", limit, {**criteria, "unread_only": unread_only}
    )


def get(account: Account, mail_id: str, *, guard: Guard | None = None) -> dict[str, Any]:
    raw, folder, unread = _with_message(account, guard, mail_id)
    msg = parse(raw)
    text, truncated = truncate(body_text(msg))
    return {
        "id": str(mail_id),
        "folder": folder,
        "message_id": _header(msg, "Message-ID"),
        "from": _header(msg, "From"),
        "to": _header(msg, "To"),
        "cc": _header(msg, "Cc"),
        "reply_to": _header(msg, "Reply-To"),
        "date": _header(msg, "Date"),
        "subject": _header(msg, "Subject"),
        "in_reply_to": _header(msg, "In-Reply-To"),
        "unread": unread,
        "text": text,
        "text_truncated": truncated,
        "attachments": attachments(msg),
    }


def get_attachment(
    account: Account, mail_id: str, attachment_id: str, *, guard: Guard | None = None
) -> dict[str, Any]:
    """One attachment: its details, its bytes (`data`), and for a text type
    also its text, cut like a mail's (`text`, `text_truncated`)."""
    raw, _, _ = _with_message(account, guard, mail_id)
    msg = parse(raw)
    parts = _attachment_parts(msg)
    try:
        index = int(str(attachment_id).strip())
        if index < 1:
            raise IndexError
        part = parts[index - 1]
    except (ValueError, IndexError):
        raise MailError(
            f"This mail has no attachment {attachment_id}; it has {len(parts)}. "
            "Take the attachment id from mail_get."
        ) from None
    data = _part_bytes(part)
    if len(data) > MAX_ATTACHMENT_BYTES:
        raise MailError(
            f"This attachment is {_size(len(data))}, larger than the "
            f"{_size(MAX_ATTACHMENT_BYTES)} that can be read."
        )
    mime = part.get_content_type()
    result: dict[str, Any] = {
        "id": str(mail_id),
        "attachment_id": str(index),
        "name": _attachment_name(part, index),
        "type": mime,
        "size": len(data),
        "data": data,
    }
    if part.get_content_maintype() == "text" or mime in _TEXT_TYPES:
        # Only with a real text encoding; the whole file travels as `data`.
        try:
            content = data.decode(_codec(part.get_content_charset()), "replace")
        except (UnicodeError, LookupError, ValueError):
            content = data.decode("utf-8", "replace")
        result["text"], result["text_truncated"] = truncate(content)
    return result


def _need_imap(account: Account, what: str) -> None:
    if account.incoming_protocol == "pop3":
        raise _pop3_unsupported(what)


def move(
    account: Account, mail_id: str, folder: str, *, guard: Guard | None = None
) -> dict[str, Any]:
    _need_imap(account, "folders to move mail between")
    parsed_id = ImapId.parse(mail_id)
    with imap_session(account, guard) as conn:
        folders = _listed(conn)
        entry = listed_folder(folders, folder)
        if entry is None:
            raise MailError(f"The folder {folder!r} does not exist.")
        if in_trash(folders, entry):
            raise MailError(TRASH_REFUSED)
        asked, folder = folder, entry[0]
        typ, _ = conn.select(_folder_arg(folder), readonly=True)
        if typ != "OK":
            raise MailError(f"The folder {asked!r} does not exist.")
        _select_id(conn, parsed_id, readonly=False)
        _imap_size(conn, parsed_id.uid)
        uid = str(parsed_id.uid)
        removed = True
        if "MOVE" in conn.capabilities:
            typ, data = conn.xatom("UID", "MOVE", uid, _folder_arg(folder))
            _ok(typ, data, "The server refused to move the mail.")
        else:
            typ, data = conn.uid("COPY", uid, _folder_arg(folder))
            _ok(typ, data, "The server refused to move the mail.")
            removed = _delete_uid(conn, uid)
        new_id = _copied_id(conn, data, folder)
    result: dict[str, Any] = {"status": "moved" if removed else "copied", "folder": folder}
    if not removed:
        result["note"] = (
            "The server supports neither MOVE nor UIDPLUS, so the mail was copied and the "
            "original only flagged as deleted in its folder. " + _NO_UIDPLUS_WHY
        )
    if new_id:
        result["id"] = new_id
    else:
        result["note"] = (
            result.get("note", "") + " Search the folder for the mail's new id."
        ).strip()
    return result


_COPYUID = re.compile(rb"COPYUID (\d+) \S+ (\d+)")


def _copied_id(conn: imaplib.IMAP4, data: Any, folder: str) -> str | None:
    candidates: list[bytes] = []
    for value in [*(data or []), *conn.untagged_responses.get("OK", [])]:
        if isinstance(value, bytes):
            candidates.append(value)
    for value in candidates:
        if m := _COPYUID.search(value):
            return str(ImapId(folder, int(m.group(1)), int(m.group(2))))
    return None


_NO_UIDPLUS_WHY = (
    "Removing it for good needs EXPUNGE, which without UIDPLUS would also remove every "
    "other mail flagged as deleted in that folder; a mail program removes it when it "
    "next empties deleted mail."
)
_NO_UIDPLUS = "The server does not support UIDPLUS, so the mail is only flagged as deleted. " + (
    _NO_UIDPLUS_WHY
)


def _delete_uid(conn: imaplib.IMAP4, uid: str) -> bool:
    """Flag the mail deleted and, with UIDPLUS, remove exactly that one
    (UID EXPUNGE). Without UIDPLUS it stays flagged: a plain EXPUNGE would
    remove every flagged mail in the folder, including other clients' ones.
    Returns whether the mail is gone."""
    _ok(
        *conn.uid("STORE", uid, "+FLAGS.SILENT", "(\\Deleted)"),
        "The server refused to delete the mail.",
    )
    if "UIDPLUS" not in conn.capabilities:
        return False
    _ok(*conn.xatom("UID", "EXPUNGE", uid), "The server refused to delete the mail.")
    return True


def mark_read(
    account: Account, mail_id: str, read: bool = True, *, guard: Guard | None = None
) -> dict[str, Any]:
    _need_imap(account, "read or unread flags")
    parsed_id = ImapId.parse(mail_id)
    with imap_session(account, guard) as conn:
        _select_id(conn, parsed_id, readonly=False)
        _imap_size(conn, parsed_id.uid)
        _ok(
            *conn.uid("STORE", str(parsed_id.uid), "+FLAGS" if read else "-FLAGS", "(\\Seen)"),
            "The server refused to change the mail's flags.",
        )
    return {"status": "marked read" if read else "marked unread", "id": str(mail_id)}


def delete(account: Account, mail_id: str, *, guard: Guard | None = None) -> dict[str, Any]:
    if account.incoming_protocol == "pop3":
        uidl = _uidl(mail_id)
        with pop3_session(account, guard) as conn:
            number, _ = _pop3_find(conn, uidl)
            conn.dele(number)
        return {"status": "deleted", "id": uidl}
    parsed_id = ImapId.parse(mail_id)
    with imap_session(account, guard) as conn:
        _select_id(conn, parsed_id, readonly=False)
        _imap_size(conn, parsed_id.uid)
        removed = _delete_uid(conn, str(parsed_id.uid))
    if removed:
        return {"status": "deleted", "id": str(parsed_id)}
    return {"status": "flagged as deleted", "id": str(parsed_id), "note": _NO_UIDPLUS}


# --- sending ------------------------------------------------------------------


@contextmanager
def smtp_session(account: Account, guard: Guard | None = None) -> Iterator[smtplib.SMTP]:
    host, port = account.smtp_host, account.smtp_port
    addresses = _vet(host, guard)
    try:
        context = tls_context(host, account.ca_certificate)
        conn: smtplib.SMTP
        if account.smtp_security == "ssl":
            conn = _PinnedSmtpSsl(host, port, addresses, context)
            conn.ehlo()
        else:
            conn = _PinnedSmtp(host, port, addresses)
            conn.ehlo()
            if not conn.has_extn("starttls"):
                with suppress(Exception):
                    conn.close()
                raise MailError(
                    "The outgoing server does not offer STARTTLS, so the password "
                    "would travel unencrypted. Use ssl or another port.",
                    reason="unreachable",
                )
            conn.starttls(context=context)
            conn.ehlo()
    except Exception as exc:
        raise _fail("outgoing", host, exc, account, before_login=True) from None
    try:
        try:
            conn.login(account.smtp_username, account.smtp_password)
        except UnicodeEncodeError:
            _smtp_login_utf8(conn, account)
    except smtplib.SMTPAuthenticationError:
        with suppress(Exception):
            conn.close()
        raise _rejected("outgoing") from None
    except smtplib.SMTPNotSupportedError:
        with suppress(Exception):
            conn.close()
        raise MailError("The outgoing server offers no login.", reason="auth") from None
    except Exception as exc:
        with suppress(Exception):
            conn.close()
        raise _fail("outgoing", host, exc, account, before_login=True) from None
    try:
        yield conn
    except MailError:
        raise
    except smtplib.SMTPRecipientsRefused:
        raise MailError("The outgoing server refused the recipients.") from None
    except Exception as exc:
        raise _fail("outgoing", host, exc, account) from None
    finally:
        with suppress(Exception):
            conn.quit()


def _smtp_login_utf8(conn: smtplib.SMTP, account: Account) -> None:
    """AUTH PLAIN with UTF-8, for a login smtplib cannot encode (it only
    sends ASCII)."""
    token = b"\0" + account.smtp_username.encode() + b"\0" + account.smtp_password.encode()
    code, _ = conn.docmd("AUTH", "PLAIN " + base64.b64encode(token).decode())
    if code != 235:
        raise smtplib.SMTPAuthenticationError(code, b"rejected")


@dataclass(frozen=True)
class Outgoing:
    to: list[str]
    cc: list[str]
    bcc: list[str]

    @property
    def everyone(self) -> list[str]:
        return [parseaddr(a)[1] for a in (*self.to, *self.cc, *self.bcc)]


def _recipients(
    to: Sequence[str] | None, cc: Sequence[str] | None, bcc: Sequence[str] | None
) -> Outgoing:
    out = Outgoing(_addresses(to, "To"), _addresses(cc, "Cc"), _addresses(bcc, "Bcc"))
    count = len(out.everyone)
    if count == 0:
        raise MailError("Name at least one recipient.")
    if count > MAX_RECIPIENTS:
        raise MailError(
            f"A mail may have at most {MAX_RECIPIENTS} recipients; this one has {count}."
        )
    return out


#: A media type as RFC 6838 allows it: `type/subtype`, nothing more.
_MEDIA_TYPE = re.compile(
    r"[A-Za-z0-9][A-Za-z0-9!#$&^_.+-]{0,126}/[A-Za-z0-9][A-Za-z0-9!#$&^_.+-]{0,126}"
)


def _attachment_data(
    items: Sequence[Mapping[str, Any]] | None,
) -> list[tuple[str, str, bytes]]:
    """`(name, type, bytes)` for each attachment the agent passes: a run file
    (`file`, which core has already turned into the file itself), or `name`
    plus `text` or `content_base64`; `type` is optional either way."""
    out: list[tuple[str, str, bytes]] = []
    total = 0
    for item in items or []:
        if not isinstance(item, Mapping):
            raise MailError("Each attachment needs a file, or a name and text or content_base64.")
        file = item.get("file")
        if file is not None and not isinstance(file, Mapping):
            raise MailError(
                "An attachment's `file` is a file id that oc8 turns into the file; "
                "this one reached the mail tool unresolved."
            )
        given_name = item.get("name") or (file or {}).get("name") or ""
        name = _one_line(str(given_name), 200).replace("/", "_").replace("\\", "_")
        if not name:
            raise MailError("Each attachment needs a name.")
        encoded = (file or {}).get("content_base64", item.get("content_base64"))
        if file is None and isinstance(item.get("text"), str):
            data = item["text"].encode("utf-8")
        elif isinstance(encoded, str):
            try:
                data = base64.b64decode(encoded, validate=True)
            except (binascii.Error, ValueError):
                raise MailError(f"The content of {name!r} is not valid base64.") from None
        else:
            raise MailError(f"The attachment {name!r} needs a file, text or content_base64.")
        total += len(data)
        if len(data) > MAX_ATTACHMENT_BYTES or total > MAX_ATTACHMENT_BYTES:
            raise MailError(
                f"Attachments may be at most {_size(MAX_ATTACHMENT_BYTES)} together; "
                f"{name!r} goes over that."
            )
        given = item.get("type") or (file or {}).get("mime_type")
        if given not in (None, "") and not (
            isinstance(given, str) and _MEDIA_TYPE.fullmatch(given)
        ):
            raise MailError(f"The type of {name!r} is not a media type such as application/pdf.")
        mime = str(given or "") or mimetypes.guess_type(name)[0] or "application/octet-stream"
        out.append((name, mime, data))
    return out


def _new_message(
    account: Account,
    recipients: Outgoing,
    subject: str,
    body: str,
    *,
    in_reply_to: str = "",
    references: str = "",
    auto_submitted: str = AUTO_GENERATED,
) -> EmailMessage:
    if "\r" in subject or "\n" in subject:
        raise MailError("The subject contains a line break.")
    msg = EmailMessage()
    msg["From"] = (
        formataddr((account.from_name, account.from_address))
        if account.from_name
        else account.from_address
    )
    if recipients.to:
        msg["To"] = ", ".join(recipients.to)
    if recipients.cc:
        msg["Cc"] = ", ".join(recipients.cc)
    msg["Subject"] = subject
    msg["Date"] = formatdate(localtime=True)
    msg["Message-ID"] = make_msgid(domain=account.from_address.rsplit("@", 1)[1])
    if in_reply_to:
        msg["In-Reply-To"] = in_reply_to
    if references:
        msg["References"] = references
    if auto_submitted:
        msg["Auto-Submitted"] = auto_submitted
    msg.set_content(body or "")
    return msg


def _attach(msg: EmailMessage, files: list[tuple[str, str, bytes]]) -> None:
    for name, mime, data in files:
        maintype, _, subtype = mime.partition("/")
        msg.add_attachment(data, maintype=maintype, subtype=subtype, filename=name)


def _deliver(
    account: Account, guard: Guard | None, msg: EmailMessage, recipients: Outgoing
) -> dict[str, Any]:
    with smtp_session(account, guard) as conn:
        conn.send_message(msg, from_addr=account.from_address, to_addrs=recipients.everyone)
    result: dict[str, Any] = {
        "status": "sent",
        "message_id": str(msg["Message-ID"]),
        "recipients": len(recipients.everyone),
    }
    folder, note = _keep_sent(account, guard, msg, recipients.bcc)
    if folder:
        result["sent_folder"] = folder
    if note:
        result["note"] = note
    return result


#: `sent_folder` set to this keeps no copy at all.
NO_SENT_COPY = "-"
#: The note on a sent mail when the mailbox has no folder for its copy.
NO_SENT_FOLDER_NOTE = "No Sent folder found; no copy kept. Set sent_folder on the login."
#: SMTP hosts whose provider files every mail it sends in Sent itself
#: (Gmail, Microsoft 365, Outlook.com): a copy of ours would be a second one.
AUTO_SAVING_SMTP_HOSTS = frozenset(
    {"smtp.gmail.com", "smtp.googlemail.com", "smtp.office365.com", "smtp-mail.outlook.com"}
)
#: Seconds any one step of keeping the copy may take once connected: the
#: mail is already sent, and the agent should not wait long for a copy.
SENT_COPY_TIMEOUT_SECONDS = 10.0


def _keep_sent(
    account: Account, guard: Guard | None, msg: EmailMessage, bcc: Sequence[str]
) -> tuple[str | None, str]:
    """Put a sent mail in the Sent folder, marked read, as a mail program
    does: SMTP alone keeps no copy. `(folder, "")` when it was kept, `(None,
    "")` when there is nowhere to keep it (POP3, the copy turned off, a
    provider that keeps one itself), `(None, note)` when the mailbox has no
    Sent folder or keeping it failed. Never raises: the mail is already sent.

    The copy names the Bcc recipients, as a mail program's does; the mail
    that went out never carries them."""
    if account.incoming_protocol != "imap" or account.sent_folder == NO_SENT_COPY:
        return None, ""
    if account.smtp_host.strip().rstrip(".").lower() in AUTO_SAVING_SMTP_HOSTS:
        return None, ""
    copy = msg
    if bcc:
        copy = email.message_from_bytes(msg.as_bytes(), policy=email.policy.default)
        copy["Bcc"] = ", ".join(bcc)
    folder: str | None = account.sent_folder or None
    try:
        with imap_session(account, guard) as conn:
            conn.sock.settimeout(SENT_COPY_TIMEOUT_SECONDS)
            folder = folder or sent_folder_of(_folders(conn))
            if folder is None:
                return None, NO_SENT_FOLDER_NOTE
            typ, _ = conn.append(
                _folder_arg(folder),
                "(\\Seen)",
                imaplib.Time2Internaldate(time.time()),
                copy.as_bytes(),
            )
    except Exception as exc:
        logger.info("keeping a sent mail failed: %s", type(exc).__name__)
        typ = "NO"
    if typ != "OK":
        where = f"the folder {folder!r}" if folder else "the Sent folder"
        return None, f"The mail was sent, but no copy could be kept in {where}."
    return folder, ""


def send(
    account: Account,
    *,
    to: Sequence[str],
    subject: str,
    body: str,
    cc: Sequence[str] | None = None,
    bcc: Sequence[str] | None = None,
    attachments: Sequence[Mapping[str, Any]] | None = None,
    guard: Guard | None = None,
) -> dict[str, Any]:
    recipients = _recipients(to, cc, bcc)
    files = _attachment_data(attachments)
    msg = _new_message(account, recipients, subject, body)
    _attach(msg, files)
    return _deliver(account, guard, msg, recipients)


_MESSAGE_ID = re.compile(r"<[^<>\s]+>")
#: How many of the latest ids a reply's References keeps (plus the first).
_REFERENCES_KEPT = 10


def _references(previous: str, message_id: str) -> str:
    """The thread for a reply: the ids in the original's References, then its
    own Message-ID; only whole ids, and when there are many, the first and
    the last ten (RFC 5322 3.6.4 allows shortening; the first names the
    thread's start)."""
    ids = _MESSAGE_ID.findall(previous)
    if message_id:
        ids.append(message_id)
    if len(ids) > _REFERENCES_KEPT + 1:
        ids = [ids[0], *ids[-_REFERENCES_KEPT:]]
    return " ".join(ids)


def _parses_as_date(value: str) -> bool:
    try:
        return bool(value) and parsedate_to_datetime(value) is not None
    except (TypeError, ValueError, IndexError):
        return False


def _prefixed(prefix: str, subject: str) -> str:
    return subject if subject.lower().startswith(prefix.lower()) else f"{prefix} {subject}".strip()


def reply(
    account: Account,
    mail_id: str,
    *,
    body: str,
    reply_all: bool = False,
    attachments: Sequence[Mapping[str, Any]] | None = None,
    guard: Guard | None = None,
) -> dict[str, Any]:
    """Answer a mail: to its Reply-To (else From), with reply-all adding its
    To and Cc except this mailbox. Keeps the thread (`In-Reply-To`,
    `References`) and quotes the original text."""
    msg, recipients, note = _reply_message(
        account, guard, mail_id, body=body, reply_all=reply_all, attachments=attachments
    )
    result = _deliver(account, guard, msg, recipients)
    marked = _mark_answered(account, guard, mail_id)
    if marked:
        note = " ".join(n for n in (note, marked) if n)
    if note:
        result["note"] = " ".join(n for n in (note, result.get("note")) if n)
    return result


def _reply_message(
    account: Account,
    guard: Guard | None,
    mail_id: str,
    *,
    body: str,
    reply_all: bool,
    attachments: Sequence[Mapping[str, Any]] | None,
    auto_submitted: str = AUTO_REPLIED,
) -> tuple[EmailMessage, Outgoing, str]:
    """A reply to `mail_id` as `reply` sends it -- and `draft` keeps it:
    the message, whom it goes to and a note about the target."""
    raw, _, _ = _with_message(account, guard, mail_id)
    return _reply_from_raw(
        account,
        raw,
        body=body,
        reply_all=reply_all,
        attachments=attachments,
        auto_submitted=auto_submitted,
    )


def _reply_from_raw(
    account: Account,
    raw: bytes,
    *,
    body: str,
    reply_all: bool,
    attachments: Sequence[Mapping[str, Any]] | None,
    auto_submitted: str = AUTO_REPLIED,
) -> tuple[EmailMessage, Outgoing, str]:
    """A reply to the mail `raw`, built without any server: the message,
    whom it goes to and a note about the target. IMAP/POP3 and JMAP both
    build their replies here."""
    original = parse(raw)
    recipients, note = _reply_recipients(account, original, reply_all=reply_all)
    own_id = _MESSAGE_ID.findall(_header(original, "Message-ID"))
    message_id = own_id[0] if own_id else ""
    references = _references(_header(original, "References", limit=20_000), message_id)
    quoted, _ = truncate(body_text(original))
    quote_lines = "\n".join(f"> {line}" if line else ">" for line in quoted.splitlines())
    header = f"{_header(original, 'From')} wrote:"
    if _parses_as_date(_header(original, "Date")):
        header = f"On {_header(original, 'Date')}, {header}"
    msg = _new_message(
        account,
        recipients,
        _prefixed("Re:", _header(original, "Subject")),
        f"{body}\n\n{header}\n{quote_lines}\n",
        in_reply_to=message_id,
        references=references,
        auto_submitted=auto_submitted,
    )
    _attach(msg, _attachment_data(attachments))
    return msg, recipients, note


def _reply_recipients(
    account: Account, original: EmailMessage, *, reply_all: bool
) -> tuple[Outgoing, str]:
    """Whom a reply to `original` goes to, and a note about the target."""
    own = account.own_addresses

    def others(header: str) -> list[str]:
        out = []
        for name, addr in getaddresses([_header(original, header)]):
            if addr and addr.lower() not in own:
                out.append(formataddr((name, addr)) if name else addr)
        return out

    to, note = _reply_target(original, others("Reply-To"), others("From"))
    cc: list[str] = []
    if reply_all:
        taken = {parseaddr(a)[1].lower() for a in to}
        for addr in [*others("To"), *others("Cc")]:
            if parseaddr(addr)[1].lower() not in taken:
                taken.add(parseaddr(addr)[1].lower())
                cc.append(addr)
    if not to:
        raise MailError("This mail names nobody to reply to except this mailbox.")
    return _recipients(to, cc, None), note


_NOT_MARKED_NOTE = "The reply was sent, but the original could not be marked as answered and read."


def _mark_answered(account: Account, guard: Guard | None, mail_id: str) -> str:
    """Mark the answered mail `\\Answered` and `\\Seen`, like a mail program
    does: it is done, and a later search must not offer it again as open.
    The reply is already out, so a failure here is a note, never an error.
    POP3 keeps no flags: nothing to do."""
    if account.incoming_protocol == "pop3":
        return ""
    try:
        parsed_id = ImapId.parse(mail_id)
        with imap_session(account, guard) as conn:
            _select_id(conn, parsed_id, readonly=False)
            _ok(
                *conn.uid("STORE", str(parsed_id.uid), "+FLAGS", "(\\Answered \\Seen)"),
                "The server refused to change the mail's flags.",
            )
    except Exception as exc:
        logger.info("marking an answered mail failed: %s", type(exc).__name__)
        return _NOT_MARKED_NOTE
    return ""


def _domain(address: str) -> str:
    return parseaddr(address)[1].rpartition("@")[2].lower()


def _reply_target(
    original: EmailMessage, reply_to: list[str], senders: list[str]
) -> tuple[list[str], str]:
    """Whom a reply goes to, and a note when that is not the Reply-To.

    Reply-To is followed only when every address in it is on the sender's
    own domain (From). Anyone can write any Reply-To, and an agent answering
    on its own would otherwise send its answer, and what it knows, wherever
    a stranger points it."""
    if not reply_to:
        return senders, ""
    from_domains = {_domain(a) for _, a in getaddresses([_header(original, "From")]) if a}
    if all(_domain(a) in from_domains for a in reply_to):
        return reply_to, ""
    if not senders:
        return [], ""
    return senders, (
        f"The mail asks for replies to {_one_line(', '.join(reply_to), 300)} (Reply-To), which "
        "is not on the sender's domain, so the reply went to the sender (From) instead. "
        "Use mail_send to write to that address if it is right."
    )


def forward(
    account: Account,
    mail_id: str,
    *,
    to: Sequence[str],
    body: str = "",
    cc: Sequence[str] | None = None,
    attachments: Sequence[Mapping[str, Any]] | None = None,
    guard: Guard | None = None,
) -> dict[str, Any]:
    """Send a mail on, attached whole (message/rfc822) below `body`, with any
    further `attachments` after it."""
    recipients = _recipients(to, cc, None)
    files = _attachment_data(attachments)
    raw, _, _ = _with_message(account, guard, mail_id)
    msg = _forward_message(account, raw, recipients, body, files)
    return _deliver(account, guard, msg, recipients)


def _forward_message(
    account: Account,
    raw: bytes,
    recipients: Outgoing,
    body: str,
    files: list[tuple[str, str, bytes]],
) -> EmailMessage:
    """The mail `raw` forwarded, built without any server: attached whole
    below `body`, `files` after it, all within the attachment limit."""
    if len(raw) > MAX_ATTACHMENT_BYTES:
        raise MailError(f"This mail is {_size(len(raw))}, too large to forward.")
    extra = sum(len(data) for _, _, data in files)
    if len(raw) + extra > MAX_ATTACHMENT_BYTES:
        raise MailError(
            f"The forwarded mail ({_size(len(raw))}) and the further attachments "
            f"({_size(extra)}) may be at most {_size(MAX_ATTACHMENT_BYTES)} together."
        )
    original = parse(raw)
    msg = _new_message(account, recipients, _prefixed("Fwd:", _header(original, "Subject")), body)
    msg.add_attachment(original)
    _attach(msg, files)
    return msg


#: The note on a draft when the mailbox has no folder to keep it in.
NO_DRAFTS_FOLDER = (
    "This mailbox has no Drafts folder (none marked \\Drafts, none named Drafts or "
    "Entwürfe), so no draft can be kept. Create one in the mail program."
)


def draft(
    account: Account,
    *,
    body: str,
    reply_to: str = "",
    reply_all: bool = False,
    to: Sequence[str] | None = None,
    subject: str = "",
    cc: Sequence[str] | None = None,
    bcc: Sequence[str] | None = None,
    attachments: Sequence[Mapping[str, Any]] | None = None,
    guard: Guard | None = None,
) -> dict[str, Any]:
    """Keep a mail as a draft in the mailbox's Drafts folder, flagged
    \\Draft, for a person to read, change and send from their own mail
    program. Nothing is sent. With `reply_to` (a mail id) it is a reply in
    that mail's thread, quoting it, to whom `mail_reply` would answer;
    otherwise a new mail to `to`. The draft carries no Auto-Submitted: the
    person who sends it is its author. Its Bcc stays in the draft, as a mail
    program keeps it. IMAP only: POP3 has no folders to keep it in.

    Only ever the mailbox's own Drafts folder, never one the caller names:
    an agent that may only draft must not be able to put a mail it wrote
    into the inbox (where it would read as received) or into an outbox
    some providers send from."""
    _need_imap(account, "Keeping a draft")
    original = _with_message(account, guard, reply_to)[0] if reply_to else None
    msg, recipients, note = _draft_message(
        account,
        original,
        body=body,
        reply_all=reply_all,
        to=to,
        subject=subject,
        cc=cc,
        bcc=bcc,
        attachments=attachments,
    )
    with imap_session(account, guard) as conn:
        target = drafts_folder_of(_folders(conn))
        if target is None:
            raise MailError(NO_DRAFTS_FOLDER)
        _ok(
            *conn.append(
                _folder_arg(target),
                "(\\Draft \\Seen)",
                imaplib.Time2Internaldate(time.time()),
                msg.as_bytes(),
            ),
            f"The server refused to keep the draft in {target!r}.",
        )
    return _draft_result(msg, recipients, target, note)


def _draft_message(
    account: Account,
    original: bytes | None,
    *,
    body: str,
    reply_all: bool,
    to: Sequence[str] | None,
    subject: str,
    cc: Sequence[str] | None,
    bcc: Sequence[str] | None,
    attachments: Sequence[Mapping[str, Any]] | None,
) -> tuple[EmailMessage, Outgoing, str]:
    """A draft, built without any server: a reply to the mail `original`
    when there is one, else a new mail; no Auto-Submitted, and its Bcc kept
    as a mail program keeps it. IMAP and JMAP both build drafts here."""
    if original is not None:
        msg, recipients, note = _reply_from_raw(
            account,
            original,
            body=body,
            reply_all=reply_all,
            attachments=attachments,
            auto_submitted="",
        )
    else:
        recipients = _recipients(to, cc, bcc)
        msg = _new_message(account, recipients, subject, body, auto_submitted="")
        _attach(msg, _attachment_data(attachments))
        note = ""
    if recipients.bcc:
        msg["Bcc"] = ", ".join(recipients.bcc)
    return msg, recipients, note


def _draft_result(
    msg: EmailMessage, recipients: Outgoing, folder: str, note: str
) -> dict[str, Any]:
    """What `draft` answers, on IMAP and JMAP alike."""
    result: dict[str, Any] = {
        "status": "draft_saved",
        "folder": folder,
        "message_id": str(msg["Message-ID"]),
        "to": [*recipients.to],
        "cc": [*recipients.cc],
        "subject": str(msg["Subject"]),
    }
    if note:
        result["note"] = note
    return result


# --- the connection test --------------------------------------------------------


def check_login(account: Account, *, guard: Guard | None = None) -> None:
    """Log in to the incoming server and to SMTP; send nothing. A JMAP login
    is checked by `jmap.check` (`credential.py` picks)."""
    if account.incoming_protocol == "jmap":
        raise MailError("A JMAP login is checked over JMAP.")
    if account.incoming_protocol == "pop3":
        with pop3_session(account, guard):
            pass
    else:
        with imap_session(account, guard):
            pass
    with smtp_session(account, guard):
        pass


# --- polling --------------------------------------------------------------------


@dataclass(frozen=True)
class Fetched:
    """A new mail as the poller read it. `raw` is the whole mail when it fits
    in MAX_EVENT_FETCH_BYTES (`complete`). Otherwise `raw` is its headers, and
    on IMAP `text` is the start of its text and `listed` its attachments, both
    from its structure (None when the server gave none). On JMAP `listed` is
    the server's own list of attachments, also for a complete mail."""

    id: str
    folder: str | None
    raw: bytes
    size: int
    complete: bool
    text: str | None = None
    listed: list[dict[str, Any]] | None = None


def poll(
    account: Account,
    folder: str,
    cursor: Mapping[str, Any] | None,
    limit: int,
    guard: Guard | None = None,
    skipped: list[str] | None = None,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """`(next_cursor, events)` for the new mail, at most `limit`, oldest
    first; each event is `{delivery_id, payload, summary}` (`mail_event`). A
    cursor of None (or one that does not fit) only records where the mailbox
    stands.

    Mails are read and turned into events one at a time. One that cannot be
    read becomes an event from its headers alone, or none, and the cursor
    still moves past it. After POLL_BUDGET_SECONDS the poll stops and hands
    back the cursor at the last mail done (at least one is always done).

    IMAP: `{"folder", "uidvalidity", "last_uid"}`; another folder or a changed
    UIDVALIDITY records a new position, since the old UIDs mean nothing
    there. POP3: `{"seen": [uidl, ...]}`, the last 5,000. Mail is read with
    PEEK, never marked read."""
    deadline = time.monotonic() + POLL_BUDGET_SECONDS
    # Whether this poll must take one mail even when its time is gone: the
    # last one ran out of time before its first mail (see `_out_of_time`).
    starved = isinstance(cursor, Mapping) and cursor.get("starved") is True
    if account.incoming_protocol == "pop3":
        return _poll_pop3(account, cursor, limit, guard, deadline, starved, skipped)
    folder = canonical_folder(folder or "INBOX")
    return _poll_imap(account, folder, cursor, limit, guard, deadline, starved, skipped)


def _out_of_time(deadline: float, done: int, starved: bool) -> bool:
    """Whether to stop before the next mail. A poll whose time is gone
    before its first mail (a slow login) hands the cursor back unmoved,
    marked "starved"; the poll after it then takes one mail whatever the
    time, so the trigger moves on by at least one mail every second poll."""
    if time.monotonic() < deadline:
        return False
    return not (done == 0 and starved)


def _cursor_int(cursor: Mapping[str, Any] | None, key: str) -> int | None:
    value = cursor.get(key) if isinstance(cursor, Mapping) else None
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else None


def _poll_imap(
    account: Account,
    folder: str,
    cursor: Mapping[str, Any] | None,
    limit: int,
    guard: Guard | None,
    deadline: float,
    starved: bool,
    skipped: list[str] | None = None,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    with imap_session(account, guard) as conn:
        uidvalidity = _select(conn, folder)
        last_uid = _cursor_int(cursor, "last_uid")
        if (
            last_uid is None
            or not isinstance(cursor, Mapping)
            or cursor.get("folder") != folder
            or _cursor_int(cursor, "uidvalidity") != uidvalidity
        ):
            return {
                "folder": folder,
                "uidvalidity": uidvalidity,
                "last_uid": _highest_uid(conn),
            }, []
        data = _ok(*conn.uid("SEARCH", f"UID {last_uid + 1}:*"), "The server refused the search.")
        uids = sorted(u for u in {int(x) for x in b" ".join(data or [b""]).split()} if u > last_uid)
        events: list[dict[str, Any]] = []
        done, count = last_uid, 0
        for uid in uids[:limit]:
            if _out_of_time(deadline, count, starved):
                break
            fetched = _imap_event_mail(conn, ImapId(folder, uidvalidity, uid))
            if fetched is not None and (event := _safe_event(fetched, account, skipped)):
                events.append(event)
            done, count = uid, count + 1
        next_cursor: dict[str, Any] = {
            "folder": folder,
            "uidvalidity": uidvalidity,
            "last_uid": done,
        }
        if uids and count == 0:
            next_cursor["starved"] = True
        return next_cursor, events


def _highest_uid(conn: imaplib.IMAP4) -> int:
    data = _ok(*conn.uid("SEARCH", "ALL"), "The server refused the search.")
    uids = [int(x) for x in b" ".join(data or [b""]).split()]
    return max(uids, default=0)


def _imap_event_mail(conn: imaplib.IMAP4, mail_id: ImapId) -> Fetched | None:
    """One new mail, read for its event without ever holding more than about
    MAX_EVENT_FETCH_BYTES of it. None when it is gone already."""
    uid, cap = mail_id.uid, MAX_EVENT_FETCH_BYTES
    try:
        size = _imap_size(conn, uid)
        if size <= cap:
            raw = _imap_raw(conn, uid, partial=cap)
            return Fetched(str(mail_id), mail_id.folder, raw, size, complete=True)
        head = _imap_raw(conn, uid, section="HEADER", partial=cap)
    except MailError:
        return None
    text: str | None = None
    listed: list[dict[str, Any]] | None = None
    try:
        structure = _imap_structure(conn, uid)
        if structure is not None:
            listed = _listing(structure, lambda part: part.decoded_size)
            body = _find_body(structure)
            if body is not None:
                text = _imap_text(conn, uid, body)
    except (imaplib.IMAP4.abort, OSError):
        raise  # the connection is gone: the whole poll fails and is retried
    except Exception as exc:
        # Whatever the structure or the text does to us, the mail goes on
        # by its headers and the poll moves past it.
        logger.warning(
            "mail %s: structure or text could not be read (%s); using its headers",
            mail_id,
            type(exc).__name__,
        )
        text, listed = None, None
    return Fetched(
        str(mail_id), mail_id.folder, head, size, complete=False, text=text, listed=listed
    )


def _imap_structure(conn: imaplib.IMAP4, uid: int) -> _Structure | None:
    typ, data = conn.uid("FETCH", str(uid), "(BODYSTRUCTURE)")
    if typ != "OK":
        return None
    # imaplib splits a response with literals into (text, literal) pairs;
    # put it back together for the parser.
    joined = b"".join(
        item[0] + b"\r\n" + item[1] if isinstance(item, tuple) else item
        for item in data or []
        if isinstance(item, tuple | bytes)
    )
    at = joined.find(b"BODYSTRUCTURE (")
    if at < 0:
        return None
    return _structure(_sexp(joined, at + len(b"BODYSTRUCTURE ")))


def _imap_text(conn: imaplib.IMAP4, uid: int, part: _Structure) -> str:
    """The start of a text part, decoded: no more is fetched than can be
    decoded (MAX_DECODE_BYTES, with room for base64)."""
    window = min(MAX_EVENT_FETCH_BYTES, 2 * MAX_DECODE_BYTES)
    try:
        data = _imap_raw(conn, uid, section=part.section, partial=window)
    except MailError:
        return ""
    if part.encoding == "base64":
        compact = re.sub(rb"[^A-Za-z0-9+/]", b"", data)
        data = base64.b64decode(compact[: len(compact) - len(compact) % 4])
    elif part.encoding == "quoted-printable":
        data = quopri.decodestring(data)
    text = _decode(data, part.get_content_charset())
    if part.get_content_type() == "text/html":
        text = html_to_text(text)
    return text.strip()


def _poll_pop3(
    account: Account,
    cursor: Mapping[str, Any] | None,
    limit: int,
    guard: Guard | None,
    deadline: float,
    starved: bool,
    skipped: list[str] | None = None,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    with pop3_session(account, guard) as conn:
        listing = _pop3_listing(conn)
        uidls = [u for _, u, _ in listing]
        next_cursor, new = pop3_new_uidls(uidls, cursor, limit=limit)
        if not new:
            return next_cursor, []
        by_uidl = {u: (n, s) for n, u, s in listing}
        events: list[dict[str, Any]] = []
        done = 0
        for uidl in new:
            if _out_of_time(deadline, done, starved):
                break
            number, size = by_uidl[uidl]
            complete = size <= MAX_EVENT_FETCH_BYTES
            raw = _pop3_raw(conn, number, headers_only=not complete)
            fetched = Fetched(uidl, None, raw, size, complete=complete)
            if (event := _safe_event(fetched, account, skipped)) is not None:
                events.append(event)
            done += 1
        if done < len(new):
            next_cursor, _ = pop3_new_uidls(uidls, cursor, limit=done)
        if done == 0:
            next_cursor["starved"] = True
        return next_cursor, events


# --- the event ------------------------------------------------------------------


def _safe_event(
    fetched: Fetched, account: Account, skipped: list[str] | None = None
) -> dict[str, Any] | None:
    """`mail_event`, and when that fails for any reason, an event from the
    headers alone; when even those cannot be read, none. Never raises, so
    one bad mail cannot hold up the mail after it. A mail loop protection
    skips adds why to `skipped`."""
    try:
        return mail_event(fetched, account, skipped)
    except Exception as exc:
        # The class name and our id only: the error text may quote the mail.
        logger.warning(
            "mail %s could not be read (%s); handing it on by its headers",
            fetched.id,
            type(exc).__name__,
        )
    try:
        return _header_event(fetched, account, skipped)
    except Exception:
        return None


def mail_event(
    fetched: Fetched, account: Account, skipped: list[str] | None = None
) -> dict[str, Any] | None:
    """`{delivery_id, payload, summary}` for a new mail, or None when loop
    protection skips it (and why is added to `skipped`). The delivery id is
    the mailbox's own id for the mail, never its Message-ID, which the sender
    chooses."""
    if fetched.complete:
        msg = parse(fetched.raw)
        text = body_text(msg)
        # A server's own listing wins (JMAP): the attachment ids must be the
        # ones its mail_get_attachment takes.
        listed = fetched.listed if fetched.listed is not None else attachments(msg)
        notes: list[str] = []
    else:
        msg = parse_headers(fetched.raw)
        text = fetched.text or ""
        listed = fetched.listed or []
        if fetched.text is None:
            notes = [
                f"(This mail is {_size(fetched.size)}, too large to read here; only its "
                "headers are shown. Open it with mail_get.)"
            ]
        else:
            notes = [
                f"(This mail is {_size(fetched.size)}; only the start of its text was read, "
                "and the attachment sizes are estimates. Open it with mail_get.)"
            ]
    if _skipped(msg, account, skipped):
        return None
    payload = _payload(fetched, msg, listed, account)
    return {
        "delivery_id": fetched.id,
        "payload": payload,
        "summary": render_summary(payload, text, notes),
    }


def _skipped(msg: EmailMessage, account: Account, skipped: list[str] | None) -> bool:
    reason = skip_reason(msg, account)
    if reason is not None and skipped is not None:
        skipped.append(SKIP_TEXT.get(reason, reason))
    return reason is not None


def _header_event(
    fetched: Fetched, account: Account, skipped: list[str] | None = None
) -> dict[str, Any] | None:
    msg = parse_headers(fetched.raw)
    if _skipped(msg, account, skipped):
        return None
    payload = _payload(fetched, msg, [], account)
    note = (
        "(This mail could not be read; only its headers are shown. Open it with mail_get "
        "to try again.)"
    )
    return {
        "delivery_id": fetched.id,
        "payload": payload,
        "summary": _render(payload, None, [note]),
    }


#: A header that is one address and nothing else: bare, or behind a name that
#: is quoted or plain words. Everything a parser could take for a second entry,
#: a comment or a group is none.
_ONE_ADDRESS = re.compile(
    r"""(?:"[^"\\<>]*"\s*<(?P<quoted>[^<>\s]+)>"""
    r"""|[^"\\<>()\[\],;:@]*<(?P<named>[^<>\s]+)>"""
    r"""|(?P<bare>[^<>\s]+))"""
)


def _one_address(msg: Message, header: str) -> str:
    """The address of a header that is there once and is one address and nothing
    else (`_ONE_ADDRESS`), lower-cased; "" for any other. As it was sent and as
    a reply reads it (`_header`): the parser drops what it cannot place."""
    sent = [str(value) for name, value in msg.raw_items() if name.lower() == header.lower()]
    if len(sent) != 1:
        return ""
    found = [
        _ONE_ADDRESS.fullmatch(text) for text in (_one_line(sent[0], 1_000), _header(msg, header))
    ]
    addresses = {next(filter(None, m.groups()), "") if m else "" for m in found}
    return plain_address(addresses.pop()) if len(addresses) == 1 else ""


def _answers_its_sender(msg: EmailMessage, account: Account) -> bool:
    """Whether a reply to this mail goes to the one address it is from, and
    nobody else. Its writer can name several people in From, or somebody else on
    the same domain in Reply-To, and write either so that it reads as one person
    here and another there: asked of the code that addresses the reply, and only
    for headers that can be read in one way."""
    sender = _one_address(msg, "From")
    if not sender or ("Reply-To" in msg and _one_address(msg, "Reply-To") != sender):
        return False
    try:
        recipients, _ = _reply_recipients(account, msg, reply_all=False)
    except MailError:
        return False
    return [address.lower() for address in recipients.everyone] == [sender]


def _payload(
    fetched: Fetched, msg: EmailMessage, listed: list[dict[str, Any]], account: Account
) -> dict[str, Any]:
    # Headers read up to the limit may have been cut: the answer reads the whole
    # mail, and what is missing here may name somebody else.
    cut = not fetched.complete and len(fetched.raw) >= MAX_EVENT_FETCH_BYTES
    return {
        "id": fetched.id,
        # What an answer without a release is compared with (`plugin.toml`).
        "reply_id": fetched.id if not cut and _answers_its_sender(msg, account) else "",
        "folder": fetched.folder,
        "message_id": _header(msg, "Message-ID"),
        "from": _header(msg, "From"),
        "to": _header(msg, "To"),
        "cc": _header(msg, "Cc"),
        "date": _header(msg, "Date"),
        "subject": _header(msg, "Subject"),
        "attachments": listed,
    }


_SUMMARY_ATTACHMENTS = 50


def render_summary(payload: Mapping[str, Any], text: str, notes: Sequence[str] = ()) -> str:
    """The plain text the agent's run receives for a new mail (see `_render`)."""
    return _render(payload, text, notes)


def _render(payload: Mapping[str, Any], text: str | None, notes: Sequence[str]) -> str:
    """The mail id the tools take, the headers, the attachments with their
    ids, our notes, and last the mail's text under "Text:", every line of it
    quoted with "> ". Every value above the text is flattened to one line
    and capped, so nothing a mail or its server says can pass for one of
    those lines."""

    def flat(value: Any, limit: int = 500) -> str:
        return _one_line(str(value if value is not None else ""), limit)

    lines = [
        f"Mail id: {flat(payload['id'])} (pass it to mail_get, mail_reply, mail_forward, "
        "mail_move, mail_mark_read or mail_delete)",
    ]
    if payload["folder"]:
        lines.append(f"Folder: {flat(payload['folder'])}")
    for label, key in (
        ("From", "from"),
        ("To", "to"),
        ("Cc", "cc"),
        ("Date", "date"),
        ("Subject", "subject"),
        ("Message-ID", "message_id"),
    ):
        if payload[key]:
            lines.append(f"{label}: {flat(payload[key], 1_000)}")
    listed = payload["attachments"]
    if listed:
        lines += [
            "",
            "Attachments (fetch one with mail_get_attachment, passing the mail id and "
            "the attachment id):",
        ]
        for item in listed[:_SUMMARY_ATTACHMENTS]:
            size = _size(int(item["size"]))
            lines.append(
                f"- attachment id {flat(item['id'], 20)}: {flat(item['name'], 200)} "
                f"({flat(item['type'], 255)}, {size})"
            )
        if len(listed) > _SUMMARY_ATTACHMENTS:
            lines.append(f"- ... and {len(listed) - _SUMMARY_ATTACHMENTS} more")
    notes = list(notes)
    if text is not None and len(text) > MAX_TEXT_CHARS:
        notes.append(
            f"(Text truncated: showing the first {MAX_TEXT_CHARS:,} of {len(text):,} characters.)"
        )
        text = text[:MAX_TEXT_CHARS]
    if notes:
        lines += ["", *notes]
    if text is not None:
        quoted = [f"> {line}" if line else ">" for line in text.splitlines()]
        lines += ["", "Text:", *quoted] if quoted else ["", "Text: (none)"]
    return "\n".join(lines)

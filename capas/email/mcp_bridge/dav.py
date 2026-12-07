"""WebDAV for CalDAV (RFC 4791) and CardDAV (RFC 6352): discovery, PROPFIND,
REPORT and conditional PUT.

Everything goes through one `WebClient` per tool call or check, so the rules
of `webclient.py` hold: https only, every host resolved once and guarded,
credentials only to origins in scope, bounded answers, no secret in any
error. On top of them:

* **XML from the server** is parsed with `defusedxml` only: a DTD is
  refused (`forbid_dtd`), and so are entities and external references. A
  multistatus is at most `MAX_MULTISTATUS` bytes.
* **Every href** in an answer is resolved against the URL that answered,
  must be https, and must be in the client's credential scope; otherwise the
  whole answer is refused.
* **Where credentials may go** (RFC 6764 discovery): the CalDAV/CardDAV URL
  the person entered is the scope. A bare server address gets
  `/.well-known/caldav` (or `carddav`), asked without credentials; its
  redirects are followed only within the scope. A redirect to another
  origin is not followed: an unauthenticated answer may not widen where the
  credentials go, so discovery stops and names the target for the person to
  enter if they trust it. Only an authenticated answer may add origins: the
  `current-user-principal` href, then the `calendar-home-set` or
  `addressbook-home-set` href (iCloud puts the home on a partition host),
  each checked by the guard first. Never a `Location`.
* **Scoping.** Collections come only from the account's own home (no
  delegated or proxy homes), and only those directly inside it.
  `resolve_member` accepts an id only when it is one path segment inside a
  discovered collection, on its origin, with no dot segments, no encoded
  slashes and no query. Tools must pass every id they are given through
  `resolve_member` before `put`, `propfind` or `report` touch it: those
  check only that the URL is in the credential scope, not that it is a
  member of one of the account's own collections.
"""

from __future__ import annotations

import re
import xml.etree.ElementTree as ET
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Literal
from urllib.parse import unquote, urljoin, urlsplit, urlunsplit

import defusedxml
import defusedxml.ElementTree as SafeET

from . import text_clean
from .mailbox import Account, Guard, MailError, is_plain_address
from .webclient import MAX_REDIRECTS, Response, TooLarge, WebClient, https_url, scope_host

DAV = "DAV:"
CALDAV = "urn:ietf:params:xml:ns:caldav"
CARDDAV = "urn:ietf:params:xml:ns:carddav"
APPLE_ICAL = "http://apple.com/ns/ical/"

#: The largest multistatus read.
MAX_MULTISTATUS = 8 * 1024 * 1024
#: The largest single `.ics` or vCard written (or read, by the tools).
MAX_OBJECT_BYTES = 1024 * 1024
#: The largest answer to OPTIONS or PUT (headers matter, the body does not).
MAX_SMALL_ANSWER = 64 * 1024
#: The most collections one home lists.
MAX_COLLECTIONS = 200
#: The longest collection name kept.
MAX_NAME = 200
#: The most elements, and the deepest nesting, one XML answer may have.
MAX_XML_ELEMENTS = 100_000
MAX_XML_DEPTH = 64

Kind = Literal["calendar", "addressbook"]

_REDIRECTS = {301, 302, 303, 307, 308}
_XML = {"Content-Type": "application/xml; charset=utf-8"}
_STATUS = re.compile(r"HTTP/\d(?:\.\d)?\s+(\d{3})")
COLOR = re.compile(r"#[0-9A-Fa-f]{6}(?:[0-9A-Fa-f]{2})?")
_ETAG = re.compile(r"[\x21-\x7e]{1,256}")
_COMPONENT = re.compile(r"[A-Z][A-Z0-9-]{0,40}")
#: What a calendar without `supported-calendar-component-set` takes (RFC
#: 4791 §5.2.3: any component type).
_ALL_COMPONENTS = frozenset({"VEVENT", "VTODO", "VJOURNAL"})


@dataclass(frozen=True)
class _Protocol:
    name: str
    well_known: str
    home_set: str
    collection: str


_PROTOCOLS: Mapping[str, _Protocol] = {
    "calendar": _Protocol(
        "CalDAV", "/.well-known/caldav", f"{{{CALDAV}}}calendar-home-set", f"{{{CALDAV}}}calendar"
    ),
    "addressbook": _Protocol(
        "CardDAV",
        "/.well-known/carddav",
        f"{{{CARDDAV}}}addressbook-home-set",
        f"{{{CARDDAV}}}addressbook",
    ),
}


@dataclass(frozen=True)
class Collection:
    #: Absolute https URL, ending in "/".
    href: str
    name: str
    kind: Kind
    #: From `current-user-privilege-set`: write, write-content or all.
    writable: bool
    #: VEVENT, VTODO, ... (empty for an address book).
    components: frozenset[str]
    color: str = ""


@dataclass(frozen=True)
class DavHome:
    principal: str
    home: str
    #: `calendar-user-address-set`, `mailto:` stripped, lower-cased.
    addresses: frozenset[str]
    #: "calendar-auto-schedule" in the home's `DAV:` header (RFC 6638).
    auto_schedule: bool
    collections: tuple[Collection, ...]


@dataclass(frozen=True)
class DavResponse:
    """One `DAV:response` of a multistatus."""

    #: Absolute https URL, in the client's scope.
    href: str
    #: The response's own status, else 200.
    status: int
    #: `{namespace}name` -> the property element, from 2xx propstats only.
    props: Mapping[str, ET.Element] = field(default_factory=dict)

    def text(self, name: str) -> str:
        """The text of property `name` (`{DAV:}getetag`), "" when missing."""
        element = self.props.get(name)
        return (element.text or "").strip() if element is not None else ""


# --- the client ----------------------------------------------------------------


def client_for(
    account: Account, kind: Kind, guard: Guard | None, *, end_time: float | None = None
) -> WebClient:
    """A fresh client for one tool call or check against the login's CalDAV
    (`kind` "calendar") or CardDAV server, scoped to the URL entered, signing
    in with the calendar and contacts login (Basic; never a JMAP token)."""
    protocol = _PROTOCOLS[kind]
    url = account.caldav_url if kind == "calendar" else account.carddav_url
    if not url:
        raise MailError(f"No {protocol.name} URL is set in the login.")
    return WebClient(
        auth=(account.dav_username, account.dav_password),
        bearer=None,
        ca_certificate=account.ca_certificate,
        guard=guard,
        secrets=account.secrets,
        scope=url,
        end_time=end_time,
    )


# --- requests ------------------------------------------------------------------


def propfind(
    client: WebClient, url: str, body: bytes, depth: Literal["0", "1"]
) -> list[DavResponse]:
    """PROPFIND `body` at `url`; the multistatus, checked. Raises `MailError`."""
    return _multistatus(client, "PROPFIND", url, body, depth)[1]


def report(
    client: WebClient, url: str, body: bytes, depth: Literal["1"] = "1"
) -> list[DavResponse]:
    """REPORT `body` (a calendar-query, addressbook-query, ...) at `url`."""
    return _multistatus(client, "REPORT", url, body, depth)[1]


def put(client: WebClient, url: str, data: bytes, *, etag: str | None, create: bool) -> str:
    """Write one `.ics` or vCard at `url`, only if it is unchanged: a create
    sends `If-None-Match: *`, an update `If-Match: <etag>`. Returns the new
    ETag ("" when the server gives none: read it again). A 412 means it
    changed meanwhile."""
    if len(data) > MAX_OBJECT_BYTES:
        raise MailError("The calendar or contact data is too large.")
    head = data.lstrip()[:20].upper()
    if head.startswith(b"BEGIN:VCALENDAR"):
        content_type = "text/calendar; charset=utf-8"
    elif head.startswith(b"BEGIN:VCARD"):
        content_type = "text/vcard; charset=utf-8"
    else:
        raise MailError("Only calendar or contact data can be written.")
    headers = {"Content-Type": content_type}
    if create:
        headers["If-None-Match"] = "*"
    elif isinstance(etag, str) and _ETAG.fullmatch(etag):
        headers["If-Match"] = etag
    else:
        raise MailError("The current version (ETag) is needed to change it; read it again.")
    target = https_url(url)
    if not client.allows_credentials_for(target):
        raise MailError("That address is not on the calendar or contacts server.")
    response = client.request("PUT", target, body=data, headers=headers, max_bytes=MAX_SMALL_ANSWER)
    if response.status == 412:
        raise MailError("It changed meanwhile; read it again and retry.")
    if response.status not in (200, 201, 204):
        raise client.server_error(response, "Saving it")
    new = response.headers.get("etag", "").strip()
    return new if _ETAG.fullmatch(new) else ""


def _multistatus(
    client: WebClient, method: str, url: str, body: bytes, depth: str, what: str = "WebDAV"
) -> tuple[str, list[DavResponse]]:
    """Send one PROPFIND/REPORT (same-scope redirects followed); the final
    URL and its checked responses."""
    response = client.request(
        method,
        url,
        body=body,
        headers={**_XML, "Depth": depth},
        max_bytes=MAX_MULTISTATUS,
        follow=MAX_REDIRECTS,
    )
    if response.status in (401, 403):
        raise MailError(f"The {what} server rejected the username or password.", reason="auth")
    if response.status != 207:
        raise client.server_error(response, f"The {what} request")
    return response.url, parse_multistatus(client, response.body, response.url)


def parse_multistatus(client: WebClient, body: bytes, base: str) -> list[DavResponse]:
    """The responses of a multistatus `body` that `base` answered. Refuses a
    DTD, entities, external references, more than `MAX_MULTISTATUS` bytes,
    and any href that is not https or not in the client's scope."""
    root = _xml(body)
    if root.tag != f"{{{DAV}}}multistatus":
        raise MailError("The server's answer is not a WebDAV multistatus.")
    out: list[DavResponse] = []
    for element in root.findall(f"{{{DAV}}}response"):
        href = element.find(f"{{{DAV}}}href")
        if href is None or not (href.text or "").strip():
            continue
        status = _status(element.find(f"{{{DAV}}}status"), default=200)
        props: dict[str, ET.Element] = {}
        for propstat in element.findall(f"{{{DAV}}}propstat"):
            if not 200 <= _status(propstat.find(f"{{{DAV}}}status"), default=0) < 300:
                continue
            prop = propstat.find(f"{{{DAV}}}prop")
            for child in prop if prop is not None else ():
                props.setdefault(child.tag, child)
        out.append(DavResponse(_href(client, href.text or "", base), status, props))
    return out


class _TooBig(Exception):
    """An XML answer with too many elements or nested too deeply."""


class _BoundedBuilder:
    """A parser target that builds the tree like `TreeBuilder` but stops at
    `MAX_XML_ELEMENTS` elements or `MAX_XML_DEPTH` levels, so a body within
    the byte cap cannot still cost a great deal of memory or time."""

    def __init__(self) -> None:
        self._builder = ET.TreeBuilder()
        self._count = 0
        self._depth = 0

    def start(self, tag: str, attrs: dict[str, str]) -> ET.Element:
        self._count += 1
        self._depth += 1
        if self._count > MAX_XML_ELEMENTS or self._depth > MAX_XML_DEPTH:
            raise _TooBig
        return self._builder.start(tag, attrs)

    def end(self, tag: str) -> ET.Element:
        self._depth -= 1
        return self._builder.end(tag)

    def data(self, data: str) -> None:
        self._builder.data(data)

    def close(self) -> ET.Element:
        return self._builder.close()


def _xml(body: bytes) -> ET.Element:
    if len(body) > MAX_MULTISTATUS:
        raise TooLarge("The server's answer is too large.")
    failure: MailError | None = None
    try:
        parser = SafeET.DefusedXMLParser(
            target=_BoundedBuilder(),
            forbid_dtd=True,
            forbid_entities=True,
            forbid_external=True,
        )
        parser.feed(body)
        root = parser.close()
    except defusedxml.DefusedXmlException:
        failure = MailError("The server's answer was refused: it declares a DTD or entities.")
    except _TooBig:
        failure = TooLarge(
            "The server's answer was refused: it has too many elements or is nested too deeply."
        )
    except (ET.ParseError, ValueError, UnicodeError):
        failure = MailError("The server's answer is not valid XML.")
    if failure is not None:
        # Raised outside the handler: no cause and no context to log.
        raise failure
    return root


def _status(element: ET.Element | None, *, default: int) -> int:
    match = _STATUS.match((element.text or "").strip()) if element is not None else None
    return int(match.group(1)) if match else default


def _href(client: WebClient, text: str, base: str) -> str:
    """An href of an answer, resolved against `base`: https and in scope."""
    failure: MailError
    try:
        url = https_url(text.strip(), base=base)
    except MailError as exc:
        failure = MailError(f"The server's answer names an address that {_why(exc)}.")
    else:
        if client.allows_credentials_for(url):
            return url
        failure = MailError("The server's answer names an address on another server.")
    raise failure


def _why(exc: MailError) -> str:
    """Why `https_url` refused an address, in a clause: "is not https" for
    another scheme, else "is not a valid https address" (user info, a
    numeric host, characters that do not belong)."""
    if str(exc) == "Only https addresses are allowed.":
        return "is not https"
    return "is not a valid https address"


# --- discovery ----------------------------------------------------------------


def _propfind_body(*names: str) -> bytes:
    prefixes = {DAV: "d", CALDAV: "c", CARDDAV: "r", APPLE_ICAL: "a"}
    props = "".join(
        f"<{prefixes[ns]}:{local}/>" for ns, local in (n[1:].split("}", 1) for n in names)
    )
    return (
        '<?xml version="1.0" encoding="utf-8"?><d:propfind xmlns:d="DAV:" '
        f'xmlns:c="{CALDAV}" xmlns:r="{CARDDAV}" xmlns:a="{APPLE_ICAL}">'
        f"<d:prop>{props}</d:prop></d:propfind>"
    ).encode()


_PRINCIPAL = f"{{{DAV}}}current-user-principal"
_RESOURCETYPE = f"{{{DAV}}}resourcetype"
_DISPLAYNAME = f"{{{DAV}}}displayname"
_PRIVILEGES = f"{{{DAV}}}current-user-privilege-set"
_COMPONENTS = f"{{{CALDAV}}}supported-calendar-component-set"
_ADDRESSES = f"{{{CALDAV}}}calendar-user-address-set"
_COLOR_PROP = f"{{{APPLE_ICAL}}}calendar-color"
_COLLECTION_PROPS = (_RESOURCETYPE, _DISPLAYNAME, _PRIVILEGES, _COMPONENTS, _COLOR_PROP)


def discover(client: WebClient, url: str, kind: Kind) -> DavHome:
    """The account's calendars (`kind` "calendar") or address books at the
    CalDAV/CardDAV `url` (RFC 6764, 4791 §6, 6352 §7). Raises `MailError`."""
    protocol = _PROTOCOLS[kind]
    name = protocol.name
    context = _context_url(client, url, protocol)
    body = _propfind_body(_PRINCIPAL, *_COLLECTION_PROPS)
    answered, responses = _first(client, context, body, name)
    # The account must be on the origin that answered; only the home set
    # may move to another origin (iCloud's partition hosts), once.
    principal = _named(
        client, answered, responses.props.get(_PRINCIPAL), name, "account", same_origin=True
    )
    if _is_kind(responses, protocol):
        # The URL is a calendar (or address book) itself: the only one.
        only = _collection(responses, kind)
        addresses = (
            _principal(client, principal, protocol, home=False)[1] if principal else frozenset()
        )
        return DavHome(
            principal=principal,
            home=only.href,
            addresses=addresses,
            auto_schedule=_auto_schedule(client, only.href, kind),
            collections=(only,),
        )
    if not principal:
        raise MailError(
            f"The {name} server did not name your account (current-user-principal); "
            f"enter the address of your {'calendar' if kind == 'calendar' else 'address book'} "
            f"home as the {name} URL."
        )
    home, addresses = _principal(client, principal, protocol)
    listed_at, members = _multistatus(
        client, "PROPFIND", home, _propfind_body(*_COLLECTION_PROPS), "1", name
    )
    # After a redirect within the scope the home is where it was listed, and
    # only that collection's children count.
    home = _collection_url(listed_at)
    collections: list[Collection] = []
    for member in members:
        if len(collections) >= MAX_COLLECTIONS:
            break
        if _is_kind(member, protocol) and _child_of(listed_at, member.href):
            collections.append(_collection(member, kind))
    return DavHome(
        principal=principal,
        home=home,
        addresses=addresses,
        auto_schedule=_auto_schedule(client, home, kind),
        collections=tuple(collections),
    )


def _context_url(client: WebClient, url: str, protocol: _Protocol) -> str:
    """Where to ask for the principal: `url` itself, or for a bare server
    address its well-known URL, after redirects within the scope."""
    url = https_url(url)
    parts = urlsplit(url)
    if parts.path not in ("", "/") or parts.query:
        return url
    url = urljoin(url, protocol.well_known)
    body = _propfind_body(_PRINCIPAL)
    for _ in range(MAX_REDIRECTS + 1):
        response = client.request(
            "PROPFIND",
            url,
            body=body,
            headers={**_XML, "Depth": "0"},
            max_bytes=MAX_MULTISTATUS,
            send_auth=False,
        )
        if response.status not in _REDIRECTS:
            if response.status == 404 and urlsplit(url).path == protocol.well_known:
                # No well-known URL there: the server's root is the context.
                return urljoin(url, "/")
            return url
        url = _in_scope_target(client, url, response, protocol.name)
    raise MailError(f"The {protocol.name} server redirected too many times.")


def _in_scope_target(client: WebClient, url: str, response: Response, name: str) -> str:
    """The target of an unauthenticated redirect from `url`, when it stays in
    the scope. Another origin is refused and named: the answer was not
    authenticated, so it may not choose where credentials go."""
    location = response.headers.get("location", "")
    if not location:
        raise MailError(f"The {name} server sent a redirect without a target.")
    failure: MailError
    try:
        target = https_url(location, base=url)
    except MailError as exc:
        failure = MailError(f"The {name} server redirected to an address that {_why(exc)}.")
    else:
        if client.allows_credentials_for(target):
            return target
        shown = client.scrub(target)[:200]
        failure = MailError(
            f"The {name} server sends you to {shown}. If you trust that address, "
            f"enter it as the {name} URL."
        )
    raise failure


def _first(client: WebClient, url: str, body: bytes, name: str) -> tuple[str, DavResponse]:
    """A Depth-0 PROPFIND with credentials; the URL that answered and its
    one response."""
    answered, responses = _multistatus(client, "PROPFIND", url, body, "0", name)
    for response in responses:
        if _same_resource(response.href, answered):
            return answered, response
    raise MailError(f"The {name} server's answer does not describe the address it was asked.")


def same_resource(href: str, url: str) -> bool:
    """Whether `href` and `url` name one resource (same origin, same decoded
    path, a trailing slash aside); False when either is not a valid https
    address."""
    try:
        return _same_resource(href, url)
    except MailError:
        return False


def _same_resource(href: str, url: str) -> bool:
    """Whether `href` and `url` name one resource: same origin and the same
    decoded path, a trailing slash aside."""
    a, b = _place(https_url(href)), _place(https_url(url))
    if a is not None and b is not None:
        return a == b
    return https_url(href).rstrip("/") == https_url(url).rstrip("/")


def _named(
    client: WebClient,
    base: str,
    prop: ET.Element | None,
    name: str,
    what: str,
    *,
    same_origin: bool = False,
) -> str:
    """The href inside `prop` of an authenticated answer from `base`
    (`current-user-principal`, `calendar-home-set`, ...): https, passed by
    the guard, then added to the scope. With `same_origin` it must be on
    `base`'s origin. "" when there is none."""
    href = prop.find(f"{{{DAV}}}href") if prop is not None else None
    text = (href.text or "").strip() if href is not None else ""
    if not text:
        return ""
    failure: MailError
    try:
        url = https_url(text, base=base)
    except MailError as exc:
        failure = MailError(f"The {name} server names an {what} address that {_why(exc)}.")
    else:
        # Only an answer that carried credentials may widen the scope.
        if not client.allows_credentials_for(base):
            raise MailError(f"The {name} server's answer was not signed in.")
        if same_origin and urlsplit(url).netloc != urlsplit(https_url(base)).netloc:
            shown = client.scrub(urlsplit(url).netloc)[:200]
            raise MailError(
                f"The {name} server names your account at {shown}. If you trust it, "
                f"enter that address as the {name} URL."
            )
        client.vet(url, who=f"The {name} {what} server")
        client.extend_scope([url])
        return url
    raise failure


def _principal(
    client: WebClient, principal: str, protocol: _Protocol, *, home: bool = True
) -> tuple[str, frozenset[str]]:
    """The home (from the principal's home set; "" when `home` is False) and
    the calendar user addresses."""
    name = protocol.name
    calendar = protocol is _PROTOCOLS["calendar"]
    if not home and not calendar:
        return "", frozenset()
    props = [protocol.home_set] if home else []
    if calendar:
        props.append(_ADDRESSES)
    answered, response = _first(client, principal, _propfind_body(*props), name)
    addresses = _addresses(response.props.get(_ADDRESSES))
    if not home:
        return "", addresses
    found = _named(client, answered, response.props.get(protocol.home_set), name, "home")
    if not found:
        what = "calendar home" if calendar else "address book home"
        raise MailError(f"The {name} server names no {what} for this account.")
    return _collection_url(found), addresses


def _addresses(prop: ET.Element | None) -> frozenset[str]:
    found: set[str] = set()
    for href in prop.findall(f"{{{DAV}}}href") if prop is not None else ():
        text = (href.text or "").strip()
        if text[:7].lower() != "mailto:":
            continue
        # Checked before lower-casing: some non-ASCII letters (the Kelvin
        # sign) lower-case to ASCII ones.
        address = unquote(text[7:]).strip()
        if is_plain_address(address):
            found.add(address.lower())
    return frozenset(found)


def _is_kind(response: DavResponse, protocol: _Protocol) -> bool:
    kinds = response.props.get(_RESOURCETYPE)
    return kinds is not None and kinds.find(protocol.collection) is not None


def _collection(response: DavResponse, kind: Kind) -> Collection:
    href = _collection_url(response.href)
    name = text_clean.line(response.text(_DISPLAYNAME), MAX_NAME)
    if not name:
        name = text_clean.line(
            unquote(urlsplit(href).path.rstrip("/").rsplit("/", 1)[-1]), MAX_NAME
        )
    privileges = response.props.get(_PRIVILEGES)
    writable = privileges is not None and any(
        privileges.find(f"{{{DAV}}}privilege/{{{DAV}}}{p}") is not None
        for p in ("write", "write-content", "all")
    )
    components: frozenset[str] = frozenset()
    if kind == "calendar":
        supported = response.props.get(_COMPONENTS)
        if supported is None:
            components = _ALL_COMPONENTS
        else:
            components = frozenset(
                c.get("name", "").upper()
                for c in supported.findall(f"{{{CALDAV}}}comp")
                if _COMPONENT.fullmatch(c.get("name", "").upper())
            )
    color = response.text(_COLOR_PROP)
    return Collection(
        href=href,
        name=name,
        kind=kind,
        writable=writable,
        components=components,
        color=color if COLOR.fullmatch(color) else "",
    )


def _auto_schedule(client: WebClient, url: str, kind: Kind) -> bool:
    """Whether the `DAV:` header of `url` names calendar-auto-schedule."""
    if kind != "calendar":
        return False
    response = client.request("OPTIONS", url, max_bytes=MAX_SMALL_ANSWER)
    if not 200 <= response.status < 300:
        return False
    tokens = {t.strip().lower() for t in response.headers.get("dav", "").split(",")}
    return "calendar-auto-schedule" in tokens


# --- scoping -------------------------------------------------------------------


def _collection_url(url: str) -> str:
    url = https_url(url)
    return url if url.endswith("/") else url + "/"


def _segments(path: str) -> list[str] | None:
    """The decoded segments of `path`, or None when it is not plain: a
    segment starting with "." (dot segments and `..;` tricks), an empty one
    (but a trailing slash), an encoded slash or backslash, a ";" (path
    parameters some servers strip), a "%" left after decoding, or a character
    that is not printable (controls, hidden and directional characters).

    A name with a literal "%" (sent as `%25`) is therefore not supported: it
    is refused like a double-encoded slash, which it cannot be told from."""
    if not path.startswith("/"):
        return None
    raw = path[1:].split("/")
    if raw and raw[-1] == "":
        raw.pop()
    out: list[str] = []
    for segment in raw:
        try:
            decoded = unquote(segment, errors="strict")
        except UnicodeDecodeError:
            return None
        if (
            not decoded
            or decoded.startswith(".")
            or any(c in decoded for c in "/\\%;")
            or not decoded.isprintable()
        ):
            return None
        out.append(decoded)
    return out


def _place(url: str) -> tuple[str, list[str]] | None:
    """The origin and path segments of the https `url`; None when it has a
    query or a path that is not plain."""
    parts = urlsplit(url)
    if parts.query:
        return None
    segments = _segments(parts.path or "/")
    return None if segments is None else (parts.netloc, segments)


def _child_of(parent: str, href: str) -> bool:
    """Whether `href` is one segment directly inside the collection `parent`."""
    outer, inner = _place(https_url(parent)), _place(https_url(href))
    return (
        outer is not None
        and inner is not None
        and inner[0] == outer[0]
        and inner[1][:-1] == outer[1]
        and len(inner[1]) == len(outer[1]) + 1
    )


_ESCAPE = re.compile(r"%([0-9A-Fa-f]{2})")
_UNRESERVED = frozenset("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-._~")


def canonical(url: str) -> str:
    """`url` in the one form member ids (events, contacts) are issued in:
    `https_url`'s, with percent-escapes of unreserved characters decoded and
    the others in upper case (RFC 3986 §6.2.2). Ids are compared, and core keys its
    once-per-record guard on them, in this form only."""

    def one(match: re.Match[str]) -> str:
        char = chr(int(match.group(1), 16))
        return char if char in _UNRESERVED else "%" + match.group(1).upper()

    parts = urlsplit(https_url(url))
    return urlunsplit((parts.scheme, parts.netloc, _ESCAPE.sub(one, parts.path), parts.query, ""))


def resolve_member(home: DavHome, href: str) -> tuple[Collection, str]:
    """The collection `href` (an absolute https URL, as the tools give out)
    is directly inside, and `href` normalised. Refuses the collection itself,
    anything nested deeper, another origin and any path trick. Every id a
    tool is given goes through here before `put`, `propfind` or `report`."""
    failure = MailError("That id is not in one of your calendars or address books.")
    try:
        url = https_url(href) if isinstance(href, str) and href else ""
    except MailError:
        url = ""
    if not url or url.endswith("/") or _place(url) is None:
        raise failure
    for collection in home.collections:
        if _child_of(collection.href, url):
            return collection, url
    raise failure


def resolve_issued(home: DavHome, href: str) -> tuple[Collection, str]:
    """`resolve_member` for an id the tools issued: refused unless `href` is
    already in `canonical` form and `resolve_member` leaves it unchanged, so
    one resource has exactly one id."""
    failure = MailError("That id is not in one of your calendars or address books.")
    try:
        issued = isinstance(href, str) and canonical(href) == href
    except MailError:
        issued = False
    if not issued:
        raise failure
    collection, url = resolve_member(home, href)
    if url != href:
        raise failure
    return collection, url


# --- "Save & test" ------------------------------------------------------------

#: The longest check label (core cuts there too, `CHECK_LABEL_MAX`).
MAX_LABEL = 80
#: The longest host a label names before it is shortened.
MAX_LABEL_HOST = 40
#: The room the mail part ("IMAP …") always keeps.
MIN_LABEL_MAIL = 6
_SEPARATOR = " · "
_ELLIPSIS = "…"
_STATUS_IN_ERROR = re.compile(r"\(HTTP (\d{3})\)")
_WORD = {"calendar": "calendar", "addressbook": "contacts"}


def lower_first(text: str) -> str:
    """`text` with its first word lower-cased, when it is an ordinary word
    ("The server ...", "Another server ..."), not a name such as CalDAV."""
    word = text.split(" ", 1)[0]
    if word[:1].isupper() and word[1:] == word[1:].lower():
        return text[:1].lower() + text[1:]
    return text


def _shorten(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    return text[: max(limit - 1, 0)] + _ELLIPSIS


def check(account: Account, kind: Kind, guard: Guard | None) -> str:
    """For "Save & test", once the mail part passed: sign in to the login's
    CalDAV (`kind` "calendar") or CardDAV server and find the account's
    calendars or address books, with the same discovery and credential rules
    as the tools. At least one calendar that holds events (or one address
    book) must be there. Returns the host the home is on (iCloud's
    partition host, say, rather than the URL entered), with `:port` when
    its port differs from the URL entered.

    Raises `MailError` worded "Mail signs in, but calendar: ..." (or
    "... contacts: ..."), with the reason of the failure underneath, and
    never with the server's own text: a failed request is named by its
    status only."""
    protocol = _PROTOCOLS[kind]
    entered = account.caldav_url if kind == "calendar" else account.carddav_url
    try:
        client = client_for(account, kind, guard)
        home = discover(client, entered, kind)
        if kind == "calendar":
            found = any("VEVENT" in c.components for c in home.collections)
            missing = f"no calendar found on the {protocol.name} server."
        else:
            found = any(c.kind == "addressbook" for c in home.collections)
            missing = f"no address book found on the {protocol.name} server."
        if not found:
            raise MailError(missing)
        host = scope_host(home.home)
        port = urlsplit(home.home).port or 443
        moved_port = port != (urlsplit(https_url(entered)).port or 443)
    except MailError as exc:
        status = _STATUS_IN_ERROR.search(str(exc))
        text = (
            f"the {protocol.name} server answered HTTP {status.group(1)}."
            if status
            else lower_first(str(exc))
        )
        failure = MailError(f"Mail signs in, but {_WORD[kind]}: {text}", reason=exc.reason)
    else:
        return f"{host}:{port}" if moved_port else host
    raise failure from None


def fit_label(mail: str, dav_parts: Sequence[tuple[str, str]], other_parts: Sequence[str]) -> str:
    """The check label: `mail`, then each `(protocol, host)` as
    `CalDAV at host`, then `other_parts`, joined by " · ", at most
    `MAX_LABEL` characters. The parts stay whole. A host is shortened with
    an ellipsis only when it is longer than `MAX_LABEL_HOST` or than its
    share of the room (a shorter host leaves its unused share to the
    other); the mail part gets what is left, at least `MIN_LABEL_MAIL`."""
    fixed = (
        sum(len(f"{name} at ") for name, _ in dav_parts)
        + sum(len(part) for part in other_parts)
        + len(_SEPARATOR) * (len(dav_parts) + len(other_parts))
        + MIN_LABEL_MAIL
    )
    budget = MAX_LABEL - fixed
    allotted: dict[int, int] = {}
    order = sorted(range(len(dav_parts)), key=lambda i: len(dav_parts[i][1]))
    for left, index in zip(range(len(order), 0, -1), order, strict=True):
        share = min(len(dav_parts[index][1]), MAX_LABEL_HOST, max(budget // left, 1))
        allotted[index] = share
        budget -= share
    parts = [
        f"{name} at {_shorten(host, allotted[i])}" for i, (name, host) in enumerate(dav_parts)
    ] + list(other_parts)
    room = MAX_LABEL - len(_SEPARATOR.join(parts)) - (len(_SEPARATOR) if parts else 0)
    return _SEPARATOR.join([_shorten(mail, max(room, len(_ELLIPSIS))), *parts])[:MAX_LABEL]


def check_label(
    mail: str,
    account: Account,
    guard: Guard | None,
    *,
    jmap_calendars: bool = False,
    jmap_contacts: bool = False,
) -> str:
    """The "Save & test" label after the mail part (`mail`, "IMAP at host")
    passed: each CalDAV/CardDAV URL of the login is checked (`check`) and
    named by where its home is; without one, the JMAP server's own calendars
    or contacts are named when it offers them. A URL the person entered wins
    over JMAP, as in `calendar.backend_for` and `contacts.backend_for`."""
    dav_parts: list[tuple[str, str]] = []
    other: list[str] = []
    if account.caldav_url:
        dav_parts.append(("CalDAV", check(account, "calendar", guard)))
    elif jmap_calendars:
        other.append("calendars (JMAP)")
    if account.carddav_url:
        dav_parts.append(("CardDAV", check(account, "addressbook", guard)))
    elif jmap_contacts:
        other.append("contacts (JMAP)")
    return fit_label(mail, dav_parts, other)

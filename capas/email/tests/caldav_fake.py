"""A small CalDAV server on conftest's `FakeHttps`, for the calendar tool
tests: discovery (principal, home, collections), `calendar-query` and
`calendar-multiget` REPORTs, and conditional PUT with ETags. Every request
is recorded on the `FakeHttps`."""

from __future__ import annotations

import base64
import re
from collections.abc import Callable
from typing import Any
from urllib.parse import unquote

PASSWORD = "Cal-s3cret_pw"
USER = "alice"
ADDRESS = "alice@example.test"
BASIC = "Basic " + base64.b64encode(f"{USER}:{PASSWORD}".encode()).decode()

ROOT = "/dav/"
PRINCIPAL = "/dav/principals/alice/"
HOME = "/dav/cal/alice/"
PERSONAL = HOME + "personal/"
SHARED = HOME + "shared/"
TASKS = HOME + "tasks/"

NS = 'xmlns:d="DAV:" xmlns:c="urn:ietf:params:xml:ns:caldav"'
CALENDAR = "<d:resourcetype><d:collection/><c:calendar/></d:resourcetype>"
WRITE = (
    "<d:current-user-privilege-set><d:privilege><d:read/></d:privilege>"
    "<d:privilege><d:write/></d:privilege></d:current-user-privilege-set>"
)
READ_ONLY = (
    "<d:current-user-privilege-set><d:privilege><d:read/></d:privilege>"
    "</d:current-user-privilege-set>"
)


def components(*names: str) -> str:
    inner = "".join(f'<c:comp name="{n}"/>' for n in names)
    return f"<c:supported-calendar-component-set>{inner}</c:supported-calendar-component-set>"


def multistatus(*responses: str) -> bytes:
    return (
        f'<?xml version="1.0" encoding="utf-8"?><d:multistatus {NS}>'
        + "".join(responses)
        + "</d:multistatus>"
    ).encode()


def response(href: str, props: str) -> str:
    return (
        f"<d:response><d:href>{href}</d:href><d:propstat><d:prop>{props}</d:prop>"
        "<d:status>HTTP/1.1 200 OK</d:status></d:propstat></d:response>"
    )


def missing(href: str) -> str:
    return (
        f"<d:response><d:href>{href}</d:href>"
        "<d:status>HTTP/1.1 404 Not Found</d:status></d:response>"
    )


def escape(text: str) -> str:
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def ics(*lines: str) -> bytes:
    return ("\r\n".join(lines) + "\r\n").encode()


def vevent(
    uid: str,
    start: str,
    end: str,
    summary: str = "Planning",
    *extra: str,
) -> list[str]:
    return [
        "BEGIN:VEVENT",
        f"UID:{uid}",
        "DTSTAMP:20261201T100000Z",
        f"DTSTART{start}",
        f"DTEND{end}",
        f"SUMMARY:{summary}",
        *extra,
        "END:VEVENT",
    ]


def calendar_object(*events: list[str], extra: tuple[str, ...] = ()) -> bytes:
    lines = ["BEGIN:VCALENDAR", "VERSION:2.0", "PRODID:-//test//fake//EN", *extra]
    for one in events:
        lines += one
    return ics(*lines, "END:VCALENDAR")


class FakeCalDav:
    """alice's CalDAV account: `personal/` (VEVENT, writable), `shared/`
    (VEVENT, read-only) and `tasks/` (VTODO only). `objects` maps a path to
    `(etag, data)`; `query_answer` overrides what a calendar-query returns
    for a path (an expanded answer, say)."""

    def __init__(self, server: Any, *, auto_schedule: bool = True) -> None:
        self.server = server
        self.auto_schedule = auto_schedule
        #: The display name of `personal/`.
        self.personal_name = "Personal"
        self.objects: dict[str, tuple[str, bytes]] = {}
        self.query_answer: dict[str, bytes] = {}
        self.send_etag = True
        #: When set, reads report this ETag instead of the stored one (the
        #: event changed after it was read).
        self.stale_etag = ""
        #: After this many multiget REPORTs, the objects they read change
        #: (a new ETag): a change between two reads. 0: never.
        self.bump_after_reads = 0
        self._multigets = 0
        self.addresses = [f"mailto:{ADDRESS}"]
        self._counter = 0
        fake = self

        class Routes(dict[str, Callable[[Any, Any], None]]):
            def get(self, key: str, default: Any = None) -> Any:  # type: ignore[override]
                if key in self:
                    return self[key]
                if key.startswith((PERSONAL, SHARED, TASKS)) and not key.endswith("/"):
                    return fake._object
                return default

        server.routes = Routes(
            {
                ROOT: self._authed(self._root),
                PRINCIPAL: self._authed(self._principal),
                HOME: self._authed(self._home),
                PERSONAL: self._authed(self._collection),
                SHARED: self._authed(self._collection),
                TASKS: self._authed(self._collection),
            }
        )

    # --- helpers for tests ---------------------------------------------------------

    def url(self, path: str = ROOT) -> str:
        return str(self.server.url(path))

    def add(self, path: str, data: bytes) -> str:
        self._counter += 1
        etag = f'"v{self._counter}"'
        self.objects[path] = (etag, data)
        return etag

    def requests(self, method: str) -> list[Any]:
        return [r for r in self.server.requests if r.method == method]

    # --- routes ------------------------------------------------------------------

    def _authed(self, route: Callable[[Any, Any], None]) -> Callable[[Any, Any], None]:
        def wrapped(handler: Any, request: Any) -> None:
            if request.headers.get("authorization") != BASIC:
                handler.reply(401, b"", {"WWW-Authenticate": 'Basic realm="dav"'})
            else:
                route(handler, request)

        return wrapped

    @staticmethod
    def _xml(handler: Any, body: bytes) -> None:
        handler.reply(207, body, {"Content-Type": "application/xml; charset=utf-8"})

    def _root(self, handler: Any, request: Any) -> None:
        principal = (
            f"<d:current-user-principal><d:href>{PRINCIPAL}</d:href></d:current-user-principal>"
        )
        self._xml(handler, multistatus(response(ROOT, principal)))

    def _principal(self, handler: Any, request: Any) -> None:
        addresses = "".join(f"<d:href>{a}</d:href>" for a in self.addresses)
        props = (
            f"<c:calendar-home-set><d:href>{HOME}</d:href></c:calendar-home-set>"
            f"<c:calendar-user-address-set>{addresses}</c:calendar-user-address-set>"
        )
        self._xml(handler, multistatus(response(PRINCIPAL, props)))

    def _home(self, handler: Any, request: Any) -> None:
        if request.method == "OPTIONS":
            dav = "1, 3, calendar-access" + (
                ", calendar-auto-schedule" if self.auto_schedule else ""
            )
            handler.reply(200, b"", {"DAV": dav})
            return
        self._xml(
            handler,
            multistatus(
                response(HOME, "<d:resourcetype><d:collection/></d:resourcetype>"),
                response(
                    PERSONAL,
                    CALENDAR
                    + f"<d:displayname>{self.personal_name}</d:displayname>"
                    + components("VEVENT")
                    + WRITE,
                ),
                response(
                    SHARED,
                    CALENDAR
                    + "<d:displayname>Team</d:displayname>"
                    + components("VEVENT")
                    + READ_ONLY,
                ),
                response(
                    TASKS,
                    CALENDAR + "<d:displayname>Tasks</d:displayname>" + components("VTODO") + WRITE,
                ),
            ),
        )

    def _found(self, path: str, data: bytes) -> str:
        etag = self.objects[path][0] if path in self.objects else '"x"'
        etag = self.stale_etag or etag
        props = (
            f"<d:getetag>{escape(etag)}</d:getetag>"
            f"<c:calendar-data>{escape(data.decode())}</c:calendar-data>"
        )
        return response(path, props)

    def _collection(self, handler: Any, request: Any) -> None:
        if request.method != "REPORT":
            handler.reply(405, b"")
            return
        body = request.body.decode()
        out: list[str] = []
        if "calendar-multiget" in body:
            self._multigets += 1
            expand = "expand" in body
            for href in re.findall(r"<(?:\w+:)?href>([^<]*)</(?:\w+:)?href>", body):
                path = next((p for p in self.objects if unquote(p) == unquote(href)), href)
                if path in self.objects:
                    data = self.objects[path][1]
                    if expand:
                        data = self.query_answer.get(path, data)
                    out.append(self._found(path, data))
                    if self._multigets == self.bump_after_reads:
                        self.add(path, self.objects[path][1])
                else:
                    out.append(missing(path))
        else:
            for path, (_, data) in sorted(self.objects.items()):
                if path.startswith(request.path) and path.count("/") == request.path.count("/"):
                    answer = self.query_answer.get(path, data)
                    if answer:
                        out.append(self._found(path, answer))
            for path, answer in sorted(self.query_answer.items()):
                if path not in self.objects and path.startswith(request.path):
                    out.append(self._found(path, answer))
        self._xml(handler, multistatus(*out))

    def _object(self, handler: Any, request: Any) -> None:
        if request.headers.get("authorization") != BASIC:
            handler.reply(401, b"")
            return
        if request.method != "PUT":
            handler.reply(405, b"")
            return
        path = request.path
        current = self.objects.get(path)
        if request.headers.get("if-none-match") == "*" and current is not None:
            handler.reply(412, b"")
            return
        if_match = request.headers.get("if-match")
        if if_match is not None and (current is None or current[0] != if_match):
            handler.reply(412, b"")
            return
        etag = self.add(path, request.body)
        headers = {"ETag": etag} if self.send_etag else {}
        handler.reply(201 if current is None else 204, b"", headers)


def login(fake: FakeCalDav, **overrides: str) -> dict[str, str]:
    """An IMAP `mail_account` login with this server as its CalDAV URL."""
    values = {
        "incoming_protocol": "imap",
        "incoming_host": "imap.example.test",
        "incoming_port": "993",
        "incoming_security": "ssl",
        "smtp_host": "smtp.example.test",
        "smtp_port": "465",
        "smtp_security": "ssl",
        "username": USER,
        "password": PASSWORD,
        "from_address": ADDRESS,
        "from_name": "Alice",
        "caldav_url": fake.url(),
        "time_zone": "Europe/Berlin",
        "ca_certificate": fake.server.ca_pem,
    }
    values.update(overrides)
    return values


def loopback(host: str) -> list[str]:
    """A guard for the tests: every name is the fake server on loopback."""
    return ["127.0.0.1"]

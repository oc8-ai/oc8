"""Fake contacts servers for the contacts tool tests, built on the existing
fakes:

* `FakeCardDav`: alice's CardDAV account on conftest's `FakeHttps`, with the
  helpers of `caldav_fake` (discovery, `addressbook-query` and
  `addressbook-multiget` REPORTs). A query matches a vCard when one of its
  text-match values occurs, case-insensitively, in its FN, EMAIL, ORG or TEL
  lines. `answer` replaces what a book's REPORT returns, for hostile
  answers.
* `FakeJmapContacts`: `FakeJmap` plus `urn:ietf:params:jmap:contacts`, with
  `AddressBook/get`, `ContactCard/query` (`text`, or an `OR` of `name`,
  `email` and `organization`; `refuse_text` answers `text` with
  `unsupportedFilter`, as a server without full-text search may) and
  `ContactCard/get` (with `properties`).

Every request is recorded on the `FakeHttps`; every JMAP call in `calls`.
"""

from __future__ import annotations

import html
import re
from collections.abc import Callable
from typing import Any
from urllib.parse import unquote

from .caldav_fake import BASIC, PASSWORD, USER, escape, response
from .conftest import FakeHttps, FakeJmap, JmapMethodError

CONTACTS = "urn:ietf:params:jmap:contacts"

ROOT = "/dav/"
PRINCIPAL = "/dav/principals/alice/"
HOME = "/dav/card/alice/"
BOOK = HOME + "contacts/"
WORK = HOME + "work/"

BOOK_TYPE = (
    "<d:resourcetype><d:collection/><card:addressbook/></d:resourcetype>"
    "<d:current-user-privilege-set><d:privilege><d:read/></d:privilege>"
    "</d:current-user-privilege-set>"
)
NS = 'xmlns:d="DAV:" xmlns:card="urn:ietf:params:xml:ns:carddav"'


def vcard(*lines: str, version: str = "4.0") -> bytes:
    return (
        "\r\n".join(["BEGIN:VCARD", f"VERSION:{version}", *lines, "END:VCARD"]) + "\r\n"
    ).encode()


def card_multistatus(*responses: str) -> bytes:
    return (
        f'<?xml version="1.0" encoding="utf-8"?><d:multistatus {NS}>'
        + "".join(responses)
        + "</d:multistatus>"
    ).encode()


def found(path: str, data: bytes, etag: str = '"e1"') -> str:
    props = (
        f"<d:getetag>{escape(etag)}</d:getetag>"
        f"<card:address-data>{escape(data.decode())}</card:address-data>"
    )
    return response(path, props)


class FakeCardDav:
    """alice's CardDAV account: the address books `contacts/` and `work/`.
    `cards` maps a path to its vCard."""

    def __init__(self, server: FakeHttps) -> None:
        self.server = server
        self.cards: dict[str, bytes] = {}
        #: book path -> the raw multistatus its REPORTs answer with instead.
        self.answer: dict[str, bytes] = {}
        #: Answer a query with at most `<card:nresults>` vCards, as RFC 6352
        #: §8.6.1 allows (the default ignores the limit).
        self.honour_limit = False
        #: Book paths whose REPORT answers with more than the 8 MB a
        #: multistatus may have.
        self.oversized: set[str] = set()

        class Routes(dict[str, Callable[[Any, Any], None]]):
            def get(self, key: str, default: Any = None) -> Any:  # type: ignore[override]
                return self[key] if key in self else default

        server.routes = Routes(
            {
                ROOT: self._authed(self._root),
                PRINCIPAL: self._authed(self._principal),
                HOME: self._authed(self._home),
                BOOK: self._authed(self._book),
                WORK: self._authed(self._book),
            }
        )

    def url(self, path: str = ROOT) -> str:
        return str(self.server.url(path))

    def reports(self) -> list[Any]:
        return [r for r in self.server.requests if r.method == "REPORT"]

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
        self._xml(handler, card_multistatus(response(ROOT, principal)))

    def _principal(self, handler: Any, request: Any) -> None:
        props = f"<card:addressbook-home-set><d:href>{HOME}</d:href></card:addressbook-home-set>"
        self._xml(handler, card_multistatus(response(PRINCIPAL, props)))

    def _home(self, handler: Any, request: Any) -> None:
        self._xml(
            handler,
            card_multistatus(
                response(HOME, "<d:resourcetype><d:collection/></d:resourcetype>"),
                response(BOOK, BOOK_TYPE + "<d:displayname>Contacts</d:displayname>"),
                response(WORK, BOOK_TYPE + "<d:displayname>Work</d:displayname>"),
            ),
        )

    def _book(self, handler: Any, request: Any) -> None:
        if request.method != "REPORT":
            handler.reply(405, b"")
            return
        if request.path in self.answer:
            self._xml(handler, self.answer[request.path])
            return
        if request.path in self.oversized:
            handler.reply(207, b"x" * (8 * 1024 * 1024 + 1))
            return
        body = request.body.decode()
        out: list[str] = []
        if "addressbook-multiget" in body:
            for href in re.findall(r"<(?:\w+:)?href>([^<]*)</(?:\w+:)?href>", body):
                path = next((p for p in self.cards if unquote(p) == unquote(href)), href)
                if path in self.cards:
                    out.append(found(path, self.cards[path]))
                else:
                    out.append(
                        f"<d:response><d:href>{path}</d:href>"
                        "<d:status>HTTP/1.1 404 Not Found</d:status></d:response>"
                    )
        else:
            needles = [
                html.unescape(n).casefold()
                for n in re.findall(r"<(?:\w+:)?text-match[^>]*>([^<]*)</", body)
            ]
            for path, data in sorted(self.cards.items()):
                if not path.startswith(request.path) or path.count("/") != request.path.count("/"):
                    continue
                lines = [
                    line.casefold()
                    for line in data.decode().split("\r\n")
                    if re.match(r"(?i)(?:[a-z0-9-]+\.)?(FN|EMAIL|ORG|TEL)[;:]", line)
                ]
                if any(n in line.split(":", 1)[-1] for n in needles for line in lines):
                    out.append(found(path, data))
            limit = re.search(r"<(?:\w+:)?nresults>([0-9]+)</", body)
            if self.honour_limit and limit:
                out = out[: int(limit.group(1))]
        self._xml(handler, card_multistatus(*out))


def card_login(fake: FakeCardDav, **overrides: str) -> dict[str, str]:
    """An IMAP `mail_account` login with this server as its CardDAV URL."""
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
        "from_address": "alice@example.test",
        "carddav_url": fake.url(),
        "ca_certificate": fake.server.ca_pem,
    }
    values.update(overrides)
    return values


# --- JMAP Contacts ------------------------------------------------------------------


def card(card_id: str, **fields: Any) -> dict[str, Any]:
    """A JSContact card (RFC 9553) in the book `AB1`."""
    return {"id": card_id, "@type": "Card", "addressBookIds": {"AB1": True}, **fields}


class FakeJmapContacts(FakeJmap):
    """A JMAP server with mail and contacts; `cards` maps an id to its card."""

    def __init__(self, server: FakeHttps) -> None:
        super().__init__(server)
        self.session["capabilities"][CONTACTS] = {}
        self.session["accounts"]["A1"]["accountCapabilities"][CONTACTS] = {
            "maxAddressBooksPerCard": None,
            "mayCreateAddressBook": True,
        }
        self.session["primaryAccounts"][CONTACTS] = "A1"
        self.books = [{"id": "AB1", "name": "Personal", "isDefault": True}]
        self.cards: dict[str, dict[str, Any]] = {}
        self.refuse_text = False

    def _AddressBook_get(self, args: dict[str, Any]) -> dict[str, Any]:
        return {"accountId": "A1", "state": "ab1", "list": self.books, "notFound": []}

    @staticmethod
    def _text_of(value: Any) -> str:
        if isinstance(value, dict):
            return " ".join(FakeJmapContacts._text_of(v) for v in value.values())
        if isinstance(value, list):
            return " ".join(FakeJmapContacts._text_of(v) for v in value)
        return str(value) if isinstance(value, str) else ""

    def _matches(self, one: dict[str, Any], condition: dict[str, Any]) -> bool:
        if "operator" in condition:
            results = [self._matches(one, c) for c in condition["conditions"]]
            return any(results) if condition["operator"] == "OR" else all(results)
        for key, needle in condition.items():
            where = {
                "text": one,
                "name": one.get("name"),
                "email": one.get("emails"),
                "organization": one.get("organizations"),
            }
            if key not in where:
                raise JmapMethodError("unsupportedFilter")
            if key == "text" and self.refuse_text:
                raise JmapMethodError("unsupportedFilter")
            if needle.casefold() not in self._text_of(where[key]).casefold():
                return False
        return True

    def _ContactCard_query(self, args: dict[str, Any]) -> dict[str, Any]:
        condition = args.get("filter") or {}
        ids = [i for i, c in sorted(self.cards.items()) if self._matches(c, condition)]
        total = len(ids)
        if args.get("limit") is not None:
            ids = ids[: args["limit"]]
        return {"accountId": "A1", "queryState": "q1", "ids": ids, "position": 0, "total": total}

    def _ContactCard_get(self, args: dict[str, Any]) -> dict[str, Any]:
        props = args.get("properties")
        found_cards, missing = [], []
        for card_id in args.get("ids") or []:
            if card_id in self.cards:
                one = self.cards[card_id]
                found_cards.append(
                    {k: v for k, v in one.items() if props is None or k in props or k == "id"}
                )
            else:
                missing.append(card_id)
        return {"accountId": "A1", "state": "c1", "list": found_cards, "notFound": missing}

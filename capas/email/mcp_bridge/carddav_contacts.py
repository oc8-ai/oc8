"""Contacts over CardDAV (RFC 6352): the `ContactsBackend` for a login with
a CardDAV URL.

* **Scoping.** Only the address books of the account's own home are read
  (`dav.discover`). A contact id is the absolute URL of its vCard, issued
  in `dav.canonical` form; every id a call is given goes through
  `dav.resolve_issued` before any request touches it, and an answer whose
  href is not directly inside the address book asked is skipped.
* **Search.** One `addressbook-query` REPORT per address book, matching the
  query anywhere in FN, EMAIL, ORG or TEL (`anyof`, `i;unicode-casemap`,
  `contains`). `address-data` asks only for the properties shown, so a
  server that honours it sends no PHOTO.
* **Big cards.** Whatever the server sends, a binary property (PHOTO,
  LOGO, SOUND, KEY) is cut out of the vCard text line by line before the
  vCard is parsed, and what is left must be at most `dav.MAX_OBJECT_BYTES`
  (1 MB): a 5 MB photo is dropped, never parsed.
* **Read-only.** Nothing here writes.

One backend serves one tool call: it discovers the home once, and keeps its
`WebClient` only for that call.
"""

from __future__ import annotations

import re
from urllib.parse import urlsplit
from xml.sax.saxutils import escape

from . import dav, ical
from .contacts_shared import (
    NOT_A_CONTACT,
    NOT_FOUND,
    Contact,
    contact,
    line,
    more_note,
    unreadable_note,
)
from .dav import CARDDAV, Collection, DavHome, DavResponse
from .mailbox import Account, Guard, MailError
from .webclient import TooLarge, WebClient

_ADDRESS_DATA = f"{{{CARDDAV}}}address-data"
#: The properties a search matches the query in.
SEARCHED = ("FN", "EMAIL", "ORG", "TEL")
#: The properties asked for in `address-data`: those shown, no PHOTO.
ASKED = ("VERSION", "UID", "FN", "N", "EMAIL", "TEL", "ORG", "TITLE", "ADR", "NOTE")
#: A content line of a binary property, with or without a vCard group.
_BINARY = re.compile(rb"(?i)(?:[a-z0-9-]+\.)?(?:PHOTO|LOGO|SOUND|KEY)[;:]")
_SCHEME = re.compile(r"(?i)^\s*(?:mailto|tel):")
_TOO_MUCH = "answered too much; narrow the query."
_XML_BAD = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\ufffe\uffff]")
_HEAD = (
    '<?xml version="1.0" encoding="utf-8"?>'
    '<card:{report} xmlns:d="DAV:" xmlns:card="urn:ietf:params:xml:ns:carddav">'
)


def _address_data() -> str:
    asked = "".join(f'<card:prop name="{name}"/>' for name in ASKED)
    return f"<d:prop><d:getetag/><card:address-data>{asked}</card:address-data></d:prop>"


def query_body(query: str, limit: int) -> bytes:
    """An `addressbook-query` for vCards with `query` in any of `SEARCHED`,
    at most `limit` of them."""
    text = escape(_XML_BAD.sub("", query))
    filters = "".join(
        f'<card:prop-filter name="{name}"><card:text-match collation="i;unicode-casemap" '
        f'match-type="contains">{text}</card:text-match></card:prop-filter>'
        for name in SEARCHED
    )
    return (
        _HEAD.format(report="addressbook-query")
        + _address_data()
        + f'<card:filter test="anyof">{filters}</card:filter>'
        + f"<card:limit><card:nresults>{limit}</card:nresults></card:limit>"
        + "</card:addressbook-query>"
    ).encode()


def multiget_body(path: str) -> bytes:
    """An `addressbook-multiget` of the one vCard at `path`."""
    return (
        _HEAD.format(report="addressbook-multiget")
        + _address_data()
        + f"<d:href>{escape(path)}</d:href>"
        + "</card:addressbook-multiget>"
    ).encode()


def strip_binary(data: bytes) -> bytes:
    """`data` without its binary properties (PHOTO, LOGO, SOUND, KEY) and
    their folded continuation lines; one pass, without parsing."""
    out: list[bytes] = []
    skipping = False
    for raw in data.split(b"\n"):
        if raw[:1] in (b" ", b"\t"):
            if not skipping:
                out.append(raw)
            continue
        skipping = _BINARY.match(raw) is not None
        if not skipping:
            out.append(raw)
    return b"\n".join(out)


class CardDavContacts:
    """A login's address books on its CardDAV server."""

    def __init__(self, account: Account, guard: Guard | None) -> None:
        self.account = account
        self.guard = guard
        self._opened: tuple[WebClient, DavHome] | None = None

    def _open(self) -> tuple[WebClient, DavHome]:
        if self._opened is None:
            client = dav.client_for(self.account, "addressbook", self.guard)
            home = dav.discover(client, self.account.carddav_url, "addressbook")
            self._opened = (client, home)
        return self._opened

    @staticmethod
    def _books(home: DavHome) -> list[Collection]:
        return [c for c in home.collections if c.kind == "addressbook"]

    def search(self, query: str, limit: int) -> tuple[list[Contact], list[str]]:
        client, home = self._open()
        body = query_body(query, limit + 1)
        found: dict[str, Contact] = {}
        unreadable = 0
        cut = False
        notes: list[str] = []
        books = self._books(home)
        too_big = 0
        for book in books:
            try:
                responses = dav.report(client, book.href, body)
            except TooLarge:
                # One huge book must not hide the others' matches.
                too_big += 1
                notes.append(f"Address book {line(book.name, 80) or 'without a name'} {_TOO_MUCH}")
                continue
            answered = 0
            for response in responses:
                url = _member(home, book, response)
                if url is None:
                    continue
                answered += 1
                try:
                    found.setdefault(url, _contact(url, response))
                except MailError:
                    unreadable += 1
            cut = cut or answered > limit
        if books and too_big == len(books):
            raise MailError(f"Every address book {_TOO_MUCH}")
        contacts = sorted(found.values(), key=lambda c: (c.name.casefold(), c.id))
        if unreadable:
            notes.append(unreadable_note(unreadable))
        if len(contacts) > limit:
            notes.append(more_note(len(contacts) - limit, exact=not cut))
            contacts = contacts[:limit]
        return contacts, notes

    def contact(self, contact_id: str) -> Contact:
        client, home = self._open()
        try:
            located: tuple[Collection, str] | None = dav.resolve_issued(home, contact_id)
        except MailError:
            located = None
        if located is None or located[0].kind != "addressbook":
            raise MailError(NOT_A_CONTACT)
        book, url = located
        match: DavResponse | None = None
        for response in dav.report(client, book.href, multiget_body(urlsplit(url).path)):
            if dav.same_resource(response.href, url):
                match = response
        if match is None or match.status != 200 or not match.text(_ADDRESS_DATA):
            raise MailError(NOT_FOUND)
        return _contact(url, match)


def _member(home: DavHome, book: Collection, response: DavResponse) -> str | None:
    """The canonical id of an answer that is a vCard directly inside `book`;
    None for anything else (the book itself, another book, a status)."""
    if response.status != 200:
        return None
    try:
        collection, url = dav.resolve_member(home, response.href)
        return dav.canonical(url) if collection == book else None
    except MailError:
        return None


def _parse(response: DavResponse) -> ical.Component:
    data = strip_binary(response.text(_ADDRESS_DATA).encode("utf-8", "replace"))
    root = ical.parse(data, max_bytes=dav.MAX_OBJECT_BYTES)
    if root.name != "VCARD":
        raise MailError("That is not a vCard.")
    return root


def _texts(card: ical.Component, name: str) -> list[str]:
    return [ical.text_value(p) for p in card.find(name)]


def _joined(prop: ical.Prop | None, order: tuple[int, ...] | None = None) -> str:
    """A structured value (N, ORG, ADR), its non-empty parts joined."""
    if prop is None:
        return ""
    parts = ical.text_parts(prop)
    if order is not None:
        parts = [parts[i] for i in order if i < len(parts)]
    words = [" ".join(p.split()) for p in parts]
    return ", ".join(w for w in words if w) if order is None else " ".join(w for w in words if w)


def _contact(url: str, response: DavResponse) -> Contact:
    card = _parse(response)
    name = next((n for n in _texts(card, "FN") if n.strip()), "")
    if not name:
        # N is family;given;additional;prefix;suffix.
        name = _joined(card.first("N"), (3, 1, 2, 0, 4))
    return contact(
        url,
        name=name,
        emails=(_SCHEME.sub("", e, count=1).strip() for e in _texts(card, "EMAIL")),
        phones=(_SCHEME.sub("", t, count=1).strip() for t in _texts(card, "TEL")),
        organization=_joined(card.first("ORG")),
        title=next((t for t in _texts(card, "TITLE") if t.strip()), ""),
        addresses=(_joined(a) for a in card.find("ADR")),
        note="\n\n".join(n for n in _texts(card, "NOTE") if n.strip()),
    )

"""Contacts over JMAP Contacts (RFC 9610, cards in JSContact, RFC 9553): the
`ContactsBackend` of a JMAP login whose server advertises
`urn:ietf:params:jmap:contacts`, when the login names no CardDAV URL.

* **Ids.** A contact id is the server's JMAP `Id` (letters, digits, `-` and
  `_`) in the account the session names for contacts, and nothing else: any
  other id is refused before a request. A card the server answers for
  another id than the one asked for is not used.
* **Search.** `ContactCard/query` with the filter `{"text": query}`. A
  server that refuses it (`unsupportedFilter`) is asked again with an `OR`
  of `name`, `email` and `organization`. Then `ContactCard/get` of the ids,
  in the same request, with only the properties shown: never `media`, so
  no photo is ever read.
* **Read-only.** Nothing here writes.

One backend serves one tool call, with the call's `WebClient` and session.
"""

from __future__ import annotations

import re
from collections.abc import Iterator, Mapping
from typing import Any

from . import jmap
from .contacts_shared import NOT_A_CONTACT, NOT_FOUND, Contact, contact, more_note
from .jmap import CONTACTS, CORE, MethodError, Session
from .mailbox import Account, Guard, MailError
from .webclient import WebClient

USING = [CORE, CONTACTS]
#: A JMAP `Id` (RFC 8620 §1.2).
_ID = re.compile(r"[A-Za-z0-9_-]{1,255}")
#: What is read of a card; not `media` (photos, logos, sounds).
PROPERTIES = [
    "id",
    "addressBookIds",
    "name",
    "emails",
    "phones",
    "organizations",
    "titles",
    "addresses",
    "notes",
]
#: The conditions a search falls back to when `text` is refused.
FALLBACK = ("name", "email", "organization")


def for_account(account: Account, guard: Guard | None) -> JmapContacts | None:
    """The JMAP contacts of this login, or None when its server offers none."""
    client = jmap.client_for(account, guard)
    session = jmap.discover_session(account, client)
    account_id = session.account_for(CONTACTS)
    if CONTACTS not in session.capabilities or account_id is None:
        return None
    offered = session.accounts.get(account_id, {}).get("accountCapabilities")
    if not isinstance(offered, Mapping) or not isinstance(offered.get(CONTACTS), Mapping):
        return None
    return JmapContacts(client, session, account_id)


class JmapContacts:
    """A login's contacts on its JMAP server."""

    def __init__(self, client: WebClient, session: Session, account_id: str) -> None:
        self.client = client
        self.session = session
        self.account_id = account_id

    def _query_and_get(self, condition: dict[str, Any], limit: int) -> tuple[dict[str, Any], ...]:
        calls: list[tuple[str, dict[str, Any]]] = [
            (
                "ContactCard/query",
                {
                    "accountId": self.account_id,
                    "filter": condition,
                    "limit": limit,
                    "calculateTotal": True,
                },
            ),
            (
                "ContactCard/get",
                {
                    "accountId": self.account_id,
                    "#ids": {"resultOf": "c0", "name": "ContactCard/query", "path": "/ids"},
                    "properties": PROPERTIES,
                },
            ),
        ]
        answers = dict(jmap.call(self.client, self.session, USING, calls))
        if "ContactCard/query" not in answers or "ContactCard/get" not in answers:
            raise MailError("The JMAP server did not answer the contacts search.")
        return answers["ContactCard/query"], answers["ContactCard/get"]

    def search(self, query: str, limit: int) -> tuple[list[Contact], list[str]]:
        try:
            found, got = self._query_and_get({"text": query}, limit)
        except MethodError as exc:
            if exc.method != "ContactCard/query" or exc.kind != "unsupportedFilter":
                raise
            condition = {"operator": "OR", "conditions": [{key: query} for key in FALLBACK]}
            found, got = self._query_and_get(condition, limit)
        ids = [i for i in found.get("ids") or [] if isinstance(i, str) and _ID.fullmatch(i)]
        cards = {c["id"]: c for c in _cards(got)}
        out = [_contact(cards[i]) for i in ids[:limit] if i in cards]
        notes: list[str] = []
        total = found.get("total")
        if isinstance(total, int) and not isinstance(total, bool) and total > len(out):
            notes.append(more_note(total - len(out)))
        return out, notes

    def contact(self, contact_id: str) -> Contact:
        if not isinstance(contact_id, str) or not _ID.fullmatch(contact_id):
            raise MailError(NOT_A_CONTACT)
        arguments = {"accountId": self.account_id, "ids": [contact_id], "properties": PROPERTIES}
        for name, answer in jmap.call(
            self.client, self.session, USING, [("ContactCard/get", arguments)]
        ):
            if name == "ContactCard/get":
                for card in _cards(answer):
                    if card["id"] == contact_id:
                        return _contact(card)
        raise MailError(NOT_FOUND)


def _cards(answer: Mapping[str, Any]) -> Iterator[dict[str, Any]]:
    for card in answer.get("list") or []:
        if isinstance(card, dict) and isinstance(card.get("id"), str) and _ID.fullmatch(card["id"]):
            yield card


def _map(value: Any) -> list[Mapping[str, Any]]:
    """The objects of a JSContact map (`{"e1": {...}, ...}`), in order."""
    if not isinstance(value, Mapping):
        return []
    return [v for v in value.values() if isinstance(v, Mapping)]


def _components(value: Mapping[str, Any]) -> str:
    """The values of a name's or address's `components`, separators aside,
    joined by spaces."""
    parts = value.get("components")
    if not isinstance(parts, list):
        return ""
    return " ".join(
        p["value"]
        for p in parts
        if isinstance(p, Mapping)
        and isinstance(p.get("value"), str)
        and p.get("kind") != "separator"
        and p["value"].strip()
    )


def _name(card: Mapping[str, Any]) -> str:
    name = card.get("name")
    if not isinstance(name, Mapping):
        return ""
    full = name.get("full")
    if isinstance(full, str) and full.strip():
        return full
    return _components(name)


def _organization(card: Mapping[str, Any]) -> str:
    for org in _map(card.get("organizations")):
        parts = [org.get("name")]
        units = org.get("units")
        if isinstance(units, list):
            parts += [u.get("name") for u in units if isinstance(u, Mapping)]
        text = ", ".join(p for p in parts if isinstance(p, str) and p.strip())
        if text:
            return text
    return ""


def _address(address: Mapping[str, Any]) -> str:
    full = address.get("full")
    if isinstance(full, str) and full.strip():
        return full
    return _components(address)


def _contact(card: Mapping[str, Any]) -> Contact:
    titles = [t.get("name") for t in _map(card.get("titles"))]
    notes = [n.get("note") for n in _map(card.get("notes"))]
    return contact(
        str(card["id"]),
        name=_name(card),
        emails=(e.get("address") for e in _map(card.get("emails"))),
        phones=(p.get("number") for p in _map(card.get("phones"))),
        organization=_organization(card),
        title=next((t for t in titles if isinstance(t, str) and t.strip()), ""),
        addresses=(_address(a) for a in _map(card.get("addresses"))),
        note="\n\n".join(n for n in notes if isinstance(n, str) and n.strip()),
    )

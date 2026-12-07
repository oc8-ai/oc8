"""The contacts tools, independent of the protocol, and read-only: the
`ContactsBackend` each protocol implements (CardDAV in `carddav_contacts`,
JMAP Contacts in `jmap_contacts`), which backend a login uses, and the two
tools' work. The neutral `Contact` and the cleaning of the server's text
are in `contacts_shared`.

**Which backend.** A CardDAV URL the person entered wins; otherwise a JMAP
login whose server advertises `urn:ietf:params:jmap:contacts` uses JMAP
Contacts; otherwise there are no contacts, and the tools say how to set
them up.

**Limits.** At most `MAX_CONTACTS` (50) contacts per search, a query of at
most `MAX_QUERY_CHARS` characters, and a note cut at 2,000 characters.
"""

from __future__ import annotations

from typing import Any, Protocol

from . import carddav_contacts, jmap_contacts
from .contacts_shared import MAX_CONTACTS, Contact, line
from .mailbox import Account, Guard, MailError

__all__ = ["MAX_CONTACTS", "Contact", "ContactsBackend", "backend_for"]

DEFAULT_CONTACTS = 20
MAX_QUERY_CHARS = 200

NO_CONTACTS = (
    "No contacts are set up for this mailbox. Enter the address of the contacts "
    "server in the mailbox's login under CardDAV URL (for example "
    "https://cloud.example.com/remote.php/dav/), then try again."
)


class ContactsBackend(Protocol):
    def search(self, query: str, limit: int) -> tuple[list[Contact], list[str]]:
        """At most `limit` contacts matching `query` by name, e-mail
        address, organization (or phone, where the server matches it),
        sorted by name where the protocol leaves the order open; and notes
        for the model."""
        ...

    def contact(self, contact_id: str) -> Contact:
        """One contact by an id a search issued; `MailError` otherwise."""
        ...


def backend_for(account: Account, guard: Guard | None) -> ContactsBackend:
    """The contacts of this login: CardDAV when a CardDAV URL is set (the
    person typed it, so it wins over a JMAP server's own contacts), else
    JMAP Contacts when the login's JMAP server offers them, else none."""
    if account.carddav_url:
        return carddav_contacts.CardDavContacts(account, guard)
    if account.incoming_protocol == "jmap":
        backend = jmap_contacts.for_account(account, guard)
        if backend is not None:
            return backend
    raise MailError(NO_CONTACTS)


def _limit(value: Any) -> int:
    if value is None or value == "":
        return DEFAULT_CONTACTS
    if isinstance(value, bool) or not isinstance(value, int):
        raise MailError("`limit` must be a number.")
    return max(1, min(value, MAX_CONTACTS))


def _query(value: Any) -> str:
    if value is not None and not isinstance(value, str):
        raise MailError("`query` must be text.")
    if isinstance(value, str) and len(value) > MAX_QUERY_CHARS:
        raise MailError(f"`query` is longer than {MAX_QUERY_CHARS} characters.")
    query = line(value, MAX_QUERY_CHARS)
    if not query:
        raise MailError("`query` is required: a name, an e-mail address or an organization.")
    return query


def search_contacts(
    account: Account, query: Any, *, limit: Any = None, guard: Guard | None = None
) -> dict[str, Any]:
    wanted = _query(query)
    count = _limit(limit)
    found, notes = backend_for(account, guard).search(wanted, count)
    return {
        "query": wanted,
        "contacts": [c.as_result(note=False) for c in found[:count]],
        "notes": notes,
    }


def get_contact(account: Account, contact_id: Any, *, guard: Guard | None = None) -> dict[str, Any]:
    backend = backend_for(account, guard)
    return backend.contact(contact_id).as_result(note=True)

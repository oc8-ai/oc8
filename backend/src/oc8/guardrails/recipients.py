"""A call's recipient domains: the one reader for the domain condition and
the learning signal.

Pure: it reads a call's arguments and nothing else.

A recipient field is a top-level argument whose name, lowercased, is in
`RECIPIENT_PATHS` or contains "recipient" (`toRecipients`, `ccRecipients`).
Its value is a string of comma- or semicolon-separated addresses
(`addresses.parse_addresses`, display names dropped) or a list of such
strings. An empty string or list adds no recipient. The read keeps the
domain of every address, never the address itself.

The read is *unclear* -- doubt, which never loosens -- when oc8 cannot be
sure it saw every recipient as the mailer will deliver it:

- a recipient field holds anything but a string or a list of strings;
- an address does not parse (quoted local part, non-ASCII, a lookalike at
  sign, a one-label domain);
- an address's local part routes beyond its domain or mailbox: a `+tag`
  subaddress, a `%` percent-hack or a `!` bang path;
- a recipient-named key sits *below* the top level (`message.toRecipients`).
  The reader does not interpret nested shapes, and a recipient it cannot
  read must never let a domain condition pass on `to` alone;
- the arguments nest deeper than `_MAX_DEPTH` (the bound `facts` uses), so a
  nested recipient name could hide below what the reader looks at.

A call without any recipient-named key, at the top or nested, has no
recipient read at all (None).
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Final

from oc8.guardrails.addresses import ascii_lower, normalised_address, parse_addresses

#: The argument names that carry recipients (also the instant parser's).
RECIPIENT_PATHS: Final = frozenset({"to", "recipient", "recipients", "email", "cc", "bcc"})
#: The most domains one domain condition may list.
MAX_DOMAINS: Final = 50
#: Local-part characters that can route mail elsewhere: a `+tag` subaddress,
#: a `%` percent-hack (`user%other.host@relay`) and a `!` bang path.
_ROUTING: Final = frozenset("+%!")
#: How deep the reader looks for nested recipient names; mirrors
#: `facts._MAX_DEPTH` (not imported: `facts` reads through this module).
_MAX_DEPTH: Final = 8


def is_recipient_name(name: str) -> bool:
    lowered = name.lower()
    return lowered in RECIPIENT_PATHS or "recipient" in lowered


def canonical_domain(raw: str) -> str | None:
    """`raw` as a bare, comparable domain (one leading `@` and one trailing
    dot dropped, A-Z lowercased), or None when it is not a domain of at
    least two LDH labels."""
    d = ascii_lower(raw.strip()).removeprefix("@").removesuffix(".")
    address = f"x@{d}"
    return d if normalised_address(address) == address else None


@dataclass(frozen=True)
class RecipientRead:
    domains: frozenset[str]
    unclear: bool

    @property
    def clear(self) -> bool:
        """Whether the read names at least one domain and nothing is in doubt."""
        return not self.unclear and bool(self.domains)


def _read_text(text: str, domains: set[str]) -> bool:
    """Add the domains `text` names; False when it is not plainly readable."""
    if not text.strip():
        return True
    found = parse_addresses(text)
    if found is None:
        return False
    clear = True
    for address in found:
        local, _, domain = address.partition("@")
        if _ROUTING.intersection(local):
            clear = False
        domains.add(domain)
    return clear


def _read_value(value: Any, domains: set[str]) -> bool:
    if isinstance(value, str):
        return _read_text(value, domains)
    if isinstance(value, list):
        clear = True
        for item in value:
            if not isinstance(item, str) or not _read_text(item, domains):
                clear = False
        return clear
    return False


def _nested(value: Any, depth: int) -> tuple[bool, bool]:
    """(a recipient name is nested in `value`, `value` nests past the bound)."""
    if not isinstance(value, Mapping | list):
        return False, False
    if depth > _MAX_DEPTH:
        return False, True
    items = value.items() if isinstance(value, Mapping) else ((None, v) for v in value)
    named = too_deep = False
    for key, sub in items:
        if isinstance(key, str) and is_recipient_name(key):
            named = True
        sub_named, sub_deep = _nested(sub, depth + 1)
        named, too_deep = named or sub_named, too_deep or sub_deep
    return named, too_deep


def recipient_read(arguments: Mapping[str, Any]) -> RecipientRead | None:
    """The recipient domains of a call's arguments, or None when no key,
    top-level or nested, names recipients."""
    domains: set[str] = set()
    top = False
    unclear = False
    for key, value in arguments.items():
        if is_recipient_name(str(key)):
            top = True
            if not _read_value(value, domains):
                unclear = True
            continue
        named, too_deep = _nested(value, 1)
        if named or too_deep:
            unclear = True
    if not top and not unclear:
        return None
    return RecipientRead(frozenset(domains), unclear=unclear)

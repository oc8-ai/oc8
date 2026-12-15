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

That reading by name is only a guess at a tool's recipients. A capa declares
them per tool instead (`recipient_fields_spec`: its manifest config's
`recipient_fields`, `{tool: [argument paths]}`, every path that can carry an
address; `[]`: the tool reaches nobody). Given those paths, `recipient_read`
reads exactly them and nothing by name:

- a path is dotted (`message.toRecipients.emailAddress.address`) and maps
  over every list on its way; the value at its end is a string or a list of
  strings, as above. An absent or None path adds no recipient, unless a list
  element lacks it (an element whose address cannot be read is unclear);
  anything else on the way is unclear;
- every other string of the arguments, at any depth, is scanned: one that
  looks like an address (`addresses.looks_like_address`, an `@` or a
  lookalike) makes the read unclear, as does a key that is one. A recipient
  the capa did not declare must never let a domain condition pass. Only a
  string that is itself the value of a free-text name (`FREE_TEXT_NAMES`: body, content, text,
  html, message, subject, note) is skipped: signatures and quoted mail carry
  addresses that are not recipients, and would hold every call. An object or
  a list under such a name is still scanned;
- the arguments nest deeper than `_MAX_DEPTH`: unclear.

A declared read is never None: with no recipient at all it names no domain,
which is not clear either.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Final

from oc8.guardrails.addresses import (
    ascii_lower,
    looks_like_address,
    normalised_address,
    parse_addresses,
)

logger = logging.getLogger(__name__)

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
#: Argument names whose string value is free text, never scanned for an
#: address outside the declared paths (see the module docstring).
FREE_TEXT_NAMES: Final = frozenset(
    {"body", "content", "text", "html", "message", "subject", "note"}
)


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


def recipient_read(
    arguments: Mapping[str, Any], paths: Sequence[str] | None = None
) -> RecipientRead | None:
    """The recipient domains of a call's arguments. With a capa's declared
    `paths` for the tool, exactly those (never None); without, by name, None
    when no key, top-level or nested, names recipients."""
    if paths is not None:
        return _declared_read(arguments, paths)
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


def recipient_fields_spec(config: Mapping[str, Any] | None) -> dict[str, tuple[str, ...]] | None:
    """A capa's declared recipient paths per tool, from its manifest config's
    `recipient_fields`; None when it declares none, or an invalid table
    (logged; every tool is then undeclared, which never loosens)."""
    raw = (config or {}).get("recipient_fields")
    if raw is None:
        return None
    out: dict[str, tuple[str, ...]] = {}
    valid = isinstance(raw, Mapping)
    for tool, paths in raw.items() if isinstance(raw, Mapping) else ():
        if (
            not isinstance(tool, str)
            or not tool
            or not isinstance(paths, list)
            or not all(isinstance(p, str) and p and all(p.split(".")) for p in paths)
        ):
            valid = False
            break
        out[tool] = tuple(paths)
    if not valid:
        logger.warning("guardrails: an invalid recipient_fields table is ignored")
        return None
    return out


def _read_path(
    value: Any, parts: Sequence[str], domains: set[str], *, depth: int, in_list: bool
) -> bool:
    """Add the domains at `parts` below `value`; False when unclear."""
    if depth > _MAX_DEPTH:
        return False
    if value is None:
        return not in_list
    if not parts:
        if in_list and value in ("", []):
            return False
        return _read_value(value, domains)
    if isinstance(value, list):
        return all(
            [_read_path(item, parts, domains, depth=depth + 1, in_list=True) for item in value]
        )
    if isinstance(value, Mapping):
        if parts[0] not in value:
            return not in_list
        return _read_path(value[parts[0]], parts[1:], domains, depth=depth + 1, in_list=in_list)
    return False


def _outside(
    value: Any,
    at: tuple[str, ...],
    declared: frozenset[tuple[str, ...]],
    depth: int,
    *,
    keyed: bool = False,
) -> bool:
    """Whether `value` (at key path `at`; `keyed`: the value of that key
    itself, not an element of a list there) holds an address outside the
    declared paths, or nests too deep to tell."""
    if at in declared:
        return False
    if depth > _MAX_DEPTH:
        return True
    if isinstance(value, str):
        free = keyed and at[-1].lower() in FREE_TEXT_NAMES
        return not free and looks_like_address(value)
    if isinstance(value, list):
        return any(_outside(item, at, declared, depth + 1) for item in value)
    if isinstance(value, Mapping):
        for key, sub in value.items():
            name = str(key)
            if looks_like_address(name.lstrip("@")):
                return True
            if _outside(sub, (*at, name), declared, depth + 1, keyed=True):
                return True
    return False


def _declared_read(arguments: Mapping[str, Any], paths: Sequence[str]) -> RecipientRead:
    domains: set[str] = set()
    clear = True
    for path in paths:
        if not _read_path(arguments, path.split("."), domains, depth=0, in_list=False):
            clear = False
    if _outside(arguments, (), frozenset(tuple(p.split(".")) for p in paths), 0):
        clear = False
    return RecipientRead(frozenset(domains), unclear=not clear)

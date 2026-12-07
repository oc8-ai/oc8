"""What both contacts backends share (`carddav_contacts`, `jmap_contacts`):
the neutral `Contact`, how the server's text is cleaned before the model
reads it, and the messages a call is refused with. Kept apart from
`contacts`, which imports both backends.

**Untrusted text.** Every field comes from the contacts server and goes back
to the model, so it is cleaned once, here: control characters (C0, DEL,
C1), the Unicode line and paragraph separators and invisible characters
(zero-width, directional marks and overrides, BOM, soft hyphen, tags) are
dropped; one-line fields have their whitespace collapsed and
are cut at `MAX_FIELD_CHARS`; the note keeps its line breaks and is cut at
`MAX_NOTE_CHARS`; a contact shows at most `MAX_VALUES` addresses, phone
numbers and postal addresses each.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any

#: The most contacts one search returns.
MAX_CONTACTS = 50
#: The longest note shown.
MAX_NOTE_CHARS = 2_000
#: The longest name, address, title, ... shown.
MAX_FIELD_CHARS = 300
#: The most e-mail addresses, phone numbers and postal addresses shown.
MAX_VALUES = 20

NOT_A_CONTACT = "That is not a contact id from contacts_search."
NOT_FOUND = "That contact was not found; it may have been deleted or moved."

# Control characters and the Unicode line and paragraph separators (each
# becomes a space in a line).
_CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f\u2028\u2029]")
# Invisible characters, dropped: the soft hyphen, the Arabic letter mark,
# zero-width spaces and joiners, the directional marks, embeddings,
# overrides and isolates, the byte order mark and the tag characters.
_INVISIBLE = r"\u00ad\u061c\u200b-\u200f\u202a-\u202e\u2066-\u2069\ufeff\U000e0000-\U000e007f"
_HIDDEN = re.compile(f"[{_INVISIBLE}]")
_NEWLINE = re.compile(r"\r\n|[\r\n\u2028\u2029]")
_BLOCK_BAD = re.compile(f"[\\x00-\\x09\\x0b-\\x1f\\x7f-\\x9f{_INVISIBLE}]")


def line(value: Any, limit: int = MAX_FIELD_CHARS) -> str:
    """`value` as one clean line of at most `limit` characters; "" when it
    is not text."""
    if not isinstance(value, str):
        return ""
    text = _HIDDEN.sub("", value)
    return " ".join(_CONTROL.sub(" ", text).split())[:limit]


def block(value: Any, limit: int = MAX_NOTE_CHARS) -> tuple[str, bool]:
    """`value` as clean text that keeps its line breaks, at most `limit`
    characters; and whether it was cut."""
    if not isinstance(value, str):
        return "", False
    text = _BLOCK_BAD.sub("", _NEWLINE.sub("\n", value))
    text = "\n".join(part.rstrip() for part in text.split("\n")).strip()
    return text[:limit], len(text) > limit


def values(items: Iterable[Any], limit: int = MAX_FIELD_CHARS) -> tuple[str, ...]:
    """The clean, non-empty, distinct lines of `items`, at most `MAX_VALUES`."""
    out: list[str] = []
    for item in items:
        text = line(item, limit)
        if text and text not in out:
            out.append(text)
            if len(out) == MAX_VALUES:
                break
    return tuple(out)


@dataclass(frozen=True)
class Contact:
    id: str
    name: str
    emails: tuple[str, ...]
    phones: tuple[str, ...]
    organization: str
    title: str
    addresses: tuple[str, ...]
    #: Cut at `MAX_NOTE_CHARS`.
    note: str
    note_truncated: bool = False

    def as_result(self, *, note: bool) -> dict[str, Any]:
        out: dict[str, Any] = {
            "id": self.id,
            "name": self.name,
            "emails": list(self.emails),
            "phones": list(self.phones),
            "organization": self.organization,
            "title": self.title,
            "addresses": list(self.addresses),
        }
        if note:
            out["note"] = self.note
            out["note_truncated"] = self.note_truncated
        return out


def contact(
    contact_id: str,
    *,
    name: Any,
    emails: Iterable[Any],
    phones: Iterable[Any],
    organization: Any,
    title: Any,
    addresses: Iterable[Any],
    note: Any,
) -> Contact:
    """A `Contact` from the server's raw values, every one of them cleaned
    and capped."""
    text, cut = block(note)
    return Contact(
        id=contact_id,
        name=line(name),
        emails=values(emails),
        phones=values(phones),
        organization=line(organization),
        title=line(title),
        addresses=values(addresses, 2 * MAX_FIELD_CHARS),
        note=text,
        note_truncated=cut,
    )


def more_note(count: int, *, exact: bool = True) -> str:
    """The note of a search cut at its limit, `count` contacts short (at
    least, when the server itself cut its answer: `exact` False)."""
    many = f"{count}" if exact else f"At least {count}"
    return f"{many} more contact(s) match; narrow the query or raise the limit (at most 50)."


def unreadable_note(count: int) -> str:
    return f"{count} contact(s) could not be read and are left out."

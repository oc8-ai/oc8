"""Whether a wording stood in a message, for a yes to be about it (`notes._agreed`).

Only as a piece of its own: between quotation marks, on whole lines (of a list, a block
quote or code too), or in bold after a label. "Send invoices to Anna" is no piece of "never
send invoices to Anna". In doubt it did not stand there; Oscar then shows it once more."""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Iterator
from typing import Final

from oc8.memory.router import one_line_of

_EMPHASIS: Final = re.compile(r"(?<!\w)(\*{1,3}|_{1,3})(?=\S)(.+?)(?<=\S)\1(?!\w)", re.DOTALL)
_BLOCK_QUOTE: Final = re.compile(r"^(?:\s*>)+")
_LIST_ITEM: Final = re.compile(r"^\s*(?:[-*+•]|\d{1,3}[.)]|#{1,6})\s+")
_FENCE: Final = re.compile(r"^\s*(?:```|~~~)\w*\s*$")
#: Not in single ones: an apostrophe would end a wording halfway.
_QUOTED: Final = re.compile(
    r'(?<!\w)"(?=\S)(?P<straight>.+?)(?<=\S)"(?!\w)'
    r"|„(?P<low>.+?)[“”]"
    r"|“(?P<high>.+?)”"
    r"|«(?P<out>.+?)»"
    r"|»(?P<into>.+?)«"
    r"|`(?P<code>[^`]+)`",
    re.DOTALL,
)
_QUOTES: Final = re.compile('["„“”«»`]')
_LABELLED: Final = re.compile(r"^(?:.*:(?:\*\*|__)?\s*)?(\*\*|__)(?P<bold>(?:(?!\1).)+)\1[.,?!]*$")


def _plain(text: str) -> str:
    """As it reads. One full stop at the end is no other wording; three stay two."""
    line = one_line_of(_QUOTES.sub("", _EMPHASIS.sub(r"\2", text))).casefold()
    return line[:-1].rstrip() if line.endswith((".", ",")) else line


def says_something(wording: str) -> bool:
    """Not only marks and spaces, which would stand in any message."""
    return any(
        unicodedata.category(char)[0] in "LN" or unicodedata.category(char) == "So"
        for char in wording
    )


def _runs(lines: list[str], wanted: str) -> Iterator[str]:
    """What whole lines after one another say, as far as `wanted` may be it."""
    for start, first in enumerate(lines):
        if not first.strip():
            continue
        for end in range(start + 1, len(lines) + 1):
            said = _plain("\n".join(lines[start:end]))
            yield said
            if len(said) > len(wanted) + 8:  # Marks of emphasis not closed yet.
                break


def stands_in(wording: str, message: str) -> bool:
    """Whether `wording` is a whole piece of `message`."""
    wanted = _plain(wording)
    if not says_something(wanted):
        return False
    written = [line for line in message.splitlines() if not _FENCE.match(line)]
    unquoted = [_BLOCK_QUOTE.sub("", line) for line in written]
    items = [_LIST_ITEM.sub("", line) for line in unquoted]
    # A marker may belong to the wording itself, so each way to read them counts.
    for lines in (written, unquoted, items):
        if wanted in _runs(lines, wanted):
            return True
        for quoted in _QUOTED.finditer("\n".join(lines)):
            kind = quoted.lastgroup
            inside = quoted[kind] if kind else ""
            # Another one within it: where it ends is anybody's guess.
            if not _QUOTES.search(inside) and _plain(inside) == wanted:
                return True
    return any(
        (bold := _LABELLED.match(line.strip())) is not None and _plain(bold["bold"]) == wanted
        for line in items
    )

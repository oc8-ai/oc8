"""Whether a wording stood in a message, for a yes to be about it (`notes._agreed`).

What counts is a block as the reader sees it: a whole paragraph or heading, a whole list
item, a whole block quote, a whole block of code, or what stands between two double
quotation marks. "Send invoices to Anna" is no piece of "never send invoices to Anna",
wherever a line ends. A wording of several blocks has to stand in one quote, one block of
code or one pair of marks.

Where the page may show something else than is written -- html, a link, struck-out text, a
character nobody sees -- nothing is proven. In doubt it did not stand there; Oscar then
shows it once more."""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field
from typing import Final

from oc8.memory.router import one_line_of

#: A longer message proves nothing. Far above what an answer has.
MOST_READ: Final = 50_000
#: The conversation shows a longer block of code as a closed card, and one in another
#: language may be a card or a drawing (`conversation/artifacts/extract.ts`).
_CODE_LINES: Final = 14
_CODE_LANGUAGES: Final = frozenset({"", "text", "txt", "plaintext"})

_FENCE: Final = re.compile(r"^ *(?:(`{3,})([^`]*)|(~{3,})(.*))$")
_ITEM: Final = re.compile(r"^ *(?:[-*+]|(\d{1,9})[.)]) +(?=[^ ])")
_HEADING: Final = re.compile(r"^#{1,6} +")
_RULE: Final = re.compile(r"^(?:-+|(?:- *){3,}|(?:\* *){3,}|(?:_ *){3,})$")
_QUOTE_MARKS: Final = re.compile(r"^ *>(?: *>)* ?")

_EMPHASIS: Final = re.compile(r"(?<!\w)[*_]{1,3}(?=\S)|(?<=\S)[*_]{1,3}(?!\w)")
_QUOTES: Final = re.compile('["„“”«»]')
#: What each closes. The first two may open one as well.
_CLOSES: Final = {'"': '"', "“": "„", "”": "„“", "«": "»", "»": "«"}

#: Something the page may show otherwise: a tag or an entity, a link or a picture (its
#: target and title), a definition, struck-out text, an escape, a fence within the block.
_ALTERED: Final = re.compile(r"<[a-zA-Z/!?]|&#?\w{1,32};|\]\(|\]\[|!\[|\]:|~[^~]*~|\\|```")
#: What may swallow the blocks after it as well: a comment, some tags, a formula, a footnote.
_SWALLOWS: Final = re.compile(
    r"<[!?]|<(?:script|pre|style|textarea)\b|\$\$|\[\^[^\]\n]{1,200}\]:", re.IGNORECASE
)
_NOT_PLAIN: Final = re.compile(r"[^\x20-\x7e\n]")
#: Letters and signs without a shape that are in none of the categories below.
_BLANK: Final = frozenset("\u034f\u115f\u1160\u17b4\u17b5\u2800\u3164\uffa0")
_EMOJI_PARTS: Final = frozenset("\u200d\ufe0e\ufe0f")
#: Stands for a block that proves nothing.
_UNREAD: Final = "\0"


def _plain(text: str) -> str:
    """As it reads. One full stop at the end is no other wording; three stay two."""
    line = one_line_of(_QUOTES.sub("", _EMPHASIS.sub("", text))).casefold()
    return line[:-1].rstrip() if line.endswith((".", ",")) else line


def _unseen(text: str) -> bool:
    """Whether there is a character in it that nobody sees."""
    for found in _NOT_PLAIN.finditer(text):
        char = found[0]
        if char in _EMOJI_PARTS:
            before = text[found.start() - 1 : found.start()] or " "
            if unicodedata.category(before) not in ("So", "Sk", "Mn", "Po", "Nd"):
                return True
        elif (
            char in _BLANK
            or "\ufe00" <= char <= "\ufe0d"
            or char >= "\U000e0000"
            or unicodedata.category(char) in ("Cc", "Cf", "Cn", "Co", "Cs", "Zl", "Zp")
        ):
            return True
    return False


def says_something(wording: str) -> bool:
    """Whether somebody can be shown it: not only marks and spaces, which would stand in any
    message, nor with something in it that cannot be seen."""
    return not _unseen(wording.replace("\r\n", "\n").replace("\t", " ")) and any(
        unicodedata.category(char)[0] in "LN" or unicodedata.category(char) == "So"
        for char in wording
    )


@dataclass
class _Block:
    #: "text", "item", "quote" or "code".
    kind: str
    lines: list[str] = field(default_factory=list)
    #: False where the reader sees that it goes on in another one.
    whole: bool = True
    #: What a list item begins with.
    marker: str = ""


def _blocks(message: str) -> list[_Block]:
    """The message cut where its reader sees a block end. In doubt a block is too long here,
    or not whole."""
    blocks: list[_Block] = []
    fence, fence_depth = "", 0
    #: The list item that goes on, also after an empty line: its block, how deep its marker
    #: is, and its text.
    item: _Block | None = None
    marker_at = text_at = 0
    #: No empty line since the last block.
    going_on = False
    for line in message.split("\n"):
        said = line.strip(" ")
        depth = len(line) - len(line.lstrip(" "))
        if fence:
            if set(said) == {fence[0]} and len(said) >= len(fence) and depth <= fence_depth + 3:
                fence = ""
            else:
                blocks[-1].lines.append(line)
            continue
        if not said:
            going_on = False
            continue
        last = blocks[-1] if blocks else None
        if going_on and last is not None and last.kind == "quote":
            last.lines.append(line)  # Without its mark too.
            continue
        within = item is not None and depth > marker_at
        opens = _FENCE.match(line)
        if opens is not None and (depth <= 3 or (within and text_at <= depth <= text_at + 3)):
            if within and item is not None:
                item.whole = False
            else:
                item = None
            fence, fence_depth = opens[1] or opens[3], text_at if within else 0
            language = (opens[2] or opens[4] or "").strip().lower()
            blocks.append(_Block("code", whole=language in _CODE_LANGUAGES))
            going_on = False
            continue
        marker = _ITEM.match(line)
        if marker is not None and depth > 3 and not (within and depth <= text_at + 3):
            marker = None  # Code by its indent, or the paragraph that goes on.
        if marker is not None and going_on and item is None and marker[1] not in (None, "1"):
            marker = None  # Only these begin a list right below a paragraph.
        if _RULE.match(said) or (going_on and set(said) == {"="}):
            going_on = False
            if depth <= marker_at:
                item = None
        elif said.startswith(">") and (depth <= 3 or within):
            if item is not None and within:
                item.whole = False
            else:
                item = None
            blocks.append(_Block("quote", [line]))
            going_on = True
        elif marker is not None:
            if item is not None and within:
                item.whole = False
            item = _Block("item", [line[marker.end() :]], marker=marker[0])
            marker_at, text_at = depth, marker.end()
            blocks.append(item)
            going_on = True
        elif _HEADING.match(said) and depth <= 3:
            item = None
            blocks.append(_Block("text", [_HEADING.sub("", said)]))
            going_on = False
        elif last is not None and (going_on or (within and last is item)):
            last.lines.append(line)
            going_on = True
        else:
            # Indented it is code, or belongs to the list before it.
            blocks.append(_Block("text", [line], whole=depth == 0))
            if item is not None:
                item.whole = item.whole and not within
            if depth == 0:
                item = None
            going_on = True
    return blocks


def _between_marks(text: str) -> list[str]:
    """What stands between two double quotation marks, with none within: where such a one
    ends would be anybody's guess."""
    found: list[str] = []
    open_marks: list[str] = []
    start, alone = 0, True
    for mark in _QUOTES.finditer(text):
        char, at = mark[0], mark.start()
        before, after = text[at - 1 : at] if at else " ", text[at + 1 : at + 2] or " "
        closes = bool(open_marks) and open_marks[-1] in _CLOSES.get(char, "")
        opens = char != "”"
        if char == '"':
            closes = closes and not before.isspace() and not after.isalnum()
            opens = not after.isspace() and not before.isalnum()
        if closes:
            open_marks.pop()
            if not open_marks and alone:
                found.append(text[start:at])
        elif opens:
            if open_marks:
                alone = False
            else:
                start, alone = at + 1, True
            open_marks.append(char)
    return found


def pieces_of(message: str) -> frozenset[str]:
    """What the reader of `message` saw as a piece of its own, for `is_among`."""
    if len(message) > MOST_READ:
        return frozenset()
    pieces: set[str] = set()
    seen: list[str] = []
    for block in _blocks(message.replace("\r\n", "\n").expandtabs(4)):
        text = "\n".join(block.lines)
        if block.kind == "code":
            if block.whole and len(block.lines) <= _CODE_LINES and not _unseen(text):
                pieces.add(_plain(text))
            seen.append(_UNREAD)
            continue
        if _SWALLOWS.search(text):
            return frozenset()
        if block.kind == "quote":
            text = "\n".join(_QUOTE_MARKS.sub("", line) for line in block.lines)
        # In a formula the rest after a percent sign is a remark.
        formula = any("%" in part for part in text.split("$")[1:-1])
        if formula or _ALTERED.search(text) or _unseen(text):
            seen.append(_UNREAD)
            continue
        seen.append(block.marker + text)
        if block.whole:
            pieces.update((_plain(text), _plain(block.marker + text)))
    pieces.update(_plain(inside) for inside in _between_marks("\n\n".join(seen)))
    return frozenset(pieces)


def is_among(wording: str, pieces: frozenset[str]) -> bool:
    return says_something(wording) and _plain(wording) in pieces


def stands_in(wording: str, message: str) -> bool:
    """Whether `wording` is a whole piece of `message`."""
    return is_among(wording, pieces_of(message))

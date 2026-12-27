"""Which `[3]` in a text cites a source, and which is the text's own.

The one rule for it, for the answer in a chat and for what the model writes elsewhere. A
number is a citation if it stands apart as a mark behind a statement does, outside of
code, and the text itself does not say what it stands for. In doubt it is none: a stray
number is a blemish, a changed text in somebody's system is damage. The chat's page has
the same rule (`frontend/src/components/citations.ts`).
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from typing import Final

#: Two digits, as the row of numbers has (`records.sources`).
_MARK: Final = re.compile(r"\[(\d{1,2})\]")
#: Blocks between fences, also one that never ends, inline code, formulas and HTML's code.
_CODE: Final = re.compile(
    r"(?P<fence>`{3,}|~{3,})[\s\S]*?(?:(?P=fence)|\Z)"
    r"|(?<!`)(?P<tick>`{1,2})(?!`)(?:(?!\n[ \t]*\n)[^`]|(?!(?P=tick)(?!`))`)+(?P=tick)(?!`)"
    r"|\$\$[\s\S]*?(?:\$\$|\Z)"
    r"|<(?P<tag>pre|code)\b[\s\S]*?(?:</(?P=tag)>|\Z)",
    re.IGNORECASE,
)
_LIST_ITEM: Final = re.compile(r"[ \t]*(?:[-*+]|\d{1,9}[.)])[ \t]")
_INDENTED: Final = re.compile(r"(?: {4}| {0,3}\t)")
#: What may come before a mark at the start of its line: of quotes, lists, tables, HTML.
_LEAD: Final = r"(?:[ \t>*+|•_-]|\d{1,3}[.)][ \t]|<[^<>\n]{0,200}>)*"
#: `[1] What it is`, `[1]: https://…`, and an address on the next line. Not a line that
#: has nothing but marks.
_DEFINED: Final = re.compile(
    rf"(?:^|<(?:p|li|div|td|br|dt)\b[^<>\n]{{0,200}}>){_LEAD}\[(\d{{1,2}})\]"
    r"(?=[*_]{0,2}(?::|[ \t]+(?!\[\d{1,2}\])[^\s.,;:!?)]|(?:[ \t]*\[\d{1,2}\])+[ \t]+\w"
    r"|[ \t]*\n[ \t>]*<?https?://))",
    re.MULTILINE | re.IGNORECASE,
)
#: Before a mark: part of a word, an index, a value, a name in a list.
_JOINED: Final = re.compile(
    r"(?:[\w)\]}\[{=<>/\\@#$%&~^+-]|[^\s(]\(|[,;]"
    r"|[=<>\[{]\s+|['\"]\s*[,:]\s*"
    r"|(?:^|\n)[ \t]*(?:-[ \t]+)?[a-z_][\w.-]*:[ \t]*"
    r"|\b(?:\w+_\w*|ids?)\s+(?:not\s+)?in\s+)\Z",
)
#: After it: a link, an index, a name of a file.
_GOES_ON: Final = re.compile(r"[\w(\[{]|\.\w|\s*[\]}]")
_BEHIND_ANOTHER: Final = re.compile(r"(\[\d{1,2}\])[,;]?\Z")
#: How far back `_JOINED` looks.
_BACK: Final = 80


def citations(text: str) -> list[re.Match[str]]:
    """The marks in `text` that cite a source, if there is one of their number."""
    if _MARK.search(text) is None:
        return []
    defined = defined_numbers([text])
    code = [match.span() for match in _CODE.finditer(text)] + _indented_code(text)
    found: list[re.Match[str]] = []
    for match in _MARK.finditer(text):
        start, end = match.span()
        if int(match[1]) in defined or any(a <= start < b for a, b in code):
            continue
        before = text[max(0, start - _BACK) : start]
        behind = _BEHIND_ANOTHER.search(before)
        if behind is not None:
            # `[1][2]`: two marks if the first is one, else a link by its number.
            ends = start - len(before) + behind.end(1)
            apart = bool(found) and found[-1].end() == ends
        else:
            apart = _JOINED.search(before) is None
        if apart and (_MARK.match(text, end) or _GOES_ON.match(text, end) is None):
            found.append(match)
    return found


def cited_numbers(text: str) -> frozenset[int]:
    return frozenset(int(match[1]) for match in citations(text))


def defined_numbers(texts: Iterable[str]) -> frozenset[int]:
    """Those a text says itself what they stand for, in a footnote or for a link."""
    return frozenset(int(match[1]) for text in texts for match in _DEFINED.finditer(text))


def _indented_code(text: str) -> list[tuple[int, int]]:
    """The lines that are indented as code is, and not as what belongs to a list."""
    found, at, in_list = [], 0, False
    for line in text.splitlines(keepends=True):
        if line.strip():
            if _LIST_ITEM.match(line) and (in_list or not _INDENTED.match(line)):
                in_list = True
            elif not _INDENTED.match(line):
                in_list = in_list and line[0] in " \t"
            elif not in_list:
                found.append((at, at + len(line)))
        at += len(line)
    return found


__all__ = ["citations", "cited_numbers", "defined_numbers"]

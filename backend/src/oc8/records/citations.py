"""Which `[3]` in an answer cites a source, and which is the text's own.

A number counts wherever it stands, also right behind a word, as models often write it:
outside of code and formulas, and unless the text says itself what it stands for, in a
footnote with an address. The chat's page has the same rule
(`frontend/src/components/citations.ts`): an answer lists what it has a mark for.
"""

from __future__ import annotations

import re
from typing import Final

#: Two digits, as the row of numbers has (`records.sources`). Not a link.
_MARK: Final = re.compile(r"\[([0-9]{1,2})\](?!\()")
#: Up to the next blank line.
_GOES_ON: Final = r"(?:(?!\n[ \t]*\n)[\s\S])"
#: Blocks between fences and `<pre>` (with the rest of its line, which is no Markdown), also
#: one that never ends, inline code, formulas as the chat's page reads them, and what a
#: backslash takes its meaning from.
_CODE: Final = re.compile(
    r"(`{3,}|~{3,})[\s\S]*?(?:\1|\Z)"
    rf"|(?<!`)(`{{1,2}})(?!`){_GOES_ON}*?[^`]\2(?!`)"
    r"|<pre>[\s\S]*?(?:</pre>[^\n]*|\Z)|<code>[\s\S]*?(?:</code>|\Z)"
    r"|\$\$[\s\S]*?(?:\$\$|\Z)"
    r"|\$(?![\s$])(?:(?!\n[ \t]*\n)[^$])*(?<![\s\\])\$(?![^\W_]|\$)"
    rf"|\\\({_GOES_ON}{{0,500}}?\\\)|\\\[{_GOES_ON}{{0,500}}?\\\]|\\[\\$\[(]"
)
#: `[1] https://...`, `[1] The ruling: https://...`, or the address on the next line.
_DEFINED: Final = re.compile(
    r"^[ \t>*+_-]*\[([0-9]{1,2})\][*_]*:?[*_]*"
    r"(?:\s*<?https?://|[^\n]*https?://[^\s]{1,500}[ \t]*$)",
    re.MULTILINE,
)
_LIST_ITEM: Final = re.compile(r"[ \t]*(?:[-*+]|[0-9]{1,9}[.)])[ \t]")
_INDENTED: Final = re.compile(r"(?: {4}| {0,3}\t)")


def citations(text: str) -> list[re.Match[str]]:
    """The marks in `text` that cite a source, if there is one of their number."""
    if _MARK.search(text) is None:
        return []
    defined = {match[1] for match in _DEFINED.finditer(text)}
    code = [match.span() for match in _CODE.finditer(text)] + _indented_code(text)
    return [
        match
        for match in _MARK.finditer(text)
        if match[1] not in defined and not any(a <= match.start() < b for a, b in code)
    ]


def cited_numbers(text: str) -> frozenset[int]:
    return frozenset(int(match[1]) for match in citations(text))


def _indented_code(text: str) -> list[tuple[int, int]]:
    """The lines that are indented as code is, and belong to no paragraph and no list."""
    found, at, in_list, in_text = [], 0, False, False
    for line in text.split("\n"):
        end = at + len(line) + 1
        if not line.strip():
            in_text = False
        elif _LIST_ITEM.match(line) and (in_list or not _INDENTED.match(line)):
            in_list = in_text = True
        elif not _INDENTED.match(line):
            in_list, in_text = in_list and line[0] in " \t", True
        elif not in_list and not in_text:
            found.append((at, end))
        at = end
    return found


__all__ = ["citations", "cited_numbers"]

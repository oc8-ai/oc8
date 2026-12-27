"""Which `[3]` in an answer cites a source, and which is the text's own. Two rules:

* `listed_marks`, for the chat, which changes no text: a number counts wherever it stands,
  also right behind a word, as models often write it, outside of code and formulas and
  unless the text says itself what it stands for, in a footnote with an address. The
  chat's page has the same rule (`frontend/src/components/citations.ts`): an answer lists
  what it has a mark for.
* `replaceable_marks`, for an answer that leaves the chat, where words take the place of
  its numbers: of those only what stands apart as a mark behind a statement does. In doubt
  the text stays: a stray number is a blemish, another path or list is wrong.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterator, Mapping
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

#: What may come before a mark at the start of its line: of quotes, lists, tables, HTML.
_LEAD: Final = r"(?:[ \t>*+|•_-]|[0-9]{1,3}[.)][ \t]|<[^<>\n]{0,200}>)*"
#: A line that starts with a mark and says anything: a footnote, or a list by number.
_SAYS: Final = re.compile(
    rf"(?:^|<(?:p|li|div|td|br|dt)\b[^<>\n]{{0,200}}>){_LEAD}\[([0-9]{{1,2}})\]"
    r"(?=[*_]{0,2}(?::|[ \t]+(?!\[[0-9]{1,2}\])[^\s.,;:!?)]"
    r"|(?:[ \t]*\[[0-9]{1,2}\])+[ \t]+\w|[ \t]*\n[ \t>]*<?https?://))",
    re.MULTILINE | re.IGNORECASE,
)
#: Before a mark: part of a word, an index, a value, a name in a list.
_JOINED: Final = re.compile(
    r"(?:[\w)\]}\[{=<>/\\@#$%&~^+-]|[^\s(]\(|[,;]"
    r"|[=<>\[{]\s+|['\"]\s*[,:]\s*"
    r"|(?:^|\n)[ \t]*(?:-[ \t]+)?[a-z_][\w.-]*:[ \t]*"
    r"|\b(?:\w+_\w*|ids?)\s+(?:not\s+)?in\s+)\Z",
)
#: After it: an index, a name of a file.
_RUNS_ON: Final = re.compile(r"[\w\[{]|\.\w|\s*[\]}]")
_BEHIND_ANOTHER: Final = re.compile(r"(\[[0-9]{1,2}\])[,;]?\Z")
#: How far back `_JOINED` looks.
_BACK: Final = 80
#: They show code, in which no number cites.
_CODE_COMPONENTS: Final = ("code", "diff")


def listed_marks(text: str) -> list[re.Match[str]]:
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


def cited_numbers(*texts: str) -> frozenset[int]:
    return frozenset(int(match[1]) for text in texts for match in listed_marks(text))


def component_texts(components: object) -> Iterator[str]:
    """What the components a run rendered say, each text by itself."""
    if isinstance(components, str):
        yield components
    elif isinstance(components, Mapping):
        key = components.get("componentKey") or components.get("component_key")
        if key not in _CODE_COMPONENTS:
            yield from component_texts(list(components.values()))
    elif isinstance(components, list):
        for one in components:
            yield from component_texts(one)


def replaceable_marks(text: str) -> list[re.Match[str]]:
    """Those of `listed_marks` that surely cite."""
    marks = listed_marks(text)
    if not marks or _is_json(text):
        return []
    said = {match[1] for match in _SAYS.finditer(text)}
    code = _indented_code(text, after_text=True)
    found: list[re.Match[str]] = []
    for match in marks:
        start, end = match.span()
        if match[1] in said or any(a <= start < b for a, b in code):
            continue
        before = text[max(0, start - _BACK) : start]
        behind = _BEHIND_ANOTHER.search(before)
        if behind is not None:
            # `[1][2]`: two marks if the first is one, else a link by its number.
            ends = start - len(before) + behind.end(1)
            apart = bool(found) and found[-1].end() == ends
        else:
            apart = _JOINED.search(before) is None
        if apart and (_MARK.match(text, end) or _RUNS_ON.match(text, end) is None):
            found.append(match)
    return found


def _is_json(text: str) -> bool:
    if text.lstrip()[:1] not in ("{", "["):
        return False
    try:
        json.loads(text)
    except (ValueError, RecursionError):
        return False
    return True


def _indented_code(text: str, *, after_text: bool = False) -> list[tuple[int, int]]:
    """The lines that are indented as code is, and belong to no list and, but for
    `after_text`, to no paragraph."""
    found, at, in_list, in_text = [], 0, False, False
    for line in text.split("\n"):
        end = at + len(line) + 1
        if not line.strip():
            in_text = False
        elif _LIST_ITEM.match(line) and (in_list or not _INDENTED.match(line)):
            in_list = in_text = True
        elif not _INDENTED.match(line):
            in_list, in_text = in_list and line[0] in " \t", True
        elif not in_list and (after_text or not in_text):
            found.append((at, end))
        at = end
    return found


__all__ = ["cited_numbers", "component_texts", "listed_marks", "replaceable_marks"]

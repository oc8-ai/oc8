"""How text a server sent is cleaned before the model reads it: the
contacts and calendar backends, DAV collection names and the server text in
an error (`webclient.server_error`).

Control characters (C0, DEL, C1) and the Unicode line and paragraph
separators are dropped, and so are invisible characters: the soft hyphen,
the Arabic letter mark, zero-width spaces and joiners, the directional
marks, embeddings, overrides and isolates, the byte order mark and the tag
characters. `line` also collapses whitespace; `block` keeps line breaks.
"""

from __future__ import annotations

import re
from typing import Any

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


def line(value: Any, limit: int | None = None) -> str:
    """`value` as one clean line, cut at `limit` characters when given; ""
    when it is not text."""
    if not isinstance(value, str):
        return ""
    text = " ".join(_CONTROL.sub(" ", _HIDDEN.sub("", value)).split())
    return text if limit is None else text[:limit]


def block(value: Any, limit: int | None = None) -> tuple[str, bool]:
    """`value` as clean text that keeps its line breaks, cut at `limit`
    characters when given; and whether it was cut."""
    if not isinstance(value, str):
        return "", False
    text = _BLOCK_BAD.sub("", _NEWLINE.sub("\n", value))
    text = "\n".join(part.rstrip() for part in text.split("\n")).strip()
    if limit is None:
        return text, False
    return text[:limit], len(text) > limit

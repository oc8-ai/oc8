"""What is kept of an answer while it comes.

Whoever sends an invitation chooses how long its text is, and Graph sends the text along:
a calendar's changes take no `$select`. So the size of one appointment must not matter.
Here long texts and long lists are cut in the JSON itself, before anything holds them, and
what is left is JSON again. That rests on nothing but the grammar of JSON: not on what
Graph names its fields, nor on two of its lists having the same appointments."""

from __future__ import annotations

import re
from typing import Final

#: Characters of one text. No id or name is that long.
_MOST_TEXT: Final = 8192
#: Of one entry, from where on its lists are cut. The people core keeps take a fifth.
_MOST_ENTRY: Final = 200_000
_SIGN: Final = re.compile(rb'["\[\]{},]')
_IN_TEXT: Final = re.compile(rb'(?:[^"\\]|\\.)*+', re.S)
#: Up to here a text can end: not within an escape.
_WHOLE: Final = re.compile(rb'(?:[^"\\]|\\u[0-9a-fA-F]{4}|\\[^u])*+', re.S)


class Kept:
    """`entry`: how deep an entry begins, 1 being the answer itself."""

    def __init__(self, entry: int) -> None:
        self._entry = entry
        self.kept = bytearray()
        self._depth = 0
        self._began = 0
        #: Of a text that is being read.
        self._text: bytearray | None = None
        #: A list is over its bound: nothing more of it is kept.
        self._drops = False
        self._rest = b""

    def feed(self, part: bytes) -> None:
        data, at = self._rest + part, 0
        self._rest = b""
        while at < len(data):
            if self._text is not None:
                at = self._within(data, at, self._text)
                continue
            sign = _SIGN.search(data, at)
            to = sign.start() if sign is not None else len(data)
            if not self._drops:
                self.kept += data[at:to]
            at = to + 1
            if sign is not None:
                self._take(sign.group())

    def _within(self, data: bytes, at: int, text: bytearray) -> int:
        found = _IN_TEXT.match(data, at)
        end = found.end() if found is not None else at
        # What stands beside the entries is never cut: the link to go on from.
        is_cut = self._depth >= self._entry
        if not self._drops and not (is_cut and len(text) > _MOST_TEXT):
            text += data[at : min(end, at + _MOST_TEXT + 1) if is_cut else end]
        if end == len(data):
            return end
        if data[end : end + 1] == b"\\":
            # The other half of it comes next.
            self._rest = data[end:]
            return len(data)
        if not self._drops:
            whole = bytes(text)
            if is_cut and len(whole) > _MOST_TEXT:
                whole = whole[:_MOST_TEXT].decode("utf-8", "ignore").encode()
                fits = _WHOLE.match(whole)
                whole = fits.group() if fits is not None else b""
            self.kept += b'"%s"' % whole
        self._text = None
        return end + 1

    def _take(self, sign: bytes) -> None:
        if sign == b'"':
            self._text = bytearray()
            return
        if sign in b"]}":
            if self._depth <= self._entry + 1:
                self._drops = False
            self._depth -= 1
        elif sign in b"[{":
            self._depth += 1
            if self._depth == self._entry:
                self._began = len(self.kept)
        elif self._depth == self._entry + 1 and len(self.kept) - self._began > _MOST_ENTRY:
            # Between two of a list, so that it can be closed after the first.
            self._drops = True
        if not self._drops:
            self.kept += sign


__all__ = ["Kept"]

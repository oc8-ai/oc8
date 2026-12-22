"""Program: a PDF on stdin, its text on stdout. Started by `pdf.py` only.

    python -I pdf_text.py <most pages> <most characters> <seconds>

It writes one line of JSON at a time, so that what is there stays when it is
ended in the middle: `{"pages": n}`, then `{"text": ...}` for each page, and
`{"end": "limit"}` or `{"end": "time"}` unless a page could not be read. It
says nothing about the file when that cannot be read at all.
"""

from __future__ import annotations

import contextlib
import io
import json
import logging
import resource
import signal
import sys
import time
from typing import Any

from pypdf import PdfReader
from pypdf.errors import PdfReadError

MAX_MEMORY = 512 * 1024 * 1024


def _limit(what: int, most: int) -> None:
    # Not every system knows every limit; the time limits hold anyway.
    with contextlib.suppress(ValueError, OSError):
        resource.setrlimit(what, (most, most))


def _opened(data: bytes) -> PdfReader:
    try:
        return PdfReader(io.BytesIO(data))
    except PdfReadError:
        # The end of the file is missing, which says where its table of
        # contents is. With a wrong position there, pypdf looks for itself.
        return PdfReader(io.BytesIO(data + b"\nstartxref\n0\n%%EOF\n"))


def _tell(**line: Any) -> None:
    sys.stdout.buffer.write(json.dumps(line).encode() + b"\n")
    sys.stdout.buffer.flush()


def main() -> None:
    max_pages, max_chars, seconds = map(int, sys.argv[1:])
    logging.disable(logging.CRITICAL)
    # Also ends it when nobody is left to do so.
    signal.alarm(2 * seconds)
    _limit(resource.RLIMIT_CPU, 2 * seconds)
    _limit(resource.RLIMIT_AS, MAX_MEMORY)
    stop = time.monotonic() + seconds

    reader = _opened(sys.stdin.buffer.read())
    if reader.is_encrypted and not reader.decrypt(""):
        sys.exit(1)
    _tell(pages=len(reader.pages))
    left = max_chars
    for number, page in enumerate(reader.pages):
        if number >= max_pages or left <= 0:
            break
        if time.monotonic() > stop:
            _tell(end="time")
            return
        # A damaged font table can yield halves of characters.
        text = page.extract_text().strip().encode("utf-8", "replace").decode()[:left]
        _tell(text=text)
        left -= len(text) + 2
    _tell(end="limit")


if __name__ == "__main__":
    try:
        main()
    except Exception:
        sys.exit(1)

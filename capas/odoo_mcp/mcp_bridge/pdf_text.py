"""Program: a PDF on stdin, its text on stdout. Started by `pdf.py` only.

    python -I pdf_text.py <most pages> <most characters> <seconds>

The answer is `{"text", "pages", "pages_read"}` as JSON. It ends with an error,
and without a word about the file, when the file cannot be read.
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

from pypdf import PdfReader
from pypdf.errors import PdfReadError

MAX_MEMORY = 1024 * 1024 * 1024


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
    pages = len(reader.pages)
    texts: list[str] = []
    length = 0
    for page in reader.pages:
        if len(texts) >= max_pages or length >= max_chars or time.monotonic() > stop:
            break
        texts.append(page.extract_text().strip())
        length += len(texts[-1]) + 2
    text = "\n\n".join(text for text in texts if text)[:max_chars]
    # A damaged font table can yield halves of characters.
    text = text.encode("utf-8", "replace").decode()
    answer = {"text": text, "pages": pages, "pages_read": len(texts)}
    sys.stdout.buffer.write(json.dumps(answer).encode())


if __name__ == "__main__":
    try:
        main()
    except Exception:
        sys.exit(1)

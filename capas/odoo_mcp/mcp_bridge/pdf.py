"""The text of a PDF, taken out by a process of its own.

A PDF comes from strangers, and one can be built to keep a parser busy or to
fill the memory. A thread could not be stopped and would hold up every other
call, so `pdf_text.py` runs as a separate program: it gets the file and nothing
else, no login and no address, and is ended when it takes too long.
"""

from __future__ import annotations

import asyncio
import json
import sys
from dataclasses import dataclass, field
from pathlib import Path

import anyio

MAX_PAGES = 200
#: The program stops by itself after the first, and is ended after the second.
READ_SECONDS = 15
KILL_SECONDS = 20.0
AT_ONCE = 2

_PROGRAM = Path(__file__).with_name("pdf_text.py")
_slots = asyncio.Semaphore(AT_ONCE)


@dataclass(frozen=True, slots=True)
class PdfText:
    text: str = field(repr=False)
    pages: int
    pages_read: int


async def read_pdf(data: bytes, max_chars: int) -> PdfText | None:
    """At most `max_chars` characters; None if the file cannot be read."""
    async with _slots:
        # -I: no PYTHONPATH, no user packages, nothing from the current folder.
        limits = (str(MAX_PAGES), str(max_chars), str(READ_SECONDS))
        process = await asyncio.create_subprocess_exec(
            sys.executable,
            "-I",
            str(_PROGRAM),
            *limits,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
            env={},
        )
        try:
            async with asyncio.timeout(KILL_SECONDS):
                answer, _ = await process.communicate(data)
        except TimeoutError:
            return None
        finally:
            if process.returncode is None:
                process.kill()
                with anyio.CancelScope(shield=True):
                    await process.wait()
    if process.returncode != 0:
        return None
    found = json.loads(answer)
    return PdfText(found["text"], found["pages"], found["pages_read"])

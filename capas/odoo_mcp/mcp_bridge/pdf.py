"""The text of a PDF, taken out by a process of its own.

A PDF comes from strangers, and one can be built to keep a parser busy or to
fill the memory. A thread could not be stopped and would hold up every other
call, so `pdf_text.py` runs as a separate program: it gets the file and nothing
else, no login and no address, and is ended when it takes too long. The pages it
had read by then are kept.
"""

from __future__ import annotations

import asyncio
import contextlib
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
    """`stopped` says why there are no more pages: "limit" when enough was
    read, "time", or "page" when the next one could not be read."""

    text: str = field(repr=False)
    pages: int
    pages_read: int
    stopped: str


async def read_pdf(data: bytes, max_chars: int) -> PdfText | None:
    """At most `max_chars` characters; None if the file cannot be read."""
    # What the program wrote before it ended, whichever way that was.
    answer = bytearray()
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
            with contextlib.suppress(TimeoutError):
                async with asyncio.timeout(KILL_SECONDS):
                    await _exchange(process, data, answer)
        finally:
            if process.returncode is None:
                with contextlib.suppress(ProcessLookupError):
                    process.kill()
                with anyio.CancelScope(shield=True):
                    await process.wait()
    return _read(bytes(answer), max_chars)


async def _exchange(process: asyncio.subprocess.Process, data: bytes, answer: bytearray) -> None:
    """The program writes nothing before it has the whole file."""
    assert process.stdin and process.stdout
    with contextlib.suppress(ConnectionError):  # it ended before it read all
        process.stdin.write(data)
        await process.stdin.drain()
        process.stdin.close()
    while chunk := await process.stdout.read(65536):
        answer += chunk
    await process.wait()


def _read(answer: bytes, max_chars: int) -> PdfText | None:
    # After the last line end there is nothing, or a line that was cut off.
    lines = [json.loads(line) for line in answer.split(b"\n")[:-1]]
    if not lines:
        return None
    texts = [line["text"] for line in lines if "text" in line]
    return PdfText(
        "\n\n".join(text for text in texts if text)[:max_chars],
        lines[0]["pages"],
        len(texts),
        lines[-1].get("end", "page"),
    )

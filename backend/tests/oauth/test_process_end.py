"""A worker or the scheduler ends: what is being renewed is stored first."""

from __future__ import annotations

import signal
import subprocess
import sys

import pytest

_PROCESS = """
import asyncio, sys
from oc8.cli import _serve
from oc8.oauth import tokens

async def renewal():
    await asyncio.sleep(1)
    print("stored", flush=True)
    return ""

async def work(how):
    asyncio.create_task(tokens._finished(renewal()))
    await asyncio.sleep(0.1)
    print("ready", flush=True)
    if how == "fails":
        raise RuntimeError
    if how == "waits":
        await asyncio.sleep(60)

_serve(work(sys.argv[1]))
"""


@pytest.mark.parametrize(
    ("how", "sent"),
    [("ends", None), ("fails", None), ("waits", signal.SIGTERM), ("waits", signal.SIGINT)],
)
def test_a_process_ends_after_its_renewals(how: str, sent: signal.Signals | None) -> None:
    with subprocess.Popen(
        [sys.executable, "-c", _PROCESS, how],
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
    ) as process:
        try:
            assert process.stdout is not None
            assert process.stdout.readline() == "ready\n"
            if sent is not None:
                process.send_signal(sent)
            assert process.stdout.read() == "stored\n"
            code = process.wait(20)
        finally:
            process.kill()
    if sent is signal.SIGTERM:
        # Ended by it, as without anything to wait for.
        assert code == -signal.SIGTERM
    else:
        assert (code == 0) is (how == "ends")

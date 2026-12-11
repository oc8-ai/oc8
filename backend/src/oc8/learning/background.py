"""Learning work in the background: never on the path of a person's message
or a run's end.

A job runs on a session of its own, after the caller committed, and never
raises (each job logs its own failure). Tests swap `_spawn` out, so nothing
runs behind a test's back (`tests/conftest.py`)."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Coroutine
from typing import Any

Job = Callable[[], Coroutine[Any, Any, None]]


def _spawn_task(job: Job) -> None:
    task = asyncio.get_running_loop().create_task(job())
    _jobs.add(task)
    task.add_done_callback(_jobs.discard)


#: Live references to running jobs: an unreferenced task can be
#: garbage-collected mid-flight.
_jobs: set[asyncio.Task[None]] = set()
#: How a job is started. Swapped out in tests.
_spawn: Callable[[Job], None] = _spawn_task


def spawn(job: Job) -> None:
    """Start `job` in the background. Raises RuntimeError without a running
    event loop."""
    _spawn(job)

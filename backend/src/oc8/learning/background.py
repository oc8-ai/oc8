"""Learning work in the background: never on the path of a person's message
or a run's end.

A job runs on a session of its own, after the caller committed, and never
raises (each job logs its own failure). Tests swap `_spawn` out, so nothing
runs behind a test's back (`tests/conftest.py`).

`after_commit` starts a job once the caller's ROOT transaction commits
(`realtime.emit.call_after_commit`): never on a released SAVEPOINT -- which
would run it, and every `after_commit` hook the caller registered, before the
caller's rows exist -- and never after a rollback."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable, Coroutine
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

logger = logging.getLogger(__name__)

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


def after_commit(db: AsyncSession, job: Job, *, what: str) -> None:
    """Start `job` in the background once `db`'s root transaction commits;
    dropped if it rolls back. Never raises: `what` names the job in the log."""
    from oc8.realtime.emit import call_after_commit

    def _start() -> None:
        try:
            spawn(job)
        except RuntimeError:
            # No running event loop (a synchronous commit): nothing to run on.
            logger.warning("learning: could not start %s", what)

    try:
        call_after_commit(db, _start)
    except Exception:
        logger.warning("learning: could not queue %s", what, exc_info=True)

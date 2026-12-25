"""Savepoints: work a fault of which must not cost the caller's (`contained`),
and what a rollback took back, for whoever stages work on a session until its
root transaction commits (`after_soft_rollback` listeners)."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import SessionTransaction


@asynccontextmanager
async def contained(db: AsyncSession) -> AsyncIterator[None]:
    """A savepoint, so that a failing statement leaves the caller's transaction
    usable. On the connection: rolling back one of the session's would expire
    every object the caller holds."""
    await db.flush()
    async with (await db.connection()).begin_nested():
        yield


def rolled_back_by(previous_transaction: SessionTransaction) -> SessionTransaction:
    """The savepoint or root transaction that `after_soft_rollback` is about.

    A failed flush reports its own inner transaction, which is neither: what
    was rolled back is the one around it, which may end without another event."""
    while not previous_transaction.nested and previous_transaction.parent is not None:
        previous_transaction = previous_transaction.parent
    return previous_transaction


def staged_inside(scope: SessionTransaction | None, rolled_back: SessionTransaction) -> bool:
    """Whether what was staged while `scope` was the innermost savepoint (None:
    none was open) went with `rolled_back`: in it, or in one it encloses,
    released or not."""
    if not rolled_back.nested:
        return True
    while scope is not None:
        if scope is rolled_back:
            return True
        scope = scope.parent
    return False

"""What a rollback took back, for whoever stages work on a session until its
root transaction commits (`after_soft_rollback` listeners)."""

from __future__ import annotations

from sqlalchemy.orm import SessionTransaction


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

"""Not asking the same question twice while one answer is put together."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

from sqlalchemy import FrozenResult, Result, event
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import ORMExecuteState


@contextmanager
def each_query_once(db: AsyncSession) -> Iterator[None]:
    """Within it, a `SELECT` sent through `db` with the same values as an
    earlier one gets that one's answer.

    For a page that asks a rule made for one row about each of many: which
    member is live, which login a department has. The rule stays one function,
    for the page as for the gates. Rows it read stay in the session as long, so
    `db.get` finds them there. Only around reading for a page: nothing in
    it may write, and never around a gate, which must see what is stored now.
    A query that locks rows is always sent."""
    # The key keeps the values it was made of alive: one that prints as its
    # address never gets another's answer.
    answers: dict[Any, tuple[Any, FrozenResult[Any]]] = {}

    def answer(state: ORMExecuteState) -> Result[Any] | None:
        asked = state.statement
        if (
            not state.is_select
            or state.is_column_load
            or state.is_relationship_load
            or getattr(asked, "_for_update_arg", None) is not None
            or (key := asked._generate_cache_key()) is None  # type: ignore[attr-defined]
        ):
            return None
        given = state.parameters
        values = repr(([bound.effective_value for bound in key.bindparams], given))
        if (key.key, values) not in answers:
            answers[key.key, values] = (key, given), state.invoke_statement().freeze()
        return answers[key.key, values][1]()

    event.listen(db.sync_session, "do_orm_execute", answer)
    try:
        yield
    finally:
        event.remove(db.sync_session, "do_orm_execute", answer)

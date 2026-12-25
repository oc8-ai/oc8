"""Asking for many rows at once."""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any, Final

from sqlalchemy import ARRAY, ColumnElement, Select, any_, literal, select, tuple_
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import InstrumentedAttribute

#: How many candidates `newest` looks at first for each row asked for, and by
#: how much more every further time.
_FIRST_LOOK: Final = 4
_FURTHER: Final = 8


def one_of(
    column: ColumnElement[Any] | InstrumentedAttribute[Any], values: Iterable[Any]
) -> ColumnElement[bool]:
    """`column = ANY(:values)`: `in_` for a list that grows with the
    organisation. That sends a parameter for each value, and one statement
    takes 32,767; this sends one list."""
    return column == any_(literal(list(values), ARRAY(column.type)))


async def newest[Row](
    db: AsyncSession,
    stmt: Select[tuple[Row]],
    *among: ColumnElement[bool],
    by: tuple[InstrumentedAttribute[Any], InstrumentedAttribute[Any]],
    limit: int,
) -> list[Row]:
    """The first `limit` rows of `stmt`, newest first `by` a time and an id.

    For a statement with a condition that is dear to test, on JSON say.
    PostgreSQL cannot tell how many rows pass one and tests them all before it
    sorts. This asks among the newest candidates first, and further back only
    when too few pass. `among`: the cheap conditions, on columns, that `stmt`
    has as well; they say which rows are candidates."""
    newest_first = [column.desc() for column in by]
    look = _FIRST_LOOK * limit
    while True:
        oldest = (
            await db.execute(
                select(*by).where(*among).order_by(*newest_first).offset(look - 1).limit(1)
            )
        ).one_or_none()
        found = stmt.order_by(*newest_first).limit(limit)
        if oldest is not None:
            bound = (literal(value, column.type) for value, column in zip(oldest, by, strict=True))
            found = found.where(tuple_(*by) >= tuple_(*bound))
        rows = list((await db.execute(found)).scalars())
        if oldest is None or len(rows) >= limit:
            return rows
        look *= _FURTHER

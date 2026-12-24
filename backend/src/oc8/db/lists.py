"""Asking for many rows at once."""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any

from sqlalchemy import ARRAY, ColumnElement, any_, literal
from sqlalchemy.orm import InstrumentedAttribute


def one_of(
    column: ColumnElement[Any] | InstrumentedAttribute[Any], values: Iterable[Any]
) -> ColumnElement[bool]:
    """`column = ANY(:values)`: `in_` for a list that grows with the
    organisation. That sends a parameter for each value, and one statement
    takes 32,767; this sends one list."""
    return column == any_(literal(list(values), ARRAY(column.type)))

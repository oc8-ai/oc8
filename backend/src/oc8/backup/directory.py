"""What the backup takes of the company directory: all that was typed by hand. Of what was
fetched only that a person is hidden, and by what they are known: without it a typed entry
or a member of the same person would show after a restore, and so would they themselves
once the directory is read again."""

from __future__ import annotations

from typing import Any, Final

from sqlalchemy import ColumnElement, or_

from oc8.backup.tables import table_by_name
from oc8.directory.store import HAND

_TABLE: Final = "directory_person"


def not_fetched(name: str) -> list[ColumnElement[bool]]:
    if name != _TABLE:
        return []
    table = table_by_name(name)
    return [or_(table.c.source == HAND, table.c.hidden)]


def only_hidden(name: str, row: dict[str, Any]) -> dict[str, Any]:
    """`row` without what was fetched."""
    if name != _TABLE or row["source"] == HAND:
        return row
    return {**row, "name": None, "department": None, "job_title": None}


__all__ = ["not_fetched", "only_hidden"]

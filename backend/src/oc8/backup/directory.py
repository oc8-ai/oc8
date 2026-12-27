"""What the backup takes of the company directory: all that was typed by hand, and the ids
of hidden persons. Not what was fetched: it is read again."""

from __future__ import annotations

from typing import Final

from sqlalchemy import ColumnElement

from oc8.backup.tables import table_by_name
from oc8.directory.store import HAND

#: A restore adds to this one. Who is hidden now stays so, also with a backup from before.
#: How many they are is told nowhere.
ADDED_TO: Final = "directory_hidden"


def not_fetched(name: str) -> list[ColumnElement[bool]]:
    if name != "directory_person":
        return []
    return [table_by_name(name).c.source == HAND]


__all__ = ["ADDED_TO", "not_fetched"]

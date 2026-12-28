"""What the backup takes of the company directory: all that was typed by hand, and the ids
of hidden persons. Not what was fetched: it is read again. What an archive has goes
through the cleaning that typed and fetched words go through (`as_kept`)."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any, Final

from sqlalchemy import ColumnElement

from oc8.backup.errors import BackupError
from oc8.backup.tables import table_by_name
from oc8.directory.store import HAND
from oc8.directory.texts import fetched

#: A restore adds to this one. Who is hidden now stays so, also with a backup from before.
#: How many they are is told nowhere.
ADDED_TO: Final = "directory_hidden"

_WORDS: Final = ("name", "department", "job_title")


def not_fetched(name: str) -> list[ColumnElement[bool]]:
    if name != "directory_person":
        return []
    return [table_by_name(name).c.source == HAND]


def was_fetched(row: Mapping[str, Any]) -> bool:
    """Of `directory_person`. No export has such a row, so none is restored."""
    return row.get("source") != HAND


def as_kept(row: Mapping[str, Any]) -> dict[str, Any] | None:
    """A row of `directory_person` as it is restored: the directory tells what stands there
    as it is, and an archive may have been written by anybody. None: nobody could be told
    by such a name. Whether they are hidden is kept all the same. Raises BackupError for
    what is no text."""
    for name in _WORDS:
        word = row.get(name)
        if not isinstance(word, str) and (word is not None or name == "name"):
            raise BackupError(f"directory_person has a {name} that is no text")
    words = {name: fetched(row.get(name)) for name in _WORDS}
    return {**row, **words} if words["name"] is not None else None


__all__ = ["ADDED_TO", "as_kept", "not_fetched", "was_fetched"]

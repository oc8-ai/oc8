"""A member's own appointments, mails and chats: shown to nobody but them and their Oscar.

Only the modules here touch the tables (`models.world_own`): `store` writes, `read` is the
one that answers, `gone` deletes. Nothing of it gets into the shared map, a count or a
suggestion of it."""

from __future__ import annotations

import uuid
from collections.abc import Iterable
from typing import Any, Final

from sqlalchemy import ColumnElement, cast, func
from sqlalchemy.dialects.postgresql import JSONPATH

OWN_SYSTEM: Final = "oc8/personal"
_BEGINS: Final = f"{OWN_SYSTEM}:"


def OWN_MARK(member_id: uuid.UUID) -> str:
    """What a run holds that was told of them (`data_rights.touched`): an entry that opens
    to this member alone. Not `oc8/oscar`: that one Oscar does not hand on with the work he
    delegates (`data_rights.pins`), and this has to go with it."""
    return f"{_BEGINS}member:{member_id}"


def holds_own(entries: Iterable[str]) -> bool:
    """Whether what has these entries was told of somebody's own."""
    return any(entry.startswith(_BEGINS) for entry in entries)


def holds_own_sql(entries: ColumnElement[Any]) -> ColumnElement[bool]:
    """`holds_own` for a stored JSON list of entries. NULL where there is none."""
    return func.jsonb_path_exists(entries, cast(f'$[*] ? (@ starts with "{_BEGINS}")', JSONPATH))


__all__ = ["OWN_MARK", "OWN_SYSTEM", "holds_own", "holds_own_sql"]

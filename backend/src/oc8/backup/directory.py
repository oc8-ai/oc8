"""What the backup takes of the company directory: all that was typed by hand. Of what was
fetched only that a person is hidden, as the next reading would bring everybody back, and
until then a member who is hidden by it would show."""

from __future__ import annotations

import uuid
from collections.abc import Collection
from typing import Any, Final

from sqlalchemy import ColumnElement, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m
from oc8.backup.tables import table_by_name
from oc8.directory.store import HAND

_TABLE: Final = "directory_person"


async def members_mails(db: AsyncSession, *, tenant_id: uuid.UUID) -> frozenset[str]:
    """In lower case, as the directory has them."""
    member = m.OrgMember
    found = await db.scalars(
        select(func.lower(func.btrim(member.email))).where(
            member.tenant_id == tenant_id, member.email.is_not(None)
        )
    )
    return frozenset(found)


def not_fetched(name: str) -> list[ColumnElement[bool]]:
    if name != _TABLE:
        return []
    table = table_by_name(name)
    return [or_(table.c.source == HAND, table.c.hidden)]


def only_hidden(name: str, row: dict[str, Any], mails: Collection[str]) -> dict[str, Any]:
    """`row` without what was fetched. The address stays if it is a member's, whom it
    hides: the archive has that one anyway."""
    if name != _TABLE or row["source"] == HAND:
        return row
    mail = row["mail"] if row["mail"] in mails else None
    return {**row, "name": None, "department": None, "job_title": None, "mail": mail}


__all__ = ["members_mails", "not_fetched", "only_hidden"]

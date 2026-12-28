"""Who an administrator has hidden: `directory_hidden` keeps the ids of such a person until
they are shown again.

A key is the id of an entry (its source and id there) or of a member. An entry linked to a
member is the same person: hidden is the member then, with every entry of theirs. That
goes one step and no further, and never by a name or an address, which people give
themselves.

`settle` follows each change of an entry or link, so a key of its own is kept for all who
are hidden, whatever is changed next.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

from sqlalchemy import (
    ColumnElement,
    Select,
    Text,
    cast,
    delete,
    func,
    literal,
    or_,
    select,
    union,
    union_all,
    update,
)
from sqlalchemy import text as sql_text
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import InstrumentedAttribute

from oc8 import models as m
from oc8.db.base import uuid7

_UNIQUE = "uq_directory_hidden_key"


def entry_key(source: str, there: str) -> str:
    return f"{source}:{there}"


def own_key() -> ColumnElement[str]:
    """`entry_key` of a row of `directory_person`."""
    return m.DirectoryPerson.source + ":" + m.DirectoryPerson.there


def member_key(id_: ColumnElement[Any] | InstrumentedAttribute[Any]) -> ColumnElement[str]:
    return literal("member:") + cast(id_, Text)


def hidden_keys(tenant_id: uuid.UUID) -> Select[tuple[str]]:
    kept = m.DirectoryHidden
    return select(kept.key).where(kept.tenant_id == tenant_id)


@asynccontextmanager
async def hashed(db: AsyncSession) -> AsyncIterator[None]:
    """With a nested loop, a wrong guess of how many people there are costs minutes. After
    an error the transaction is over, and the setting with it."""
    await db.execute(sql_text("SELECT set_config('enable_nestloop', 'off', true)"))
    yield
    await db.execute(sql_text("SELECT set_config('enable_nestloop', 'on', true)"))


async def one_at_a_time(db: AsyncSession, tenant_id: uuid.UUID) -> None:
    """Until the transaction ends no other changes the directory of the tenant."""
    await db.execute(
        select(func.pg_advisory_xact_lock(func.hashtextextended(f"directory:{tenant_id}", 0)))
    )


async def settle(db: AsyncSession, tenant_id: uuid.UUID) -> None:
    """Hide the whole person of whom one id is hidden, as entries are linked now."""
    row, kept = m.DirectoryPerson, m.DirectoryHidden
    linked = (row.tenant_id == tenant_id, row.member_id.is_not(None))
    members = union(
        select(row.member_id.label("id")).where(*linked, own_key().in_(hidden_keys(tenant_id))),
        select(kept.member_id).where(
            kept.tenant_id == tenant_id, kept.key == member_key(kept.member_id)
        ),
    ).cte("members")
    theirs = union_all(
        select(member_key(members.c.id).label("key"), members.c.id.label("member_id")),
        select(own_key(), row.member_id).where(*linked, row.member_id.in_(select(members.c.id))),
    ).subquery()
    new = insert(kept).from_select(
        ["id", "tenant_id", "key", "member_id"],
        select(func.gen_random_uuid(), literal(tenant_id), theirs.c.key, theirs.c.member_id),
    )
    async with hashed(db):
        await db.execute(
            new.on_conflict_do_update(
                constraint=_UNIQUE,
                set_={"member_id": new.excluded.member_id},
                where=kept.member_id.is_distinct_from(new.excluded.member_id),
            )
        )
        # Of an entry that is there still, but nobody's now.
        await db.execute(
            update(kept)
            .where(
                kept.tenant_id == tenant_id,
                kept.member_id.is_not(None),
                kept.key.in_(
                    select(own_key()).where(row.tenant_id == tenant_id, row.member_id.is_(None))
                ),
            )
            .values(member_id=None)
            .execution_options(synchronize_session=False)
        )


async def hide(db: AsyncSession, tenant_id: uuid.UUID, *keys: str) -> None:
    if keys:
        new = insert(m.DirectoryHidden).on_conflict_do_nothing(constraint=_UNIQUE)
        await db.execute(new, [{"id": uuid7(), "tenant_id": tenant_id, "key": key} for key in keys])
    await settle(db, tenant_id)


async def show(
    db: AsyncSession, tenant_id: uuid.UUID, key: str, member_id: uuid.UUID | None
) -> None:
    """The entry of this key and, once settled, all else of the member it is linked to."""
    kept = m.DirectoryHidden
    theirs = kept.key == key
    if member_id is not None:
        theirs = or_(theirs, kept.member_id == member_id)
    await db.execute(
        delete(kept)
        .where(kept.tenant_id == tenant_id, theirs)
        .execution_options(synchronize_session=False)
    )

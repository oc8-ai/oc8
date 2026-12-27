"""Who an administrator has hidden: `directory_hidden` keeps every key such a person was
ever known by, until they are shown again.

A key is an entry (its source and id there), a member, or an address. Whoever has one of
them is hidden, with all they are known by themselves, and so on: in doubt one person too
many. As it is kept, no later change of an address, link or entry shows anybody.

A change can only part what belongs together, so `settle` keeps it before one as well as
after. Of members only the address matters: it is written in many places, and a trigger
(migration 0200) keeps the old and the new one. What becomes known in between is worked
out by `hidden_ids` with each answer.
"""

from __future__ import annotations

import uuid
from collections import defaultdict
from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager

from sqlalchemy import (
    CTE,
    ColumnElement,
    Select,
    Text,
    cast,
    delete,
    func,
    literal,
    select,
    union_all,
    update,
)
from sqlalchemy import text as sql_text
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m
from oc8.db.base import uuid7


def entry_key(source: str, there: str) -> str:
    return f"{source}:{there}"


def own_key() -> ColumnElement[str]:
    """`entry_key` of a row of `directory_person`."""
    return m.DirectoryPerson.source + ":" + m.DirectoryPerson.there


def known_by(tenant_id: uuid.UUID) -> CTE:
    """`id` of each entry and member, also a removed one, with each `key` of theirs."""
    row, account = m.DirectoryPerson, m.OrgMember
    entries = row.tenant_id == tenant_id
    accounts = account.tenant_id == tenant_id
    # As in `oc8_keep_member_hidden` of migration 0200.
    address = func.lower(func.btrim(account.email))
    member = literal("member:")
    mail = literal("mail:")
    return union_all(
        select(row.id, own_key().label("key")).where(entries),
        select(row.id, mail + row.mail).where(entries, row.mail.is_not(None)),
        select(row.id, member + cast(row.member_id, Text)).where(
            entries, row.member_id.is_not(None)
        ),
        select(account.id, member + cast(account.id, Text)).where(accounts),
        select(account.id, mail + address).where(accounts, func.nullif(address, "").is_not(None)),
    ).cte("known")


def _all_keys(tenant_id: uuid.UUID, known: CTE) -> CTE:
    """All that leads to a hidden person. By keys and not by rows: with an address that
    many have, each step stays as long as they are."""
    kept = m.DirectoryHidden
    found = select(kept.key).where(kept.tenant_id == tenant_id).cte("hidden_keys", recursive=True)
    has, too = known.alias("has"), known.alias("too")
    return found.union(
        select(too.c.key).join(has, has.c.id == too.c.id).join(found, found.c.key == has.c.key)
    )


def hidden_ids(tenant_id: uuid.UUID) -> Select[tuple[uuid.UUID]]:
    """Of entries and members."""
    known = known_by(tenant_id)
    return select(known.c.id).where(known.c.key.in_(select(_all_keys(tenant_id, known).c.key)))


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
    """Keep all that hidden persons are known by now. Two found to be one become one."""
    kept = m.DirectoryHidden
    known = known_by(tenant_id)
    hit = known.alias("hit")
    hidden = select(hit.c.id).join(kept, kept.key == hit.c.key).where(kept.tenant_id == tenant_id)
    theirs = (
        select(known.c.id, known.c.key, kept.person)
        .outerjoin(kept, (kept.key == known.c.key) & (kept.tenant_id == tenant_id))
        .where(known.c.id.in_(hidden))
    )
    while await db.scalar(select(kept.id).where(kept.tenant_id == tenant_id).limit(1)):
        keys: dict[uuid.UUID, set[str]] = defaultdict(set)
        persons: dict[uuid.UUID, set[uuid.UUID]] = defaultdict(set)
        async with hashed(db):
            found = (await db.execute(theirs)).tuples().all()
        for id_, key, person in found:
            if person is None:
                keys[id_].add(key)
            else:
                persons[id_].add(person)
        now: dict[uuid.UUID, uuid.UUID] = {}

        def who(person: uuid.UUID, now: dict[uuid.UUID, uuid.UUID] = now) -> uuid.UUID:
            while person in now:
                person = now[person]
            return person

        for same in persons.values():
            first, *others = sorted({who(person) for person in same})
            now.update(dict.fromkeys(others, first))
        for person in now:
            await db.execute(
                update(kept)
                .where(kept.tenant_id == tenant_id, kept.person == person)
                .values(person=who(person))
                .execution_options(synchronize_session=False)
            )
        new = {key: who(min(persons[id_])) for id_, more in keys.items() for key in more}
        if not new:
            return
        await _keep(db, tenant_id, new)


async def hide(db: AsyncSession, tenant_id: uuid.UUID, key: str) -> None:
    await _keep(db, tenant_id, {key: uuid7()})
    await settle(db, tenant_id)


async def show(db: AsyncSession, tenant_id: uuid.UUID, person: uuid.UUID | None) -> None:
    kept = m.DirectoryHidden
    await db.execute(delete(kept).where(kept.tenant_id == tenant_id, kept.person == person))


async def person_of(db: AsyncSession, tenant_id: uuid.UUID, key: str) -> uuid.UUID | None:
    """The hidden person whose key this is, once settled."""
    kept = m.DirectoryHidden
    found: uuid.UUID | None = await db.scalar(
        select(kept.person).where(kept.tenant_id == tenant_id, kept.key == key)
    )
    return found


async def _keep(db: AsyncSession, tenant_id: uuid.UUID, persons: Mapping[str, uuid.UUID]) -> None:
    """`persons`: whose key it is, by key."""
    new = insert(m.DirectoryHidden).on_conflict_do_nothing(constraint="uq_directory_hidden_key")
    rows = [
        {"id": uuid7(), "tenant_id": tenant_id, "person": person, "key": key}
        for key, person in persons.items()
    ]
    await db.execute(new, rows)

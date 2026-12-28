"""The one place that tells of colleagues: name, department, job title and nothing else.

An entry with a link to a member is one person with them, and nothing else is: neither a
name nor an address says so. Which fetched one gets a link is up to
`store.replace_fetched`. The members without one are told, by name alone, only while
nobody was fetched. From then on the directory of the company is the list, with what was
typed.

With a member who was removed goes what was typed of them; whom the company's directory
still has, works there. Who is hidden is not told (`directory.hiding`).

An `id` is made for the answer. The one of a member would say that they have access to
oc8, and since when.
"""

from __future__ import annotations

import hashlib
import hmac
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, Final

from sqlalchemy import (
    ARRAY,
    CTE,
    ColumnElement,
    Integer,
    Text,
    and_,
    case,
    cast,
    false,
    func,
    literal,
    not_,
    null,
    or_,
    select,
    tuple_,
    type_coerce,
    union_all,
)
from sqlalchemy import text as sql_text
from sqlalchemy.dialects.postgresql import aggregate_order_by
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import InstrumentedAttribute

from oc8 import models as m
from oc8.config import get_settings
from oc8.directory.hiding import hashed, hidden_keys, member_key, own_key
from oc8.directory.texts import ADDRESS, GONE, SPACES, UNSEEN
from oc8.models.directory import DIRECTORY_CHARS
from oc8.world.paging import sealed_bytes, unsealed_bytes

#: `Organization.settings[DIRECTORY_SETTING]`; only an explicit True is on.
DIRECTORY_SETTING: Final = "directory"

#: The most people of one page.
MOST_PEOPLE: Final = 200

#: So many words of a search count: each costs time for everybody there is.
MOST_WORDS: Final = 8


@dataclass(frozen=True)
class Colleague:
    id: uuid.UUID
    name: str
    department: str | None
    job_title: str | None


@dataclass(frozen=True)
class Page[T]:
    items: list[T]
    #: What to go on with, `after`. None: there are no more.
    next: str | None


async def switched_on(db: AsyncSession, tenant_id: uuid.UUID) -> bool:
    settings = await db.scalar(
        select(m.Organization.settings).where(m.Organization.id == tenant_id)
    )
    return (settings or {}).get(DIRECTORY_SETTING) is True


async def people(
    db: AsyncSession, *, text: str | None, after: str | None, limit: int
) -> Page[Colleague]:
    """By name. `text`: each of its words, up to `MOST_WORDS`, is in the name, department
    or job title as they are shown; nothing else is searched. `after`: the `next` of the
    page before, for the same `text`; raises ValueError for another. Nobody while the
    directory is off."""
    wanted = " ".join((text or "").split())
    bound = await db.scalar(sql_text("SELECT current_setting('app.tenant_id', true)"))
    if not bound:
        return Page([], None)
    tenant_id = uuid.UUID(bound)
    question = ("directory", tenant_id, wanted)
    place = place_in(after, question)
    if "\0" in wanted or not await switched_on(db, tenant_id):
        return Page([], None)
    person = _persons(tenant_id)
    order = func.lower(person.c.name)
    found = select(person, order.label("place")).where(
        person.c.name.is_not(None),
        *matching(wanted, person.c.name, person.c.department, person.c.job_title),
    )
    if place is not None:
        found = found.where(tuple_(order, person.c.id) > tuple_(*map(literal, place)))
    limit = max(1, min(limit, MOST_PEOPLE))
    async with hashed(db):
        rows = (await db.execute(found.order_by(order, person.c.id).limit(limit + 1))).all()
    told = rows[:limit]
    return Page(
        [
            Colleague(_told_id(tenant_id, row.id), row.name, row.department, row.job_title)
            for row in told
        ],
        place_after(told[-1].place, told[-1].id, question) if len(rows) > limit else None,
    )


def matching(
    wanted: str, *fields: ColumnElement[Any] | InstrumentedAttribute[Any]
) -> list[ColumnElement[bool]]:
    return [
        or_(*(field.icontains(word, autoescape=True) for field in fields))
        for word in wanted.split()[:MOST_WORDS]
    ]


def place_after(name: str, key: uuid.UUID, question: Sequence[object]) -> str:
    """The cursor of a list that is sorted by a name in lower case and an id."""
    return sealed_bytes(key.bytes + name.encode(), question)


def place_in(cursor: str | None, question: Sequence[object]) -> tuple[str, uuid.UUID] | None:
    if cursor is None:
        return None
    plain = unsealed_bytes(cursor, question)
    return plain[16:].decode(), uuid.UUID(bytes=plain[:16])


def _shown(column: InstrumentedAttribute[Any]) -> ColumnElement[Any]:
    """What a member calls themselves, as `texts.fetched` would keep it. NULL for what
    nobody can read, and for what has an address in it: many accounts are named by theirs,
    which is told to nobody.

    Only for that: an entry was cleaned when it was written, and here it would be done for
    everybody there is, for each page."""
    line = func.translate(column, SPACES + GONE, " " * len(SPACES), type_=Text)
    line = func.btrim(func.regexp_replace(line, " {2,}", " ", "g"), type_=Text)
    text = func.btrim(func.left(line, DIRECTORY_CHARS), type_=Text)
    return case(
        (
            and_(
                text.regexp_match(f"[^{UNSEEN}]"),
                # The first costs nothing, and is true of nearly all.
                or_(func.strpos(line, "@") == 0, not_(line.regexp_match(ADDRESS))),
            ),
            text,
        ),
        else_=null(),
    )


def _told_id(tenant_id: uuid.UUID, row_id: uuid.UUID) -> uuid.UUID:
    """The same for the same person, and nothing can be read off it."""
    secret = b"oc8-directory-id\0" + get_settings().jwt_secret.encode()
    return uuid.UUID(
        bytes=hmac.digest(secret, tenant_id.bytes + row_id.bytes, hashlib.sha256)[:16], version=4
    )


def is_still_there(tenant_id: uuid.UUID) -> ColumnElement[bool]:
    """What was typed of a member goes with them. Who was fetched still works there."""
    row, account = m.DirectoryPerson, m.OrgMember
    works_here = select(account.id).where(
        account.tenant_id == tenant_id, account.deleted_at.is_(None)
    )
    return or_(row.source != "hand", row.member_id.is_(None), row.member_id.in_(works_here))


def _persons(tenant_id: uuid.UUID) -> CTE:
    """One row for each person who may be shown: `id` (of what is known first), `name`
    (NULL: none is known), `department`, `job_title`."""
    row, account = m.DirectoryPerson, m.OrgMember
    hidden = hidden_keys(tenant_id)
    typed = row.source == "hand"
    entries = select(
        func.coalesce(row.member_id, row.id).label("key"),
        # The company's directory says it first.
        case((typed, 1), else_=0).label("rank"),
        row.id,
        row.name.label("name"),
        row.department.label("department"),
        row.job_title.label("job_title"),
        own_key().in_(hidden).label("out"),
    ).where(row.tenant_id == tenant_id, is_still_there(tenant_id))
    is_fetched = select(row.id).where(row.tenant_id == tenant_id, not_(typed)).exists()
    members = select(
        account.id,
        literal(2, Integer),
        account.id,
        _shown(account.display_name),
        cast(null(), Text),
        cast(null(), Text),
        member_key(account.id).in_(hidden),
    ).where(account.tenant_id == tenant_id, account.deleted_at.is_(None), not_(is_fetched))
    part = union_all(entries, members).cte("part")

    def first(column: ColumnElement[Any]) -> Any:
        in_order = aggregate_order_by(column, part.c.rank, part.c.id)
        said = func.array_agg(in_order, type_=ARRAY(column.type))
        return type_coerce(said.filter(column.is_not(None)), ARRAY(column.type))[1]

    return (
        select(
            first(part.c.id).label("id"),
            first(part.c.name).label("name"),
            first(part.c.department).label("department"),
            first(part.c.job_title).label("job_title"),
        )
        .group_by(part.c.key)
        .having(func.bool_or(part.c.out).is_(false()))
        .cte("person")
    )

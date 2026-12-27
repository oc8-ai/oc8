"""The one place that tells of colleagues: name, department, job title and nothing else.

What oc8 knows of its members (by name alone) and what the directory says are put
together here, for display only: nothing is stored of it and nobody's right hangs on it.
A person is told once, by the link an entry has to a member, else by an equal address
that exactly one entry of its source and one member have.

Hidden wins, in doubt over one person too many: a hidden entry hides every entry and
member it shares an address or a link with, those they share one with in turn, and so on
(`_hidden_keys`). That an address is not one person's alone matters only for what is shown
together. With a member who was removed goes what was typed of them; whom the company's
directory still has, works there.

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
from oc8.models.directory import DIRECTORY_CHARS
from oc8.world.paging import sealed_bytes, unsealed_bytes

#: `Organization.settings[DIRECTORY_SETTING]`; only an explicit True is on.
DIRECTORY_SETTING: Final = "directory"

#: The most people of one page.
MOST_PEOPLE: Final = 200

#: Many accounts are named by their address, which is told to nobody.
_ADDRESS: Final = r"[^@\s]@[^@\s]"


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
    """By name. `text`: each of its words is in the name, department or job title as they
    are shown; nothing else is searched. `after`: the `next` of the page before, for the
    same `text`; raises ValueError for another. Nobody while the directory is off."""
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
    # With a nested loop, a wrong guess of how many people there are costs minutes.
    await db.execute(sql_text("SELECT set_config('enable_nestloop', 'off', true)"))
    rows = (await db.execute(found.order_by(order, person.c.id).limit(limit + 1))).all()
    await db.execute(sql_text("SELECT set_config('enable_nestloop', 'on', true)"))
    shown = rows[:limit]
    return Page(
        [
            Colleague(_told_id(tenant_id, row.id), row.name, row.department, row.job_title)
            for row in shown
        ],
        place_after(shown[-1].place, shown[-1].id, question) if len(rows) > limit else None,
    )


def matching(
    wanted: str, *fields: ColumnElement[Any] | InstrumentedAttribute[Any]
) -> list[ColumnElement[bool]]:
    return [
        or_(*(field.icontains(word, autoescape=True) for field in fields))
        for word in wanted.split()
    ]


def place_after(name: str, key: uuid.UUID, question: Sequence[object]) -> str:
    """The cursor of a list that is sorted by a name in lower case and an id."""
    return sealed_bytes(key.bytes + name.encode(), question)


def place_in(cursor: str | None, question: Sequence[object]) -> tuple[str, uuid.UUID] | None:
    if cursor is None:
        return None
    plain = unsealed_bytes(cursor, question)
    return plain[16:].decode(), uuid.UUID(bytes=plain[:16])


def _name(column: ColumnElement[Any]) -> ColumnElement[Any]:
    name = func.left(func.btrim(column), DIRECTORY_CHARS)
    return case((or_(name == "", column.regexp_match(_ADDRESS)), null()), else_=name)


def _told_id(tenant_id: uuid.UUID, row_id: uuid.UUID) -> uuid.UUID:
    """The same for the same person, and nothing can be read off it."""
    secret = b"oc8-directory-id\0" + get_settings().jwt_secret.encode()
    return uuid.UUID(
        bytes=hmac.digest(secret, tenant_id.bytes + row_id.bytes, hashlib.sha256)[:16], version=4
    )


def _known_by(tenant_id: uuid.UUID) -> CTE:
    """`id` of each entry and member, also a removed one, with each `key` it is known by:
    an address, or a member."""
    row, account = m.DirectoryPerson, m.OrgMember
    entries = row.tenant_id == tenant_id
    accounts = account.tenant_id == tenant_id
    own_mail = func.lower(func.btrim(account.email))
    return union_all(
        select(row.id, row.mail.label("key")).where(entries, row.mail.is_not(None)),
        select(row.id, cast(row.member_id, Text)).where(entries, row.member_id.is_not(None)),
        select(row.id, func.unnest(row.former_mails)).where(entries),
        select(row.id, cast(func.unnest(row.former_member_ids), Text)).where(entries),
        select(account.id, cast(account.id, Text)).where(accounts),
        select(account.id, own_mail).where(accounts, func.nullif(own_mail, "").is_not(None)),
    ).cte("known")


def _hidden_keys(tenant_id: uuid.UUID, known: CTE) -> CTE:
    """All that leads to a hidden person. By keys and not by rows: with an address that
    many have, each step stays as long as they are."""
    row = m.DirectoryPerson
    found = (
        select(known.c.key)
        .join(row, row.id == known.c.id)
        .where(row.tenant_id == tenant_id, row.hidden)
        .cte("hidden_keys", recursive=True)
    )
    has, too = known.alias("has"), known.alias("too")
    return found.union(
        select(too.c.key).join(has, has.c.id == too.c.id).join(found, found.c.key == has.c.key)
    )


def _persons(tenant_id: uuid.UUID) -> CTE:
    """One row for each person who may be shown: `id` (of what is known first), `name`
    (NULL: none is known), `department`, `job_title`."""
    row, account = m.DirectoryPerson, m.OrgMember
    entry = (
        select(
            row.id,
            row.source,
            row.name,
            row.department,
            row.job_title,
            row.member_id,
            row.mail,
            row.hidden,
            func.count().over(partition_by=(row.source, row.mail)).label("same"),
        )
        .where(row.tenant_id == tenant_id)
        .cte("entry")
    )
    address = func.nullif(func.lower(func.btrim(account.email)), "")
    member = (
        select(
            account.id,
            account.display_name.label("name"),
            address.label("mail"),
            func.count().over(partition_by=address).label("same"),
        )
        .where(account.tenant_id == tenant_id, account.deleted_at.is_(None))
        .cte("member")
    )

    # An entry and a member of the same address, unless either is linked already.
    linked = (
        select(entry.c.member_id, entry.c.source)
        .where(entry.c.member_id.is_not(None))
        .distinct()
        .cte("linked")
    )
    by_mail = (
        select(
            entry.c.id.label("entry_id"),
            member.c.id.label("member_id"),
        )
        .join(member, member.c.mail == entry.c.mail)
        .outerjoin(
            linked, and_(linked.c.member_id == member.c.id, linked.c.source == entry.c.source)
        )
        .where(
            entry.c.member_id.is_(None),
            linked.c.member_id.is_(None),
            entry.c.same == 1,
            member.c.same == 1,
        )
        .cte("by_mail")
    )

    known = _known_by(tenant_id)
    out = select(known.c.id).where(known.c.key.in_(select(_hidden_keys(tenant_id, known).c.key)))
    placed = (
        select(entry, func.coalesce(entry.c.member_id, by_mail.c.member_id).label("person"))
        .outerjoin(by_mail, by_mail.c.entry_id == entry.c.id)
        .cte("placed")
    )
    # Typed and fetched, of one address.
    other = placed.alias("other")
    typed = placed.c.source == "hand"
    key = func.coalesce(placed.c.person, other.c.person, case((typed, other.c.id)), placed.c.id)
    entries = (
        select(
            key.label("key"),
            # The company's directory says it first.
            case((typed, 1), else_=0).label("rank"),
            placed.c.id,
            _name(placed.c.name).label("name"),
            placed.c.department,
            placed.c.job_title,
            or_(placed.c.hidden, placed.c.id.in_(out)).label("out"),
        )
        .outerjoin(
            other,
            and_(
                other.c.mail == placed.c.mail,
                other.c.same == 1,
                placed.c.same == 1,
                # An inequality of two sources, said so that it can be hashed.
                case((other.c.source == "hand", 1), else_=0) == case((typed, 0), else_=1),
            ),
        )
        .outerjoin(member, member.c.id == placed.c.member_id)
        # What was typed of a member goes with them. Who was fetched still works there.
        .where(
            or_(
                placed.c.source != "hand",
                placed.c.hidden,
                placed.c.member_id.is_(None),
                member.c.id.is_not(None),
            )
        )
    )
    members = select(
        member.c.id,
        literal(2, Integer),
        member.c.id,
        _name(member.c.name),
        cast(null(), Text),
        cast(null(), Text),
        member.c.id.in_(out),
    )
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

"""What an administrator types, hides and has fetched of the company directory. Adds and
flushes only; the caller owns the commit.

That a typed address is also another's is told to nobody, the administrator included:
the entry is taken as any other."""

from __future__ import annotations

import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Final

from sqlalchemy import (
    ColumnElement,
    all_,
    and_,
    case,
    delete,
    func,
    literal,
    select,
    tuple_,
    update,
)
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import InstrumentedAttribute

from oc8 import models as m
from oc8.audit import append_event
from oc8.auth.principal import Principal
from oc8.data_rights.systems import member_of
from oc8.db.base import uuid7
from oc8.db.lists import one_of
from oc8.directory.read import (
    DIRECTORY_SETTING,
    MOST_PEOPLE,
    Page,
    matching,
    place_after,
    place_in,
)
from oc8.models.directory import DIRECTORY_CHARS

HAND: Final = "hand"

#: The columns an administrator may type.
TYPED: Final = ("name", "department", "job_title", "mail", "member_id", "hidden")


class UnknownMember(ValueError):
    """The entry was to be of a member there is not."""


class Fetched(ValueError):
    """What the company's directory says is changed there; here it can only be hidden."""


@dataclass(frozen=True)
class FetchedPerson:
    #: The person's id there.
    there: str
    name: str
    department: str | None = None
    job_title: str | None = None
    mail: str | None = None
    member_id: uuid.UUID | None = None


async def switch(db: AsyncSession, principal: Principal, *, on: bool) -> bool:
    """False: there is no such organisation."""
    organization = await db.get(m.Organization, principal.tenant_id, with_for_update=True)
    if organization is None:
        return False
    before = organization.settings.get(DIRECTORY_SETTING) is True
    if before is on:
        return True
    organization.settings = {**organization.settings, DIRECTORY_SETTING: on}
    await append_event(
        db,
        tenant_id=principal.tenant_id,
        actor_type="operator",
        actor_id=await member_of(db, principal),
        category="admin",
        action="organization.settings.updated",
        resource={
            "organization_id": str(organization.id),
            "by": principal.subject,
            "before": {DIRECTORY_SETTING: before},
            "after": {DIRECTORY_SETTING: on},
        },
        principal=principal,
    )
    return True


async def entries(
    db: AsyncSession, tenant_id: uuid.UUID, *, text: str, after: str | None, limit: int
) -> Page[m.DirectoryPerson]:
    """All of them, the hidden ones too, for who manages them: one that lost its name comes
    last. `after` as in `read.people`."""
    row = m.DirectoryPerson
    wanted = " ".join(text.split())
    question = ("directory-entries", tenant_id, wanted)
    place = place_in(after, question)
    # After every name, whatever the sorting of the database.
    nameless = row.name.is_(None)
    order = func.lower(func.coalesce(row.name, ""))
    found = select(row, order).where(
        row.tenant_id == tenant_id, *matching(wanted, row.name, row.department, row.job_title)
    )
    if place is not None:
        name, last = place
        at = tuple_(literal(name == ""), literal(name), literal(last))
        found = found.where(tuple_(nameless, order, row.id) > at)
    limit = max(1, min(limit, MOST_PEOPLE))
    rows = (await db.execute(found.order_by(nameless, order, row.id).limit(limit + 1))).all()
    shown = [(one, name) for one, name in rows[:limit]]
    more = len(rows) > limit
    return Page(
        [one for one, _ in shown],
        place_after(shown[-1][1], shown[-1][0].id, question) if more else None,
    )


async def add(
    db: AsyncSession, principal: Principal, typed: Mapping[str, Any]
) -> m.DirectoryPerson:
    await _known_member(db, principal.tenant_id, typed.get("member_id"))
    id_ = uuid7()
    row = m.DirectoryPerson(
        id=id_, tenant_id=principal.tenant_id, source=HAND, there=str(id_), **typed
    )
    db.add(row)
    await db.flush()
    await _audit(db, principal, "directory.entry.added", row)
    return row


async def change(
    db: AsyncSession, principal: Principal, id_: uuid.UUID, typed: Mapping[str, Any]
) -> m.DirectoryPerson | None:
    """None: there is none."""
    row = await _entry(db, principal.tenant_id, id_)
    if row is None:
        return None
    if row.source != HAND and set(typed) - {"hidden"}:
        raise Fetched
    changed = {name: value for name, value in typed.items() if getattr(row, name) != value}
    if not changed:
        return row
    await _known_member(db, principal.tenant_id, changed.get("member_id"))
    if changed.get("hidden") is False:
        row.former_mails, row.former_member_ids = [], []
    if row.name is None:
        # It said nothing but that; the next reading brings the person.
        row.hidden = False
        await db.delete(row)
    else:
        for name, value in changed.items():
            setattr(row, name, value)
    await db.flush()
    await _audit(db, principal, "directory.entry.changed", row, sorted(changed))
    return row


async def remove(db: AsyncSession, principal: Principal, id_: uuid.UUID) -> bool:
    """False: there is none."""
    row = await _entry(db, principal.tenant_id, id_)
    if row is None:
        return False
    if row.source != HAND:
        raise Fetched
    await db.delete(row)
    await db.flush()
    await _audit(db, principal, "directory.entry.removed", row)
    return True


async def replace_fetched(
    db: AsyncSession, tenant_id: uuid.UUID, source: str, persons: Sequence[FetchedPerson]
) -> None:
    """Take a whole reading of `source` for the one before. Who was hidden stays so, also
    when they are gone from there: they may come back, and may still be a member. Of them
    is kept only what hides them, with what they were known by before this reading."""
    row = m.DirectoryPerson
    mine = (row.tenant_id == tenant_id, row.source == source)
    # One reading at a time.
    await db.execute(
        select(func.pg_advisory_xact_lock(func.hashtextextended(f"directory:{tenant_id}", 0)))
    )
    read = {one.there: one for one in persons if one.name.strip()}
    before = (await db.execute(select(row.id, row.there).where(*mine))).tuples()
    gone = [id_ for id_, there in before if there not in read]
    await db.execute(delete(row).where(*mine, one_of(row.id, gone), row.hidden.is_(False)))
    await db.execute(
        update(row)
        .where(*mine, one_of(row.id, gone))
        .values(name=None, department=None, job_title=None)
        .execution_options(synchronize_session=False)
    )
    if not read:
        return
    new = insert(row)
    said = ("name", "department", "job_title", "mail", "member_id")
    known = {name: new.excluded[name] for name in said} | {
        "former_mails": _and_former(row.former_mails, row.mail, new.excluded.mail),
        "former_member_ids": _and_former(
            row.former_member_ids, row.member_id, new.excluded.member_id
        ),
    }
    await db.execute(
        new.on_conflict_do_update(
            constraint="uq_directory_person_there",
            set_=known,
        ),
        [
            {
                "id": uuid7(),
                "tenant_id": tenant_id,
                "source": source,
                "there": one.there,
                "name": _short(one.name),
                "department": _short(one.department),
                "job_title": _short(one.job_title),
                "mail": (one.mail or "").strip().lower() or None,
                "member_id": one.member_id,
                "hidden": False,
            }
            for one in read.values()
        ],
    )


def _and_former(
    former: InstrumentedAttribute[Any], was: InstrumentedAttribute[Any], now: ColumnElement[Any]
) -> ColumnElement[Any]:
    is_new = and_(
        m.DirectoryPerson.hidden,
        was.is_not(None),
        was.is_distinct_from(now),
        was != all_(former),
    )
    return case((is_new, func.array_append(former, was)), else_=former)


def _short(text: str | None) -> str | None:
    return " ".join((text or "").replace("\0", "").split())[:DIRECTORY_CHARS].strip() or None


async def _entry(
    db: AsyncSession, tenant_id: uuid.UUID, id_: uuid.UUID
) -> m.DirectoryPerson | None:
    row = m.DirectoryPerson
    found: m.DirectoryPerson | None = await db.scalar(
        select(row).where(row.id == id_, row.tenant_id == tenant_id).with_for_update()
    )
    return found


async def _known_member(
    db: AsyncSession, tenant_id: uuid.UUID, member_id: uuid.UUID | None
) -> None:
    if member_id is None:
        return
    member = m.OrgMember
    known = select(member.id).where(
        member.id == member_id, member.tenant_id == tenant_id, member.deleted_at.is_(None)
    )
    if await db.scalar(known) is None:
        raise UnknownMember


async def _audit(
    db: AsyncSession,
    principal: Principal,
    action: str,
    row: m.DirectoryPerson,
    changed: Sequence[str] = (),
) -> None:
    """Which entry and which of its fields. Not what is in them: who reads the audit need
    not know who is hidden, and a name there could never be erased."""
    resource: dict[str, object] = {"entry_id": str(row.id)}
    if changed:
        resource["fields"] = list(changed)
    await append_event(
        db,
        tenant_id=principal.tenant_id,
        actor_type="operator",
        actor_id=await member_of(db, principal),
        category="directory",
        action=action,
        resource=resource,
        principal=principal,
    )

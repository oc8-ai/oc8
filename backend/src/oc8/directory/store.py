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
    Text,
    and_,
    case,
    cast,
    delete,
    func,
    literal,
    null,
    select,
    true,
    tuple_,
    union_all,
)
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m
from oc8.audit import append_event
from oc8.auth.principal import Principal
from oc8.data_rights.systems import member_of
from oc8.db.base import uuid7
from oc8.db.lists import one_of
from oc8.directory.hiding import (
    entry_key,
    hashed,
    hidden_ids,
    hide,
    one_at_a_time,
    own_key,
    person_of,
    settle,
    show,
)
from oc8.directory.read import (
    DIRECTORY_SETTING,
    MOST_PEOPLE,
    Page,
    matching,
    place_after,
    place_in,
    shown,
)
from oc8.directory.texts import fetched

HAND: Final = "hand"
MICROSOFT: Final = "microsoft"

#: The columns an administrator may type.
TYPED: Final = ("name", "department", "job_title", "mail", "member_id", "hidden")


class UnknownMember(ValueError):
    """The entry was to be of a member there is not."""


class Fetched(ValueError):
    """What the company's directory says is changed there; here it can only be hidden."""


@dataclass(frozen=True)
class Entry:
    """As whoever manages the directory sees it."""

    id: uuid.UUID
    #: None: nothing is left of a hidden person but that they are.
    name: str | None
    department: str | None
    job_title: str | None
    source: str
    #: Also if it is another entry of the same person that was hidden.
    hidden: bool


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
) -> Page[Entry]:
    """All of them, the hidden ones too, for who manages them. After every name come those
    hidden of whom no entry is left. `after` as in `read.people`."""
    row = m.DirectoryPerson
    kept = m.DirectoryHidden
    wanted = " ".join(text.split())
    question = ("directory-entries", tenant_id, wanted)
    place = place_in(after, question)
    said = (shown(row.name), shown(row.department), shown(row.job_title))
    named = select(
        row.id,
        said[0].label("name"),
        said[1].label("department"),
        said[2].label("job_title"),
        row.source,
        row.id.in_(hidden_ids(tenant_id)).label("hidden"),
        func.lower(func.coalesce(said[0], "")).label("place"),
    ).where(row.tenant_id == tenant_id, *matching(wanted, *said))
    nothing = cast(null(), Text)
    typed = func.bool_and(kept.key.not_like(f"{MICROSOFT}:%"))
    nameless = (
        select(
            kept.person,
            nothing,
            nothing,
            nothing,
            case((typed, HAND), else_=MICROSOFT),
            true(),
            literal(""),
        )
        .outerjoin(row, and_(row.tenant_id == tenant_id, own_key() == kept.key))
        .where(kept.tenant_id == tenant_id)
        .group_by(kept.person)
        .having(func.count(row.id) == 0)
    )
    found = (named if wanted else union_all(named, nameless)).subquery()
    # Said so, as the sorting of the database may put "" anywhere.
    order = (found.c.name.is_(None), found.c.place, found.c.id)
    asked = select(found)
    if place is not None:
        name, last = place
        at = tuple_(literal(name == ""), literal(name), literal(last))
        asked = asked.where(tuple_(*order) > at)
    limit = max(1, min(limit, MOST_PEOPLE))
    async with hashed(db):
        rows = (await db.execute(asked.order_by(*order).limit(limit + 1))).all()
    told = rows[:limit]
    return Page(
        [
            Entry(one.id, one.name, one.department, one.job_title, one.source, one.hidden)
            for one in told
        ],
        place_after(told[-1].place, told[-1].id, question) if len(rows) > limit else None,
    )


async def add(db: AsyncSession, principal: Principal, typed: Mapping[str, Any]) -> Entry:
    tenant_id = principal.tenant_id
    await one_at_a_time(db, tenant_id)
    await _known_member(db, tenant_id, typed.get("member_id"))
    id_ = uuid7()
    said = {name: value for name, value in typed.items() if name != "hidden"}
    row = m.DirectoryPerson(id=id_, tenant_id=tenant_id, source=HAND, there=str(id_), **said)
    db.add(row)
    await db.flush()
    if typed.get("hidden"):
        await hide(db, tenant_id, entry_key(row.source, row.there))
    else:
        await settle(db, tenant_id)
    await _audit(db, principal, "directory.entry.added", id_)
    return await _told(db, row)


async def change(
    db: AsyncSession, principal: Principal, id_: uuid.UUID, typed: Mapping[str, Any]
) -> Entry | None:
    """None: there is none. Showing one again shows the whole person."""
    tenant_id = principal.tenant_id
    await one_at_a_time(db, tenant_id)
    await settle(db, tenant_id)
    row = await _entry(db, tenant_id, id_)
    if row is None:
        return await _change_nameless(db, principal, id_, typed)
    if row.source != HAND and set(typed) - {"hidden"}:
        raise Fetched
    before = await _told(db, row)
    changed = {
        name: value
        for name, value in typed.items()
        if getattr(before if name == "hidden" else row, name) != value
    }
    if not changed:
        return before
    await _known_member(db, tenant_id, changed.get("member_id"))
    for name in changed.keys() - {"hidden"}:
        setattr(row, name, changed[name])
    await db.flush()
    key = entry_key(row.source, row.there)
    if changed.get("hidden"):
        await hide(db, tenant_id, key)
    else:
        await settle(db, tenant_id)
    if changed.get("hidden") is False:
        await show(db, tenant_id, await person_of(db, tenant_id, key))
    await _audit(db, principal, "directory.entry.changed", id_, sorted(changed))
    return await _told(db, row)


async def _change_nameless(
    db: AsyncSession, principal: Principal, person: uuid.UUID, typed: Mapping[str, Any]
) -> Entry | None:
    source = await _nameless(db, principal.tenant_id, person)
    if source is None:
        return None
    if set(typed) - {"hidden"}:
        raise Fetched
    hidden = typed.get("hidden", True)
    if not hidden:
        await show(db, principal.tenant_id, person)
        await _audit(db, principal, "directory.entry.changed", person, ["hidden"])
    return Entry(person, None, None, None, source, hidden)


async def remove(db: AsyncSession, principal: Principal, id_: uuid.UUID) -> bool:
    """False: there is none. Whoever was hidden by it stays so."""
    tenant_id = principal.tenant_id
    await one_at_a_time(db, tenant_id)
    row = await _entry(db, tenant_id, id_)
    if row is None:
        if await _nameless(db, tenant_id, id_) is not None:
            raise Fetched
        return False
    if row.source != HAND:
        raise Fetched
    await settle(db, tenant_id)
    await db.delete(row)
    await db.flush()
    await _audit(db, principal, "directory.entry.removed", id_)
    return True


async def replace_fetched(
    db: AsyncSession, tenant_id: uuid.UUID, source: str, persons: Sequence[FetchedPerson]
) -> int:
    """Take a whole reading of `source` for the one before. Who was hidden stays so, also
    when they are gone from there or come back. How many were left out, as their name
    cannot be read or is an address."""
    row = m.DirectoryPerson
    mine = (row.tenant_id == tenant_id, row.source == source)
    await one_at_a_time(db, tenant_id)
    await settle(db, tenant_id)
    read = {
        one.there: {
            "id": uuid7(),
            "tenant_id": tenant_id,
            "source": source,
            "there": one.there,
            "name": name,
            "department": fetched(one.department),
            "job_title": fetched(one.job_title),
            "mail": (one.mail or "").strip().lower() or None,
            "member_id": one.member_id,
        }
        for one in persons
        if (name := fetched(one.name)) is not None
    }
    before = (await db.execute(select(row.id, row.there).where(*mine))).tuples()
    gone = [id_ for id_, there in before if there not in read]
    await db.execute(delete(row).where(*mine, one_of(row.id, gone)))
    if read:
        new = insert(row)
        said = ("name", "department", "job_title", "mail", "member_id")
        known = new.on_conflict_do_update(
            constraint="uq_directory_person_there",
            set_={name: new.excluded[name] for name in said},
        )
        await db.execute(known, list(read.values()))
        await settle(db, tenant_id)
    return len(persons) - len(read)


async def _told(db: AsyncSession, row: m.DirectoryPerson) -> Entry:
    """Once settled."""
    person = await person_of(db, row.tenant_id, entry_key(row.source, row.there))
    return Entry(
        row.id, row.name, row.department, row.job_title, row.source, hidden=person is not None
    )


async def _nameless(db: AsyncSession, tenant_id: uuid.UUID, person: uuid.UUID) -> str | None:
    """Where a hidden person of whom no entry is left was from. None: there is none."""
    kept = m.DirectoryHidden
    theirs = select(kept.key).where(kept.tenant_id == tenant_id, kept.person == person)
    keys = list(await db.scalars(theirs))
    row = m.DirectoryPerson
    still = select(row.id).where(row.tenant_id == tenant_id, one_of(own_key(), keys)).limit(1)
    if not keys or await db.scalar(still) is not None:
        return None
    return MICROSOFT if any(key.startswith(f"{MICROSOFT}:") for key in keys) else HAND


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
    entry_id: uuid.UUID,
    changed: Sequence[str] = (),
) -> None:
    """Which entry and which of its fields. Not what is in them: who reads the audit need
    not know who is hidden, and a name there could never be erased."""
    resource: dict[str, object] = {"entry_id": str(entry_id)}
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

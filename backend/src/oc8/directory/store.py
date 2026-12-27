"""What an administrator types, hides and has fetched of the company directory. Adds and
flushes only; the caller owns the commit."""

from __future__ import annotations

import uuid
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Final

from sqlalchemy import (
    ARRAY,
    Text,
    Uuid,
    and_,
    case,
    cast,
    delete,
    func,
    literal,
    null,
    or_,
    select,
    true,
    tuple_,
    union_all,
    update,
)
from sqlalchemy.dialects.postgresql import aggregate_order_by, insert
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
    hidden_keys,
    hide,
    one_at_a_time,
    own_key,
    settle,
    show,
)
from oc8.directory.read import (
    MOST_PEOPLE,
    Page,
    is_still_there,
    matching,
    place_after,
    place_in,
)
from oc8.directory.texts import fetched

HAND: Final = "hand"
MICROSOFT: Final = "microsoft"

#: The columns an administrator may type.
TYPED: Final = ("name", "department", "job_title", "member_id", "hidden")


class UnknownMember(ValueError):
    """The entry was to be of a member there is not."""


class MemberHasEntry(ValueError):
    """The entry was to be of a member who has a typed one."""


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
    #: Who signed in to that account.
    members: frozenset[uuid.UUID] = frozenset()


async def entries(
    db: AsyncSession,
    tenant_id: uuid.UUID,
    *,
    text: str,
    after: str | None,
    limit: int,
    hidden: bool | None = None,
) -> Page[Entry]:
    """All of them, the hidden ones too, for who manages them. After every name come those
    hidden of whom no entry is left. What was typed of a member who was removed is told to
    nobody, and is listed only while it is hidden.

    `hidden`: only who is, or only who is not. `after` as in `read.people`, for the same
    `text` and `hidden`."""
    row = m.DirectoryPerson
    kept = m.DirectoryHidden
    wanted = " ".join(text.split())
    question = ("directory-entries", tenant_id, wanted, hidden)
    place = place_in(after, question)
    said = (row.name, row.department, row.job_title)
    is_hidden = own_key().in_(hidden_keys(tenant_id))
    named = select(
        row.id,
        *said,
        row.source,
        is_hidden.label("hidden"),
        func.lower(row.name).label("place"),
    ).where(
        row.tenant_id == tenant_id,
        or_(is_still_there(tenant_id), is_hidden),
        *matching(wanted, *said),
    )
    nothing = cast(null(), Text)
    typed = func.bool_and(kept.key.not_like(f"{MICROSOFT}:%"))
    nameless = (
        select(
            func.array_agg(aggregate_order_by(kept.id, kept.id), type_=ARRAY(Uuid))[1],
            nothing,
            nothing,
            nothing,
            case((typed, HAND), else_=MICROSOFT),
            true(),
            literal(""),
        )
        .outerjoin(row, and_(row.tenant_id == tenant_id, own_key() == kept.key))
        .where(kept.tenant_id == tenant_id)
        .group_by(func.coalesce(kept.member_id, kept.id))
        .having(func.count(row.id) == 0)
    )
    found = (named if wanted else union_all(named, nameless)).subquery()
    # Said so, as the sorting of the database may put "" anywhere.
    order = (found.c.name.is_(None), found.c.place, found.c.id)
    asked = select(found)
    if hidden is not None:
        asked = asked.where(found.c.hidden.is_(hidden))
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
    await _may_be_of(db, tenant_id, typed.get("member_id"))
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
    await _may_be_of(db, tenant_id, changed.get("member_id"))
    for name in changed.keys() - {"hidden"}:
        setattr(row, name, changed[name])
    await db.flush()
    key = entry_key(row.source, row.there)
    if changed.get("hidden"):
        await hide(db, tenant_id, key)
    else:
        await settle(db, tenant_id)
    if changed.get("hidden") is False:
        await show(db, tenant_id, key, row.member_id)
    await _audit(db, principal, "directory.entry.changed", id_, sorted(changed))
    return await _told(db, row)


async def _change_nameless(
    db: AsyncSession, principal: Principal, id_: uuid.UUID, typed: Mapping[str, Any]
) -> Entry | None:
    found = await _nameless(db, principal.tenant_id, id_)
    if found is None:
        return None
    source, one = found
    if set(typed) - {"hidden"}:
        raise Fetched
    hidden = typed.get("hidden", True)
    if not hidden:
        await show(db, principal.tenant_id, one.key, one.member_id)
        await _audit(db, principal, "directory.entry.changed", id_, ["hidden"])
    return Entry(id_, None, None, None, source, hidden)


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
    await db.delete(row)
    await db.flush()
    await _audit(db, principal, "directory.entry.removed", id_)
    return True


async def replace_fetched(
    db: AsyncSession, tenant_id: uuid.UUID, source: str, persons: Sequence[FetchedPerson]
) -> int:
    """Take a whole reading of `source` for the one before. Who was hidden stays so, also
    when they are gone from there or come back. How many were left out, as their name
    cannot be read or is an address.

    An entry is a member's only if the two belong to each other alone. An account that
    several have, or one of several that a member has, may be a reception's: it would take
    somebody's place in the list, and hiding the one would hide the other.

    Only an administrator hides or shows. So no link is made between one who is hidden and
    one who is not: it would hide the other. The one exception is an entry that is new, of
    an account a hidden member is signed in to. It is hidden, link or not."""
    row = m.DirectoryPerson
    mine = (row.tenant_id == tenant_id, row.source == source)
    await one_at_a_time(db, tenant_id)
    read: dict[str, dict[str, Any]] = {
        one.there: {
            "id": uuid7(),
            "tenant_id": tenant_id,
            "source": source,
            "there": one.there,
            "name": name,
            "department": fetched(one.department),
            "job_title": fetched(one.job_title),
            "member_id": None,
        }
        for one in persons
        if (name := fetched(one.name)) is not None
    }
    signed_in = {one.there: one.members for one in persons if one.there in read}
    accounts = Counter(member for members in signed_in.values() for member in members)
    known = (await db.execute(select(row.there, row.id, row.member_id).where(*mine))).tuples()
    before = {there: (id_, member) for there, id_, member in known}
    hidden = set(await db.scalars(hidden_keys(tenant_id)))
    to_hide: list[str] = []
    for there, members in signed_in.items():
        key = entry_key(source, there)
        hidden_members = {one for one in members if entry_key("member", str(one)) in hidden}
        is_hidden = key in hidden
        if hidden_members and not is_hidden and there not in before:
            to_hide.append(key)
            is_hidden = True
        if len(members) != 1 or accounts[only := min(members)] != 1:
            continue
        if is_hidden is (only in hidden_members):
            read[there]["member_id"] = only
    gone = [id_ for there, (id_, _) in before.items() if there not in read]
    await db.execute(delete(row).where(*mine, one_of(row.id, gone)))
    # First of all, as a link may go from one entry to another.
    unlinked = [
        id_
        for there, (id_, member) in before.items()
        if member is not None and there in read and read[there]["member_id"] != member
    ]
    await db.execute(
        update(row)
        .where(*mine, one_of(row.id, unlinked))
        .values(member_id=None)
        .execution_options(synchronize_session=False)
    )
    if read:
        new = insert(row)
        said = ("name", "department", "job_title", "member_id")
        anew = new.on_conflict_do_update(
            constraint="uq_directory_person_there",
            set_={name: new.excluded[name] for name in said},
            # Most of them are as they were the day before.
            where=or_(*(getattr(row, one).is_distinct_from(new.excluded[one]) for one in said)),
        )
        await db.execute(anew, list(read.values()))
        await hide(db, tenant_id, *to_hide)
    return len(persons) - len(read)


async def _told(db: AsyncSession, row: m.DirectoryPerson) -> Entry:
    theirs = m.DirectoryHidden.key == entry_key(row.source, row.there)
    hidden = await db.scalar(hidden_keys(row.tenant_id).where(theirs)) is not None
    return Entry(row.id, row.name, row.department, row.job_title, row.source, hidden)


async def _nameless(
    db: AsyncSession, tenant_id: uuid.UUID, id_: uuid.UUID
) -> tuple[str, m.DirectoryHidden] | None:
    """A hidden person of whom no entry is left, and where they were from. None: there is
    none."""
    kept, row = m.DirectoryHidden, m.DirectoryPerson
    one = await db.scalar(select(kept).where(kept.tenant_id == tenant_id, kept.id == id_))
    if one is None:
        return None
    keys = [one.key]
    if one.member_id is not None:
        theirs = hidden_keys(tenant_id).where(kept.member_id == one.member_id)
        keys = list(await db.scalars(theirs))
    still = select(row.id).where(row.tenant_id == tenant_id, one_of(own_key(), keys)).limit(1)
    if await db.scalar(still) is not None:
        return None
    return MICROSOFT if any(key.startswith(f"{MICROSOFT}:") for key in keys) else HAND, one


async def _entry(
    db: AsyncSession, tenant_id: uuid.UUID, id_: uuid.UUID
) -> m.DirectoryPerson | None:
    row = m.DirectoryPerson
    found: m.DirectoryPerson | None = await db.scalar(
        select(row).where(row.id == id_, row.tenant_id == tenant_id).with_for_update()
    )
    return found


async def _may_be_of(db: AsyncSession, tenant_id: uuid.UUID, member_id: uuid.UUID | None) -> None:
    """Of a new link."""
    if member_id is None:
        return
    member, row = m.OrgMember, m.DirectoryPerson
    known = select(member.id).where(
        member.id == member_id, member.tenant_id == tenant_id, member.deleted_at.is_(None)
    )
    if await db.scalar(known) is None:
        raise UnknownMember
    typed = select(row.id).where(
        row.tenant_id == tenant_id, row.source == HAND, row.member_id == member_id
    )
    if await db.scalar(typed) is not None:
        raise MemberHasEntry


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

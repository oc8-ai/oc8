"""What a member watches: for that member alone, whom the caller names from the session.

Their rows open only while they are bound (`db.session.bind_member`), right before each
statement: a question to a system ends the transaction. Nothing here is logged or audited:
that somebody watches a customer is personal."""

from __future__ import annotations

import datetime as dt
import uuid
from collections.abc import Collection
from dataclasses import dataclass
from typing import Final, Literal

from sqlalchemy import delete, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m
from oc8.db.lists import one_of
from oc8.db.session import bind_member
from oc8.notifications.service import NotificationKind
from oc8.world import read
from oc8.world.contract import EventCode
from oc8.world.joins import Name
from oc8.world.paging import Place
from oc8.world.sight import SeenRef, WorldSight
from oc8.world.watch.contract import WatchOn
from oc8.world.watch.knows import may_know

NOTICE: Final[NotificationKind] = "world.watch"
#: The most a member can have that have not ended.
MOST_WATCHES: Final = 50
#: What was told is shown so long, and of one watch so much.
TOLD_FOR: Final = dt.timedelta(days=30)
MOST_TOLD: Final = 200

State = Literal["on", "nothing_found", "ended"]


class TooMany(Exception):
    """They have `MOST_WATCHES` already."""


@dataclass(frozen=True, slots=True)
class Event:
    kind: str
    what: EventCode


@dataclass(frozen=True, slots=True)
class Link:
    kind: str
    open: bool


@dataclass(frozen=True, slots=True)
class On:
    kind: Literal["thing", "list"]
    record: read.Card | None
    list_kind: str | None


@dataclass(frozen=True, slots=True)
class Watch:
    id: uuid.UUID
    on: On
    events: list[Event]
    open_only: bool
    link: Link | None
    name: str | None
    own_login: bool
    state: State
    #: Since when a notice of it is unread.
    new_since: dt.datetime | None
    #: These tell their member. One that starts an agent is a trigger.
    agent: None = None


async def listed(
    db: AsyncSession, sight: WorldSight | None, *, tenant_id: uuid.UUID, member_id: uuid.UUID
) -> list[Watch]:
    """The member's, the newest first. `sight`: what they see of the map; None: they may not
    look at it, and it is as if nothing they watch were there."""
    row = m.WorldWatch
    await bind_member(db, member_id)
    found = await db.scalars(
        select(row)
        .where(row.tenant_id == tenant_id, row.member_id == member_id)
        .order_by(row.created_at.desc(), row.id.desc())
    )
    rows = found.all()
    await bind_member(db, None)
    if not rows:
        return []
    unread = await _unread(db, tenant_id, member_id)
    ons = {one.id: watched(one) for one in rows}
    cards: dict[Name, read.Card] = {}
    if sight is not None:
        names = {on.record_ref for on in ons.values() if on.record_ref is not None}
        cards = await read.cards(db, sight, names)
    not_all_read = await _not_all_read(db, tenant_id)
    told = []
    for one in rows:
        on = ons[one.id]
        record = cards.get(on.record_ref) if on.record_ref is not None else None
        state = "ended" if one.ended_at is not None else _state(sight, on, record, not_all_read)
        told.append(_told(one, on, record, state, unread.get(one.id)))
    return told


async def _not_all_read(db: AsyncSession, tenant_id: uuid.UUID) -> set[str]:
    """The systems of which more may come than is there: while one is read anew, as with
    another login, it was emptied first."""
    source = m.WorldSource
    asked = select(source.system_key).where(source.tenant_id == tenant_id)
    return set(await db.scalars(asked.where(source.state != "live")))


def _state(
    sight: WorldSight | None, on: WatchOn, record: read.Card | None, not_all_read: Collection[str]
) -> State:
    if sight is None:
        return "nothing_found"
    if on.list_kind is not None:
        return "on" if on.list_kind in sight.shows else "nothing_found"
    assert on.record_ref is not None
    # A system that did not answer may have it all the same, and so may one read anew.
    may_be_there = bool(sight.silent) or on.record_ref[0] in not_all_read
    return "on" if record is not None or may_be_there else "nothing_found"


def _told(
    row: m.WorldWatch,
    on: WatchOn,
    record: read.Card | None,
    state: State,
    new_since: dt.datetime | None = None,
) -> Watch:
    link = None
    if on.link_kind is not None and on.link_open is not None:
        link = Link(on.link_kind, on.link_open)
    return Watch(
        id=row.id,
        on=On(on.kind, record, on.list_kind),
        events=[Event(kind, what) for kind, what in on.events],
        open_only=on.open_only,
        link=link,
        name=row.name,
        own_login=row.own_login,
        state=state,
        new_since=new_since,
    )


async def add(
    db: AsyncSession,
    on: WatchOn,
    record: read.Card | None,
    *,
    tenant_id: uuid.UUID,
    member_id: uuid.UUID,
    name: str | None,
    own_login: bool,
) -> Watch:
    """`on`: what the member may see and the systems offer (`choices`), with `record` as they
    see it. It begins now by the database's clock, whatever `on` says. Raises TooMany."""
    row = m.WorldWatch
    # Two at once would both find a place for one.
    key = func.hashtextextended(f"world-watch\x1f{member_id}", 0)
    await db.execute(select(func.pg_advisory_xact_lock(key)))
    await bind_member(db, member_id)
    there = select(func.count()).where(
        row.tenant_id == tenant_id, row.member_id == member_id, row.ended_at.is_(None)
    )
    if (await db.scalar(there) or 0) >= MOST_WATCHES:
        raise TooMany
    columns = {part: value for part, value in on.as_config().items() if part != "since"}
    made = row(**columns, tenant_id=tenant_id, member_id=member_id, name=name, own_login=own_login)
    db.add(made)
    await db.flush()
    await bind_member(db, None)
    return _told(made, on, record, "on")


async def no_own_login(
    db: AsyncSession, watch_id: uuid.UUID, *, tenant_id: uuid.UUID, member_id: uuid.UUID
) -> bool:
    """The member takes back that their own login may be asked while they are away. False:
    there is no such watch of theirs."""
    row = m.WorldWatch
    await bind_member(db, member_id)
    found = await db.scalar(
        update(row)
        .where(row.id == watch_id, row.tenant_id == tenant_id, row.member_id == member_id)
        .values(own_login=False)
        .returning(row.id)
    )
    await bind_member(db, None)
    return found is not None


async def end(
    db: AsyncSession, watch_id: uuid.UUID, *, tenant_id: uuid.UUID, member_id: uuid.UUID
) -> bool:
    """It goes, with what happened at it and the notice that is still unread. False: as in
    `no_own_login`."""
    return bool(await _remove(db, tenant_id, member_id, only=[watch_id]))


async def forget_member(db: AsyncSession, *, tenant_id: uuid.UUID, member_id: uuid.UUID) -> None:
    """A member leaves: their row stays (a soft delete), so no foreign key does this."""
    await _remove(db, tenant_id, member_id)


async def _remove(
    db: AsyncSession,
    tenant_id: uuid.UUID,
    member_id: uuid.UUID,
    only: Collection[uuid.UUID] | None = None,
) -> list[uuid.UUID]:
    row, notice = m.WorldWatch, m.MemberNotification
    theirs = delete(row).where(row.tenant_id == tenant_id, row.member_id == member_id)
    if only is not None:
        theirs = theirs.where(one_of(row.id, only))
    await bind_member(db, member_id)
    gone = list(await db.scalars(theirs.returning(row.id)))
    await bind_member(db, None)
    await db.execute(
        delete(notice).where(
            notice.tenant_id == tenant_id,
            notice.member_id == member_id,
            notice.kind == NOTICE,
            notice.subject_id.in_(gone),
            notice.read_at.is_(None),
        )
    )
    return gone


async def news(
    db: AsyncSession,
    sight: WorldSight,
    watch_id: uuid.UUID,
    *,
    member_id: uuid.UUID,
    after: Place | None = None,
) -> read.History | None:
    """What the member was told of at a watch, the newest first, as far as they may know of
    it now. None: there is no such watch of theirs."""
    row, hit = m.WorldWatch, m.WorldWatchHit
    whose = row.id == watch_id, row.tenant_id == sight.tenant_id, row.member_id == member_id
    await bind_member(db, member_id)
    watch = await db.scalar(select(row).where(*whose))
    told = await db.scalars(
        select(hit.event_id)
        .where(hit.watch_id == watch_id, hit.member_id == member_id)
        .where(hit.told_at > func.now() - TOLD_FOR)
        .order_by(hit.told_at.desc(), hit.id.desc())
        .limit(MOST_TOLD)
    )
    ids = list(told)
    await bind_member(db, None)
    if watch is None:
        return None
    on = watched(watch)
    answers = await may_know(db, sight, [on], [(on, id_) for id_ in ids])
    seen = {id_: ref for id_, ref in zip(ids, answers, strict=True) if isinstance(ref, SeenRef)}
    return await read.happened(db, sight, seen, after=after)


def watched(row: m.WorldWatch) -> WatchOn:
    return WatchOn.parse({column.key: getattr(row, column.key) for column in row.__table__.columns})


async def _unread(
    db: AsyncSession, tenant_id: uuid.UUID, member_id: uuid.UUID
) -> dict[uuid.UUID | None, dt.datetime]:
    """By watch, since when a notice of it has been unread."""
    notice = m.MemberNotification
    rows = await db.execute(
        select(notice.subject_id, notice.created_at).where(
            notice.tenant_id == tenant_id,
            notice.member_id == member_id,
            notice.kind == NOTICE,
            notice.read_at.is_(None),
        )
    )
    return dict(rows.tuples().all())


__all__ = [
    "MOST_TOLD",
    "MOST_WATCHES",
    "NOTICE",
    "TOLD_FOR",
    "TooMany",
    "Watch",
    "add",
    "end",
    "forget_member",
    "listed",
    "news",
    "no_own_login",
    "watched",
]

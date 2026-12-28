"""What a member watches: for that member alone, whom the caller names from the session.

Their rows open only while they are bound (`db.session.bind_member`), right before each
statement: a question to a system ends the transaction. Nothing here is logged or audited:
that somebody watches a customer is personal."""

from __future__ import annotations

import datetime as dt
import uuid
from collections.abc import Collection
from dataclasses import dataclass, replace
from typing import Final, Literal

from sqlalchemy import ColumnElement, delete, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m
from oc8.collab.flow_finished import CORE_SOURCE
from oc8.data_rights.private_work import holds_private_words
from oc8.db.lists import one_of
from oc8.db.session import bind_member
from oc8.notifications.service import NotificationKind
from oc8.triggers.world import FINDS_NOTHING, not_a_watch
from oc8.world import read
from oc8.world.contract import EventCode
from oc8.world.joins import Name
from oc8.world.paging import Place
from oc8.world.sight import SeenRef, WorldSight, world_sight
from oc8.world.watch.contract import WORLD_CHANGED, WatchOn
from oc8.world.watch.knows import is_login_refused, may_know, seen_by
from oc8.world.watch.whom import Rests, sight_of, starter

NOTICE: Final[NotificationKind] = "world.watch"
#: The most a member can have that have not ended.
MOST_WATCHES: Final = 50
#: What was told is shown so long, and of one watch so much.
TOLD_FOR: Final = dt.timedelta(days=30)
MOST_TOLD: Final = 200

State = Literal["on", "nothing_found", "ended"]


class TooMany(Exception):
    """They have `MOST_WATCHES` already."""


class PrivateWords(Exception):
    """What it is made out of holds words that are for one person alone."""


@dataclass(frozen=True, slots=True)
class Event:
    kind: str
    what: EventCode


@dataclass(frozen=True, slots=True)
class Link:
    kind: str
    open: bool


@dataclass(frozen=True, slots=True)
class Named:
    id: uuid.UUID
    #: None: the list of the agents does not show it to the member any more.
    name: str | None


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
    #: The systems it is about do not all take that login (`own.refused`).
    own_login_refused: bool
    state: State
    #: Since when a notice of it is unread.
    new_since: dt.datetime | None
    #: Whom it starts: such a watch is a trigger. None: it tells its member.
    agent: Named | None = None
    #: False: the agent may not see what happened last, or the entry at all. None also where
    #: the member may not start it: what it sees is not theirs to know then.
    agent_finds: bool | None = None
    #: Why nothing starts it now.
    agent_rests: Rests | None = None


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
    rows: list[m.WorldWatch | m.Trigger] = list(found)
    await bind_member(db, None)
    started = await db.execute(
        select(m.Trigger, m.Agent)
        .outerjoin(m.Agent, m.Agent.id == m.Trigger.agent_id)
        .where(*_starting(tenant_id, member_id))
    )
    agents: dict[uuid.UUID, m.Agent | None] = {}
    for trigger, agent in started.tuples():
        rows.append(trigger)
        agents[trigger.id] = agent
    if not rows:
        return []
    rows.sort(key=lambda one: (one.created_at, one.id), reverse=True)
    unread = await _unread(db, tenant_id, member_id)
    ons = {one.id: watch_of(one) if isinstance(one, m.Trigger) else watched(one) for one in rows}
    cards: dict[Name, read.Card] = {}
    if sight is not None:
        sight = await seen_by(db, sight, ons.values())
        names = {on.record_ref for on in ons.values() if on.record_ref is not None}
        cards = await read.cards(db, sight, names)
    not_all_read = await _not_all_read(db, tenant_id)
    who = await starter(db, member_id) if agents else None
    told = []
    for one in rows:
        on = ons[one.id]
        record = cards.get(on.record_ref) if on.record_ref is not None else None
        ended = not one.enabled if isinstance(one, m.Trigger) else one.ended_at is not None
        state = "ended" if ended else _state(sight, on, record, not_all_read)
        refused = sight is not None and is_login_refused(sight, on)
        starts = agents.get(one.id)
        seen = _told(one, on, record, state, refused, unread.get(one.id), starts)
        if starts is not None:
            rests = who.why_not(starts) if who is not None else "not_allowed"
            if rests == "not_allowed":
                seen = replace(seen, agent_finds=None)
                if who is None or not await who.sees(db, starts):
                    seen = replace(seen, agent=Named(starts.id, None))
            seen = replace(seen, agent_rests=None if ended else rests)
        told.append(seen)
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
    silent = {sight.places[source_id] for source_id in sight.asking.silent}
    may_be_there = on.record_ref[:2] in silent or on.record_ref[0] in not_all_read
    return "on" if record is not None or may_be_there else "nothing_found"


def _told(
    row: m.WorldWatch | m.Trigger,
    on: WatchOn,
    record: read.Card | None,
    state: State,
    refused: bool = False,
    new_since: dt.datetime | None = None,
    agent: m.Agent | None = None,
) -> Watch:
    link = None
    if on.link_kind is not None and on.link_open is not None:
        link = Link(on.link_kind, on.link_open)
    own_login = isinstance(row, m.WorldWatch) and row.own_login
    return Watch(
        id=row.id,
        on=On(on.kind, record, on.list_kind),
        events=[Event(kind, what) for kind, what in on.events],
        open_only=on.open_only,
        link=link,
        name=row.name,
        own_login=own_login,
        own_login_refused=own_login and refused,
        state=state,
        new_since=new_since,
        agent=Named(agent.id, agent.name) if agent is not None else None,
        agent_finds=row.last_skip_reason != FINDS_NOTHING if isinstance(row, m.Trigger) else None,
    )


def _starting(tenant_id: uuid.UUID, member_id: uuid.UUID) -> tuple[ColumnElement[bool], ...]:
    """The member's that start an agent. No policy of the database holds these apart."""
    trigger = m.Trigger
    return (
        trigger.tenant_id == tenant_id,
        trigger.created_by_member_id == member_id,
        ~not_a_watch(),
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
    await _room_for_one(db, tenant_id, member_id)
    row = m.WorldWatch
    await bind_member(db, member_id)
    columns = {part: value for part, value in on.as_config().items() if part != "since"}
    made = row(**columns, tenant_id=tenant_id, member_id=member_id, name=name, own_login=own_login)
    db.add(made)
    await db.flush()
    await bind_member(db, None)
    return _told(made, on, record, "on")


async def _room_for_one(db: AsyncSession, tenant_id: uuid.UUID, member_id: uuid.UUID) -> None:
    # Two at once would both find a place for one.
    key = func.hashtextextended(f"world-watch\x1f{member_id}", 0)
    await db.execute(select(func.pg_advisory_xact_lock(key)))
    if await has_no_room(db, tenant_id=tenant_id, member_id=member_id):
        raise TooMany


async def has_no_room(db: AsyncSession, *, tenant_id: uuid.UUID, member_id: uuid.UUID) -> bool:
    """Whether they have `MOST_WATCHES` that have not ended."""
    row, trigger = m.WorldWatch, m.Trigger
    await bind_member(db, member_id)
    telling = select(func.count(row.id)).where(
        row.tenant_id == tenant_id, row.member_id == member_id, row.ended_at.is_(None)
    )
    there = await db.scalar(telling) or 0
    await bind_member(db, None)
    starting = _starting(tenant_id, member_id)
    counted = select(func.count(trigger.id)).where(*starting, trigger.enabled.is_(True))
    return there + (await db.scalar(counted) or 0) >= MOST_WATCHES


async def add_starting(
    db: AsyncSession,
    on: WatchOn,
    record: read.Card | None,
    *,
    tenant_id: uuid.UUID,
    member_id: uuid.UUID,
    name: str | None,
    agent: m.Agent,
    task: str,
    made_in: m.AgentRun | None = None,
) -> Watch:
    """As `add`, but it starts `agent`, which a watch of the member's may start (`whom`).
    Whoever may read the agent's runs reads the task, so none is made in a run (`made_in`)
    that holds private words (`PrivateWords`)."""
    if made_in is not None and await holds_private_words(db, made_in):
        raise PrivateWords
    sees = await sight_of(db, member_id, agent)
    sight = await world_sight(db, asker=sees, agent=agent, own_login=False)
    finds = on.list_kind in sight.shows
    if on.record_ref is not None:
        finds = on.record_ref in await read.cards(db, sight, {on.record_ref})
    await _room_for_one(db, tenant_id, member_id)
    since = await db.scalar(select(func.now())) or on.since
    made = m.Trigger(
        tenant_id=tenant_id,
        agent_id=agent.id,
        created_by_member_id=member_id,
        kind="event",
        event_source=CORE_SOURCE,
        event_type=WORLD_CHANGED,
        event_config=replace(on, since=since).as_config(),
        task_text=task,
        name=name,
        last_skip_reason=None if finds else FINDS_NOTHING,
    )
    db.add(made)
    await db.flush()
    return _told(made, on, record, "on", agent=agent)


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
    starting = delete(m.Trigger).where(*_starting(tenant_id, member_id))
    if only is not None:
        starting = starting.where(one_of(m.Trigger.id, only))
    # Their hits go with them, which are the member's too.
    gone += await db.scalars(starting.returning(m.Trigger.id))
    left = await db.scalar(
        select(row.id).where(row.tenant_id == tenant_id, row.member_id == member_id).limit(1)
    )
    await bind_member(db, None)
    if left is None:
        left = await db.scalar(
            select(m.Trigger.id).where(*_starting(tenant_id, member_id)).limit(1)
        )
    # With the last one also that there is more (`on_watch_news`).
    of = gone if left is not None else [*gone, member_id]
    await db.execute(
        delete(notice).where(
            notice.tenant_id == tenant_id,
            notice.member_id == member_id,
            notice.kind == NOTICE,
            notice.subject_id.in_(of),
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
    # What is told of it is asked of no other system either.
    sight = await seen_by(db, sight, [on])
    answers = await may_know(db, sight, [on], [(on, id_) for id_ in ids])
    seen = {id_: ref for id_, ref in zip(ids, answers, strict=True) if isinstance(ref, SeenRef)}
    return await read.happened(db, sight, seen, after=after)


def watched(row: m.WorldWatch) -> WatchOn:
    return WatchOn.parse({column.key: getattr(row, column.key) for column in row.__table__.columns})


def watch_of(trigger: m.Trigger) -> WatchOn:
    return WatchOn.parse(trigger.event_config)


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
    "PrivateWords",
    "TooMany",
    "Watch",
    "add",
    "add_starting",
    "end",
    "forget_member",
    "listed",
    "news",
    "no_own_login",
    "watch_of",
    "watched",
]

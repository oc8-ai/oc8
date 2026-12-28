"""Tells members that something is new at what they watch, of the hits the matcher left
(`world.watch.run`). `knows.may_know` alone decides whether they may know of it.

A notice says no more than that. While one of a watch is unread there is no second one, and
it keeps its time: since then there is something new.

What they may not know of is dropped without a word. What a silent system holds back is
asked about again for a day. The answers are stored in a transaction of their own, as a
question ends the one it is asked in, and nothing in them is taken for granted there: the
watch is held, and may have ended meanwhile."""

from __future__ import annotations

import asyncio
import datetime as dt
import logging
import time
import uuid
from collections import Counter
from collections.abc import AsyncIterator, Collection, Mapping, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from typing import Final

from sqlalchemy import ColumnElement, delete, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m
from oc8.db.lists import one_of
from oc8.db.session import bind_member, bind_watch_matcher, tenant_session
from oc8.guardrails.setup_audit import at_once
from oc8.notifications.events import on_watch_news
from oc8.world.watch import store
from oc8.world.watch.contract import WatchOn
from oc8.world.watch.knows import Answer, may_know, sight_while_away
from oc8.world.watch.run import go_round

logger = logging.getLogger(__name__)

#: How many members are told with one look, and how many of the hits of one are asked about
#: together. The rest comes with the next one.
MEMBERS_AT_ONCE: Final = 50
HITS_AT_ONCE: Final = 500
#: The longest an organisation is told in one go, but for the question that is open then.
MOST_S: Final = 20.0
TICK_S: Final = 30.0
#: After a silence a system is left alone so long, and after a day it is given up.
AGAIN_AFTER: Final = dt.timedelta(minutes=5)
GIVEN_UP_AFTER: Final = dt.timedelta(days=1)
#: The notices of a member within a day. Then one more says that there is more.
MOST_A_DAY: Final = 20
_DAY: Final = dt.timedelta(days=1)
#: Longer than any question takes. After that the place of a process that died is free.
_PLACE_LASTS_S: Final = 120.0
#: When what was told long ago was last removed, by organisation.
_CLEAN_EVERY_S: Final = 3600.0
_cleaned: dict[uuid.UUID, float] = {}


@dataclass(frozen=True, slots=True)
class _Waiting:
    id: uuid.UUID
    event_id: uuid.UUID
    created_at: dt.datetime
    was_tried: bool


@dataclass(frozen=True, slots=True)
class _Watch:
    on: WatchOn
    own_login: bool


@dataclass
class _Look:
    """One look at an organisation."""

    tenant_id: uuid.UUID
    #: All that is told with it has one time, so that of these the newest are the last.
    now: dt.datetime
    #: How much of each watch.
    told: Counter[uuid.UUID] = field(default_factory=Counter)


async def tick(tenant_id: uuid.UUID, stop: asyncio.Event | None = None) -> None:
    """Tell the members of the organisation what waits, one part of each after the other,
    for no longer than `MOST_S`."""
    late = time.monotonic() + MOST_S
    async with tenant_session(tenant_id) as db:
        look = _Look(tenant_id, await db.scalar(select(func.now())) or dt.datetime.now(dt.UTC))
        members = await _who_waits(db, look)
    while members:
        more = []
        for member_id in members:
            if time.monotonic() >= late or (stop is not None and stop.is_set()):
                return
            async with _place(member_id) as taken:
                if taken and await _guarded(look, member_id):
                    more.append(member_id)
        members = more
    await _forget_old(tenant_id)


@asynccontextmanager
async def _place(member_id: uuid.UUID) -> AsyncIterator[bool]:
    """One question for a member who is away, beside those they ask themselves and those of
    their runs (`world.asking`): neither waits for the other."""
    key = f"oc8:watch_questions:{member_id}"
    async with at_once(key, name="watch-question", most=1, lasts_s=_PLACE_LASTS_S) as taken:
        yield taken


def _waits(now: dt.datetime) -> list[ColumnElement[bool]]:
    hit = m.WorldWatchHit
    again = or_(hit.tried_at.is_(None), hit.tried_at < now - AGAIN_AFTER)
    return [hit.watch_id.is_not(None), hit.told_at.is_(None), again]


async def _who_waits(db: AsyncSession, look: _Look) -> list[uuid.UUID]:
    """Whoever has something that was never tried comes first, then the longest untried."""
    hit = m.WorldWatchHit
    await bind_watch_matcher(db)
    first = func.min(hit.created_at).filter(hit.tried_at.is_(None))
    found = await db.scalars(
        select(hit.member_id)
        .where(hit.tenant_id == look.tenant_id, *_waits(look.now))
        .group_by(hit.member_id)
        .order_by(first.nulls_last(), func.min(hit.tried_at), hit.member_id)
        .limit(MEMBERS_AT_ONCE)
    )
    return list(found)


async def _guarded(look: _Look, member_id: uuid.UUID) -> bool:
    """What cannot be stored for one, as somebody else holds it, waits for the next look."""
    try:
        return await _some(look, member_id)
    except Exception as exc:
        logger.warning("watches: telling a member failed: %s", type(exc).__name__)
        return False


async def _some(look: _Look, member_id: uuid.UUID) -> bool:
    """Ask about a part of what waits for the member, and tell. Whether there is more."""
    waiting, watches = await _part(look, member_id)
    if not waiting:
        return False
    answers: dict[uuid.UUID, Answer] = {}
    for own_login in (False, True):
        of = {id_: one for id_, one in watches.items() if one.own_login is own_login}
        try:
            answers |= await _asked(look, member_id, of, waiting, own_login)
        except Exception as exc:
            # Only its type: the text of one may quote what somebody watches.
            logger.warning("watches: asking for a member failed: %s", type(exc).__name__)
            answers |= {hit.id: "unknown" for id_ in of for hit in waiting[id_]}
    await _store(look, member_id, waiting, watches, answers)
    return sum(len(hits) for hits in waiting.values()) >= HITS_AT_ONCE


async def _part(
    look: _Look, member_id: uuid.UUID
) -> tuple[dict[uuid.UUID, list[_Waiting]], dict[uuid.UUID, _Watch]]:
    """By watch what to ask about, the newest first, and of each watch as much as of the
    others: none waits for one that much happens at."""
    row, hit = m.WorldWatch, m.WorldWatchHit
    async with tenant_session(look.tenant_id) as db:
        await bind_member(db, member_id)
        nth = func.row_number().over(partition_by=hit.watch_id, order_by=hit.id.desc())
        found = await db.execute(
            select(hit.watch_id, hit.id, hit.event_id, hit.created_at, hit.tried_at)
            .where(hit.member_id == member_id, *_waits(look.now))
            .order_by(nth, hit.id.desc())
            .limit(HITS_AT_ONCE)
        )
        waiting: dict[uuid.UUID, list[_Waiting]] = {}
        for watch_id, id_, event_id, created_at, tried_at in found:
            one = _Waiting(id_, event_id, created_at, tried_at is not None)
            waiting.setdefault(watch_id, []).append(one)
        rows = await db.scalars(select(row).where(one_of(row.id, waiting), row.ended_at.is_(None)))
        watches = {one.id: _Watch(store.watched(one), one.own_login) for one in rows}
    return waiting, watches


async def _asked(
    look: _Look,
    member_id: uuid.UUID,
    watches: Mapping[uuid.UUID, _Watch],
    waiting: Mapping[uuid.UUID, Sequence[_Waiting]],
    own_login: bool,
) -> dict[uuid.UUID, Answer]:
    asked = [(watch.on, hit) for id_, watch in watches.items() for hit in waiting[id_]]
    if not asked:
        return {}
    async with tenant_session(look.tenant_id) as db:
        sight = await sight_while_away(db, member_id, own_login=own_login)
        if sight is None:
            return {}
        answers = await may_know(
            db,
            sight,
            [one.on for one in watches.values()],
            [(on, hit.event_id) for on, hit in asked],
        )
    return {hit.id: answer for (_, hit), answer in zip(asked, answers, strict=True)}


async def _store(
    look: _Look,
    member_id: uuid.UUID,
    waiting: Mapping[uuid.UUID, Sequence[_Waiting]],
    watches: Mapping[uuid.UUID, _Watch],
    answers: Mapping[uuid.UUID, Answer],
) -> None:
    """All in one transaction: what is told, what is dropped, and the notices."""
    row, hit = m.WorldWatch, m.WorldWatchHit
    async with tenant_session(look.tenant_id) as db:
        await bind_member(db, member_id)
        # Held, so that whoever ends one meanwhile takes the notice along, and so that a
        # second scheduler sees what this one told.
        held = await db.execute(
            select(row.id, row.own_login)
            .where(one_of(row.id, waiting), row.member_id == member_id, row.ended_at.is_(None))
            .order_by(row.id)
            .with_for_update(key_share=True)
        )
        still = dict(held.tuples().all())
        asked = {one.id for hits in waiting.values() for one in hits}
        untold = await db.scalars(
            select(hit.id).where(one_of(hit.id, asked), hit.told_at.is_(None))
        )
        left = set(untold)
        told, tried, dropped = set[uuid.UUID](), set[uuid.UUID](), set[uuid.UUID]()
        news: list[uuid.UUID] = []
        for watch_id, hits in waiting.items():
            if watch_id in still and watch_id in watches:
                if watches[watch_id].own_login and not still[watch_id]:
                    # The answers were made with a login that is not to be used any more.
                    continue
            seen = 0
            for one in hits:
                if one.id not in left:
                    continue
                answer = answers.get(one.id, "no") if watch_id in still else "no"
                if answer == "unknown":
                    is_over = one.was_tried and one.created_at < look.now - GIVEN_UP_AFTER
                    (dropped if is_over else tried).add(one.id)
                elif answer == "no":
                    dropped.add(one.id)
                else:
                    told.add(one.id)
                    seen += 1
            if seen:
                news.append(watch_id)
            look.told[watch_id] += seen
            if look.told[watch_id] >= store.MOST_TOLD:
                # The page shows no more of it, and these are older.
                older = hit.watch_id == watch_id, hit.id < min(one.id for one in hits)
                await db.execute(delete(hit).where(*older, hit.told_at.is_(None)))
        await _set(db, told, told_at=look.now)
        await _set(db, tried, tried_at=func.now())
        if dropped:
            await db.execute(delete(hit).where(one_of(hit.id, dropped)))
        await bind_member(db, None)
        await _tell(db, look.tenant_id, member_id, news)


async def _set(db: AsyncSession, ids: Collection[uuid.UUID], **fields: object) -> None:
    if ids:
        hit = m.WorldWatchHit
        await db.execute(update(hit).where(one_of(hit.id, ids)).values(**fields))


async def _tell(
    db: AsyncSession, tenant_id: uuid.UUID, member_id: uuid.UUID, news: Sequence[uuid.UUID]
) -> None:
    """A notice for each watch that has none unread, as long as the day has not had its
    many."""
    if not news:
        return
    notice = m.MemberNotification
    rows = await db.execute(
        select(notice.subject_id, notice.read_at.is_(None), notice.created_at > func.now() - _DAY)
        .where(notice.tenant_id == tenant_id, notice.member_id == member_id)
        .where(notice.kind == store.NOTICE)
        .where(or_(notice.read_at.is_(None), notice.created_at > func.now() - _DAY))
    )
    there = rows.tuples().all()
    unread = {subject for subject, is_unread, _ in there if is_unread}
    today = [subject for subject, _, is_new in there if is_new]
    many = sum(subject != member_id for subject in today)
    for watch_id in news:
        if watch_id in unread:
            continue
        if many < MOST_A_DAY:
            await on_watch_news(db, tenant_id, member_id, watch_id)
            many += 1
        elif member_id not in unread and member_id not in today:
            await on_watch_news(db, tenant_id, member_id, None)
            return


async def _forget_old(tenant_id: uuid.UUID) -> None:
    """Of what was told only what the page shows is kept (`store.news`)."""
    now = time.monotonic()
    if now - _cleaned.get(tenant_id, -_CLEAN_EVERY_S) < _CLEAN_EVERY_S:
        return
    hit = m.WorldWatchHit
    was_told = hit.watch_id.is_not(None), hit.told_at.is_not(None)
    is_old = hit.told_at < func.now() - store.TOLD_FOR
    async with tenant_session(tenant_id) as db:
        await bind_watch_matcher(db)
        too_much = or_(func.count() > store.MOST_TOLD, func.bool_or(is_old))
        members = await db.scalars(
            select(hit.member_id)
            .where(hit.tenant_id == tenant_id, *was_told)
            .group_by(hit.member_id, hit.watch_id)
            .having(too_much)
        )
        whose = set(members)
    for member_id in whose:
        async with tenant_session(tenant_id) as db:
            await bind_member(db, member_id)
            newest = (hit.told_at.desc(), hit.id.desc())
            nth = func.row_number().over(partition_by=hit.watch_id, order_by=newest)
            all_ = select(hit.id, nth.label("nth"), is_old.label("is_old")).where(*was_told)
            of = all_.where(hit.member_id == member_id).subquery()
            gone = select(of.c.id).where(or_(of.c.nth > store.MOST_TOLD, of.c.is_old))
            await db.execute(delete(hit).where(hit.id.in_(gone)))
    _cleaned[tenant_id] = now


async def run_watch_teller(stop: asyncio.Event) -> None:
    """Tell until `stop` is set, each organisation in a task of its own: one whose systems
    are slow holds up no other, nor the matcher."""
    running: dict[uuid.UUID, asyncio.Task[None]] = {}
    stopped = asyncio.create_task(stop.wait())
    try:
        while not stop.is_set():
            try:
                await go_round(running, None, stop, tick)
            except Exception as exc:
                logger.error("watches: looking for organisations failed: %s", type(exc).__name__)
            await asyncio.wait({stopped}, timeout=TICK_S)
    finally:
        stopped.cancel()
        if running:
            await asyncio.gather(*running.values(), return_exceptions=True)


__all__ = ["run_watch_teller", "tick"]

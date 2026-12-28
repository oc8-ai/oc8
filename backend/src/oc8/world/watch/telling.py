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
from collections import Counter, defaultdict, deque
from collections.abc import AsyncIterator, Collection, Mapping, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from typing import Final

from sqlalchemy import ColumnElement, delete, func, or_, select, true, update
from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m
from oc8.db.lists import one_of
from oc8.db.session import bind_member, bind_watch_matcher, tenant_session
from oc8.guardrails.setup_audit import at_once, take_within
from oc8.notifications.events import on_watch_news
from oc8.world.watch import store
from oc8.world.watch.contract import WatchOn
from oc8.world.watch.knows import Answer, may_know, sight_while_away
from oc8.world.watch.run import go_round
from oc8.world.watch.starting import forget_started, start_agents

logger = logging.getLogger(__name__)

#: How many members are asked about with one look, and how many of the hits of one
#: together. The rest comes with the next one.
MEMBERS_AT_ONCE: Final = 50
HITS_AT_ONCE: Final = 500
DROPPED_AT_ONCE: Final = 5000
#: The longest an organisation is told in one go, but for the question that is open then.
MOST_S: Final = 20.0
TICK_S: Final = 30.0
#: What got no answer is asked about again after so long. With an own login the pause grows:
#: it is as long as the silence has lasted, up to an hour, for all that needs the login.
#: After a day it is given up.
AGAIN_AFTER: Final = dt.timedelta(minutes=10)
LONGEST_PAUSE: Final = dt.timedelta(hours=1)
GIVEN_UP_AFTER: Final = dt.timedelta(days=1)
#: A question with an own login is some 50 to its systems, however many watches it is about.
#: So each member has one within `AGAIN_AFTER`, and an organisation so many within an hour:
#: at more, the news come later, those that waited longest first.
OWN_QUESTIONS_AN_HOUR: Final = 600
_own_turns: dict[uuid.UUID, deque[float]] = {}
_own_questions: dict[uuid.UUID, deque[float]] = {}
#: The notices of a member within a day. Then one more says that there is more.
MOST_A_DAY: Final = 20
_DAY: Final = dt.timedelta(days=1)
#: Longer than any question takes. After that the place of a process that died is free.
_PLACE_LASTS_S: Final = 120.0
#: When what is over was last removed, by organisation.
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
    """Tell the members of the organisation what waits, for no longer than `MOST_S`. First
    all that needs no login of their own: no system can hold that up. Before that agents are
    started, which asks no system either."""
    late = time.monotonic() + MOST_S
    await _forget_old(tenant_id)
    async with tenant_session(tenant_id) as db:
        look = _Look(tenant_id, await db.scalar(select(func.now())) or dt.datetime.now(dt.UTC))

    def is_over() -> bool:
        return time.monotonic() >= late or (stop is not None and stop.is_set())

    await start_agents(tenant_id, lambda: time.monotonic() >= late - MOST_S / 2 or is_over())
    members = await _who_waits(look)
    while members:
        more = []
        for member_id in members:
            if is_over():
                return
            async with _place(member_id) as taken:
                if taken and await _guarded(look, member_id, own_login=False):
                    more.append(member_id)
        members = more
    asked = 0
    for member_id in await _whose_login(look):
        if is_over() or asked >= MEMBERS_AT_ONCE:
            return
        async with _place(member_id) as taken:
            if taken and await _is_their_turn(member_id):
                if not await _may_ask_again(tenant_id):
                    break
                asked += 1
                await _guarded(look, member_id, own_login=True)


async def _is_their_turn(member_id: uuid.UUID) -> bool:
    window_s, key = AGAIN_AFTER.total_seconds(), f"oc8:watch_turn:{member_id}"
    wait = await take_within(
        key, _own_turns, member_id, name="watch-turn", most=1, window_s=window_s
    )
    return wait is None


async def _may_ask_again(tenant_id: uuid.UUID) -> bool:
    """Whether the organisation has not had all its questions of this hour."""
    most, key = OWN_QUESTIONS_AN_HOUR, f"oc8:watch_own_questions:{tenant_id}"
    wait = await take_within(
        key, _own_questions, tenant_id, name="watch-own-questions", most=most, window_s=3600
    )
    return wait is None


@asynccontextmanager
async def _place(member_id: uuid.UUID) -> AsyncIterator[bool]:
    """One question for a member who is away, beside those they ask themselves and those of
    their runs (`world.asking`): neither waits for the other."""
    key = f"oc8:watch_questions:{member_id}"
    async with at_once(key, name="watch-question", most=1, lasts_s=_PLACE_LASTS_S) as taken:
        yield taken


async def _who_waits(look: _Look) -> list[uuid.UUID]:
    """Of the watches that need no login of theirs. Whoever has something that was never
    tried comes first, then the longest untried."""
    row, hit = m.WorldWatch, m.WorldWatchHit
    never = hit.tried_at.is_(None)
    async with tenant_session(look.tenant_id) as db:
        await bind_watch_matcher(db)
        found = await db.scalars(
            select(hit.member_id)
            .join(row, row.id == hit.watch_id)
            .where(hit.tenant_id == look.tenant_id, hit.told_at.is_(None), ~row.own_login)
            .where(or_(never, hit.tried_at < look.now - AGAIN_AFTER))
            .group_by(hit.member_id)
            .order_by(
                func.min(hit.created_at).filter(never).nulls_last(),
                func.min(hit.tried_at),
                hit.member_id,
            )
            .limit(MEMBERS_AT_ONCE)
        )
        return list(found)


async def _whose_login(look: _Look) -> list[uuid.UUID]:
    """Of the watches that may use theirs, and need it. Whoever waits for a system that is
    silent comes last, and also with what is new only after the pause."""
    row, hit = m.WorldWatch, m.WorldWatchHit
    last = func.max(hit.tried_at)
    silent_for = last - func.min(hit.created_at).filter(hit.tried_at.is_not(None))
    pause = func.least(func.greatest(silent_for, AGAIN_AFTER), LONGEST_PAUSE)
    async with tenant_session(look.tenant_id) as db:
        await bind_watch_matcher(db)
        found = await db.scalars(
            select(hit.member_id)
            .join(row, row.id == hit.watch_id)
            .where(hit.tenant_id == look.tenant_id, hit.told_at.is_(None), row.own_login)
            .group_by(hit.member_id)
            .having(or_(last.is_(None), last < look.now - pause))
            .order_by(last.nulls_first(), func.min(hit.created_at), hit.member_id)
        )
        return list(found)


async def _guarded(look: _Look, member_id: uuid.UUID, *, own_login: bool) -> bool:
    """What cannot be stored for one, as somebody else holds it, waits for the next look."""
    try:
        return await _some(look, member_id, own_login=own_login)
    except Exception as exc:
        logger.warning("watches: telling a member failed: %s", type(exc).__name__)
        return False


async def _some(look: _Look, member_id: uuid.UUID, *, own_login: bool) -> bool:
    """Ask about a part of what waits for the member, and tell. Whether there is more.
    `own_login`: of the watches that may use theirs, or of the others."""
    waiting, watches = await _part(look, member_id, own_login=own_login)
    if not waiting:
        return False
    try:
        answers = await _asked(look, member_id, watches, waiting, own_login)
    except Exception as exc:
        # Only its type: the text of one may quote what somebody watches.
        logger.warning("watches: asking for a member failed: %s", type(exc).__name__)
        answers = {hit.id: "unknown" for hits in waiting.values() for hit in hits}
    await _store(look, member_id, waiting, watches, answers)
    return sum(len(hits) for hits in waiting.values()) >= HITS_AT_ONCE


async def _part(
    look: _Look, member_id: uuid.UUID, *, own_login: bool
) -> tuple[dict[uuid.UUID, list[_Waiting]], dict[uuid.UUID, _Watch]]:
    """By watch what to ask about, the newest first, and of each watch as much as of the
    others: none waits for one that much happens at."""
    row, hit = m.WorldWatch, m.WorldWatchHit
    again = look.now - AGAIN_AFTER
    async with tenant_session(look.tenant_id) as db:
        await bind_member(db, member_id)
        # Watch by watch: of one with hundreds of thousands the newest are quick to find.
        newest = (
            select(hit.id, hit.event_id, hit.created_at, hit.tried_at)
            .where(hit.watch_id == row.id, hit.member_id == member_id, hit.told_at.is_(None))
            .where(or_(row.own_login, hit.tried_at.is_(None), hit.tried_at < again))
            .order_by(hit.id.desc())
            .limit(HITS_AT_ONCE)
            .lateral()
        )
        found = await db.execute(
            select(row.id, newest)
            .join(newest, true())
            .where(row.member_id == member_id, row.own_login.is_(own_login))
        )
        of_watch: dict[uuid.UUID, list[_Waiting]] = defaultdict(list)
        for watch_id, id_, event_id, created_at, tried_at in found:
            one = _Waiting(id_, event_id, created_at, tried_at is not None)
            of_watch[watch_id].append(one)
        in_turn = [
            (n, watch_id, one)
            for watch_id, hits in of_watch.items()
            for n, one in enumerate(sorted(hits, key=lambda one: one.id, reverse=True))
        ]
        in_turn.sort(key=lambda one: one[0])
        waiting: dict[uuid.UUID, list[_Waiting]] = defaultdict(list)
        for _, watch_id, one in in_turn[:HITS_AT_ONCE]:
            waiting[watch_id].append(one)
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
        news, too_old = list[uuid.UUID](), dict[uuid.UUID, uuid.UUID]()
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
                too_old[watch_id] = min(one.id for one in hits)
        await _set(db, told, told_at=look.now)
        await _set(db, tried, tried_at=func.now())
        if dropped:
            await db.execute(delete(hit).where(one_of(hit.id, dropped)))
        await bind_member(db, None)
        await _tell(db, look.tenant_id, member_id, news)
    for watch_id, first in too_old.items():
        # The page shows no more of it, and these are older.
        await _drop_untold(look.tenant_id, member_id, hit.watch_id == watch_id, hit.id < first)


async def _drop_untold(
    tenant_id: uuid.UUID, member_id: uuid.UUID, *which: ColumnElement[bool]
) -> None:
    """There may be hundreds of thousands: in parts, so that nobody waits long for a lock."""
    hit = m.WorldWatchHit
    of = hit.member_id == member_id, hit.watch_id.is_not(None), hit.told_at.is_(None)
    some = select(hit.id).where(*of, *which).limit(DROPPED_AT_ONCE)
    gone = DROPPED_AT_ONCE
    while gone == DROPPED_AT_ONCE:
        async with tenant_session(tenant_id) as db:
            await bind_member(db, member_id)
            # Whatever somebody else holds goes with the next look. Not in one statement: the
            # database may ask for "some" anew for each row then.
            ids = (await db.scalars(some.with_for_update(skip_locked=True))).all()
            await db.execute(delete(hit).where(one_of(hit.id, ids)))
            gone = len(ids)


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
    """Of what was told only what the page shows is kept (`store.news`). What was not told
    within a day goes too, asked about or not. Not at the first look: after a standstill all
    of it has its chance first."""
    now = time.monotonic()
    if now - _cleaned.setdefault(tenant_id, now) < _CLEAN_EVERY_S:
        return
    hit = m.WorldWatchHit
    is_over = hit.created_at < func.now() - GIVEN_UP_AFTER
    async with tenant_session(tenant_id) as db:
        await bind_watch_matcher(db)
        late = hit.watch_id.is_not(None), hit.told_at.is_(None), is_over
        asked = select(hit.member_id).where(hit.tenant_id == tenant_id, *late).distinct()
        waited = list(await db.scalars(asked))
    for member_id in waited:
        await _drop_untold(tenant_id, member_id, is_over)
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
    await forget_started(tenant_id)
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

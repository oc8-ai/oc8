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
from collections.abc import AsyncIterator, Callable, Collection, Mapping, Sequence
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import dataclass, field
from typing import Any, Final

from sqlalchemy import (
    ColumnElement,
    DateTime,
    Numeric,
    SQLColumnExpression,
    Text,
    and_,
    cast,
    delete,
    func,
    or_,
    select,
    true,
    update,
)
from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m
from oc8.db.lists import one_of
from oc8.db.session import bind_member, bind_watch_matcher, tenant_session
from oc8.guardrails.setup_audit import at_once, forget_taken, take_within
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
#: it is as long as the silence has lasted, up to an hour. After a day it is given up.
AGAIN_AFTER: Final = dt.timedelta(minutes=10)
LONGEST_PAUSE: Final = dt.timedelta(hours=1)
#: A hit has the time at which storing it began. By then it is there.
STORED_WITHIN: Final = dt.timedelta(minutes=1)
GIVEN_UP_AFTER: Final = dt.timedelta(days=1)
#: The own login of a member is used at fixed times, one in each `AGAIN_AFTER`, for what had
#: come by then (`_turn`). Whatever comes later waits for the next one, whether or not
#: anything hidden came before it: else the time of a notice would tell of that.
#: A question with it is some 50 to its systems, however many watches it is about. So many
#: are asked at once in an organisation, each for another member, and so many within an
#: hour: at more, the news come later, those that waited longest first. If more waits for a
#: member than goes into one question, the next ones follow when all others had theirs, at
#: the same time of theirs: else the time of a notice would tell how much is hidden.
#: Without redis each process counts for itself, and from the start when it begins anew. Two
#: schedulers then may ask twice, and still tell once.
OWN_AT_ONCE: Final = 5
OWN_QUESTIONS_AN_HOUR: Final = 600
_own_turns: dict[uuid.UUID, deque[float]] = {}
_own_questions: dict[uuid.UUID, deque[float]] = {}
#: For whom something went wrong, and at which of their times: not again before the next.
_failed: dict[uuid.UUID, dt.datetime] = {}
#: The notices of a member within a day. Then one more says that there is more.
MOST_A_DAY: Final = 20
_DAY: Final = dt.timedelta(days=1)
#: Longer than any question takes. After that the place of a process that died is free.
_PLACE_LASTS_S: Final = 120.0
#: When what is over was last removed, by organisation. After a start soon: a process may
#: never last for an hour.
_CLEAN_EVERY_S: Final = 3600.0
_FIRST_CLEAN_AFTER_S: Final = 600.0
_cleaned: dict[uuid.UUID, float] = {}


@dataclass(frozen=True, slots=True)
class _Waiting:
    id: uuid.UUID
    event_id: uuid.UUID
    created_at: dt.datetime
    tried_at: dt.datetime | None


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
    all that needs no login of their own, as no system can hold that up, but half of the
    time is for the others. Before that agents are started, which asks no system either."""
    began = time.monotonic()
    async with tenant_session(tenant_id) as db:
        look = _Look(tenant_id, await db.scalar(select(func.now())) or dt.datetime.now(dt.UTC))

    def after(part: float) -> Callable[[], bool]:
        late = began + MOST_S * part
        return lambda: time.monotonic() >= late or (stop is not None and stop.is_set())

    await start_agents(tenant_id, after(0.25))
    is_all = await _without_logins(look, after(0.5))
    await _with_logins(look, after(1))
    if not is_all:
        await _without_logins(look, after(1))
    if stop is not None and stop.is_set():
        return
    try:
        await _forget_old(tenant_id)
    except Exception as exc:
        logger.warning("watches: tidying up failed: %s", type(exc).__name__)


async def _without_logins(look: _Look, is_over: Callable[[], bool]) -> bool:
    """Whether it got through."""
    members = await _who_waits(look)
    while members:
        more = []
        for member_id in members:
            if is_over():
                return False
            async with _place(member_id) as taken:
                if taken and await _guarded(look, member_id):
                    more.append(member_id)
        members = more
    return True


async def _with_logins(look: _Look, is_over: Callable[[], bool]) -> None:
    """Some at once: they have no login in common. Whoever had a question at this time of
    theirs already, with this look or an earlier one, comes after those who had none."""
    waiting = deque((*one, True) for one in await _whose_login(look))
    in_turn = asyncio.Lock()
    has_had_all = False

    async def one_by_one() -> None:
        nonlocal has_had_all
        while True:
            goes_on = False
            async with AsyncExitStack() as place:
                # What the organisation has left goes to those that waited longest.
                async with in_turn:
                    if not waiting or has_had_all or is_over():
                        return
                    member_id, turn, is_first = waiting.popleft()
                    if not await place.enter_async_context(_place(member_id)):
                        continue
                    if is_first and not await _is_their_turn(member_id, turn):
                        goes_on = True
                    elif not is_first and not await _is_left(look, member_id, turn):
                        continue
                    elif not await _may_ask_again(look.tenant_id):
                        has_had_all = True
                        if is_first:
                            await forget_taken(_turn_key(member_id, turn), _own_turns, member_id)
                        return
                if not goes_on:
                    goes_on = await _guarded(look, member_id, turn)
            # Not before their place is free: whoever came to them would pass them over.
            if goes_on:
                waiting.append((member_id, turn, False))

    await asyncio.gather(*(one_by_one() for _ in range(OWN_AT_ONCE)))


def _turn(
    at: SQLColumnExpression[Any], member_id: SQLColumnExpression[uuid.UUID]
) -> ColumnElement[Any]:
    """The last of the member's fixed times by then. They hang on who it is alone, and are
    spread."""
    every = int(AGAIN_AFTER.total_seconds())
    spread = func.mod(func.hashtextextended(cast(member_id, Text), 0), every)
    seconds = cast(func.extract("epoch", at), Numeric)
    return func.to_timestamp(seconds - func.mod(seconds + spread + every, every))


def _turn_key(member_id: uuid.UUID, turn: dt.datetime) -> str:
    return f"oc8:watch_turn:{member_id}:{int(turn.timestamp())}"


async def _is_their_turn(member_id: uuid.UUID, turn: dt.datetime) -> bool:
    """Whether they had no question at this time of theirs."""
    # No longer than until the next: without redis all of them count as one.
    window_s = (turn + AGAIN_AFTER - dt.datetime.now(dt.UTC)).total_seconds()
    wait = await take_within(
        _turn_key(member_id, turn),
        _own_turns,
        member_id,
        name="watch-turn",
        most=1,
        window_s=max(window_s, 1),
    )
    return wait is None


async def _is_left(look: _Look, member_id: uuid.UUID, turn: dt.datetime) -> bool:
    if _failed.get(member_id) == turn:
        return False
    waiting, _ = await _part(look, member_id, turn)
    return bool(waiting)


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


async def _whose_login(look: _Look) -> list[tuple[uuid.UUID, dt.datetime]]:
    """Of the watches that may use theirs, and need it, and the time it is asked for. Whoever
    has only what a silent system held back comes last."""
    row, hit = m.WorldWatch, m.WorldWatchHit
    turn, never = _turn(_time(look.now), hit.member_id), hit.tried_at.is_(None)
    async with tenant_session(look.tenant_id) as db:
        await bind_watch_matcher(db)
        found = await db.execute(
            select(hit.member_id, func.max(turn))
            .join(row, row.id == hit.watch_id)
            .where(hit.tenant_id == look.tenant_id, hit.told_at.is_(None), row.own_login)
            .where(_is_due(turn))
            .group_by(hit.member_id)
            .order_by(
                func.min(hit.created_at).filter(never).nulls_last(),
                func.min(hit.tried_at),
                hit.member_id,
            )
        )
        return list(found.tuples())


def _is_due(turn: ColumnElement[Any]) -> ColumnElement[bool]:
    """Each hit by itself, so that none is asked about earlier or later for another."""
    hit = m.WorldWatchHit
    # However late in it that was.
    tried = _turn(hit.tried_at, hit.member_id)
    pause = func.least(func.greatest(tried - hit.created_at, AGAIN_AFTER), LONGEST_PAUSE)
    # What is stored a little after it came is not to be told at once or later by whether
    # something else was asked about meanwhile.
    came = hit.created_at < turn - STORED_WITHIN
    return and_(came, or_(hit.tried_at.is_(None), tried + pause <= turn))


def _time(at: dt.datetime) -> ColumnElement[Any]:
    return cast(at, DateTime(timezone=True))


async def _guarded(look: _Look, member_id: uuid.UUID, turn: dt.datetime | None = None) -> bool:
    """What cannot be stored for one, as somebody else holds it, waits for the next look."""
    try:
        return await _some(look, member_id, turn)
    except Exception as exc:
        logger.warning("watches: telling a member failed: %s", type(exc).__name__)
        if turn is not None:
            _failed[member_id] = turn
        return False


async def _some(look: _Look, member_id: uuid.UUID, turn: dt.datetime | None) -> bool:
    """Ask about a part of what waits for the member, and tell. Whether there is more.
    `turn`: of the watches that may use their login, which had come by this time. None: of
    the others."""
    waiting, watches = await _part(look, member_id, turn)
    if not waiting:
        return False
    own_login = turn is not None
    try:
        answers = await _asked(look, member_id, watches, waiting, own_login)
    except Exception as exc:
        # Only its type: the text of one may quote what somebody watches.
        logger.warning("watches: asking for a member failed: %s", type(exc).__name__)
        answers = {hit.id: "unknown" for hits in waiting.values() for hit in hits}
    await _store(look, member_id, waiting, watches, answers, own_login)
    return sum(len(hits) for hits in waiting.values()) >= HITS_AT_ONCE


async def _part(
    look: _Look, member_id: uuid.UUID, turn: dt.datetime | None
) -> tuple[dict[uuid.UUID, list[_Waiting]], dict[uuid.UUID, WatchOn]]:
    """By watch what to ask about, and of each watch as much as of the others: none waits for
    one that much happens at. First what was never tried, the newest first, then what was
    tried longest ago: what a silent system holds back is in nobody's way."""
    row, hit = m.WorldWatch, m.WorldWatchHit
    if turn is None:
        is_due = or_(hit.tried_at.is_(None), hit.tried_at < look.now - AGAIN_AFTER)
    else:
        is_due = _is_due(_time(turn))
    async with tenant_session(look.tenant_id) as db:
        await bind_member(db, member_id)
        # Watch by watch: of one with hundreds of thousands the newest are quick to find.
        newest = (
            select(hit.id, hit.event_id, hit.created_at, hit.tried_at)
            .where(hit.watch_id == row.id, hit.member_id == member_id, hit.told_at.is_(None))
            .where(is_due)
            .order_by(hit.tried_at.nulls_first(), hit.id.desc())
            .limit(HITS_AT_ONCE)
            .lateral()
        )
        found = await db.execute(
            select(row.id, newest)
            .join(newest, true())
            .where(row.member_id == member_id, row.own_login.is_(turn is not None))
        )
        of_watch: dict[uuid.UUID, list[_Waiting]] = defaultdict(list)
        for watch_id, id_, event_id, created_at, tried_at in found:
            of_watch[watch_id].append(_Waiting(id_, event_id, created_at, tried_at))
        in_turn = [
            (n, watch_id, one)
            for watch_id, hits in of_watch.items()
            for n, one in enumerate(sorted(hits, key=_first))
        ]
        in_turn.sort(key=lambda one: one[0])
        waiting: dict[uuid.UUID, list[_Waiting]] = defaultdict(list)
        for _, watch_id, one in in_turn[:HITS_AT_ONCE]:
            waiting[watch_id].append(one)
        rows = await db.scalars(select(row).where(one_of(row.id, waiting), row.ended_at.is_(None)))
        watches = {one.id: store.watched(one) for one in rows}
    return waiting, watches


def _first(one: _Waiting) -> tuple[bool, float, int]:
    tried = one.tried_at.timestamp() if one.tried_at is not None else 0
    return one.tried_at is not None, tried, -one.id.int


async def _asked(
    look: _Look,
    member_id: uuid.UUID,
    watches: Mapping[uuid.UUID, WatchOn],
    waiting: Mapping[uuid.UUID, Sequence[_Waiting]],
    own_login: bool,
) -> dict[uuid.UUID, Answer]:
    asked = [(on, hit) for id_, on in watches.items() for hit in waiting[id_]]
    if not asked:
        return {}
    async with tenant_session(look.tenant_id) as db:
        sight = await sight_while_away(db, member_id, own_login=own_login)
        if sight is None:
            return {}
        answers = await may_know(
            db,
            sight,
            list(watches.values()),
            [(on, hit.event_id) for on, hit in asked],
        )
    return {hit.id: answer for (_, hit), answer in zip(asked, answers, strict=True)}


async def _store(
    look: _Look,
    member_id: uuid.UUID,
    waiting: Mapping[uuid.UUID, Sequence[_Waiting]],
    watches: Mapping[uuid.UUID, WatchOn],
    answers: Mapping[uuid.UUID, Answer],
    own_login: bool,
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
            if own_login and still.get(watch_id) is False:
                # The answers were made with a login that is not to be used any more.
                continue
            seen = 0
            for one in hits:
                if one.id not in left:
                    continue
                answer = answers.get(one.id, "no") if watch_id in still else "no"
                if answer == "unknown":
                    is_old = one.created_at < look.now - GIVEN_UP_AFTER
                    (dropped if is_old and one.tried_at is not None else tried).add(one.id)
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
    first = now - _CLEAN_EVERY_S + _FIRST_CLEAN_AFTER_S
    if now - _cleaned.setdefault(tenant_id, first) < _CLEAN_EVERY_S:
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

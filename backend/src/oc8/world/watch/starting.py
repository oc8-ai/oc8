"""Starts agents at what the matcher left for the watches that start one: a `Trigger` on
`core/world.changed`.

Only if whoever made the watch and the agent may both know of it now. Each is asked as for
`world.watch.telling` (`knows.may_know`), the agent for what a run of its own reads that
nobody asked for, and somebody's personal agent for what they see (`whom.sight_of`); no login
of a person is used, so no system is asked anything here. The run gets the entry from here and
nowhere else (`intake.enqueue_run`), and reads it again with the same rights.

Whoever may read the agent's runs learns that it was started, so that something it may see
fitted somebody's watch, and reads the task in its maker's words. Not what it was, nor who
watches.

What agents did after such a start starts none: neither the agent itself again, nor two each
other. A run is known by the record it touched and the time (`touches.runs_behind`). In doubt
nothing is started: a person's change goes unnoticed if it was the nearest to one an agent
made within the interval a source is read in, as where the agent changed what makes no news."""

from __future__ import annotations

import datetime as dt
import logging
import uuid
from collections import deque
from collections.abc import Callable, Collection, Sequence
from dataclasses import dataclass, field
from typing import Final

from sqlalchemy import (
    ColumnElement,
    Text,
    and_,
    cast,
    delete,
    false,
    func,
    not_,
    or_,
    select,
    update,
)
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import load_only

from oc8 import models as m
from oc8.data_rights.asker import AUTOMATIC
from oc8.db.lists import one_of
from oc8.db.session import bind_member, bind_watch_matcher, tenant_session
from oc8.notifications.events import on_watch_news
from oc8.runtime.states import RunState
from oc8.triggers.scheduler import fire_trigger
from oc8.triggers.world import FINDS_NOTHING, start_key
from oc8.world.given import THING_KEY
from oc8.world.sight import SeenRef, world_sight
from oc8.world.touches import (
    CLOCKS_DIFFER,
    own_runs_behind,
    runs_behind,
    was_at_work,
    with_all_behind,
)
from oc8.world.watch import store
from oc8.world.watch.knows import Answer, may_know, sight_while_away
from oc8.world.watch.whom import sight_of, why_not

logger = logging.getLogger(__name__)

#: How many watches are looked at in one go, and how many hits of each at once. The others
#: have their turn before the next ones of the same watch.
WATCHES_AT_ONCE: Final = 50
HITS_AT_ONCE: Final = 100
#: The most starts of one watch within an hour. What is more waits for its turn.
MOST_AN_HOUR: Final = 10
_HOUR: Final = dt.timedelta(hours=1)
#: What agents that are at work did is known when they are through. They are waited for, but
#: no longer than this.
WAITS_FOR_WORK: Final = dt.timedelta(minutes=30)
#: Of so many it is looked up whom they work for, those of a personal agent counted apart. If
#: there are more, any of them may be one to wait for.
MOST_AT_WORK: Final = 200
#: After that nothing is started any more, and what was is forgotten.
_KEPT_FOR: Final = dt.timedelta(days=1)
_DROPPED_AT_ONCE: Final = 5000
_ALWAYS: Final = dt.datetime.min.replace(tzinfo=dt.UTC)


@dataclass(frozen=True, slots=True)
class _Waiting:
    id: uuid.UUID
    event_id: uuid.UUID
    stored_at: dt.datetime
    created_at: dt.datetime


@dataclass(frozen=True, slots=True)
class _Run:
    agent_id: uuid.UUID
    by_watch: bool
    #: Whose personal agent it is of.
    owner_id: uuid.UUID | None


@dataclass(frozen=True, slots=True)
class _Work:
    since: dt.datetime
    #: The run itself, and those it works for, however it was handed on.
    run: _Run
    behind: Sequence[_Run]

    def is_of(self, agent_id: uuid.UUID, maker_id: uuid.UUID) -> bool:
        """Whether the agent did it, or one that a watch started. Not what somebody else's
        personal agent did: no one but its owner finds its runs, and that nothing is started
        now would tell the maker of the watch of them. Two such agents that start each other
        are held by `MOST_AN_HOUR` alone."""
        theirs = (None, maker_id)
        return self.run.owner_id in theirs and any(
            one.by_watch or one.agent_id == agent_id
            for one in self.behind
            if one.owner_id in theirs
        )


@dataclass(frozen=True, slots=True)
class _Look:
    began: dt.datetime
    #: By whose personal agents they are of, None for all others. As first asked for, once
    #: for all watches. None: too many.
    at_work: dict[uuid.UUID | None, Sequence[_Work] | None] = field(default_factory=dict)

    async def at_work_since(
        self, db: AsyncSession, agent_id: uuid.UUID, maker_id: uuid.UUID
    ) -> dt.datetime:
        """Since when the agent, or one that a watch started, is: what was stored later may
        be its doing. Who began to work during the look is not known. How many runs somebody
        else's personal agents have is not asked: that the start is late would tell it."""
        since = self.began
        for owner_id in (None, maker_id):
            if owner_id not in self.at_work:
                self.at_work[owner_id] = await _at_work(db, owner_id)
            work = self.at_work[owner_id]
            if work is None:
                return _ALWAYS
            since = min([since, *(one.since for one in work if one.is_of(agent_id, maker_id))])
        return since


@dataclass
class _Watch:
    """One look at a watch. Its agent is started when all is judged that waits: else the
    number and the time of the starts would tell how much of it is hidden."""

    trigger_id: uuid.UUID
    member_id: uuid.UUID
    #: By entry what to start the agent at.
    starts: dict[uuid.UUID, list[_Waiting]] = field(default_factory=dict)

    def oldest_first(self) -> list[tuple[uuid.UUID, list[uuid.UUID]]]:
        rows = sorted(self.starts.items(), key=lambda row: min(one.stored_at for one in row[1]))
        return [(ref_id, [one.id for one in waiting]) for ref_id, waiting in rows]


async def start_agents(tenant_id: uuid.UUID, is_over: Callable[[], bool]) -> None:
    """What waits at each watch, in parts, those that were never looked at first."""
    hit = m.WorldWatchHit
    async with tenant_session(tenant_id) as db:
        await bind_watch_matcher(db)
        rows = await db.execute(
            select(hit.trigger_id, hit.member_id)
            .where(hit.tenant_id == tenant_id, hit.trigger_id.is_not(None), hit.told_at.is_(None))
            .group_by(hit.trigger_id, hit.member_id)
            .order_by(func.max(hit.tried_at).nulls_first(), func.min(hit.created_at))
            .limit(WATCHES_AT_ONCE)
        )
        waiting = deque(_Watch(id_, member_id) for id_, member_id in rows.tuples() if id_)
    if not waiting:
        return
    async with tenant_session(tenant_id) as db:
        look = _Look(await _now(db))
    while waiting:
        one, is_late = waiting.popleft(), is_over()
        try:
            if not is_late and await _judge_some(tenant_id, one, look):
                waiting.append(one)
                continue
            for ref_id, hits in one.oldest_first()[:MOST_AN_HOUR]:
                await _start(tenant_id, one.trigger_id, one.member_id, ref_id, hits)
        except Exception as exc:
            # Only its type: the text of one may quote what somebody watches.
            logger.warning("watches: starting an agent failed: %s", type(exc).__name__)


async def forget_started(tenant_id: uuid.UUID) -> None:
    """What was started long ago: nobody is shown it."""
    hit = m.WorldWatchHit
    async with tenant_session(tenant_id) as db:
        await bind_watch_matcher(db)
        of = select(hit.trigger_id, hit.member_id).where(hit.tenant_id == tenant_id, _is_old())
        found = (await db.execute(of.where(hit.trigger_id.is_not(None)).distinct())).tuples().all()
    for trigger_id, member_id in found:
        assert trigger_id is not None
        async with tenant_session(tenant_id) as db:
            await _drop(db, trigger_id, member_id, _is_old())


def _is_old() -> ColumnElement[bool]:
    """But for what still counts for the hour (`_room`)."""
    hit = m.WorldWatchHit
    counts = func.coalesce(hit.told_at > func.now() - _HOUR, false())
    return and_(hit.created_at < func.now() - _KEPT_FOR, not_(counts))


async def _now(db: AsyncSession) -> dt.datetime:
    """The database's, as all times here are."""
    return (await db.execute(select(func.now()))).scalar_one()


async def _judge_some(tenant_id: uuid.UUID, one: _Watch, look: _Look) -> bool:
    """Whether there may be more to start it at."""
    hit, trigger_id, member_id = m.WorldWatchHit, one.trigger_id, one.member_id
    async with tenant_session(tenant_id) as db:
        await _drop(db, trigger_id, member_id, _is_old())
        if await _held(db, trigger_id) is None:
            return False
        waiting = await _next(db, one, look)
    async with tenant_session(tenant_id) as db:
        trigger = await db.get(m.Trigger, trigger_id)
        agent = await _startable(db, trigger, member_id)
        if trigger is None or agent is None:
            # Nothing is caught up later, as with other triggers of an agent that is paused.
            await _drop(db, trigger_id, member_id, hit.told_at.is_(None))
            return False
        await bind_member(db, member_id)
        room = await _room(db, trigger_id)
        await bind_member(db, None)
        if room <= 0 or not waiting:
            return False
        starts, unseen, dropped = await _judged(db, trigger, agent, member_id, waiting, look)
    await _store(tenant_id, trigger_id, member_id, dropped, unseen=unseen)
    for ref_id, hits in starts.items():
        one.starts.setdefault(ref_id, []).extend(hits)
    return len(waiting) >= HITS_AT_ONCE


async def _startable(
    db: AsyncSession, trigger: m.Trigger | None, member_id: uuid.UUID
) -> m.Agent | None:
    """The agent, if a watch of its creator's may start it now."""
    if trigger is None or not trigger.enabled or trigger.agent_id is None:
        return None
    agent = await db.get(m.Agent, trigger.agent_id)
    if agent is None or await why_not(db, member_id, agent) is not None:
        return None
    return agent


async def _next(db: AsyncSession, one: _Watch, look: _Look) -> list[_Waiting]:
    """Those that had no turn in this look yet, the oldest of those that never had one first.
    That is their turn, also if it fails: else they would stay in front, and so would the
    watch."""
    hit, event = m.WorldWatchHit, m.WorldEvent
    await bind_member(db, one.member_id)
    rows = await db.execute(
        select(hit.id, event.id, event.stored_at, hit.created_at)
        .join(event, event.id == hit.event_id)
        .where(hit.trigger_id == one.trigger_id, hit.told_at.is_(None))
        .where(or_(hit.tried_at.is_(None), hit.tried_at <= look.began))
        .order_by(hit.tried_at.nulls_first(), event.stored_at, hit.id)
        .limit(HITS_AT_ONCE)
    )
    found = [_Waiting(*row) for row in rows.tuples()]
    ids = {waiting.id for waiting in found}
    now = func.clock_timestamp()
    await db.execute(update(hit).where(one_of(hit.id, ids)).values(tried_at=now))
    await bind_member(db, None)
    return found


async def _room(db: AsyncSession, trigger_id: uuid.UUID) -> int:
    """How many starts there may be now. All the hits of one start have the same time."""
    hit = m.WorldWatchHit
    started = select(func.count(hit.told_at.distinct())).where(
        hit.trigger_id == trigger_id, hit.told_at > func.now() - _HOUR
    )
    return MOST_AN_HOUR - (await db.scalar(started) or 0)


async def _judged(
    db: AsyncSession,
    trigger: m.Trigger,
    agent: m.Agent,
    member_id: uuid.UUID,
    waiting: Sequence[_Waiting],
    look: _Look,
) -> tuple[dict[uuid.UUID, list[_Waiting]], bool, list[uuid.UUID]]:
    """By entry what to start the agent at; whether the creator alone sees one; and the
    hits to forget. The rest waits."""
    on = store.watch_of(trigger)
    asked = [(on, one.event_id) for one in waiting]
    sight = await sight_while_away(db, member_id, own_login=False)
    theirs: list[Answer] = ["no"] * len(asked)
    if sight is not None:
        theirs = await may_know(db, sight, [on], asked)
    whose = await sight_of(db, member_id, agent)
    sight = await world_sight(db, asker=whose, agent=agent, own_login=False)
    its = await may_know(db, sight, [on], asked)
    is_own = whose != AUTOMATIC
    at_work = await look.at_work_since(db, agent.id, member_id)
    starts: dict[uuid.UUID, list[_Waiting]] = {}
    unseen, dropped = False, list[uuid.UUID]()
    for one, sees, found in zip(waiting, theirs, its, strict=True):
        if sees == "no" or found == "no":
            unseen |= isinstance(sees, SeenRef)
            dropped.append(one.id)
        elif isinstance(sees, SeenRef) and isinstance(found, SeenRef):
            if await _is_of_agents(db, one, agent.id, member_id) or (
                is_own and await _is_of_a_start(db, one, agent.id, member_id)
            ):
                dropped.append(one.id)
            elif at_work >= one.stored_at or one.created_at < look.began - WAITS_FOR_WORK:
                starts.setdefault(found.id, []).append(one)
    return starts, unseen, dropped


async def _is_of_agents(
    db: AsyncSession, one: _Waiting, agent_id: uuid.UUID, maker_id: uuid.UUID
) -> bool:
    runs = await runs_behind(db, one.event_id)
    for run in [*runs, *await own_runs_behind(db, one.event_id, maker_id)]:
        if (await _work(db, run)).is_of(agent_id, maker_id):
            return True
    return False


async def _is_of_a_start(
    db: AsyncSession, one: _Waiting, agent_id: uuid.UUID, maker_id: uuid.UUID
) -> bool:
    """For the maker's own agent, whose work leaves no touch: whether it happened at an entry
    while a watch of theirs had the agent work there. Also what a person did then: nobody can
    tell. While the run waits for its owner the agent does nothing."""
    event = await db.get_one(m.WorldEvent, one.event_id)
    ref = await db.get_one(m.WorldRef, event.ref_id)
    source = await db.get_one(m.WorldSource, ref.source_id)
    run, trigger, at, of = m.AgentRun, m.Trigger, m.WorldRef, m.WorldSource
    worked = (
        select(run.id)
        .join(trigger, cast(trigger.id, Text) == run.context["trigger_id"].astext)
        .join(at, cast(at.id, Text) == run.context[THING_KEY].astext)
        .join(of, of.id == at.source_id)
        .where(
            run.agent_id == agent_id,
            run.source == "event",
            # As `start_key`: the context is no proof.
            run.idempotency_key.startswith(func.concat("world:", trigger.id, ":")),
            trigger.agent_id == agent_id,
            trigger.created_by_member_id == maker_id,
            # Two connections may read one record.
            of.system_key == source.system_key,
            of.target == source.target,
            at.entity == ref.entity,
            at.record_id == ref.record_id,
            # What was told of before it began, as to another watch, is not its doing.
            run.created_at < event.stored_at,
            run.created_at <= event.happened_at + CLOCKS_DIFFER,
            was_at_work(event.happened_at),
        )
    )
    return await db.scalar(worked.limit(1)) is not None


async def _work(db: AsyncSession, run: m.AgentRun) -> _Work:
    behind = [await _run(db, one) for one in await with_all_behind(db, run)]
    return _Work(run.created_at, await _run(db, run), behind)


async def _run(db: AsyncSession, run: m.AgentRun) -> _Run:
    by_watch = run.source == "event" and THING_KEY in (run.context or {})
    return _Run(run.agent_id, by_watch, await _owner_of(db, run.agent_id))


async def _owner_of(db: AsyncSession, agent_id: uuid.UUID) -> uuid.UUID | None:
    """Also of an agent or a department that is deleted."""
    owner = select(m.Department.owner_member_id).join(
        m.Agent, m.Agent.department_id == m.Department.id
    )
    return (await db.scalars(owner.where(m.Agent.id == agent_id))).one_or_none()


async def _at_work(db: AsyncSession, owner_id: uuid.UUID | None) -> list[_Work] | None:
    """The runs of the member's personal agents; None: of all that are nobody's. In one
    process with the scheduler a run that works still reads as queued."""
    run = m.AgentRun
    found = await db.scalars(
        select(run)
        .outerjoin(m.Agent, m.Agent.id == run.agent_id)
        .outerjoin(m.Department, m.Department.id == m.Agent.department_id)
        .where(
            run.state.in_((RunState.QUEUED.value, RunState.RUNNING.value)),
            m.Department.owner_member_id.is_not_distinct_from(owner_id),
        )
        .options(load_only(run.agent_id, run.source, run.context, run.created_at))
        .limit(MOST_AT_WORK + 1)
    )
    runs = found.all()
    if len(runs) > MOST_AT_WORK:
        return None
    return [await _work(db, one) for one in runs]


async def _store(
    tenant_id: uuid.UUID,
    trigger_id: uuid.UUID,
    member_id: uuid.UUID,
    dropped: Collection[uuid.UUID],
    *,
    unseen: bool,
) -> None:
    hit, notice = m.WorldWatchHit, m.MemberNotification
    async with tenant_session(tenant_id) as db:
        trigger = await _held(db, trigger_id)
        if trigger is None:
            return
        await bind_member(db, member_id)
        await db.execute(delete(hit).where(one_of(hit.id, dropped), hit.told_at.is_(None)))
        await bind_member(db, None)
        if not unseen:
            return
        trigger.last_skip_reason = FINDS_NOTHING
        before = select(notice.id).where(
            notice.member_id == member_id,
            notice.kind == store.NOTICE,
            notice.subject_id == trigger_id,
        )
        # Once: the page says it from then on.
        if await db.scalar(before.limit(1)) is None:
            await on_watch_news(db, tenant_id, member_id, trigger_id)


async def _start(
    tenant_id: uuid.UUID,
    trigger_id: uuid.UUID,
    member_id: uuid.UUID,
    ref_id: uuid.UUID,
    hits: Collection[uuid.UUID],
) -> None:
    """A transaction for each start, which ends with it (`enqueue_run`)."""
    hit = m.WorldWatchHit
    async with tenant_session(tenant_id) as db:
        trigger = await _held(db, trigger_id)
        if trigger is None:
            return
        if await _startable(db, trigger, member_id) is None:
            # Since it was judged.
            await _drop(db, trigger_id, member_id, one_of(hit.id, hits))
            return
        await bind_member(db, member_id)
        if await _room(db, trigger_id) <= 0:
            return
        # Another scheduler may have been first.
        mine = update(hit).where(one_of(hit.id, hits), hit.told_at.is_(None))
        left = await db.scalars(mine.values(told_at=func.now()).returning(hit.id))
        ids = left.all()
        await bind_member(db, None)
        if not ids:
            return
        if trigger.last_skip_reason == FINDS_NOTHING:
            trigger.last_skip_reason = None
        key = start_key(trigger_id, min(ids))
        if not await fire_trigger(
            db, trigger, tenant_id=tenant_id, idempotency_key=key, cause=AUTOMATIC, thing=ref_id
        ):
            # Paused or deleted at this moment.
            await _drop(db, trigger_id, member_id, one_of(hit.id, ids))


async def _held(db: AsyncSession, trigger_id: uuid.UUID) -> m.Trigger | None:
    """Until the transaction ends, but for the matcher, which adds hits meanwhile."""
    row = select(m.Trigger).where(m.Trigger.id == trigger_id).with_for_update(key_share=True)
    trigger: m.Trigger | None = await db.scalar(row.execution_options(populate_existing=True))
    return trigger


async def _drop(
    db: AsyncSession, trigger_id: uuid.UUID, member_id: uuid.UUID, which: ColumnElement[bool]
) -> None:
    """A part, if there are very many: the rest goes with the next look."""
    hit = m.WorldWatchHit
    await bind_member(db, member_id)
    some = select(hit.id).where(hit.trigger_id == trigger_id, which)
    ids = await db.scalars(some.limit(_DROPPED_AT_ONCE).with_for_update(skip_locked=True))
    await db.execute(delete(hit).where(one_of(hit.id, ids.all())))
    await bind_member(db, None)


__all__ = ["forget_started", "start_agents"]

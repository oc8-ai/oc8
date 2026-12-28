"""Starts agents at what the matcher left for the watches that start one: a `Trigger` on
`core/world.changed`.

Only if whoever made the watch and the agent may both know of it now. Each is asked as for
`world.watch.telling` (`knows.may_know`), the agent for what a run of its own reads that
nobody asked for; no login of a person is used, so no system is asked anything here. The run
gets the entry from here and nowhere else (`intake.enqueue_run`), and reads it again with the
agent's rights.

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

from sqlalchemy import ColumnElement, delete, func, select, true, update
from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m
from oc8.data_rights.asker import AUTOMATIC
from oc8.db.lists import one_of
from oc8.db.session import bind_member, bind_watch_matcher, tenant_session
from oc8.notifications.events import on_watch_news
from oc8.runtime.states import RunState
from oc8.triggers.scheduler import fire_trigger
from oc8.triggers.world import FINDS_NOTHING, is_watch
from oc8.world.given import THING_KEY
from oc8.world.sight import SeenRef, world_sight
from oc8.world.touches import runs_behind, with_all_behind
from oc8.world.watch import store
from oc8.world.watch.knows import Answer, may_know, sight_while_away
from oc8.world.watch.whom import why_not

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
#: After that nothing is started any more, and what was is forgotten.
_KEPT_FOR: Final = dt.timedelta(days=1)
_DROPPED_AT_ONCE: Final = 5000


@dataclass(frozen=True, slots=True)
class _Waiting:
    id: uuid.UUID
    event_id: uuid.UUID
    ref_id: uuid.UUID
    stored_at: dt.datetime
    created_at: dt.datetime


@dataclass
class _Watch:
    """One look at a watch. Its agent is started when all is judged that waits: else the
    number and the time of the starts would tell how much of it is hidden."""

    trigger_id: uuid.UUID
    member_id: uuid.UUID
    #: The last hit that was read.
    after: uuid.UUID | None = None
    #: By entry the hits to start the agent at.
    starts: dict[uuid.UUID, list[uuid.UUID]] = field(default_factory=dict)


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
    while waiting:
        one, is_late = waiting.popleft(), is_over()
        try:
            if not is_late and await _judge_some(tenant_id, one):
                waiting.append(one)
                continue
            for ref_id, hits in one.starts.items():
                await _start(tenant_id, one.trigger_id, one.member_id, ref_id, hits)
        except Exception as exc:
            # Only its type: the text of one may quote what somebody watches.
            logger.warning("watches: starting an agent failed: %s", type(exc).__name__)


async def forget_started(tenant_id: uuid.UUID) -> None:
    """What was started long ago: nobody is shown it."""
    hit = m.WorldWatchHit
    is_old = hit.trigger_id.is_not(None), hit.created_at < func.now() - _KEPT_FOR
    async with tenant_session(tenant_id) as db:
        await bind_watch_matcher(db)
        of = select(hit.trigger_id, hit.member_id).where(hit.tenant_id == tenant_id, *is_old)
        found = (await db.execute(of.distinct())).tuples().all()
    for trigger_id, member_id in found:
        assert trigger_id is not None
        async with tenant_session(tenant_id) as db:
            await _drop(db, trigger_id, member_id, is_old[1])


async def _judge_some(tenant_id: uuid.UUID, one: _Watch) -> bool:
    """Whether there may be more to start it at."""
    hit, trigger_id, member_id = m.WorldWatchHit, one.trigger_id, one.member_id
    async with tenant_session(tenant_id) as db:
        await _drop(db, trigger_id, member_id, hit.created_at < func.now() - _KEPT_FOR)
    async with tenant_session(tenant_id) as db:
        trigger = await db.get(m.Trigger, trigger_id)
        agent = await _startable(db, trigger, member_id)
        if trigger is None or agent is None:
            # Nothing is caught up later, as with other triggers of an agent that is paused.
            await _drop(db, trigger_id, member_id, hit.told_at.is_(None))
            return False
        await bind_member(db, member_id)
        waiting = await _waiting(db, trigger_id, one.after)
        room = await _room(db, trigger_id)
        await bind_member(db, None)
        starts, unseen, dropped = (
            await _judged(db, trigger, agent, member_id, waiting) if room > 0 else ({}, False, [])
        )
    await _store(tenant_id, trigger_id, member_id, waiting, dropped, unseen=unseen)
    for ref_id, hits in starts.items():
        # What happens at an entry it is started at anyway needs no place.
        if ref_id in one.starts or len(one.starts) < room:
            one.starts.setdefault(ref_id, []).extend(hits)
    one.after = max((left.id for left in waiting), default=None)
    return room > 0 and len(waiting) >= HITS_AT_ONCE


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


async def _waiting(
    db: AsyncSession, trigger_id: uuid.UUID, after: uuid.UUID | None
) -> list[_Waiting]:
    """The oldest first."""
    hit, event = m.WorldWatchHit, m.WorldEvent
    rows = await db.execute(
        select(hit.id, event.id, event.ref_id, event.stored_at, hit.created_at)
        .join(event, event.id == hit.event_id)
        .where(hit.trigger_id == trigger_id, hit.told_at.is_(None))
        .where(hit.id > after if after is not None else true())
        .order_by(hit.id)
        .limit(HITS_AT_ONCE)
    )
    # Those that were left together have ids in no order.
    found = [_Waiting(*row) for row in rows.tuples()]
    return sorted(found, key=lambda one: (one.stored_at, one.event_id))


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
) -> tuple[dict[uuid.UUID, list[uuid.UUID]], bool, list[uuid.UUID]]:
    """By entry the hits to start the agent at; whether the creator alone sees one; and the
    hits to forget. The rest waits."""
    on = store.watch_of(trigger)
    asked = [(on, one.event_id) for one in waiting]
    sight = await sight_while_away(db, member_id, own_login=False)
    theirs: list[Answer] = ["no"] * len(asked)
    if sight is not None:
        theirs = await may_know(db, sight, [on], asked)
    sight = await world_sight(db, asker=AUTOMATIC, agent=agent, own_login=False)
    its = await may_know(db, sight, [on], asked)
    now = await db.scalar(select(func.now())) or dt.datetime.now(dt.UTC)
    at_work = await _at_work_since(db, agent.id)
    starts: dict[uuid.UUID, list[uuid.UUID]] = {}
    unseen, dropped = False, list[uuid.UUID]()
    for one, sees, found in zip(waiting, theirs, its, strict=True):
        if sees == "no" or found == "no":
            unseen |= isinstance(sees, SeenRef)
            dropped.append(one.id)
        elif isinstance(sees, SeenRef) and isinstance(found, SeenRef):
            if await _is_of_agents(db, one, agent.id):
                dropped.append(one.id)
            elif (
                at_work is None or at_work >= one.stored_at or one.created_at < now - WAITS_FOR_WORK
            ):
                starts.setdefault(found.id, []).append(one.id)
    return starts, unseen, dropped


async def _is_of_agents(db: AsyncSession, one: _Waiting, agent_id: uuid.UUID) -> bool:
    for run in await runs_behind(db, one.event_id):
        if await _is_in_the_circle(db, run, agent_id):
            return True
    return False


async def _is_in_the_circle(db: AsyncSession, run: m.AgentRun, agent_id: uuid.UUID) -> bool:
    """Whether it is work of the agent, or of one that a watch started, itself or by others
    it had work for it."""
    return any(
        one.agent_id == agent_id or (one.source == "event" and THING_KEY in (one.context or {}))
        for one in await with_all_behind(db, run)
    )


async def _at_work_since(db: AsyncSession, agent_id: uuid.UUID) -> dt.datetime | None:
    """Since when one of these is. In one process with the scheduler a run that works still
    reads as queued."""
    run = m.AgentRun
    at_work = run.state.in_((RunState.QUEUED.value, RunState.RUNNING.value))
    runs = await db.scalars(select(run).where(at_work).order_by(run.created_at))
    for one in runs.all():
        if await _is_in_the_circle(db, one, agent_id):
            return one.created_at
    return None


async def _store(
    tenant_id: uuid.UUID,
    trigger_id: uuid.UUID,
    member_id: uuid.UUID,
    waiting: Sequence[_Waiting],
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
        # The others have their turn first the next time.
        ids = {one.id for one in waiting}
        await db.execute(update(hit).where(one_of(hit.id, ids)).values(tried_at=func.now()))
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
        key = f"world:{trigger_id}:{min(ids)}"
        if not await fire_trigger(
            db, trigger, tenant_id=tenant_id, idempotency_key=key, cause=AUTOMATIC, thing=ref_id
        ):
            # Paused or deleted at this moment.
            await _drop(db, trigger_id, member_id, one_of(hit.id, ids))


async def _held(db: AsyncSession, trigger_id: uuid.UUID) -> m.Trigger | None:
    """Until the transaction ends, but for the matcher, which adds hits meanwhile."""
    row = select(m.Trigger).where(m.Trigger.id == trigger_id).with_for_update(key_share=True)
    trigger = await db.scalar(row.execution_options(populate_existing=True))
    return trigger if trigger is not None and trigger.enabled and is_watch(trigger) else None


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

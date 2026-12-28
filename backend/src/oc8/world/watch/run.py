"""Matches what arrives in the map with what is watched, and leaves the hits
(`models.world_watch.WorldWatchHit`): ids and times, for `world.watch.telling` to ask about
and tell.

Of each organisation some events after the other, in the order of arrival. The hits of some
and how far that brings the organisation are stored together or not at all, so that after a
crash neither is told twice nor lost. One process at a time has the organisation. No system
is asked anything here."""

from __future__ import annotations

import asyncio
import logging
import random
import time
import uuid
from collections.abc import Awaitable, Callable, Sequence
from itertools import batched
from typing import Final

from sqlalchemy import ARRAY, Uuid, exists, func, literal, or_, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m
from oc8.db.base import uuid7
from oc8.db.lists import one_of
from oc8.db.session import bind_watch_matcher, tenant_session
from oc8.world.watch.arrivals import GRACE, anything_new, claimed, new_events, settled
from oc8.world.watch.contract import WORLD_CHANGED, Hit
from oc8.world.watch.match import Watch, matching

logger = logging.getLogger(__name__)

#: The most events that are looked at together, and after how many hits of them the rest
#: waits for the next turn: something that everybody watches makes many.
EVENTS_AT_ONCE: Final = 500
MOST_HITS: Final = 20_000
#: So many hits are stored before others have their turn in this process.
_KEPT_AT_ONCE: Final = 2000
#: The longest an organisation keeps its place. What is left goes on with the next look.
MOST_S: Final = 20.0
#: How often is looked at all organisations, and at how many at once.
TICK_S: Final = 30.0
AT_ONCE: Final = 4

#: Those a page was stored for, and what wakes the runner of this process.
_nudged: set[uuid.UUID] = set()
_wakes: list[asyncio.Event] = []
#: Of an organisation that made many hits, how many events its next turn begins with.
_goes_on: dict[uuid.UUID, int] = {}


async def tick(tenant_id: uuid.UUID, stop: asyncio.Event | None = None) -> None:
    """Match what the organisation has that is new, for no longer than `MOST_S`. A part that
    reaches `MOST_HITS` is the last one: others have their turn, and it goes on after them."""
    late, many = time.monotonic() + MOST_S, _goes_on.pop(tenant_id, EVENTS_AT_ONCE)
    while many:
        many, is_much = await _some(tenant_id, many)
        if many and is_much:
            _goes_on[tenant_id] = many
            nudge(tenant_id)
            return
        if time.monotonic() >= late or (stop is not None and stop.is_set()):
            return


async def _some(tenant_id: uuid.UUID, many: int) -> tuple[int, bool]:
    """The next events, `many` at most, in one transaction. Returns how many to look at
    next, 0 if there are no more, and whether these made `MOST_HITS`."""
    async with tenant_session(tenant_id) as db:
        cursor = await claimed(db, tenant_id)
        if cursor is None or not await anything_new(db, cursor):
            return 0, False
        # A deletion it would wait for may wait for it.
        await db.execute(select(func.set_config("lock_timeout", "2s", True)))
        # The database takes these questions for far bigger than they are.
        await db.execute(select(func.set_config("jit", "off", True)))
        # And right after a fill, when it does not know the tables yet, it would read all
        # links of the organisation for each record (`around.LINKS`).
        await db.execute(select(func.set_config("enable_bitmapscan", "off", True)))
        before = await settled(db)
        await bind_watch_matcher(db)
        if not await _is_watched(db, tenant_id):
            # Nobody is told what was there before their watch.
            if before > cursor.stored_at:
                cursor.stored_at, cursor.event_id = before, uuid.UUID(int=0)
            return 0, False
        events = await new_events(db, cursor, before, limit=many)
        if not events:
            return 0, False
        found = await matching(db, tenant_id, events)
        hits, done = list[Hit](), 0
        for one in events:
            hits += found.hits(one)
            cursor.stored_at, cursor.event_id = one.stored_at, one.id
            done += 1
            if len(hits) >= MOST_HITS:
                break
            await asyncio.sleep(0)
        await _keep(db, tenant_id, [(found.watches[hit.of], hit) for hit in hits])
        if done < len(events):
            # The rest is looked up again: no more of it than is likely to be used.
            return done, True
        more = min(2 * many, EVENTS_AT_ONCE) if len(events) == many else 0
        return more, len(hits) >= MOST_HITS


async def _is_watched(db: AsyncSession, tenant_id: uuid.UUID) -> bool:
    watch, trigger = m.WorldWatch, m.Trigger
    by_members = exists().where(watch.tenant_id == tenant_id, watch.ended_at.is_(None))
    by_agents = exists().where(
        trigger.tenant_id == tenant_id,
        trigger.event_source == "core",
        trigger.event_type == WORLD_CHANGED,
    )
    return bool(await db.scalar(select(or_(by_members, by_agents))))


async def _keep(db: AsyncSession, tenant_id: uuid.UUID, hits: Sequence[tuple[Watch, Hit]]) -> None:
    """A watch or an event that is deleted at this moment is an error, and all is tried
    again with the next look."""
    if not hits:
        return
    event = m.WorldEvent
    # Held in one go or not at all: a record that is being removed takes its events along.
    held = select(event.id).where(one_of(event.id, {hit.event_id for _, hit in hits}))
    await db.execute(held.with_for_update(read=True, key_share=True, nowait=True))
    for some in batched(hits, _KEPT_AT_ONCE):
        await _store(db, tenant_id, some)


async def _store(db: AsyncSession, tenant_id: uuid.UUID, hits: Sequence[tuple[Watch, Hit]]) -> None:
    ids = ARRAY(Uuid)
    rows = func.unnest(
        literal([uuid7() for _ in hits], ids),
        literal([watch.member_id for watch, _ in hits], ids),
        literal([None if watch.is_trigger else watch.id for watch, _ in hits], ids),
        literal([watch.id if watch.is_trigger else None for watch, _ in hits], ids),
        literal([hit.event_id for _, hit in hits], ids),
    ).table_valued("id", "member_id", "watch_id", "trigger_id", "event_id")
    hit = m.WorldWatchHit
    names = [hit.tenant_id, hit.id, hit.member_id, hit.watch_id, hit.trigger_id, hit.event_id]
    some = select(literal(tenant_id, Uuid), *rows.render_derived().c)
    await db.execute(insert(hit).from_select(names, some).on_conflict_do_nothing())


# --------------------------------------------------------------------- the runner


def nudge(tenant_id: uuid.UUID) -> None:
    """After a commit that may have brought something new. Without a runner in this process
    that is nothing: its next look finds it."""
    for wake in _wakes:
        _nudged.add(tenant_id)
        wake.set()


async def run_watch_matcher(stop: asyncio.Event) -> None:
    """Match until `stop` is set, each organisation in a task of its own: a big one holds
    up no other."""
    running: dict[uuid.UUID, asyncio.Task[None]] = {}
    wake = asyncio.Event()
    _wakes.append(wake)
    stopped = asyncio.create_task(stop.wait())
    try:
        every_at = time.monotonic()
        while not stop.is_set():
            every = time.monotonic() >= every_at
            if every:
                every_at = time.monotonic() + TICK_S
            some = None if every else set(_nudged)
            _nudged.clear()
            wake.clear()
            try:
                await go_round(running, some, stop, tick)
            except Exception as exc:
                logger.error("watches: looking for organisations failed: %s", type(exc).__name__)
            woken = asyncio.create_task(wake.wait())
            left = max(every_at - time.monotonic(), 0)
            await asyncio.wait({stopped, woken}, timeout=left, return_when=asyncio.FIRST_COMPLETED)
            woken.cancel()
            if wake.is_set():
                # What was stored just now is not looked at yet (`arrivals.settled`).
                await asyncio.wait({stopped}, timeout=2 * GRACE.total_seconds())
    finally:
        stopped.cancel()
        _wakes.remove(wake)
        if running:
            await asyncio.gather(*running.values(), return_exceptions=True)


async def go_round(
    running: dict[uuid.UUID, asyncio.Task[None]],
    some: set[uuid.UUID] | None,
    stop: asyncio.Event,
    work: Callable[[uuid.UUID, asyncio.Event], Awaitable[None]],
) -> None:
    """Have `work` done for the organisations, `AT_ONCE` of them at a time, but for those
    in `running`. `some`: only these. None: all."""
    from oc8.triggers.scheduler import list_runnable_tenant_ids

    tenants = [id_ for id_ in await list_runnable_tenant_ids() if some is None or id_ in some]
    # Not always the same ones wait.
    random.shuffle(tenants)
    for tenant_id in tenants:
        while len(running) >= AT_ONCE:
            await asyncio.wait(running.values(), return_when=asyncio.FIRST_COMPLETED)
            await asyncio.sleep(0)
        if stop.is_set():
            return
        if tenant_id in running:
            continue
        running[tenant_id] = asyncio.create_task(_guarded(tenant_id, stop, work))
        running[tenant_id].add_done_callback(_forget(running, tenant_id))


def _forget(
    running: dict[uuid.UUID, asyncio.Task[None]], tenant_id: uuid.UUID
) -> Callable[[asyncio.Task[None]], None]:
    def forget(_: asyncio.Task[None]) -> None:
        running.pop(tenant_id, None)

    return forget


async def _guarded(
    tenant_id: uuid.UUID,
    stop: asyncio.Event,
    work: Callable[[uuid.UUID, asyncio.Event], Awaitable[None]],
) -> None:
    try:
        await work(tenant_id, stop)
    except Exception as exc:
        # Only its type: the text of one may quote what somebody watches.
        logger.warning("watches: tenant %s failed: %s", tenant_id, type(exc).__name__)


__all__ = ["go_round", "nudge", "run_watch_matcher", "tick"]

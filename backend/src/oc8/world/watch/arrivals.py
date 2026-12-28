"""What arrived in the map since the watches were matched last, in the order of arrival and
each once: also what is stored late, by a transaction that began long before."""

from __future__ import annotations

import datetime as dt
import logging
import time
import uuid
from dataclasses import dataclass
from typing import Final

from sqlalchemy import ColumnElement, exists, func, literal, or_, select, text, tuple_
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m
from oc8.world.joins import Name

logger = logging.getLogger(__name__)

#: Behind the clock: it may be set back a little.
GRACE: Final = dt.timedelta(seconds=2)
#: Before any id.
_FIRST: Final = uuid.UUID(int=0)

#: When the oldest transaction began that may have written an event and is not at its end.
#: Whoever writes to the table holds this lock from before the row has its time until the
#: commit. Not every open transaction is waited for, as `flow_finished._open_since` does: a
#: run may keep one open for minutes. Whose beginning cannot be seen began long ago.
_WRITING_SINCE: Final = text("""
    SELECT min(coalesce(active.xact_start, 'epoch'))
    FROM pg_locks held LEFT JOIN pg_stat_activity active ON active.pid = held.pid
    WHERE held.locktype = 'relation' AND held.relation = 'world_event'::regclass
        AND held.database = (SELECT oid FROM pg_database WHERE datname = current_database())
        AND held.mode = 'RowExclusiveLock' AND held.granted
        AND held.pid IS DISTINCT FROM pg_backend_pid()
""")


#: Whoever writes for longer holds up every organisation, and that is logged so often.
_LONG: Final = dt.timedelta(minutes=5)
_AGAIN_S: Final = 600.0


@dataclass
class _Held:
    """What this process knows of the wait."""

    #: Since when all that is known is that somebody writes; and when it was last logged.
    unseen_since: float | None = None
    warned_at: float | None = None

    def note(self, clock: dt.datetime, writing: dt.datetime | None) -> None:
        now = time.monotonic()
        if writing is None or writing != _UNSEEN:
            self.unseen_since = None
        elif self.unseen_since is None:
            self.unseen_since = now
        if writing is None:
            return
        age = clock - writing
        if self.unseen_since is not None:
            age = dt.timedelta(seconds=now - self.unseen_since)
        if age < _LONG or (self.warned_at is not None and now < self.warned_at + _AGAIN_S):
            return
        self.warned_at = now
        logger.warning(
            "watches: nothing is matched, as a transaction has been writing events for %d min",
            age.total_seconds() // 60,
        )


_UNSEEN: Final = dt.datetime(1970, 1, 1, tzinfo=dt.UTC)
_held: Final = _Held()


@dataclass(frozen=True, slots=True)
class Arrived:
    id: uuid.UUID
    stored_at: dt.datetime
    what: str
    happened_at: dt.datetime
    ref_id: uuid.UUID
    source_id: uuid.UUID
    kind: str
    record_ref: Name
    #: The record is open, or was when it happened.
    is_open: bool
    #: What it comes from, the same for each connection that reads the record.
    origin: str


async def claimed(db: AsyncSession, tenant_id: uuid.UUID) -> m.WorldWatchCursor | None:
    """The organisation's cursor, held until the transaction ends. None: another process
    has it, or it was only made now: what is there already is not told."""
    cursor = m.WorldWatchCursor
    here = select(cursor).where(cursor.tenant_id == tenant_id)
    found = await db.scalar(here.with_for_update(skip_locked=True))
    if found is None:
        first = {"tenant_id": tenant_id, "stored_at": await settled(db), "event_id": _FIRST}
        await db.execute(insert(cursor).values(id=uuid.uuid4(), **first).on_conflict_do_nothing())
    return found


async def settled(db: AsyncSession) -> dt.datetime:
    """Before this time nothing arrives any more. To be asked once in a transaction, which
    keeps what it saw of the others, and before the events are read."""
    clock: dt.datetime = (await db.execute(select(func.clock_timestamp()))).scalar_one()
    writing: dt.datetime | None = await db.scalar(_WRITING_SINCE)
    _held.note(clock, writing)
    return min(clock - GRACE, writing) if writing is not None else clock - GRACE


async def anything_new(db: AsyncSession, cursor: m.WorldWatchCursor) -> bool:
    return bool(await db.scalar(select(exists().where(*_beyond(cursor)))))


async def new_events(
    db: AsyncSession, cursor: m.WorldWatchCursor, before: dt.datetime, *, limit: int
) -> list[Arrived]:
    """The first ones behind the cursor. `before`: `settled`."""
    event, ref, source = m.WorldEvent, m.WorldRef, m.WorldSource
    first = (
        select(event)
        .where(*_beyond(cursor), event.stored_at < before)
        .order_by(event.stored_at, event.id)
        .limit(limit)
        .subquery()
    )
    rows = await db.execute(
        select(
            first.c.id,
            first.c.stored_at,
            first.c.what,
            first.c.happened_at,
            ref.id,
            ref.source_id,
            ref.kind,
            source.system_key,
            source.target,
            ref.entity,
            ref.record_id,
            or_(
                func.coalesce(ref.is_open, False),
                func.coalesce(first.c.params["was_open"].as_boolean(), False),
            ),
            first.c.origin,
        )
        .join(ref, ref.id == first.c.ref_id)
        .join(source, source.id == ref.source_id)
        .order_by(first.c.stored_at, first.c.id)
    )
    return [
        Arrived(
            id_,
            stored_at,
            what,
            happened_at,
            ref_id,
            source_id,
            kind,
            (system, target, entity, record_id),
            is_open,
            origin.replace(str(source_id), ""),
        )
        for (
            id_,
            stored_at,
            what,
            happened_at,
            ref_id,
            source_id,
            kind,
            system,
            target,
            entity,
            record_id,
            is_open,
            origin,
        ) in rows.tuples()
    ]


def _beyond(cursor: m.WorldWatchCursor) -> tuple[ColumnElement[bool], ...]:
    event = m.WorldEvent
    after = tuple_(literal(cursor.stored_at), literal(cursor.event_id))
    return event.tenant_id == cursor.tenant_id, tuple_(event.stored_at, event.id) > after


__all__ = ["GRACE", "Arrived", "anything_new", "claimed", "new_events", "settled"]

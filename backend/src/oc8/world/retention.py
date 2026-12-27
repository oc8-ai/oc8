"""How long the map remembers what happened."""

from __future__ import annotations

import datetime as dt
import logging
import uuid
from typing import Final

from sqlalchemy import ColumnElement, and_, delete, exists, false, func, or_
from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m
from oc8.world.own import gone as own_gone

logger = logging.getLogger(__name__)

#: 24 months, for events and for what agents touched: the events of their work
#: are made from that again after a refill. Notes only where their record is gone.
KEPT_FOR: Final = dt.timedelta(days=730)
#: The deployment-wide once-a-day gate (Redis).
GATE_KEY: Final = "oc8:world:prune"


async def prune(db: AsyncSession, *, tenant_id: uuid.UUID, now: dt.datetime | None = None) -> int:
    now = now or dt.datetime.now(dt.UTC)
    before = now - KEPT_FOR
    removed = 0
    for table, at in ((m.WorldEvent, m.WorldEvent.happened_at), (m.WorldTouch, m.WorldTouch.at)):
        result = await db.execute(
            delete(table)
            .where(table.tenant_id == tenant_id, at < before)
            .execution_options(synchronize_session=False)
        )
        removed += int(getattr(result, "rowcount", 0) or 0)
    result = await db.execute(
        delete(m.WorldNote)
        .where(m.WorldNote.tenant_id == tenant_id, m.WorldNote.created_at < before, _gone())
        .execution_options(synchronize_session=False)
    )
    removed += int(getattr(result, "rowcount", 0) or 0)
    return removed + await own_gone.prune(db, tenant_id=tenant_id, now=now)


def _gone() -> ColumnElement[bool]:
    """Whether the record of a note is certain to be there no longer: every source of its
    place has read all there is of this kind, and none has it."""
    note, source, cursor, ref = m.WorldNote, m.WorldSource, m.WorldCursor, m.WorldRef
    here = and_(
        source.tenant_id == note.tenant_id,
        source.system_key == note.system_key,
        source.target == note.target,
    )
    refused = func.coalesce(cursor.token["refused"].as_boolean(), false())
    all_read = exists().where(
        cursor.source_id == source.id,
        cursor.entity == note.entity,
        cursor.phase == "live",
        ~refused,
    )
    has_it = exists().where(
        ref.source_id == source.id, ref.entity == note.entity, ref.record_id == note.record_id
    )
    unsure = or_(source.state != "live", ~all_read, has_it)
    return and_(exists().where(here), ~exists().where(here, unsure))


async def _claim_today() -> bool:
    """True for one caller a day. Not without Redis."""
    from oc8.runtime.job_record import redis_client

    try:
        client = redis_client()
        try:
            stamp = dt.datetime.now(dt.UTC).isoformat()
            return bool(await client.set(GATE_KEY, stamp, nx=True, ex=24 * 3600))
        finally:
            await client.aclose()
    except Exception:
        logger.warning("map: prune gate unavailable; skipping", exc_info=True)
        return False


async def prune_world_history() -> int:
    """One housekeeping tick: once a day, in every organisation, also one that
    may not run. Never raises; each organisation is its own transaction."""
    from oc8.db.session import tenant_session
    from oc8.triggers.scheduler import list_active_tenant_ids

    if not await _claim_today():
        return 0
    try:
        tenants = await list_active_tenant_ids()
    except Exception:
        logger.warning("map: could not list tenants; skipping the prune", exc_info=True)
        return 0
    removed = 0
    for tenant_id in tenants:
        try:
            async with tenant_session(tenant_id) as db:
                removed += await prune(db, tenant_id=tenant_id)
        except Exception:
            logger.warning("map: pruning failed for tenant %s", tenant_id, exc_info=True)
    return removed

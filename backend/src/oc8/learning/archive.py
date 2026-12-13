"""Retiring lessons nobody recalls.

A learned lesson (`origin="learned"`, approved, live) not recalled into a
run for `LEARNED_ARCHIVE_DAYS` -- counted from its last use, or from when it
was written if it was never used -- is archived: `archived_at` is set, the
lesson stays visible under "Archiviert" and can be restored, but no run
recalls it any more. Notes a person or the agent wrote are never retired
here, nor proposals waiting for a person, nor a lesson a person edited
(`metadata.edited_by_member_id`, `reconcile.person_edited`): editing made
it the person's, and only the person retires it.

A lesson superseded copy-on-write (`learning.reconcile.supersede_lesson`)
hands its `use_count`/`last_used_at` on to its successor, so a chain counts
as used as long as its live record is; archived links of a chain are not
looked at again.

Runs on the run worker's housekeeping timer (`runtime.housekeeping`) but
once a day per deployment: the first tick claims the Redis key
`ARCHIVE_GATE_KEY` with SET NX and a 24 h expiry -- one atomic statement
that is both the lock (two workers ticking together: one wins) and the
last-run gate (until the key expires every other tick is a no-op). Redis
unreachable: no run (the archive can wait a day; it must not run per tick).
A run is one indexed UPDATE per tenant (`ix_memory_record_learned_unused`).
The same daily run prunes each tenant's rule signals past their retention
(`rule_signals.prune_rule_signals`), in a transaction of its own.
"""

from __future__ import annotations

import datetime as dt
import logging
import uuid
from typing import Final

from sqlalchemy import func, update
from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m
from oc8.learning.reconcile import EDITED_BY_KEY

logger = logging.getLogger(__name__)

#: Days a learned lesson may go unrecalled before it is archived.
LEARNED_ARCHIVE_DAYS: Final = 90
#: The deployment-wide once-a-day gate of the archive (Redis).
ARCHIVE_GATE_KEY: Final = "oc8:learning:archive:last_run"
#: How long the gate holds: one run a day.
ARCHIVE_INTERVAL_S: Final = 24 * 3600


async def archive_unused_lessons(
    db: AsyncSession, *, tenant_id: uuid.UUID, now: dt.datetime | None = None
) -> int:
    """Archive the tenant's learned lessons unused for `LEARNED_ARCHIVE_DAYS`;
    how many were archived."""
    now = now or dt.datetime.now(dt.UTC)
    cutoff = now - dt.timedelta(days=LEARNED_ARCHIVE_DAYS)
    result = await db.execute(
        update(m.MemoryRecord)
        .where(
            m.MemoryRecord.tenant_id == tenant_id,
            m.MemoryRecord.origin == "learned",
            m.MemoryRecord.status == "approved",
            m.MemoryRecord.archived_at.is_(None),
            m.MemoryRecord.record_metadata[EDITED_BY_KEY].astext.is_(None),
            func.coalesce(m.MemoryRecord.last_used_at, m.MemoryRecord.created_at) < cutoff,
        )
        .values(archived_at=now)
        .execution_options(synchronize_session=False)
    )
    return int(getattr(result, "rowcount", 0) or 0)


async def claim_daily_run(now: dt.datetime | None = None) -> bool:
    """Whether this tick runs the archive: True for the one caller a day that
    sets `ARCHIVE_GATE_KEY`; False while it is held, or without Redis."""
    from oc8.runtime.job_record import redis_client

    stamp = (now or dt.datetime.now(dt.UTC)).isoformat()
    try:
        client = redis_client()
        try:
            return bool(await client.set(ARCHIVE_GATE_KEY, stamp, nx=True, ex=ARCHIVE_INTERVAL_S))
        finally:
            await client.aclose()
    except Exception:
        logger.warning("learning: archive gate unavailable; skipping", exc_info=True)
        return False


async def archive_all_unused_lessons() -> int:
    """One housekeeping tick: once a day (`claim_daily_run`), archive unused
    lessons in every tenant; never raises. Each tenant is its own transaction
    (the tenant binding is transaction-local)."""
    from oc8.db.session import tenant_session
    from oc8.triggers.scheduler import list_active_tenant_ids

    if not await claim_daily_run():
        return 0

    try:
        tenants = await list_active_tenant_ids()
    except Exception:
        logger.warning("learning: could not list tenants; skipping the archive", exc_info=True)
        return 0
    from oc8.learning.rule_signals import prune_rule_signals

    archived = pruned = 0
    for tenant_id in tenants:
        try:
            async with tenant_session(tenant_id) as db:
                archived += await archive_unused_lessons(db, tenant_id=tenant_id)
        except Exception:
            logger.warning("learning: archive failed for tenant %s", tenant_id, exc_info=True)
        try:
            async with tenant_session(tenant_id) as db:
                pruned += await prune_rule_signals(db, tenant_id=tenant_id)
        except Exception:
            logger.warning(
                "learning: pruning rule signals failed for tenant %s", tenant_id, exc_info=True
            )
    if archived:
        logger.info("learning: archived %d unused lesson(s)", archived)
    if pruned:
        logger.info("learning: pruned %d old rule signal(s)", pruned)
    return archived


__all__ = [
    "ARCHIVE_GATE_KEY",
    "ARCHIVE_INTERVAL_S",
    "LEARNED_ARCHIVE_DAYS",
    "archive_all_unused_lessons",
    "archive_unused_lessons",
    "claim_daily_run",
]

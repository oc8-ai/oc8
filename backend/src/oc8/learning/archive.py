"""Retiring lessons nobody recalls.

A learned lesson (`origin="learned"`, approved, live) not recalled into a
run for `LEARNED_ARCHIVE_DAYS` -- counted from its last use, or from when it
was written if it was never used -- is archived: `archived_at` is set, the
lesson stays visible under "Archiviert" and can be restored, but no run
recalls it any more. Notes a person or the agent wrote are never retired
here, nor proposals waiting for a person.

A lesson superseded copy-on-write (`learning.reconcile.supersede_lesson`)
hands its `use_count`/`last_used_at` on to its successor, so a chain counts
as used as long as its live record is; archived links of a chain are not
looked at again.

Runs on the run worker's housekeeping timer (`runtime.housekeeping`): the
cut-off is days, so every tick after the first of a day finds nothing --
one indexed UPDATE per tenant (`ix_memory_record_learned_unused`).
"""

from __future__ import annotations

import datetime as dt
import logging
import uuid
from typing import Final

from sqlalchemy import func, update
from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m

logger = logging.getLogger(__name__)

#: Days a learned lesson may go unrecalled before it is archived.
LEARNED_ARCHIVE_DAYS: Final = 90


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
            func.coalesce(m.MemoryRecord.last_used_at, m.MemoryRecord.created_at) < cutoff,
        )
        .values(archived_at=now)
        .execution_options(synchronize_session=False)
    )
    return int(getattr(result, "rowcount", 0) or 0)


async def archive_all_unused_lessons() -> int:
    """One housekeeping tick: archive unused lessons in every tenant; never
    raises. Each tenant is its own transaction (the tenant binding is
    transaction-local)."""
    from oc8.db.session import tenant_session
    from oc8.triggers.scheduler import list_active_tenant_ids

    try:
        tenants = await list_active_tenant_ids()
    except Exception:
        logger.warning("learning: could not list tenants; skipping the archive", exc_info=True)
        return 0
    archived = 0
    for tenant_id in tenants:
        try:
            async with tenant_session(tenant_id) as db:
                archived += await archive_unused_lessons(db, tenant_id=tenant_id)
        except Exception:
            logger.warning("learning: archive failed for tenant %s", tenant_id, exc_info=True)
    if archived:
        logger.info("learning: archived %d unused lesson(s)", archived)
    return archived


__all__ = ["LEARNED_ARCHIVE_DAYS", "archive_all_unused_lessons", "archive_unused_lessons"]

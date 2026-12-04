"""Run sources on their schedules. Until this existed `schedule_cron` was stored
and nothing read it: a source synced only when someone pressed the button.

Each housekeeping tick (`oc8.runtime.housekeeping`), per organisation that may
run background work and per live source:

* **content sync** -- `schedule_cron` due: one `IngestionJob` per knowledge base
  the source feeds (where it has live chunks; a source never synced into a base
  has none, and the first sync stays manual), queued as the sync route queues
  one;
* **access sweep** -- the source follows access, its connector can sweep
  (`AccessSweepingConnector`), and `access_schedule_cron` (else nightly at
  `DEFAULT_ACCESS_SCHEDULE`) is due: one job of kind `ACCESS_SWEEP_JOB`.

A schedule is read in the organisation's timezone, as an agent trigger with
none named is (`triggers.zones`). It is due when its next fire after the last
one (`last_scheduled_sync_at` / `last_access_sweep_at`, else the source's
creation) has passed; firing stamps the tick's time, so a worker back from
downtime fires once, not once per missed slot. A fire whose job is still queued
or running is folded onto it: the schedule moves on and no second job is
queued. The source row is locked (`SKIP LOCKED`) while deciding, so two workers
ticking at once cannot both queue.
"""

from __future__ import annotations

import datetime as dt
import logging
import uuid
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m
from oc8.db.session import tenant_session
from oc8.knowledge.chunks import bases_fed_by
from oc8.knowledge.connectors.registry import resolve_connector
from oc8.knowledge.ingest import ACCESS_SWEEP_JOB
from oc8.knowledge.worker import get_ingestion_queue
from oc8.models.knowledge import CHAT_UPLOAD_CONNECTOR
from oc8.triggers.scheduler import list_runnable_tenant_ids
from oc8.triggers.zones import next_fire_utc, organisation_timezone

logger = logging.getLogger(__name__)

#: When a source that follows access has its lists swept, without its own
#: `access_schedule_cron`: every night at 03:00, organisation time.
DEFAULT_ACCESS_SCHEDULE = "0 3 * * *"

_ACTIVE = ("queued", "running")


def _due(
    cron: str, *, timezone: str, last: dt.datetime | None, created: dt.datetime, now: dt.datetime
) -> bool:
    """Has a fire passed since `last` (else `created`)? False for an
    expression or zone that cannot be read: it is logged, never fired."""
    try:
        return next_fire_utc(cron, timezone=timezone, after=last or created) <= now
    except Exception:
        logger.warning("knowledge: unreadable schedule %r; not fired", cron, exc_info=True)
        return False


async def _active_kinds(db: AsyncSession, ds: m.DataSource) -> list[tuple[uuid.UUID | None, Any]]:
    rows = await db.execute(
        select(m.IngestionJob.kb_id, m.IngestionJob.stats["kind"].astext).where(
            m.IngestionJob.tenant_id == ds.tenant_id,
            m.IngestionJob.data_source_id == ds.id,
            m.IngestionJob.status.in_(_ACTIVE),
        )
    )
    return [(kb, kind) for kb, kind in rows.all()]


async def _live_internal_bases(db: AsyncSession, ds: m.DataSource) -> list[uuid.UUID]:
    fed = await bases_fed_by(db, tenant_id=ds.tenant_id, data_source_id=ds.id)
    if not fed:
        return []
    rows = await db.execute(
        select(m.KnowledgeBase.id).where(
            m.KnowledgeBase.tenant_id == ds.tenant_id,
            m.KnowledgeBase.id.in_(sorted(fed)),
            m.KnowledgeBase.deleted_at.is_(None),
            m.KnowledgeBase.index_type == "internal",
        )
    )
    return sorted(rows.scalars().all())


async def _can_sweep(db: AsyncSession, ds: m.DataSource) -> bool:
    try:
        connector = await resolve_connector(db, tenant_id=ds.tenant_id, type_id=ds.connector_type)
    except Exception:
        return False
    return callable(getattr(connector, "sweep_access", None))


async def _schedule_source(
    tenant_id: uuid.UUID, source_id: uuid.UUID, *, timezone: str, now: dt.datetime
) -> list[uuid.UUID]:
    """Decide and queue one source's due jobs in one transaction; returns the
    jobs to enqueue once it has committed."""
    queued: list[uuid.UUID] = []
    async with tenant_session(tenant_id) as db:
        ds = (
            await db.execute(
                select(m.DataSource)
                .where(m.DataSource.id == source_id, m.DataSource.deleted_at.is_(None))
                .with_for_update(skip_locked=True)
            )
        ).scalar_one_or_none()
        if ds is None:
            return []
        active = await _active_kinds(db, ds)
        jobs: list[m.IngestionJob] = []

        if ds.schedule_cron and _due(
            ds.schedule_cron,
            timezone=timezone,
            last=ds.last_scheduled_sync_at,
            created=ds.created_at,
            now=now,
        ):
            ds.last_scheduled_sync_at = now
            busy = {kb for kb, kind in active if kind is None}
            for kb_id in await _live_internal_bases(db, ds):
                if kb_id not in busy:
                    jobs.append(
                        m.IngestionJob(
                            tenant_id=tenant_id, data_source_id=ds.id, kb_id=kb_id, status="queued"
                        )
                    )

        if (
            ds.follow_source_access
            and _due(
                ds.access_schedule_cron or DEFAULT_ACCESS_SCHEDULE,
                timezone=timezone,
                last=ds.last_access_sweep_at,
                created=ds.created_at,
                now=now,
            )
            and await _can_sweep(db, ds)
        ):
            ds.last_access_sweep_at = now
            if not any(kind == ACCESS_SWEEP_JOB for _, kind in active):
                jobs.append(
                    m.IngestionJob(
                        tenant_id=tenant_id,
                        data_source_id=ds.id,
                        kb_id=None,
                        status="queued",
                        stats={"kind": ACCESS_SWEEP_JOB},
                    )
                )

        db.add_all(jobs)
        await db.flush()
        queued = [job.id for job in jobs]
        # tenant_session commits here: the queued rows must be durable before
        # the worker can read their stream entries (as in the sync route).
    return queued


async def schedule_tenant_sources(tenant_id: uuid.UUID, *, now: dt.datetime | None = None) -> int:
    """One organisation's due source jobs, queued. Returns how many."""
    now = now or dt.datetime.now(tz=dt.UTC)
    async with tenant_session(tenant_id) as db:
        timezone = await organisation_timezone(db, tenant_id)
        rows = await db.execute(
            select(m.DataSource.id).where(
                m.DataSource.tenant_id == tenant_id,
                m.DataSource.deleted_at.is_(None),
                m.DataSource.connector_type != CHAT_UPLOAD_CONNECTOR,
                (m.DataSource.schedule_cron.is_not(None))
                | (m.DataSource.follow_source_access.is_(True)),
            )
        )
        source_ids = list(rows.scalars().all())
    count = 0
    for source_id in source_ids:
        try:
            jobs = await _schedule_source(tenant_id, source_id, timezone=timezone, now=now)
        except Exception:
            logger.warning("knowledge: scheduling source %s failed", source_id, exc_info=True)
            continue
        for job_id in jobs:
            # A lost publish leaves the job queued; the fold above then keeps
            # the schedule from piling more on it, and a manual sync still runs.
            await get_ingestion_queue().enqueue(run_id=job_id, tenant_id=tenant_id)
            count += 1
    return count


async def run_source_schedules(*, now: dt.datetime | None = None) -> int:
    """One housekeeping tick across every organisation that may run. Never
    raises past one organisation."""
    count = 0
    for tenant_id in await list_runnable_tenant_ids():
        try:
            count += await schedule_tenant_sources(tenant_id, now=now)
        except Exception:
            logger.warning("knowledge: scheduling failed for tenant %s", tenant_id, exc_info=True)
    return count

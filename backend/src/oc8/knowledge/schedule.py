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
one (`last_scheduled_sync_at` / `last_access_sweep_at`) has passed; firing
stamps the tick's time, so a worker back from downtime fires once, not once per
missed slot. A schedule never fired before (a source set up before this
existed, or just now) is stamped on its first tick and counts from then, so a
deploy does not fire every scheduled source at once.

A fire whose job is still queued or running is folded onto it: the schedule
moves on and no second job is queued. A job still `queued` after
`STALE_QUEUED` most likely lost its queue entry (a publish that failed, a Redis
flush) and nothing would ever start it, so it would hold the schedule for ever:
it is failed, saying so, and the fire queues a new one. Failed rather than
published again: if its entry was only slow, a second entry would let two
workers claim one job; a failed job's late entry is a no-op.

A source whose connector needs an OAuth connection it does not have is not
scheduled. The source row is locked (`SKIP LOCKED`) while deciding, so two
workers ticking at once cannot both queue.
"""

from __future__ import annotations

import datetime as dt
import logging
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from croniter import croniter
from sqlalchemy import func, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m
from oc8.db.session import tenant_session
from oc8.knowledge.chunks import bases_fed_by
from oc8.knowledge.connectors.registry import resolve_connector
from oc8.knowledge.ingest import ACCESS_SWEEP_JOB
from oc8.knowledge.worker import get_ingestion_queue
from oc8.models.knowledge import CHAT_UPLOAD_CONNECTOR, JOB_TRIGGER_SCHEDULED
from oc8.triggers.scheduler import list_runnable_tenant_ids
from oc8.triggers.zones import next_fire_utc, organisation_timezone

logger = logging.getLogger(__name__)

#: When a source that follows access has its lists swept, without its own
#: `access_schedule_cron`: every night at 03:00, organisation time.
DEFAULT_ACCESS_SCHEDULE = "0 3 * * *"

#: A job queued this long ago that no worker has claimed is taken as lost.
STALE_QUEUED = dt.timedelta(minutes=15)
STALE_QUEUED_REASON = (
    "not started within 15 minutes, so its queue entry was most likely lost; "
    "a new scheduled job replaces it"
)

_ACTIVE = ("queued", "running")


def valid_cron(expression: str) -> str:
    """`expression` when croniter can read it; ValueError, in words, otherwise."""
    if not croniter.is_valid(expression):
        raise ValueError(
            f"{expression!r} is not a cron expression -- use five fields, "
            "like '*/15 * * * *' (every 15 minutes) or '0 3 * * *' (03:00 every day)"
        )
    return expression


def _due(cron: str, *, timezone: str, last: dt.datetime, now: dt.datetime) -> bool:
    """Has a fire passed since `last`? False for an expression or zone that
    cannot be read: it is logged, never fired."""
    try:
        return next_fire_utc(cron, timezone=timezone, after=last) <= now
    except Exception:
        logger.warning("knowledge: unreadable schedule %r; not fired", cron, exc_info=True)
        return False


async def _active_kinds(
    db: AsyncSession, ds: m.DataSource, *, now: dt.datetime
) -> list[tuple[m.IngestionJob, str | None]]:
    """The source's queued and running jobs with their kind, each queued one
    that has gone stale (`STALE_QUEUED`) failed and left out."""
    rows = await db.execute(
        select(m.IngestionJob).where(
            m.IngestionJob.tenant_id == ds.tenant_id,
            m.IngestionJob.data_source_id == ds.id,
            m.IngestionJob.status.in_(_ACTIVE),
        )
    )
    out: list[tuple[m.IngestionJob, str | None]] = []
    for job in rows.scalars().all():
        if (
            job.status == "queued"
            and job.created_at <= now - STALE_QUEUED
            and await fail_stale_job(db, job.id)
        ):
            logger.warning("knowledge: ingestion job %s never started; failed", job.id)
            continue
        out.append((job, (job.stats or {}).get("kind")))
    return out


async def fail_stale_job(db: AsyncSession, job_id: uuid.UUID) -> bool:
    """Fail a queued job nothing started, only if it is STILL queued: one
    conditional UPDATE, so it and a worker's claim (which row-locks the job,
    `worker._claimable`) cannot both win. True when this call failed it."""
    failed = await db.scalar(
        update(m.IngestionJob)
        .where(m.IngestionJob.id == job_id, m.IngestionJob.status == "queued")
        .values(
            status="failed",
            # A bulk UPDATE passes no ORM hook: it ends the job itself.
            finished_at=func.now(),
            stats=func.coalesce(m.IngestionJob.stats, text("'{}'::jsonb")).op("||")(
                func.jsonb_build_object("error", STALE_QUEUED_REASON)
            ),
        )
        .returning(m.IngestionJob.id)
        .execution_options(synchronize_session=False)
    )
    return failed is not None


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


async def content_sync_jobs(
    db: AsyncSession, ds: m.DataSource, *, now: dt.datetime, trigger: str
) -> list[m.IngestionJob]:
    """One queued content sync per live internal base the source feeds, except
    a base with one queued or running already. Not added to the session; the
    caller adds them and enqueues each once it has committed. `trigger` is
    what started them (`JOB_TRIGGER_*`), for the run log."""
    active = await _active_kinds(db, ds, now=now)
    busy = {job.kb_id for job, kind in active if kind is None}
    return [
        m.IngestionJob(
            tenant_id=ds.tenant_id,
            data_source_id=ds.id,
            kb_id=kb_id,
            status="queued",
            trigger=trigger,
        )
        for kb_id in await _live_internal_bases(db, ds)
        if kb_id not in busy
    ]


def _can_run(connector: Any, ds: m.DataSource) -> bool:
    """False for a connector needing an OAuth connection the source does not
    have -- every job would only fail."""
    return not (getattr(connector, "requires_oauth", None) and ds.oauth_connection_id is None)


async def _connector(db: AsyncSession, ds: m.DataSource) -> Any | None:
    """The source's connector when it can run now, else None: not resolvable
    (a plugin this tenant no longer has), or `_can_run` says no."""
    try:
        connector = await resolve_connector(db, tenant_id=ds.tenant_id, type_id=ds.connector_type)
    except Exception:
        return None
    return connector if _can_run(connector, ds) else None


@dataclass(frozen=True)
class NextRuns:
    """When a source's schedules fire next, in UTC; None where nothing fires."""

    sync: dt.datetime | None = None
    access_sweep: dt.datetime | None = None


def _next(
    cron: str, *, timezone: str, last: dt.datetime | None, now: dt.datetime
) -> dt.datetime | None:
    """The fire `_due` waits for: the next one after `last` (from `now` for a
    schedule never fired, as its first tick counts from then). One already
    passed fires on the next tick, so it reads as `now`. None for an
    expression or zone that cannot be read."""
    try:
        nxt = next_fire_utc(cron, timezone=timezone, after=last or now)
    except Exception:
        return None
    return max(nxt, now)


async def next_runs(
    db: AsyncSession,
    ds: m.DataSource,
    *,
    timezone: str,
    now: dt.datetime,
    connectors: Mapping[str, Any],
) -> NextRuns:
    """When `_schedule_source` would queue this source's content sync and its
    access sweep next, for the run log. `connectors` is the tenant's
    `available_connectors`, read once by the caller for all its sources.

    Nothing for a source it skips: a deleted one, or one whose connector is
    not available or cannot run now. No content sync for a source that feeds
    no live internal base: the schedule queues one only into such a base."""
    if ds.deleted_at is not None or ds.connector_type == CHAT_UPLOAD_CONNECTOR:
        return NextRuns()
    connector = connectors.get(ds.connector_type)
    if connector is None or not _can_run(connector, ds):
        return NextRuns()
    sync = None
    if ds.schedule_cron and await _live_internal_bases(db, ds):
        sync = _next(ds.schedule_cron, timezone=timezone, last=ds.last_scheduled_sync_at, now=now)
    sweep = None
    if ds.follow_source_access and callable(getattr(connector, "sweep_access", None)):
        sweep = _next(
            ds.access_schedule_cron or DEFAULT_ACCESS_SCHEDULE,
            timezone=timezone,
            last=ds.last_access_sweep_at,
            now=now,
        )
    return NextRuns(sync=sync, access_sweep=sweep)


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
        connector = await _connector(db, ds)
        if connector is None:
            return []
        jobs: list[m.IngestionJob] = []

        if ds.schedule_cron:
            if ds.last_scheduled_sync_at is None:
                ds.last_scheduled_sync_at = now  # counts from here; fires nothing
            elif _due(ds.schedule_cron, timezone=timezone, last=ds.last_scheduled_sync_at, now=now):
                ds.last_scheduled_sync_at = now
                jobs.extend(await content_sync_jobs(db, ds, now=now, trigger=JOB_TRIGGER_SCHEDULED))

        if ds.follow_source_access and callable(getattr(connector, "sweep_access", None)):
            cron = ds.access_schedule_cron or DEFAULT_ACCESS_SCHEDULE
            if ds.last_access_sweep_at is None:
                ds.last_access_sweep_at = now  # counts from here; fires nothing
            elif _due(cron, timezone=timezone, last=ds.last_access_sweep_at, now=now):
                ds.last_access_sweep_at = now
                active = await _active_kinds(db, ds, now=now)
                if not any(kind == ACCESS_SWEEP_JOB for _, kind in active):
                    jobs.append(
                        m.IngestionJob(
                            tenant_id=tenant_id,
                            data_source_id=ds.id,
                            kb_id=None,
                            status="queued",
                            trigger=JOB_TRIGGER_SCHEDULED,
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
            try:
                await get_ingestion_queue().enqueue(run_id=job_id, tenant_id=tenant_id)
            except Exception:
                # The job stays queued; once stale, a later fire fails and
                # replaces it (`STALE_QUEUED`). The other sources go on.
                logger.warning("knowledge: could not enqueue job %s", job_id, exc_info=True)
                continue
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

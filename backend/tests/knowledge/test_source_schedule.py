"""Sources run on their schedules: `schedule_cron` syncs content into every base
the source feeds, and a source that follows access has its lists swept on
`access_schedule_cron`, nightly at 03:00 by default. Both read in the
organisation's timezone, fire once after downtime, and never queue a second job
beside one still queued or running.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import uuid
from typing import Any

import pytest
from sqlalchemy import func, select

from oc8 import models as m
from oc8.chat.files_kb import CHAT_FILE_JOB
from oc8.knowledge import schedule
from oc8.knowledge.connectors import registry
from oc8.knowledge.connectors.base import RawDocument, ValidationResult
from oc8.knowledge.ingest import ACCESS_SWEEP_JOB, ingest_raw_document
from oc8.knowledge.worker import ingest_job
from oc8.models.knowledge import EMBED_DIM
from oc8.runtime.queue import RunMessage
from tests.conftest import AppSessionFactory

pytestmark = pytest.mark.asyncio

STUB = "test_source_schedule"
PLAIN = "test_source_schedule_plain"
UTC = dt.UTC


class _FakeEmbedRouter:
    async def embed(self, text: str, model: str | None = None, **_: object) -> list[float]:
        return [1.0] * EMBED_DIM


class _Plain:
    type_id = PLAIN
    requires_oauth: str | None = None
    label = "Plain"
    description = "test connector"
    config_schema: dict[str, Any] = {"type": "object", "properties": {}}

    async def validate(self, config: dict[str, Any], auth: Any = None) -> ValidationResult:
        return ValidationResult(ok=True)

    async def discover(self, config: dict[str, Any], auth: Any = None) -> list[Any]:
        return []

    async def fetch(self, config: dict[str, Any], cursor: Any, auth: Any = None) -> Any:
        return
        yield


class _Sweeping(_Plain):
    type_id = STUB

    async def sweep_access(self, config: dict[str, Any], auth: Any, uris: list[str]) -> Any:
        return
        yield


class _Queue:
    def __init__(self) -> None:
        self.enqueued: list[uuid.UUID] = []

    async def enqueue(self, *, run_id: uuid.UUID, tenant_id: uuid.UUID) -> str:
        self.enqueued.append(run_id)
        return "1-0"


@pytest.fixture(autouse=True)
def _wiring(monkeypatch: pytest.MonkeyPatch) -> _Queue:
    monkeypatch.setattr("oc8.knowledge.ingest.get_model_router", lambda: _FakeEmbedRouter())
    monkeypatch.setitem(registry._CONNECTORS, STUB, _Sweeping())
    monkeypatch.setitem(registry._CONNECTORS, PLAIN, _Plain())
    queue = _Queue()
    monkeypatch.setattr(schedule, "get_ingestion_queue", lambda: queue)
    return queue


async def _setup(
    app_session: AppSessionFactory,
    *,
    connector: str = STUB,
    bases: int = 1,
    timezone: str = "UTC",
    **source: Any,
) -> tuple[uuid.UUID, uuid.UUID, list[uuid.UUID]]:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        db.add(m.Organization(id=tenant, slug=f"t-{tenant.hex[:8]}", name="T", timezone=timezone))
        await db.flush()
        kbs = [
            m.KnowledgeBase(tenant_id=tenant, name=f"KB{n}", embedding_model="nomic-embed-text")
            for n in range(bases)
        ]
        ds = m.DataSource(
            tenant_id=tenant, connector_type=connector, name="src", config={}, **source
        )
        db.add_all([*kbs, ds])
        await db.flush()
        for kb in kbs:
            await ingest_raw_document(
                db,
                tenant_id=tenant,
                data_source=ds,
                kb_id=kb.id,
                raw=RawDocument(
                    source_uri="doc://a",
                    title="a",
                    content="alpha",
                    content_type="text/plain",
                    content_hash="h-a",
                ),
            )
        return tenant, ds.id, [kb.id for kb in kbs]


async def _jobs(app_session: AppSessionFactory, tenant: uuid.UUID) -> list[m.IngestionJob]:
    async with app_session(tenant) as db:
        res = await db.execute(select(m.IngestionJob).order_by(m.IngestionJob.created_at))
        return list(res.scalars().all())


def _at(day: int, hour: int, minute: int = 0) -> dt.datetime:
    return dt.datetime(2026, 12, day, hour, minute, tzinfo=UTC)


async def test_a_due_sync_fires_once_after_downtime(
    app_session: AppSessionFactory, _wiring: _Queue
) -> None:
    tenant, ds_id, (kb, kb2) = await _setup(
        app_session,
        connector=PLAIN,
        bases=2,
        schedule_cron="*/15 * * * *",
        last_scheduled_sync_at=_at(1, 9),
    )

    # Three hours of missed quarters: one job per base, not twelve.
    await schedule.schedule_tenant_sources(tenant, now=_at(1, 12, 5))

    jobs = await _jobs(app_session, tenant)
    assert sorted(j.kb_id for j in jobs) == sorted([kb, kb2])
    assert all(j.status == "queued" and "kind" not in (j.stats or {}) for j in jobs)
    # The run log tells a scheduled run from one a person started.
    assert all(j.trigger == "scheduled" for j in jobs)
    assert sorted(_wiring.enqueued) == sorted(j.id for j in jobs)

    async with app_session(tenant) as db:
        for job in (await db.execute(select(m.IngestionJob))).scalars():
            job.status = "succeeded"
        ds = await db.get(m.DataSource, ds_id)
        assert ds is not None and ds.last_scheduled_sync_at == _at(1, 12, 5)

    # Before the next quarter: nothing more.
    await schedule.schedule_tenant_sources(tenant, now=_at(1, 12, 14))
    assert len(await _jobs(app_session, tenant)) == 2
    # At it: one more per base.
    await schedule.schedule_tenant_sources(tenant, now=_at(1, 12, 15))
    assert len(await _jobs(app_session, tenant)) == 4


async def test_no_second_job_beside_a_queued_one(
    app_session: AppSessionFactory, _wiring: _Queue
) -> None:
    tenant, ds_id, (kb,) = await _setup(
        app_session,
        connector=PLAIN,
        schedule_cron="*/15 * * * *",
        last_scheduled_sync_at=_at(1, 9),
    )
    async with app_session(tenant) as db:
        db.add(m.IngestionJob(tenant_id=tenant, data_source_id=ds_id, kb_id=kb, status="running"))

    await schedule.schedule_tenant_sources(tenant, now=_at(1, 12))

    jobs = await _jobs(app_session, tenant)
    assert len(jobs) == 1
    assert _wiring.enqueued == []
    async with app_session(tenant) as db:
        ds = await db.get(m.DataSource, ds_id)
        # The fire is folded onto the running job: the schedule still moves on.
        assert ds is not None and ds.last_scheduled_sync_at == _at(1, 12)


async def test_sweep_runs_on_the_default_nightly_schedule(
    app_session: AppSessionFactory, _wiring: _Queue
) -> None:
    tenant, ds_id, _ = await _setup(
        app_session, follow_source_access=True, last_access_sweep_at=_at(1, 3, 1)
    )

    await schedule.schedule_tenant_sources(tenant, now=_at(1, 23, 59))
    assert await _jobs(app_session, tenant) == []

    await schedule.schedule_tenant_sources(tenant, now=_at(2, 3))
    (job,) = await _jobs(app_session, tenant)
    assert job.stats == {"kind": ACCESS_SWEEP_JOB}
    assert job.trigger == "scheduled"
    assert job.kb_id is None and job.data_source_id == ds_id
    assert _wiring.enqueued == [job.id]

    # Still queued at the next night: no second one.
    await schedule.schedule_tenant_sources(tenant, now=_at(3, 3))
    assert len(await _jobs(app_session, tenant)) == 1


async def test_sweep_follows_its_own_schedule_in_the_organisation_timezone(
    app_session: AppSessionFactory,
) -> None:
    tenant, _, _ = await _setup(
        app_session,
        timezone="Europe/Berlin",
        follow_source_access=True,
        access_schedule_cron="0 6 * * *",
        last_access_sweep_at=_at(1, 6),
    )

    # 06:00 in Berlin is 05:00 UTC in December.
    await schedule.schedule_tenant_sources(tenant, now=_at(2, 4, 59))
    assert await _jobs(app_session, tenant) == []
    await schedule.schedule_tenant_sources(tenant, now=_at(2, 5))
    assert len(await _jobs(app_session, tenant)) == 1


async def test_no_sweep_without_follow_access_or_a_sweeping_connector(
    app_session: AppSessionFactory,
) -> None:
    off, _, _ = await _setup(app_session, last_access_sweep_at=_at(1, 1))
    plain, _, _ = await _setup(
        app_session, connector=PLAIN, follow_source_access=True, last_access_sweep_at=_at(1, 1)
    )
    for tenant in (off, plain):
        await schedule.schedule_tenant_sources(tenant, now=_at(5, 12))
        assert await _jobs(app_session, tenant) == []


async def test_a_deleted_source_or_a_bad_expression_queues_nothing(
    app_session: AppSessionFactory,
) -> None:
    gone, _, _ = await _setup(
        app_session,
        connector=PLAIN,
        schedule_cron="*/15 * * * *",
        last_scheduled_sync_at=_at(1, 1),
        deleted_at=_at(1, 2),
    )
    bad, _, _ = await _setup(
        app_session, connector=PLAIN, schedule_cron="not a cron", last_scheduled_sync_at=_at(1, 1)
    )
    for tenant in (gone, bad):
        await schedule.schedule_tenant_sources(tenant, now=_at(5, 12))
        assert await _jobs(app_session, tenant) == []


async def test_a_schedule_never_fired_counts_from_its_first_tick(
    app_session: AppSessionFactory,
) -> None:
    """A deploy must not fire every scheduled source at once."""
    tenant, ds_id, _ = await _setup(
        app_session, schedule_cron="*/15 * * * *", follow_source_access=True
    )

    await schedule.schedule_tenant_sources(tenant, now=_at(1, 12, 5))
    assert await _jobs(app_session, tenant) == []
    async with app_session(tenant) as db:
        ds = await db.get(m.DataSource, ds_id)
        assert ds is not None
        assert ds.last_scheduled_sync_at == _at(1, 12, 5)
        assert ds.last_access_sweep_at == _at(1, 12, 5)

    await schedule.schedule_tenant_sources(tenant, now=_at(1, 12, 15))
    assert [j.stats.get("kind") for j in await _jobs(app_session, tenant)] == [None]
    await schedule.schedule_tenant_sources(tenant, now=_at(2, 3))
    assert ACCESS_SWEEP_JOB in [j.stats.get("kind") for j in await _jobs(app_session, tenant)]


class _NeedsOAuth(_Sweeping):
    type_id = "test_source_schedule_oauth"
    requires_oauth: str | None = "someone"


async def test_a_source_without_its_oauth_connection_is_not_scheduled(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setitem(registry._CONNECTORS, _NeedsOAuth.type_id, _NeedsOAuth())
    tenant, _, _ = await _setup(
        app_session,
        connector=_NeedsOAuth.type_id,
        schedule_cron="*/15 * * * *",
        last_scheduled_sync_at=_at(1, 1),
        follow_source_access=True,
        last_access_sweep_at=_at(1, 1),
    )

    await schedule.schedule_tenant_sources(tenant, now=_at(5, 12))

    assert await _jobs(app_session, tenant) == []


async def test_a_job_queued_long_ago_and_never_started_is_replaced(
    app_session: AppSessionFactory, _wiring: _Queue
) -> None:
    """Its queue entry was lost: left alone it would hold the schedule for ever."""
    tenant, ds_id, (kb,) = await _setup(
        app_session,
        connector=PLAIN,
        schedule_cron="*/15 * * * *",
        last_scheduled_sync_at=_at(1, 9),
    )
    async with app_session(tenant) as db:
        lost = m.IngestionJob(tenant_id=tenant, data_source_id=ds_id, kb_id=kb, status="queued")
        fresh_running = m.IngestionJob(
            tenant_id=tenant, data_source_id=ds_id, kb_id=kb, status="queued"
        )
        db.add_all([lost, fresh_running])
        await db.flush()
        lost_id, fresh_id = lost.id, fresh_running.id
        now = await db.scalar(select(func.now()))
        lost.created_at = now - dt.timedelta(minutes=16)

    # A fresh queued job still holds the fire.
    await schedule.schedule_tenant_sources(tenant, now=now)
    assert _wiring.enqueued == []
    async with app_session(tenant) as db:
        assert (await db.get(m.IngestionJob, lost_id)).status == "failed"
        held = await db.get(m.IngestionJob, fresh_id)
        held.created_at = now - dt.timedelta(minutes=20)
        source = await db.get(m.DataSource, ds_id)
        source.last_scheduled_sync_at = now - dt.timedelta(hours=1)

    # Once it is stale too, the fire replaces it.
    await schedule.schedule_tenant_sources(tenant, now=now)
    async with app_session(tenant) as db:
        old = await db.get(m.IngestionJob, fresh_id)
        assert old.status == "failed"
        assert "queue entry" in old.stats["error"]
    queued = [j for j in await _jobs(app_session, tenant) if j.status == "queued"]
    assert [j.id for j in queued] == _wiring.enqueued


async def test_one_failed_enqueue_does_not_stop_the_other_sources(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    tenant, first_id, _ = await _setup(
        app_session,
        connector=PLAIN,
        schedule_cron="*/15 * * * *",
        last_scheduled_sync_at=_at(1, 9),
    )
    async with app_session(tenant) as db:
        kb = (await db.execute(select(m.KnowledgeBase))).scalars().first()
        second = m.DataSource(
            tenant_id=tenant,
            connector_type=PLAIN,
            name="second",
            config={},
            schedule_cron="*/15 * * * *",
            last_scheduled_sync_at=_at(1, 9),
        )
        db.add(second)
        await db.flush()
        await ingest_raw_document(
            db,
            tenant_id=tenant,
            data_source=second,
            kb_id=kb.id,
            raw=RawDocument(
                source_uri="doc://b",
                title="b",
                content="beta",
                content_type="text/plain",
                content_hash="h-b",
            ),
        )
        second_id = second.id

    class _Flaky(_Queue):
        async def enqueue(self, *, run_id: uuid.UUID, tenant_id: uuid.UUID) -> str:
            if not self.enqueued and not getattr(self, "failed", False):
                self.failed = True
                raise ConnectionError("redis down")
            return await super().enqueue(run_id=run_id, tenant_id=tenant_id)

    flaky = _Flaky()
    monkeypatch.setattr(schedule, "get_ingestion_queue", lambda: flaky)

    count = await schedule.schedule_tenant_sources(tenant, now=_at(1, 12))

    jobs = await _jobs(app_session, tenant)
    assert {j.data_source_id for j in jobs} == {first_id, second_id}
    assert count == 1
    assert len(flaky.enqueued) == 1


async def _queued_job(app_session: AppSessionFactory, kind: str | None) -> tuple[Any, Any]:
    tenant, ds_id, (kb,) = await _setup(app_session, connector=PLAIN)
    stats: dict[str, Any] = {}
    if kind is not None:
        stats["kind"] = kind
    if kind == CHAT_FILE_JOB:
        stats["attachment_id"] = str(uuid.uuid4())
    async with app_session(tenant) as db:
        job = m.IngestionJob(
            tenant_id=tenant,
            data_source_id=ds_id,
            kb_id=None if kind == ACCESS_SWEEP_JOB else kb,
            status="queued",
            stats=stats,
        )
        db.add(job)
        await db.flush()
        return tenant, job.id


@pytest.mark.parametrize("kind", [None, ACCESS_SWEEP_JOB, CHAT_FILE_JOB])
async def test_a_stale_fail_before_a_claim_leaves_the_claim_nothing(
    app_session: AppSessionFactory, kind: str | None
) -> None:
    tenant, job_id = await _queued_job(app_session, kind)
    message = RunMessage(
        run_id=str(job_id), tenant_id=str(tenant), entry_id="1-0", redelivered=False
    )

    async with app_session(tenant) as scheduler:
        assert await schedule.fail_stale_job(scheduler, job_id)
        # The worker's claim arrives while the fail is not committed yet: it
        # must wait for it rather than read the old `queued`.
        claim = asyncio.create_task(ingest_job(message))
        await asyncio.sleep(0.5)
        assert not claim.done()
    await claim

    async with app_session(tenant) as db:
        job = await db.get(m.IngestionJob, job_id)
        assert job is not None
        assert job.status == "failed"
        assert job.stats["error"] == schedule.STALE_QUEUED_REASON
        # Never started, but it ended: the run log shows when.
        assert job.started_at is None and job.finished_at is not None


async def test_a_claim_before_a_stale_fail_leaves_the_fail_nothing(
    app_session: AppSessionFactory,
) -> None:
    tenant, job_id = await _queued_job(app_session, None)

    async with app_session(tenant) as worker:
        # What every claim path does (`worker._claimable`), held open.
        job = await worker.get(m.IngestionJob, job_id, with_for_update=True)
        assert job is not None and job.status == "queued"
        job.status = "running"
        await worker.flush()

        async def fail() -> bool:
            async with app_session(tenant) as scheduler:
                return await schedule.fail_stale_job(scheduler, job_id)

        stale = asyncio.create_task(fail())
        await asyncio.sleep(0.5)
        assert not stale.done()
    assert await stale is False

    async with app_session(tenant) as db:
        job = await db.get(m.IngestionJob, job_id)
        assert job is not None and job.status == "running"


async def test_a_worker_run_records_when_it_started_and_finished(
    app_session: AppSessionFactory,
) -> None:
    tenant, job_id = await _queued_job(app_session, None)
    async with app_session(tenant) as db:
        job = await db.get(m.IngestionJob, job_id)
        assert job is not None and job.started_at is None and job.finished_at is None

    await ingest_job(
        RunMessage(run_id=str(job_id), tenant_id=str(tenant), entry_id="1-0", redelivered=False)
    )

    async with app_session(tenant) as db:
        job = await db.get(m.IngestionJob, job_id)
        assert job is not None and job.status in ("succeeded", "partial", "failed")
        assert job.started_at is not None and job.finished_at is not None
        assert job.started_at <= job.finished_at


async def test_a_job_stamps_its_start_and_end_as_its_status_moves() -> None:
    job = m.IngestionJob(status="queued")
    assert job.started_at is None and job.finished_at is None
    job.status = "running"
    started = job.started_at
    assert started is not None and job.finished_at is None
    job.status = "failed"
    assert job.started_at == started and job.finished_at is not None
    # A direct run is created running: it starts there.
    direct = m.IngestionJob(status="running")
    assert direct.started_at is not None and direct.finished_at is None


async def test_a_job_restamps_only_on_a_real_status_change() -> None:
    job = m.IngestionJob(status="queued")
    job.status = "running"
    job.status = "failed"
    finished = job.finished_at
    assert finished is not None
    # The same status again is no change: the end stays where it was.
    job.status = "failed"
    assert job.finished_at is finished
    # Back to a non-terminal status (a retry): it has not finished any more.
    job.status = "queued"
    assert job.finished_at is None

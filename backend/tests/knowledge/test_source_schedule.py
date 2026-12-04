"""Sources run on their schedules: `schedule_cron` syncs content into every base
the source feeds, and a source that follows access has its lists swept on
`access_schedule_cron`, nightly at 03:00 by default. Both read in the
organisation's timezone, fire once after downtime, and never queue a second job
beside one still queued or running.
"""

from __future__ import annotations

import datetime as dt
import uuid
from typing import Any

import pytest
from sqlalchemy import select

from oc8 import models as m
from oc8.knowledge import schedule
from oc8.knowledge.connectors import registry
from oc8.knowledge.connectors.base import RawDocument, ValidationResult
from oc8.knowledge.ingest import ACCESS_SWEEP_JOB, ingest_raw_document
from oc8.models.knowledge import EMBED_DIM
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

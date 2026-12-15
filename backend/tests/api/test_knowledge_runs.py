"""The run log of a data source and of a knowledge base: every sync and access
sweep, newest first, with what started it, when it ran, what it counted and why
it failed, and when the source's schedule fires next (organisation time)."""

from __future__ import annotations

import datetime as dt
import uuid
from collections.abc import AsyncIterator
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from asgi_lifespan import LifespanManager
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select

from oc8 import models as m
from oc8.auth import get_identity_provider
from oc8.knowledge.connectors.base import RawDocument
from oc8.knowledge.ingest import ACCESS_SWEEP_JOB, ingest_raw_document
from oc8.knowledge.worker import get_ingestion_queue
from oc8.main import create_app
from oc8.models.knowledge import EMBED_DIM
from tests.conftest import AppSessionFactory

pytestmark = pytest.mark.asyncio

_T0 = dt.datetime(2026, 12, 10, 8, 0, tzinfo=dt.UTC)


class _FakeEmbedRouter:
    async def embed(self, text: str, model: str | None = None, **_: object) -> list[float]:
        return [1.0] * EMBED_DIM


@pytest.fixture(autouse=True)
def _embed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("oc8.knowledge.ingest.get_model_router", lambda: _FakeEmbedRouter())


def _headers(tenant: uuid.UUID) -> dict[str, str]:
    tok = get_identity_provider().mint(tenant_id=tenant, subject="op", role="org_admin")
    return {"Authorization": f"Bearer {tok}"}


async def _get(tenant: uuid.UUID, path: str, **params: Any) -> Any:
    app = create_app()
    async with LifespanManager(app):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
            return await c.get(f"/api/v1{path}", params=params, headers=_headers(tenant))


def _job(
    tenant: uuid.UUID,
    ds: uuid.UUID,
    kb: uuid.UUID | None,
    minutes: int,
    status: str,
    trigger: str | None,
    stats: dict[str, Any],
) -> m.IngestionJob:
    created = _T0 + dt.timedelta(minutes=minutes)
    return m.IngestionJob(
        tenant_id=tenant,
        data_source_id=ds,
        kb_id=kb,
        status=status,
        trigger=trigger,
        stats=stats,
        created_at=created,
        started_at=created + dt.timedelta(seconds=5) if status != "queued" else None,
        finished_at=(
            created + dt.timedelta(seconds=65) if status not in ("queued", "running") else None
        ),
    )


async def _seed(app_session: AppSessionFactory) -> dict[str, Any]:
    """Two bases, a scheduled source feeding the first one, another source
    feeding the second, and their runs."""
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        db.add(
            m.Organization(
                id=tenant, slug=f"t-{tenant.hex[:8]}", name="T", timezone="Europe/Berlin"
            )
        )
        await db.flush()
        alpha = m.KnowledgeBase(tenant_id=tenant, name="Alpha", embedding_model="nomic-embed-text")
        beta = m.KnowledgeBase(tenant_id=tenant, name="Beta", embedding_model="nomic-embed-text")
        ds = m.DataSource(
            tenant_id=tenant,
            connector_type="website",
            name="Website",
            config={"url": "https://example.com"},
            schedule_cron="0 6 * * *",
            last_scheduled_sync_at=dt.datetime.now(tz=dt.UTC),
        )
        other = m.DataSource(
            tenant_id=tenant,
            connector_type="website",
            name="Other",
            config={"url": "https://example.org"},
        )
        db.add_all([alpha, beta, ds, other])
        await db.flush()
        for source, kb in ((ds, alpha), (other, beta)):
            await ingest_raw_document(
                db,
                tenant_id=tenant,
                data_source=source,
                kb_id=kb.id,
                raw=RawDocument(
                    source_uri=f"doc://{source.name}",
                    title="a",
                    content="alpha",
                    content_type="text/plain",
                    content_hash=f"h-{source.name}",
                ),
            )
        jobs = [
            # oldest first; an old row from before the run log: no trigger
            _job(tenant, ds.id, alpha.id, 0, "succeeded", None, {"fetched": 1}),
            _job(
                tenant,
                ds.id,
                alpha.id,
                10,
                "succeeded",
                "scheduled",
                {"fetched": 3, "ingested": 2, "unchanged": 1, "chunks": 5},
            ),
            _job(tenant, ds.id, alpha.id, 20, "failed", "manual", {"error": "401 Unauthorized"}),
            _job(
                tenant,
                ds.id,
                None,
                30,
                "partial",
                "scheduled",
                {"kind": ACCESS_SWEEP_JOB, "swept": 4, "errors": ["one list unreadable"]},
            ),
            _job(tenant, ds.id, beta.id, 40, "succeeded", "manual", {"ingested": 1}),
            _job(tenant, other.id, beta.id, 50, "running", "manual", {}),
            _job(tenant, other.id, None, 60, "succeeded", "scheduled", {"kind": ACCESS_SWEEP_JOB}),
        ]
        db.add_all(jobs)
        await db.flush()
        return {
            "tenant": tenant,
            "ds": ds.id,
            "other": other.id,
            "alpha": alpha.id,
            "beta": beta.id,
            "jobs": [j.id for j in jobs],
        }


async def test_a_source_lists_its_runs_newest_first(app_session: AppSessionFactory) -> None:
    seed = await _seed(app_session)
    r = await _get(seed["tenant"], f"/knowledge/sources/{seed['ds']}/runs")
    assert r.status_code == 200, r.text
    body = r.json()
    jobs = seed["jobs"]
    assert [i["id"] for i in body["items"]] == [str(j) for j in reversed(jobs[:5])]
    assert body["totalCount"] == 5

    beta_run, sweep, failed, scheduled, old = body["items"]
    assert scheduled["trigger"] == "scheduled"
    assert scheduled["kind"] == "sync"
    assert scheduled["status"] == "succeeded"
    assert scheduled["kbId"] == str(seed["alpha"]) and scheduled["kbName"] == "Alpha"
    assert scheduled["dataSourceName"] == "Website"
    assert scheduled["durationMs"] == 60_000
    assert scheduled["counts"] == {"fetched": 3, "ingested": 2, "unchanged": 1, "chunks": 5}
    assert scheduled["error"] is None
    assert dt.datetime.fromisoformat(scheduled["startedAt"]) == _T0 + dt.timedelta(
        minutes=10, seconds=5
    )

    assert failed["trigger"] == "manual" and failed["error"] == "401 Unauthorized"
    assert sweep["kind"] == ACCESS_SWEEP_JOB and sweep["kbId"] is None
    assert sweep["status"] == "partial" and sweep["error"] == "one list unreadable"
    assert sweep["counts"] == {"swept": 4}
    assert beta_run["kbName"] == "Beta"
    # Rows from before the run log say nothing about what started them.
    assert old["trigger"] is None


async def test_runs_page_with_limit_and_offset(app_session: AppSessionFactory) -> None:
    seed = await _seed(app_session)
    jobs = seed["jobs"]
    r = await _get(seed["tenant"], f"/knowledge/sources/{seed['ds']}/runs", limit=2, offset=2)
    assert r.status_code == 200, r.text
    assert [i["id"] for i in r.json()["items"]] == [str(jobs[2]), str(jobs[1])]
    assert r.json()["totalCount"] == 5


async def test_the_next_scheduled_run_is_in_organisation_time(
    app_session: AppSessionFactory,
) -> None:
    seed = await _seed(app_session)
    body = (await _get(seed["tenant"], f"/knowledge/sources/{seed['ds']}/runs")).json()
    nxt = dt.datetime.fromisoformat(body["nextRunAt"])
    assert nxt > dt.datetime.now(tz=dt.UTC)
    local = nxt.astimezone(ZoneInfo("Europe/Berlin"))
    assert (local.hour, local.minute) == (6, 0)
    # This connector cannot sweep access: no sweep is scheduled.
    assert body["nextAccessSweepAt"] is None

    unscheduled = (await _get(seed["tenant"], f"/knowledge/sources/{seed['other']}/runs")).json()
    assert unscheduled["nextRunAt"] is None


async def test_a_base_lists_its_runs_and_the_sweeps_of_its_sources(
    app_session: AppSessionFactory,
) -> None:
    seed = await _seed(app_session)
    jobs = seed["jobs"]
    alpha = (await _get(seed["tenant"], f"/knowledge/bases/{seed['alpha']}/runs")).json()
    # Its own runs and the sweep of the source feeding it; not the source's
    # run into Beta, nor anything of the source that feeds only Beta.
    assert [i["id"] for i in alpha["items"]] == [
        str(jobs[3]),
        str(jobs[2]),
        str(jobs[1]),
        str(jobs[0]),
    ]
    assert alpha["totalCount"] == 4
    # The earliest next run among the sources feeding it.
    assert alpha["nextRunAt"] is not None

    beta = (await _get(seed["tenant"], f"/knowledge/bases/{seed['beta']}/runs")).json()
    assert [i["id"] for i in beta["items"]] == [str(jobs[6]), str(jobs[5]), str(jobs[4])]
    running = beta["items"][1]
    assert running["status"] == "running" and running["durationMs"] is None
    assert running["dataSourceName"] == "Other"


async def test_runs_of_another_organisation_are_not_found(
    app_session: AppSessionFactory,
) -> None:
    seed = await _seed(app_session)
    stranger = uuid.uuid4()
    r = await _get(stranger, f"/knowledge/sources/{seed['ds']}/runs")
    assert r.status_code == 404
    r = await _get(stranger, f"/knowledge/bases/{seed['alpha']}/runs")
    assert r.status_code == 404


async def test_a_sync_started_by_a_person_is_manual(
    app_session: AppSessionFactory, redis_url: str, _drain_stream: None
) -> None:
    seed = await _seed(app_session)
    app = create_app()
    async with LifespanManager(app):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
            r = await c.post(
                f"/api/v1/knowledge/sources/{seed['ds']}/sync",
                json={"kbId": str(seed["alpha"])},
                headers=_headers(seed["tenant"]),
            )
    assert r.status_code == 200, r.text
    async with app_session(seed["tenant"]) as db:
        job = (
            await db.execute(
                select(m.IngestionJob).where(m.IngestionJob.id == uuid.UUID(r.json()["id"]))
            )
        ).scalar_one()
        assert job.trigger == "manual"


@pytest.fixture
async def _drain_stream() -> AsyncIterator[None]:
    yield
    try:
        q = get_ingestion_queue()
        await q._client.delete(q._key)
    except Exception:
        pass

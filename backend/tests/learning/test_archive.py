"""Retiring lessons nobody recalls (`oc8.learning.archive`), and the agent's
own "learn from outcomes" switch.

A learned lesson not recalled for `LEARNED_ARCHIVE_DAYS` is archived by the
worker's housekeeping: kept and shown, never recalled. Notes a person or the
agent wrote, proposals waiting for a person, and lessons in use stay live.
"""

from __future__ import annotations

import datetime as dt
import uuid

import pytest
from sqlalchemy import select, update

from oc8 import models as m
from oc8.learning.archive import (
    ARCHIVE_INTERVAL_S,
    LEARNED_ARCHIVE_DAYS,
    archive_all_unused_lessons,
    archive_unused_lessons,
    claim_daily_run,
)
from oc8.learning.calls import learning_allowed, learning_switched_on
from oc8.runtime import housekeeping
from tests.conftest import AppSessionFactory
from tests.learning.helpers import agent_with_run

pytestmark = pytest.mark.asyncio

_NOW = dt.datetime(2026, 12, 11, 3, 0, tzinfo=dt.UTC)
_OLD = _NOW - dt.timedelta(days=LEARNED_ARCHIVE_DAYS + 1)
_RECENT = _NOW - dt.timedelta(days=LEARNED_ARCHIVE_DAYS - 1)


async def _record(
    app_session: AppSessionFactory,
    tenant: uuid.UUID,
    agent_id: uuid.UUID,
    *,
    origin: str = "learned",
    status: str = "approved",
    created_at: dt.datetime = _OLD,
    last_used_at: dt.datetime | None = None,
) -> uuid.UUID:
    async with app_session(tenant) as db:
        store = await db.scalar(
            select(m.MemoryStore).where(
                m.MemoryStore.tier == "agent", m.MemoryStore.owner_id == agent_id
            )
        )
        if store is None:
            store = m.MemoryStore(tenant_id=tenant, tier="agent", owner_id=agent_id)
            db.add(store)
            await db.flush()
        record = m.MemoryRecord(
            tenant_id=tenant,
            store_id=store.id,
            content=f"{origin} {status} note",
            written_by=agent_id,
            origin=origin,
            status=status,
            last_used_at=last_used_at,
        )
        db.add(record)
        await db.flush()
        await db.execute(
            update(m.MemoryRecord)
            .where(m.MemoryRecord.id == record.id)
            .values(created_at=created_at)
        )
        return record.id


async def _archived(app_session: AppSessionFactory, tenant: uuid.UUID) -> dict[uuid.UUID, bool]:
    async with app_session(tenant) as db:
        rows = (await db.execute(select(m.MemoryRecord))).scalars()
        return {r.id: r.archived_at is not None for r in rows}


async def test_the_archive_window_is_ninety_days() -> None:
    assert LEARNED_ARCHIVE_DAYS == 90


async def test_unused_lessons_are_archived_and_everything_else_stays(
    app_session: AppSessionFactory,
) -> None:
    tenant, agent_id, _run = await agent_with_run(app_session)
    never_used = await _record(app_session, tenant, agent_id)
    used_long_ago = await _record(app_session, tenant, agent_id, last_used_at=_OLD)
    used_lately = await _record(app_session, tenant, agent_id, last_used_at=_RECENT)
    new_unused = await _record(app_session, tenant, agent_id, created_at=_RECENT)
    agent_note = await _record(app_session, tenant, agent_id, origin="agent")
    manual_note = await _record(app_session, tenant, agent_id, origin="manual")
    proposal = await _record(app_session, tenant, agent_id, status="pending")

    async with app_session(tenant) as db:
        assert await archive_unused_lessons(db, tenant_id=tenant, now=_NOW) == 2

    assert await _archived(app_session, tenant) == {
        never_used: True,
        used_long_ago: True,
        used_lately: False,
        new_unused: False,
        agent_note: False,
        manual_note: False,
        proposal: False,
    }


async def test_an_archived_lesson_keeps_its_archive_date(app_session: AppSessionFactory) -> None:
    tenant, agent_id, _run = await agent_with_run(app_session)
    record_id = await _record(app_session, tenant, agent_id)
    async with app_session(tenant) as db:
        assert await archive_unused_lessons(db, tenant_id=tenant, now=_NOW) == 1
    later = _NOW + dt.timedelta(days=1)
    async with app_session(tenant) as db:
        assert await archive_unused_lessons(db, tenant_id=tenant, now=later) == 0
        record = await db.get(m.MemoryRecord, record_id)
        assert record is not None and record.archived_at == _NOW


async def test_the_housekeeping_tick_archives_in_every_tenant(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    tenant, agent_id, _run = await agent_with_run(app_session)
    record_id = await _record(
        app_session, tenant, agent_id, created_at=dt.datetime(2020, 1, 1, tzinfo=dt.UTC)
    )

    async def _tenants() -> list[uuid.UUID]:
        return [tenant]

    monkeypatch.setattr("oc8.triggers.scheduler.list_active_tenant_ids", _tenants)
    monkeypatch.setattr("oc8.runtime.job_record.redis_client", lambda: _FakeRedis())
    _FakeRedis.store.clear()
    assert await archive_all_unused_lessons() == 1
    assert (await _archived(app_session, tenant))[record_id] is True


class _FakeRedis:
    """SET NX EX over a shared dict; records each `ex`."""

    store: dict[str, str] = {}
    expiries: list[int | None] = []

    async def set(self, key: str, value: str, *, nx: bool = False, ex: int | None = None) -> bool:
        self.expiries.append(ex)
        if nx and key in self.store:
            return False
        self.store[key] = value
        return True

    async def aclose(self) -> None:
        return None


async def test_the_archive_runs_once_a_day_per_deployment(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The first tick claims the day; every later tick (another worker's
    too) is a no-op until the gate expires 24 h later."""
    tenant, agent_id, _run = await agent_with_run(app_session)
    first = await _record(app_session, tenant, agent_id)

    async def _tenants() -> list[uuid.UUID]:
        return [tenant]

    monkeypatch.setattr("oc8.triggers.scheduler.list_active_tenant_ids", _tenants)
    monkeypatch.setattr("oc8.runtime.job_record.redis_client", lambda: _FakeRedis())
    _FakeRedis.store.clear()
    _FakeRedis.expiries.clear()
    assert await archive_all_unused_lessons() == 1
    second = await _record(app_session, tenant, agent_id)
    assert await archive_all_unused_lessons() == 0  # gated: same day
    assert await _archived(app_session, tenant) == {first: True, second: False}
    assert _FakeRedis.expiries == [ARCHIVE_INTERVAL_S, ARCHIVE_INTERVAL_S]
    assert ARCHIVE_INTERVAL_S == 24 * 3600
    _FakeRedis.store.clear()  # the gate expired
    assert await archive_all_unused_lessons() == 1


async def test_without_redis_the_archive_does_not_run(monkeypatch: pytest.MonkeyPatch) -> None:
    def _broken() -> _FakeRedis:
        raise ConnectionError("no redis")

    monkeypatch.setattr("oc8.runtime.job_record.redis_client", _broken)
    assert await claim_daily_run() is False
    assert await archive_all_unused_lessons() == 0


async def test_a_lesson_a_person_edited_is_never_archived(app_session: AppSessionFactory) -> None:
    tenant, agent_id, _run = await agent_with_run(app_session)
    edited = await _record(app_session, tenant, agent_id)
    async with app_session(tenant) as db:
        record = await db.get(m.MemoryRecord, edited)
        assert record is not None
        record.record_metadata = {"edited_by_member_id": str(uuid.uuid4())}
    async with app_session(tenant) as db:
        assert await archive_unused_lessons(db, tenant_id=tenant, now=_NOW) == 0
    assert await _archived(app_session, tenant) == {edited: False}


async def test_the_archive_runs_on_the_workers_housekeeping_timer() -> None:
    import inspect

    assert "archive_all_unused_lessons" in inspect.getsource(housekeeping.run_worker_housekeeping)


async def test_an_agent_switched_off_is_allowed_no_learning(
    app_session: AppSessionFactory,
) -> None:
    tenant, agent_id, run_id = await agent_with_run(app_session)
    async with app_session(tenant) as db:
        agent = await db.get(m.Agent, agent_id)
        run = await db.get(m.AgentRun, run_id)
        assert agent is not None and run is not None
        assert agent.learn_from_outcomes is True
        assert await learning_switched_on(db, agent=agent, tenant_id=tenant)
        agent.learn_from_outcomes = False
        await db.flush()
    async with app_session(tenant) as db:
        agent = await db.get(m.Agent, agent_id)
        run = await db.get(m.AgentRun, run_id)
        assert agent is not None and run is not None
        assert not await learning_switched_on(db, agent=agent, tenant_id=tenant)
        assert not await learning_allowed(db, agent=agent, tenant_id=tenant, run=run)

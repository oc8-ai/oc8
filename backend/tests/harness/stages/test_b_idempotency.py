"""B9: a write replayed within the same task returns the first result; reads,
failures, and tools declaring idempotentHint are never recorded or replayed."""

from __future__ import annotations

import uuid

import pytest

from oc8 import models as m
from oc8.agent.harness.stages.b_idempotency import record_for, replay_for
from oc8.data_rights.decide import Reader
from oc8.modelrouter import ToolCall
from tests.conftest import AppSessionFactory

#: Nobody asked: gets an answer whose login nobody noted.
ANYONE = Reader(automatic=True)

pytestmark = pytest.mark.asyncio


async def _task(db: object, tenant: uuid.UUID) -> uuid.UUID:
    dept = m.Department(tenant_id=tenant, name="Sales", frame={})
    db.add(dept)  # type: ignore[attr-defined]
    await db.flush()  # type: ignore[attr-defined]
    task = m.Task(tenant_id=tenant, department_id=dept.id, title="t", state="in_progress")
    db.add(task)  # type: ignore[attr-defined]
    await db.flush()  # type: ignore[attr-defined]
    return task.id


async def test_a_recorded_write_is_replayed(app_session: AppSessionFactory) -> None:
    tenant = uuid.uuid4()
    tc = ToolCall(id="1", name="create_record", arguments={"model": "x", "values": {"a": 1}})
    async with app_session(tenant) as db:
        task_id = await _task(db, tenant)
        assert (
            await replay_for(
                db,
                tenant_id=tenant,
                task_id=task_id,
                tc=tc,
                writes=True,
                reader=ANYONE,
                connection_id=None,
            )
            is None
        )
        await record_for(
            db,
            tenant_id=tenant,
            task_id=task_id,
            tc=tc,
            writes=True,
            output="created id=1",
            connection_id=None,
        )
        replay = await replay_for(
            db,
            tenant_id=tenant,
            task_id=task_id,
            tc=tc,
            writes=True,
            reader=ANYONE,
            connection_id=None,
        )
    assert replay is not None
    assert "created id=1" in replay
    assert "replay" in replay.lower()


async def test_reads_are_never_replayed(app_session: AppSessionFactory) -> None:
    tenant = uuid.uuid4()
    tc = ToolCall(id="1", name="search_records", arguments={"model": "x"})
    async with app_session(tenant) as db:
        task_id = await _task(db, tenant)
        await record_for(
            db,
            tenant_id=tenant,
            task_id=task_id,
            tc=tc,
            writes=False,
            output="r",
            connection_id=None,
        )
        assert (
            await replay_for(
                db,
                tenant_id=tenant,
                task_id=task_id,
                tc=tc,
                writes=False,
                reader=ANYONE,
                connection_id=None,
            )
            is None
        )


async def test_a_failure_is_not_recorded(app_session: AppSessionFactory) -> None:
    tenant = uuid.uuid4()
    tc = ToolCall(id="1", name="create_record", arguments={"model": "x"})
    async with app_session(tenant) as db:
        task_id = await _task(db, tenant)
        await record_for(
            db,
            tenant_id=tenant,
            task_id=task_id,
            tc=tc,
            writes=True,
            output="ERROR: boom",
            connection_id=None,
        )
        assert (
            await replay_for(
                db,
                tenant_id=tenant,
                task_id=task_id,
                tc=tc,
                writes=True,
                reader=ANYONE,
                connection_id=None,
            )
            is None
        )


async def test_without_a_task_nothing_happens(app_session: AppSessionFactory) -> None:
    tenant = uuid.uuid4()
    tc = ToolCall(id="1", name="create_record", arguments={"model": "x"})
    async with app_session(tenant) as db:
        await record_for(
            db, tenant_id=tenant, task_id=None, tc=tc, writes=True, output="ok", connection_id=None
        )
        assert (
            await replay_for(
                db,
                tenant_id=tenant,
                task_id=None,
                tc=tc,
                writes=True,
                reader=ANYONE,
                connection_id=None,
            )
            is None
        )


async def test_idempotent_writes_are_not_recorded_or_replayed(
    app_session: AppSessionFactory,
) -> None:
    tenant = uuid.uuid4()
    tc = ToolCall(id="1", name="upsert_record", arguments={"id": "x"})
    async with app_session(tenant) as db:
        task_id = await _task(db, tenant)
        await record_for(
            db,
            tenant_id=tenant,
            task_id=task_id,
            tc=tc,
            writes=True,
            output="ok",
            idempotent=True,
            connection_id=None,
        )
        assert (
            await replay_for(
                db,
                tenant_id=tenant,
                task_id=task_id,
                tc=tc,
                writes=True,
                idempotent=True,
                reader=ANYONE,
                connection_id=None,
            )
            is None
        )

"""`batches.service.create_batch`: code (a flow's for-each stage) creates a
batch without an uploaded file; it is a complete draft the driver can start."""

from __future__ import annotations

import uuid

import pytest
from sqlalchemy import select

from oc8 import models as m
from oc8.batches.driver import BatchIncomplete, start
from oc8.batches.service import create_batch
from oc8.batches.template import ResultColumn
from tests.collab.test_flow_agent_stage import _starter
from tests.conftest import AppSessionFactory
from tests.factories import _make_agent

# Starting a row puts its run on the queue (Redis).
pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("redis_url")]

_RESULT = [ResultColumn("price", "Unit price", "number"), ResultColumn("weeks", "")]


async def _member(db: object, tenant: uuid.UUID) -> uuid.UUID:
    member = m.OrgMember(tenant_id=tenant, subject="anna", subject_uuid=uuid.uuid4())
    db.add(member)  # type: ignore[attr-defined]
    await db.flush()  # type: ignore[attr-defined]
    return member.id


async def test_create_batch_creates_numbered_rows_and_starts(
    app_session: AppSessionFactory,
) -> None:
    agent = await _make_agent(app_session, status="idle")
    flow_run_id = uuid.uuid4()
    async with app_session(agent.tenant_id) as db:
        # A flow batch's rows act as its creator and check their start reach
        # before each row starts: a member who may start the agent.
        member_id = (await _starter(db, agent)).id
        live = await db.get(m.Agent, agent.id)
        assert live is not None
        batch = await create_batch(
            db,
            agent=live,
            created_by=member_id,
            name="Flow 'Quote', stage check",
            instruction="{{task}}",
            columns=["task"],
            rows=[{"task": "Check bolts"}, {"task": "Check nuts"}, {"task": "Check washers"}],
            result_columns=_RESULT,
            token_cap=150_000,
            flow_run_id=flow_run_id,
            flow_stage_id="check",
        )
        batch_id = batch.id
        assert batch.status == "draft"
        assert batch.row_count == 3
        assert batch.tenant_id == agent.tenant_id
        assert batch.source_key is None and batch.source_filename is None
        assert batch.result_columns == [
            {"name": "price", "description": "Unit price", "type": "number"},
            {"name": "weeks", "description": "", "type": "string"},
        ]
    # Flushed and committed by the session's end, not by create_batch.
    async with app_session(agent.tenant_id) as db:
        stored = await db.get(m.AgentBatch, batch_id)
        assert stored is not None
        assert stored.flow_run_id == flow_run_id
        assert stored.flow_stage_id == "check"
        rows = (
            (
                await db.execute(
                    select(m.AgentBatchRow)
                    .where(m.AgentBatchRow.batch_id == batch_id)
                    .order_by(m.AgentBatchRow.row_index)
                )
            )
            .scalars()
            .all()
        )
        assert [(r.row_index, r.input["task"], r.status, r.rehearsal) for r in rows] == [
            (0, "Check bolts", "queued", False),
            (1, "Check nuts", "queued", False),
            (2, "Check washers", "queued", False),
        ]
        live = await db.get(m.Agent, agent.id)
        assert live is not None
        await start(db, batch=stored, agent=live)
    async with app_session(agent.tenant_id) as db:
        started = await db.get(m.AgentBatch, batch_id)
        assert started is not None
        assert started.status == "running"
        runs = (
            (await db.execute(select(m.AgentRun).where(m.AgentRun.source == "batch")))
            .scalars()
            .all()
        )
        assert len(runs) == 1


async def test_create_batch_does_not_commit(app_session: AppSessionFactory) -> None:
    agent = await _make_agent(app_session, status="idle")
    async with app_session(agent.tenant_id) as db:
        member_id = await _member(db, agent.tenant_id)
    with pytest.raises(RuntimeError):
        async with app_session(agent.tenant_id) as db:
            live = await db.get(m.Agent, agent.id)
            assert live is not None
            await create_batch(
                db,
                agent=live,
                created_by=member_id,
                name="b",
                instruction="{{task}}",
                columns=["task"],
                rows=[{"task": "x"}],
                result_columns=_RESULT,
                token_cap=50_000,
            )
            raise RuntimeError("roll back")
    async with app_session(agent.tenant_id) as db:
        assert (await db.scalar(select(m.AgentBatch.id))) is None


@pytest.mark.parametrize(
    ("instruction", "result_columns", "error"),
    [
        ("  ", _RESULT, "The instruction is empty."),
        ("{{task}} {{other}}", _RESULT, "Unknown columns: other"),
        ("{{task}}", [], "Define at least one result column."),
    ],
)
async def test_create_batch_refuses_an_incomplete_batch(
    app_session: AppSessionFactory,
    instruction: str,
    result_columns: list[ResultColumn],
    error: str,
) -> None:
    agent = await _make_agent(app_session, status="idle")
    async with app_session(agent.tenant_id) as db:
        member_id = await _member(db, agent.tenant_id)
        live = await db.get(m.Agent, agent.id)
        assert live is not None
        with pytest.raises(BatchIncomplete) as info:
            await create_batch(
                db,
                agent=live,
                created_by=member_id,
                name="b",
                instruction=instruction,
                columns=["task"],
                rows=[{"task": "x"}],
                result_columns=result_columns,
                token_cap=50_000,
            )
        assert error in info.value.errors

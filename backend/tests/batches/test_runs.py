"""Finding every run a batch's rows had (`oc8.batches.runs`)."""

from __future__ import annotations

import os
import uuid

import pytest
from sqlalchemy import event, select, text, update
from sqlalchemy.ext.asyncio import create_async_engine

from oc8 import models as m
from oc8.batches.runs import key_of_start, runs_of_rows
from oc8.data_rights.touched import flow_agent_runs
from tests.batches.test_driver import _setup
from tests.conftest import AppSessionFactory

pytestmark = pytest.mark.asyncio

#: Postgres compiles a statement it takes to cost more (`jit_above_cost`).
JIT_ABOVE_COST = 100_000


async def test_every_start_is_found_with_the_row_it_was_of(app_session: AppSessionFactory) -> None:
    agent, _member, batch_id = await _setup(app_session, 3)
    async with app_session(agent.tenant_id) as db:
        never, twice, noted = await db.scalars(
            select(m.AgentBatchRow).order_by(m.AgentBatchRow.row_index)
        )
        twice.runs_started = 2

        def run(key: str | None) -> m.AgentRun:
            made = m.AgentRun(
                tenant_id=agent.tenant_id, agent_id=agent.id, idempotency_key=key, context={}
            )
            db.add(made)
            return made

        first, second = (run(key_of_start(batch_id, twice.id, n)) for n in (1, 2))
        # Not one of its starts, one of a row that had none, and no row's.
        run(key_of_start(batch_id, twice.id, 3))
        run(key_of_start(batch_id, never.id, 1))
        run("trigger:x")
        without_key = run(None)
        await db.flush()
        noted.agent_run_id = without_key.id
        await db.flush()
        found = runs_of_rows(m.AgentBatchRow.batch_id == batch_id)
        rows = await db.execute(select(found.c.row_id, found.c.batch_id, found.c.run_id))
        assert {tuple(row) for row in rows} == {
            (twice.id, batch_id, first.id),
            (twice.id, batch_id, second.id),
            (noted.id, batch_id, without_key.id),
        }


async def test_the_runs_of_a_small_flow_are_not_worth_compiling_for(
    app_session: AppSessionFactory,
) -> None:
    """Among many rows, Postgres still takes it for the small look-up it is."""
    agent, _member, _small = await _setup(app_session, 1)
    async with app_session(agent.tenant_id) as db:
        flow_run = m.FlowRun(
            id=uuid.uuid4(),
            tenant_id=agent.tenant_id,
            flow_version_id=uuid.uuid4(),
            status="running",
            context={},
        )
        await db.execute(update(m.AgentBatch).values(flow_run_id=flow_run.id, flow_stage_id="x"))
        for _ in range(20):
            await db.execute(
                text(
                    "INSERT INTO agent_batch_row"
                    " (id, tenant_id, batch_id, row_index, input, runs_started)"
                    " SELECT gen_random_uuid(), :tenant, :batch, n, '{}', 2"
                    " FROM generate_series(1, 1000) AS n"
                ),
                {"tenant": agent.tenant_id, "batch": uuid.uuid4()},
            )
    owner = os.environ["OC8_MIGRATION_URL"].replace("+psycopg", "+asyncpg")
    engine = create_async_engine(owner, isolation_level="AUTOCOMMIT")
    async with engine.connect() as connection:
        await connection.execute(text("ANALYZE agent_batch, agent_batch_row, agent_run"))
    await engine.dispose()
    sent: list[tuple[str, object]] = []
    async with app_session(agent.tenant_id) as db:
        opened = await db.connection()
        event.listen(
            opened.sync_connection,
            "before_cursor_execute",
            lambda _c, _cursor, statement, parameters, *_: sent.append((statement, parameters)),
        )
        await flow_agent_runs(db, flow_run)
        [(statement, parameters)] = [ask for ask in sent if "idempotency_key" in ask[0]]
        plan = await opened.exec_driver_sql(f"EXPLAIN (FORMAT JSON) {statement}", parameters)
        cost = plan.scalar_one()[0]["Plan"]["Total Cost"]
    assert cost < JIT_ABOVE_COST, cost

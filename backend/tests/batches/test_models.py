"""Batch runs: the batch and row tables and the `batch` run source."""

from __future__ import annotations

import uuid

import pytest
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from oc8 import models as m
from tests.conftest import AppSessionFactory
from tests.crypto.test_every_content_column_is_classified import unclassified
from tests.factories import _make_agent

pytestmark = pytest.mark.asyncio


def _batch(tenant: uuid.UUID, agent_id: uuid.UUID, **extra: object) -> m.AgentBatch:
    return m.AgentBatch(
        tenant_id=tenant,
        agent_id=agent_id,
        created_by=uuid.uuid4(),
        name="b",
        columns=["a"],
        token_cap=1000,
        source_key="k",
        source_filename="f.csv",
        source_content_type="text/csv",
        **extra,
    )


async def test_a_batch_run_is_a_valid_source(app_session: AppSessionFactory) -> None:
    agent = await _make_agent(app_session)
    async with app_session(agent.tenant_id) as db:
        db.add(m.AgentRun(tenant_id=agent.tenant_id, agent_id=agent.id, source="batch"))
        await db.flush()


async def test_one_row_per_index_and_kind(app_session: AppSessionFactory) -> None:
    agent = await _make_agent(app_session)
    tenant = agent.tenant_id
    async with app_session(tenant) as db:
        batch = _batch(tenant, agent.id)
        db.add(batch)
        await db.flush()
        db.add(m.AgentBatchRow(tenant_id=tenant, batch_id=batch.id, row_index=0, input={}))
        await db.flush()
        batch_id = batch.id
    with pytest.raises(IntegrityError):
        async with app_session(tenant) as db:
            db.add(m.AgentBatchRow(tenant_id=tenant, batch_id=batch_id, row_index=0, input={}))
            await db.flush()
    async with app_session(tenant) as db:
        db.add(
            m.AgentBatchRow(
                tenant_id=tenant, batch_id=batch_id, row_index=0, rehearsal=True, input={}
            )
        )
        await db.flush()


async def test_unknown_batch_status_is_refused(app_session: AppSessionFactory) -> None:
    agent = await _make_agent(app_session)
    with pytest.raises(IntegrityError):
        async with app_session(agent.tenant_id) as db:
            db.add(_batch(agent.tenant_id, agent.id, status="done"))
            await db.flush()


async def test_pause_reasons(app_session: AppSessionFactory) -> None:
    """A batch pauses by hand, at its token cap, because its organisation
    may not run work, or because its agent is paused for its budget; nothing
    else."""
    agent = await _make_agent(app_session)
    async with app_session(agent.tenant_id) as db:
        for reason in ("manual", "token_cap", "tenant_inactive", "agent_paused"):
            db.add(_batch(agent.tenant_id, agent.id, status="paused", pause_reason=reason))
        await db.flush()
    with pytest.raises(IntegrityError):
        async with app_session(agent.tenant_id) as db:
            db.add(_batch(agent.tenant_id, agent.id, status="paused", pause_reason="tired"))
            await db.flush()


async def test_batch_tables_are_tenant_isolated(app_session: AppSessionFactory) -> None:
    agent = await _make_agent(app_session)
    tenant = agent.tenant_id
    async with app_session(tenant) as db:
        batch = _batch(tenant, agent.id)
        db.add(batch)
        await db.flush()
        db.add(m.AgentBatchRow(tenant_id=tenant, batch_id=batch.id, row_index=0, input={}))
    async with app_session(uuid.uuid4()) as db:
        assert (await db.execute(select(m.AgentBatch))).first() is None
        assert (await db.execute(select(m.AgentBatchRow))).first() is None


def test_new_columns_are_classified() -> None:
    assert {c for c in unclassified() if c.startswith("agent_batch")} == set()

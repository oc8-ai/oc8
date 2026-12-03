"""Agent tests: the case, suite and result tables and the `test_gate` column."""

from __future__ import annotations

import uuid

import pytest
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from oc8 import models as m
from oc8.agents.versioning import snapshot_agent
from tests.conftest import AppSessionFactory
from tests.factories import _make_agent

pytestmark = pytest.mark.asyncio


async def test_a_rehearsal_run_is_a_valid_source(app_session: AppSessionFactory) -> None:
    agent = await _make_agent(app_session)
    async with app_session(agent.tenant_id) as db:
        db.add(m.AgentRun(tenant_id=agent.tenant_id, agent_id=agent.id, source="rehearsal"))
        await db.flush()


async def test_one_result_per_case_and_suite(app_session: AppSessionFactory) -> None:
    agent = await _make_agent(app_session)
    tenant = agent.tenant_id
    async with app_session(tenant) as db:
        case = m.AgentTestCase(
            tenant_id=tenant,
            agent_id=agent.id,
            title="t",
            input="hi",
            expectation="greets",
            input_by=uuid.uuid4(),
            expectation_by=uuid.uuid4(),
        )
        suite = m.AgentTestSuiteRun(
            tenant_id=tenant, agent_id=agent.id, payload={}, payload_hash=b"x"
        )
        db.add_all([case, suite])
        await db.flush()
        db.add(m.AgentTestResult(tenant_id=tenant, suite_run_id=suite.id, case_id=case.id))
    with pytest.raises(IntegrityError):
        async with app_session(tenant) as db:
            db.add(m.AgentTestResult(tenant_id=tenant, suite_run_id=suite.id, case_id=case.id))
            await db.flush()


async def test_test_gate_defaults_to_warn_and_is_not_versioned(
    app_session: AppSessionFactory,
) -> None:
    agent = await _make_agent(app_session)
    async with app_session(agent.tenant_id) as db:
        row = await db.get(m.Agent, agent.id)
        assert row is not None
        assert row.test_gate == "warn"
        assert "test_gate" not in await snapshot_agent(db, row)


async def test_tables_are_tenant_isolated(app_session: AppSessionFactory) -> None:
    agent = await _make_agent(app_session)
    async with app_session(agent.tenant_id) as db:
        db.add(
            m.AgentTestCase(
                tenant_id=agent.tenant_id,
                agent_id=agent.id,
                title="t",
                input="hi",
                expectation="greets",
                input_by=uuid.uuid4(),
                expectation_by=uuid.uuid4(),
            )
        )
    async with app_session(agent.tenant_id) as db:
        assert (await db.execute(select(m.AgentTestCase))).scalars().all()
    async with app_session(uuid.uuid4()) as db:
        assert (await db.execute(select(m.AgentTestCase))).scalars().all() == []

"""Test cases: what an owner keeps for an agent, at most `MAX_CASES` active
ones. Archiving keeps the row, so old results still name their case."""

from __future__ import annotations

import datetime as dt
import uuid
from typing import Literal

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m

#: Active (not archived) cases one agent may hold.
MAX_CASES = 50


class TooManyCases(Exception):
    """The agent already holds `MAX_CASES` active cases."""


async def active_cases(db: AsyncSession, agent_id: uuid.UUID) -> list[m.AgentTestCase]:
    """The agent's active cases, oldest first -- the order a suite runs them."""
    return list(
        (
            await db.execute(
                select(m.AgentTestCase)
                .where(
                    m.AgentTestCase.agent_id == agent_id,
                    m.AgentTestCase.archived_at.is_(None),
                )
                .order_by(m.AgentTestCase.created_at, m.AgentTestCase.id)
            )
        )
        .scalars()
        .all()
    )


async def active_case(
    db: AsyncSession, agent_id: uuid.UUID, case_id: uuid.UUID
) -> m.AgentTestCase | None:
    """One active case of THIS agent, or None."""
    case: m.AgentTestCase | None = await db.scalar(
        select(m.AgentTestCase).where(
            m.AgentTestCase.id == case_id,
            m.AgentTestCase.agent_id == agent_id,
            m.AgentTestCase.archived_at.is_(None),
        )
    )
    return case


async def create_case(
    db: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    agent_id: uuid.UUID,
    title: str,
    input: str,
    expectation: str,
    source: Literal["manual", "feedback"],
    source_message_id: uuid.UUID | None,
    created_by: uuid.UUID,
) -> m.AgentTestCase:
    """Add a case; `TooManyCases` at the limit. Two creates at once serialise
    on the agent, so neither can slip past the count."""
    await db.execute(
        select(func.pg_advisory_xact_lock(func.hashtextextended(f"agent-test-cases:{agent_id}", 0)))
    )
    count = await db.scalar(
        select(func.count())
        .select_from(m.AgentTestCase)
        .where(m.AgentTestCase.agent_id == agent_id, m.AgentTestCase.archived_at.is_(None))
    )
    if (count or 0) >= MAX_CASES:
        raise TooManyCases(str(agent_id))
    case = m.AgentTestCase(
        tenant_id=tenant_id,
        agent_id=agent_id,
        title=title,
        input=input,
        expectation=expectation,
        source=source,
        source_message_id=source_message_id,
        created_by=created_by,
        input_by=created_by,
        expectation_by=created_by,
    )
    db.add(case)
    await db.flush()
    return case


async def archive_case(db: AsyncSession, case: m.AgentTestCase) -> None:
    case.archived_at = dt.datetime.now(dt.UTC)
    await db.flush()


async def last_results(
    db: AsyncSession, case_ids: list[uuid.UUID]
) -> dict[uuid.UUID, m.AgentTestResult]:
    """Each case's result in the newest suite that ran it. One query."""
    if not case_ids:
        return {}
    rows = (
        (
            await db.execute(
                select(m.AgentTestResult)
                .join(
                    m.AgentTestSuiteRun,
                    m.AgentTestSuiteRun.id == m.AgentTestResult.suite_run_id,
                )
                .where(m.AgentTestResult.case_id.in_(case_ids))
                .distinct(m.AgentTestResult.case_id)
                .order_by(
                    m.AgentTestResult.case_id,
                    m.AgentTestSuiteRun.started_at.desc(),
                    m.AgentTestSuiteRun.id.desc(),
                )
            )
        )
        .scalars()
        .all()
    )
    return {row.case_id: row for row in rows}

"""`run_agent` for tests of the engine that are not about who asked."""

from __future__ import annotations

from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m
from oc8.agent import engine
from tests.data_rights.rights import NOBODY_ASKED


async def run_agent(db: AsyncSession, *, agent: m.Agent, **kwargs: Any) -> engine.RunResult:
    """As `engine.run_agent`, in a run nobody asked for when none is given:
    without a run no connected system may be reached (`oc8.data_rights`)."""
    if kwargs.get("run_id") is None:
        run = m.AgentRun(
            tenant_id=kwargs["tenant_id"],
            agent_id=agent.id,
            state="running",
            source="cron",
            context={**NOBODY_ASKED, "task": kwargs["task_text"]},
        )
        db.add(run)
        await db.flush()
        kwargs["run_id"] = run.id
    return await engine.run_agent(db, agent=agent, **kwargs)

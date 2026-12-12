"""A lead's wake-up kept while the lead is paused, handed over on its resume.

A delegated sub-run that ends wakes the lead that delegated it with its
result (`executor._maybe_wake_parent`). That wake-up is an automatic start,
so a paused lead must not get it now (`oc8.agents.pause`). Dropping it would
lose the sub-run's result, so it waits instead: the lead's task carries it
under `PENDING_WAKEUPS`, one entry per finished sub-run. That happens when
the sub-run ends while the lead is paused, and when the lead is paused after
its wake-up was queued but before it started (the executor ends that run
`agent_paused`, `executor._after_paused_drop`).

The lead's resume (`agents.pause.set_lifecycle` "start", and the budget's
`metering.budget.resume_budget_scope`) hands each entry over once, through
the same `_maybe_wake_parent` as an ordinary wake-up, under the key
`wake:<sub-run id>`: a second or concurrent resume starts nothing new.
"""

from __future__ import annotations

import logging
import uuid
from functools import partial
from typing import Any

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m
from oc8.realtime.emit import publish_after_commit, record_activity

logger = logging.getLogger(__name__)

#: `Task.payload` key of the wake-ups a paused lead is owed on this task: a
#: list of `{child_run_id, succeeded, output, sub_task_label,
#: delegation_depth, restricted, mcp_connection_id}`.
PENDING_WAKEUPS = "pending_wakeups"


def wake_key(child_run_id: uuid.UUID | str) -> str:
    """The idempotency key of the wake-up a resume hands over for a sub-run."""
    return f"wake:{child_run_id}"


async def _locked_task(db: AsyncSession, task_id: uuid.UUID) -> m.Task | None:
    return (
        await db.execute(
            select(m.Task)
            .where(m.Task.id == task_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()


async def park_wakeup(
    db: AsyncSession,
    *,
    task_id: uuid.UUID,
    lead: m.Agent,
    child_run_id: uuid.UUID,
    succeeded: bool,
    output: str,
    sub_task_label: str,
    delegation_depth: int,
    restricted: bool,
    mcp_connection_id: uuid.UUID | None,
) -> None:
    """Keep the wake-up `child_run_id` owes paused `lead` on its task
    `task_id`, once per sub-run, and say so on the activity feed. The task
    row is locked so two sub-runs ending at once both land. Flushes only."""
    task = await _locked_task(db, task_id)
    if task is None:
        return
    pending: list[dict[str, Any]] = list((task.payload or {}).get(PENDING_WAKEUPS) or [])
    if any(entry.get("child_run_id") == str(child_run_id) for entry in pending):
        return
    pending.append(
        {
            "child_run_id": str(child_run_id),
            "succeeded": succeeded,
            "output": output,
            "sub_task_label": sub_task_label,
            "delegation_depth": delegation_depth,
            "restricted": restricted,
            "mcp_connection_id": str(mcp_connection_id) if mcp_connection_id else None,
        }
    )
    task.payload = {**(task.payload or {}), PENDING_WAKEUPS: pending}
    await db.flush()
    await record_activity(
        db,
        tenant_id=task.tenant_id,
        agent_id=lead.id,
        status="info",
        message=(
            f"{lead.name}: {task.title} -- a sub-task finished; its result waits "
            "until the agent is resumed (the agent is paused)"
        ),
    )
    logger.info("run %s: wake-up of paused lead %s kept on task %s", child_run_id, lead.id, task.id)


async def deliver_parked_wakeups(db: AsyncSession, lead: m.Agent) -> list[uuid.UUID]:
    """Hand resumed `lead` the wake-ups kept for it while it was paused: one
    run per kept sub-run result, through `executor._maybe_wake_parent`.
    Called on the lead's resume, next to `collab.intake.start_parked_handoffs`.

    The tasks are locked and their entries cleared in the caller's
    transaction, and each run is created under `wake_key`, so a second or
    concurrent resume hands nothing over twice. Kept as they are while the
    organisation may not run. Flushes only, and publishes each run once that
    commits. Returns the started runs' ids."""
    from oc8.runtime.executor import wake_parent_for
    from oc8.runtime.intake import publish_run
    from oc8.runtime.repository import RunRepository
    from oc8.tenants.activity import tenant_may_run

    task_ids = (
        (
            await db.execute(
                select(m.Task.id).where(
                    m.Task.assigned_agent_id == lead.id,
                    m.Task.payload.has_key(PENDING_WAKEUPS),
                )
            )
        )
        .scalars()
        .all()
    )
    if not task_ids or not await tenant_may_run(lead.tenant_id):
        return []
    started: list[uuid.UUID] = []
    repo = RunRepository(db)
    for task_id in sorted(task_ids):
        task = await _locked_task(db, task_id)
        if task is None or PENDING_WAKEUPS not in (task.payload or {}):
            continue  # another resume took them first
        pending = list(task.payload[PENDING_WAKEUPS] or [])
        task.payload = {k: v for k, v in task.payload.items() if k != PENDING_WAKEUPS}
        await db.flush()
        for entry in pending:
            try:
                child_id = uuid.UUID(str(entry["child_run_id"]))
            except (KeyError, ValueError):
                continue
            child = await db.get(m.AgentRun, child_id)
            if child is None:
                continue
            try:
                async with db.begin_nested():
                    wake_id = await wake_parent_for(
                        db,
                        repo,
                        child,
                        parent_task_id=task.id,
                        sub_task_label=str(entry.get("sub_task_label") or ""),
                        delegation_depth=int(entry.get("delegation_depth") or 0),
                        output=str(entry.get("output") or ""),
                        succeeded=bool(entry.get("succeeded")),
                        restricted=bool(entry.get("restricted")),
                        mcp_connection_id=entry.get("mcp_connection_id"),
                        idempotency_key=wake_key(child_id),
                    )
            except IntegrityError:
                continue  # already handed over
            if wake_id is None:
                continue
            publish_after_commit(db, partial(publish_run, run_id=wake_id, tenant_id=lead.tenant_id))
            started.append(wake_id)
            logger.info("run %s: kept wake-up handed to resumed lead %s", child_id, lead.id)
    await db.flush()
    return started

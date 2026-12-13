"""A lead's wake-up kept while the lead is paused, handed over on its resume.

A delegated sub-run that ends wakes the lead that delegated it with its
result (`executor._maybe_wake_parent`). That wake-up is an automatic start,
so a paused lead must not get it now (`oc8.agents.pause`). Dropping it would
lose the sub-run's result, so it waits instead: the lead's task keeps a
reference to the sub-run under `PENDING_WAKEUPS`, one entry per finished
sub-run. That happens when the sub-run ends while the lead is paused, and
when the lead is paused after its wake-up was queued but before it started
(the executor ends that run `agent_paused`, `executor._after_paused_drop`).

Only the reference is kept, never the result: the sub-run's output, its
restricted flag and its connection are read off the sub-run itself when the
result is handed over, so nothing of it is copied into `Task.payload`, and an
entry that does not name an ended sub-run of that very task hands nothing
over.

The lead's resume (`agents.pause.set_lifecycle` "start", and the budget's
`metering.budget.resume_budget_scope`, both through `resume_parked_work`)
hands each entry over once, through the same `_maybe_wake_parent` as an
ordinary wake-up, under the key `wake:<sub-run id>`: a second or concurrent
resume starts nothing new. Those are the only two ways a pause ends.

`PENDING_WAKEUPS`, like `collab.intake.PARKED_FOR_PAUSED_LEAD`, is a system
key (`SYSTEM_TASK_KEYS`): no request writes `Task.payload`, and no task DTO
or prompt reads either key.
"""

from __future__ import annotations

import datetime as dt
import logging
import uuid
from functools import partial
from typing import TYPE_CHECKING, Any

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m
from oc8.realtime.emit import publish_after_commit, record_activity
from oc8.runtime.states import RunState

if TYPE_CHECKING:
    from oc8.runtime.repository import RunRepository

logger = logging.getLogger(__name__)

#: `Task.payload` key of the wake-ups a paused lead is owed on this task: a
#: list of `{child_run_id, parked_at}`.
PENDING_WAKEUPS = "pending_wakeups"
#: At most this many results wait on one task; one past it is logged and
#: dropped (a lead with more open sub-tasks than this is not a real shape).
MAX_PENDING_WAKEUPS = 50
#: The `Task.payload` keys only the system writes.
SYSTEM_TASK_KEYS = frozenset({PENDING_WAKEUPS, "parked_for_paused_lead"})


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


async def _still_paused(db: AsyncSession, agent_id: uuid.UUID) -> bool:
    """Whether the agent is paused as committed now, read under a share lock:
    a resume in flight is waited for, and one that starts after this read
    waits for the caller's transaction, so it sees what the caller parks."""
    row = (
        await db.execute(
            select(m.Agent.pause_reason, m.Agent.status)
            .where(m.Agent.id == agent_id)
            .with_for_update(read=True)
        )
    ).one_or_none()
    return row is not None and (row.pause_reason is not None or row.status == "paused")


async def park_wakeup(
    db: AsyncSession, *, task_id: uuid.UUID, lead: m.Agent, child_run_id: uuid.UUID
) -> bool:
    """Keep the wake-up `child_run_id` owes paused `lead` on its task
    `task_id`, once per sub-run, and say so on the activity feed.

    Returns False -- nothing kept -- when `lead` is no longer paused: a resume
    committed since the caller read the pause, so the caller wakes the lead
    as usual. The lead's row is share-locked before the task row (the order a
    resume takes them in), so a resume either committed before this read or
    waits for this transaction and then finds the entry. Flushes only."""
    if not await _still_paused(db, lead.id):
        logger.info(
            "run %s: lead %s was resumed meanwhile; it is woken as usual", child_run_id, lead.id
        )
        return False
    task = await _locked_task(db, task_id)
    if task is None:
        return True
    pending: list[dict[str, Any]] = list((task.payload or {}).get(PENDING_WAKEUPS) or [])
    if any(entry.get("child_run_id") == str(child_run_id) for entry in pending):
        return True
    if len(pending) >= MAX_PENDING_WAKEUPS:
        logger.warning(
            "run %s: task %s already keeps %d results for paused lead %s; this one is dropped",
            child_run_id,
            task.id,
            len(pending),
            lead.id,
        )
        return True
    pending.append(
        {"child_run_id": str(child_run_id), "parked_at": dt.datetime.now(tz=dt.UTC).isoformat()}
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
    return True


def _kept_result(child: m.AgentRun) -> tuple[bool, str] | None:
    """(succeeded, output) of an ended sub-run, as the executor woke its lead
    with them; None for a sub-run that has not ended in a way that wakes."""
    from oc8.agents.pause import AGENT_PAUSED, AGENT_PAUSED_OUTPUT

    context = child.context or {}
    if child.state == RunState.DONE.value:
        return True, str(context.get("output") or "")
    if child.state == RunState.FAILED.value:
        return False, str(context.get("error") or context.get("output") or "")
    if (
        child.state == RunState.INTERRUPTED.value
        and context.get("cancellation_kind") == AGENT_PAUSED
    ):
        return False, str(context.get("output") or AGENT_PAUSED_OUTPUT)
    return None


async def hand_over(
    db: AsyncSession, repo: RunRepository, *, task_id: uuid.UUID, child_run_id: uuid.UUID
) -> uuid.UUID | None:
    """Wake the lead of `task_id` with the result of sub-run `child_run_id`,
    read off the sub-run, under `wake_key`. None -- logged -- when the sub-run
    is missing, is not a sub-run of that task, has not ended, the wake-up's
    own guards wake nobody, or it was handed over already. The caller
    publishes the returned run once its transaction commits."""
    from oc8.runtime.executor import wake_parent_for

    child = await db.get(m.AgentRun, child_run_id)
    if child is None:
        logger.info("kept result of run %s dropped: the sub-run is gone", child_run_id)
        return None
    context = child.context or {}
    if str(context.get("parent_task_id")) != str(task_id):
        logger.info(
            "kept result of run %s dropped: it is not a sub-run of task %s", child_run_id, task_id
        )
        return None
    result = _kept_result(child)
    if result is None:
        logger.info(
            "kept result of run %s dropped: the sub-run has not ended (%s)",
            child_run_id,
            child.state,
        )
        return None
    succeeded, output = result
    try:
        async with db.begin_nested():
            wake_id = await wake_parent_for(
                db,
                repo,
                child,
                parent_task_id=task_id,
                sub_task_label=str(context.get("task", "")),
                delegation_depth=int(context.get("delegation_depth", 0)),
                output=output,
                succeeded=succeeded,
                restricted=bool(context.get("contains_restricted")),
                mcp_connection_id=context.get("mcp_connection_id"),
                idempotency_key=wake_key(child_run_id),
            )
    except IntegrityError:
        # `RunRepository.create` raises on a spent key; the savepoint keeps
        # the rest of the transaction.
        logger.info("kept result of run %s dropped: it was handed over already", child_run_id)
        return None
    if wake_id is None:
        logger.info("kept result of run %s dropped: the wake-up's guards wake nobody", child_run_id)
    return wake_id


async def deliver_parked_wakeups(
    db: AsyncSession, lead: m.Agent
) -> list[tuple[uuid.UUID, uuid.UUID]]:
    """Hand resumed `lead` the results kept for it while it was paused: one
    run per kept sub-run, through `hand_over`. Called by `resume_parked_work`.

    The tasks are locked and their entries cleared in the caller's
    transaction, and each run is created under `wake_key`, so a second or
    concurrent resume hands nothing over twice. Nothing is consumed while
    the organisation may not run: the entries wait for the next resume.
    Flushes only, and publishes each run once that commits. Returns
    `(task id, run id)` of each started run."""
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
    started: list[tuple[uuid.UUID, uuid.UUID]] = []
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
            except (KeyError, TypeError, ValueError):
                logger.info("task %s: a kept result without a sub-run id is dropped", task.id)
                continue
            wake_id = await hand_over(db, repo, task_id=task.id, child_run_id=child_id)
            if wake_id is None:
                continue
            publish_after_commit(db, partial(publish_run, run_id=wake_id, tenant_id=lead.tenant_id))
            started.append((task.id, wake_id))
            logger.info("run %s: kept wake-up handed to resumed lead %s", child_id, lead.id)
    await db.flush()
    return started


async def resume_parked_work(db: AsyncSession, lead: m.Agent) -> None:
    """What waited for `lead`'s resume: the results of sub-tasks that ended
    while it was paused, and handoffs parked on its desk. A task that gets a
    wake-up starts no handoff run as well -- the wake-up continues that very
    task with the result, so one run of the lead works it, not two.
    Flushes only."""
    from oc8.collab.intake import start_parked_handoffs

    woken = await deliver_parked_wakeups(db, lead)
    await start_parked_handoffs(db, lead, continued={task_id for task_id, _ in woken})

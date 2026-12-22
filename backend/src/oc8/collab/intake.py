"""An accepted handoff becomes work on somebody's desk.

§14a.3 says an intake "materializes as a new task assigned to the team-lead
agent, who decomposes it per delegation". Until now `accept_handoff` only moved
a status and recorded a `target_task_id` **the caller had to supply**. Nothing
created the task, nothing found the lead, nothing started a run — so accepting a
handoff produced a row and no work. Measured before writing this: 413 tasks in
the database, none delegated, and no run has ever had `source="delegation"`.

That also explains what a team lead is FOR here, which is worth saying because
the obvious answer is wrong. Two agents already work one queue in parallel: the
record claim keeps them off each other, and adding a coordinator to hand out
tickets would cost two runs per ticket and buy nothing. A lead earns its place
where work arrives as ONE lump that somebody has to cut up — which is exactly
what a handoff from another department is.

Deliberately at the request boundary rather than inside `accept_handoff`:
enqueueing a run commits, and a domain function that quietly commits its
caller's transaction is a trap this codebase has been bitten by before.
"""

from __future__ import annotations

import logging
import uuid
from functools import partial
from typing import Any

from sqlalchemy import func, or_, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m
from oc8.agents.pause import is_paused
from oc8.data_rights.asker import AUTOMATIC, UNIDENTIFIED, Asker, asker_stamp
from oc8.realtime.emit import publish_after_commit, record_activity
from oc8.runtime.intake import enqueue_run, publish_run
from oc8.runtime.repository import RunRepository
from oc8.tenants.activity import TenantInactive

logger = logging.getLogger(__name__)

#: `Task.payload` key of a handoff task parked because its lead was paused:
#: the lead's resume starts exactly these (`start_parked_handoffs`).
PARKED_FOR_PAUSED_LEAD = "parked_for_paused_lead"


def brief(handoff: m.Handoff, type_name: str) -> str:
    """The task text a lead is handed. Readable, and complete enough to act on.

    The payload is included verbatim: it is the whole of what the sending
    department chose to say, and summarising it here would be this system
    deciding what the other department meant.
    """
    lines = [
        f"Handoff from another department: {type_name}.",
        "",
        "This is ONE assignment, not a ticket. Break it into subtasks and hand "
        "them to your colleagues (delegate_task) unless you have to do them "
        "yourself. Report back once everything is handed out.",
        "",
        "Content of the handoff:",
    ]
    for key, value in (handoff.payload or {}).items():
        lines.append(f"- {key}: {value}")
    if not (handoff.payload or {}):
        lines.append("- (leer)")
    return "\n".join(lines)


async def _handoff_asker(db: AsyncSession, handoff: m.Handoff) -> Asker:
    """Who is behind a handoff: the flow run that made it, else the person who
    raised it -- never the one who accepts it, nor anything in its payload."""
    if handoff.flow_run_id is not None:
        flow_run = await db.get(m.FlowRun, handoff.flow_run_id)
        if flow_run is None or flow_run.tenant_id != handoff.tenant_id:
            return UNIDENTIFIED
        if flow_run.started_by_trigger_id is not None:
            return AUTOMATIC
        member_id = flow_run.started_by
    else:
        member_id = await db.scalar(
            select(m.OrgMember.id).where(
                m.OrgMember.tenant_id == handoff.tenant_id,
                m.OrgMember.subject_uuid == handoff.created_by,
                m.OrgMember.deleted_at.is_(None),
            )
        )
    return Asker("person", member_id) if member_id is not None else UNIDENTIFIED


async def _run_context(db: AsyncSession, handoff: m.Handoff, type_name: str) -> dict[str, Any]:
    return {
        "task": brief(handoff, type_name),
        **asker_stamp(await _handoff_asker(db, handoff)),
    }


async def route_to_team_lead(
    db: AsyncSession, handoff: m.Handoff, *, tenant_id: uuid.UUID
) -> uuid.UUID | None:
    """Put an accepted handoff on the target department's lead as a task.

    Returns the task id, or None when there is nobody to give it to -- a
    department without a lead accepts the handoff and leaves it for a human,
    which is honest: inventing an assignee would hide that nobody is on it.
    """
    dept = await db.get(m.Department, handoff.target_department_id)
    if dept is None or dept.team_lead_agent_id is None:
        logger.info(
            "handoff %s accepted, but department %s has no team lead to route it to",
            handoff.id,
            handoff.target_department_id,
        )
        return None
    lead = await db.get(m.Agent, dept.team_lead_agent_id)
    if lead is None or lead.deleted_at is not None:
        return None

    handoff_type = await db.get(m.HandoffType, handoff.handoff_type_id)
    type_name = handoff_type.name if handoff_type is not None else "Handoff"

    task = m.Task(
        tenant_id=tenant_id,
        department_id=dept.id,
        assigned_agent_id=lead.id,
        title=f"Handoff: {type_name}",
        state="in_progress",
    )
    db.add(task)
    await db.flush()
    handoff.target_task_id = task.id
    await db.flush()

    if is_paused(lead):
        # The lead is paused: nothing starts it automatically. The task waits
        # in the backlog, on the lead's desk: a person may work it, and the
        # lead's resume starts it (`start_parked_handoffs`, under the same
        # `handoff:<id>` key as below, so it starts once).
        await park_for_paused_lead(db, task, lead)
        logger.info(
            "handoff %s routed to task %s, but no run started: team lead %s is paused",
            handoff.id,
            task.id,
            lead.id,
        )
        return task.id

    # `handoff:<id>` rather than the task: a redelivery of the same acceptance
    # must not start the work twice, and the handoff is what was accepted once.
    #
    # `task_id` matters more than it looks: without it the engine opens a task
    # of its OWN when the run starts, and the board shows the same handoff twice
    # -- once as "Übergabe: …" with nobody working it, once titled with the
    # whole briefing text. Observed live before it was passed. It has to travel
    # with the run at creation, not be patched on afterwards: a worker can pick
    # the run up in between and open the duplicate before the update lands.
    try:
        await enqueue_run(
            db,
            tenant_id=tenant_id,
            agent_id=lead.id,
            context=await _run_context(db, handoff, type_name),
            source="handoff",
            idempotency_key=f"handoff:{handoff.id}",
            task_id=task.id,
        )
    except TenantInactive:
        # Refused before anything was committed: the task stays on the lead's
        # desk with the caller's transaction, but no run starts on it, so it
        # waits in the backlog rather than reading as work in progress.
        task.state = "backlog"
        await db.flush()
        logger.info(
            "handoff %s routed to task %s, but no run started: organisation %s is not active",
            handoff.id,
            task.id,
            tenant_id,
        )
        return task.id
    # `enqueue_run` COMMITS, and `set_config('app.tenant_id', …, is_local => true)`
    # ends with that commit. Anything the caller reads afterwards -- the DTO it
    # returns, the task it just created -- would run unbound and see nothing.
    # Re-binding here rather than in the handler keeps the trap with the code
    # that springs it, instead of with everyone who calls it later.
    await db.execute(
        text("SELECT set_config('app.tenant_id', :tid, true)"), {"tid": str(tenant_id)}
    )
    logger.info(
        "handoff %s routed to team lead %s as task %s", handoff.id, lead.name, task.id
    )
    return task.id


async def park_for_paused_lead(db: AsyncSession, task: m.Task, lead: m.Agent) -> None:
    """Put a handoff's task back in the backlog for its paused lead, marked so
    the resume starts it (`start_parked_handoffs`) and no other backlog task of
    the lead's (one a person put back there on purpose). Used when the handoff
    is routed to a paused lead, and when a pause ends the run it already had
    (`oc8.runtime.executor`). Flushes only."""
    task.state = "backlog"
    task.payload = {**(task.payload or {}), PARKED_FOR_PAUSED_LEAD: True}
    await db.flush()
    await record_activity(
        db,
        tenant_id=task.tenant_id,
        agent_id=lead.id,
        status="info",
        message=f"{lead.name}: {task.title} waits in the backlog -- the agent is paused",
    )


async def _handoff_run_key(db: AsyncSession, handoff_id: uuid.UUID) -> str:
    """The idempotency key of the handoff's next run: `handoff:<id>` for its
    first, `handoff:<id>:resume:<n>` once n runs of it exist (a pause ended
    the earlier one). Two resumes at once derive the same key, so the unique
    index lets only one of them start a run."""
    base = f"handoff:{handoff_id}"
    count = (
        await db.execute(
            select(func.count())
            .select_from(m.AgentRun)
            .where(
                or_(
                    m.AgentRun.idempotency_key == base,
                    m.AgentRun.idempotency_key.like(f"{base}:resume:%"),
                )
            )
        )
    ).scalar_one()
    return base if count == 0 else f"{base}:resume:{count}"


async def start_parked_handoffs(
    db: AsyncSession, lead: m.Agent, *, continued: set[uuid.UUID] | None = None
) -> list[uuid.UUID]:
    """Start the handoffs that waited on `lead`'s desk while it was paused:
    the backlog tasks `route_to_team_lead` parked (`PARKED_FOR_PAUSED_LEAD`)
    for an accepted handoff, while `lead` still leads the department. Called
    on the lead's resume from a pause; the marker is cleared as each starts.

    Runs under the `handoff:<id>` key the routing would have used -- or, when
    a pause ended the run it had, the next `handoff:<id>:resume:<n>` -- so a
    second or concurrent resume starts nothing new. A task in `continued`
    already got a run of the lead on this resume (a kept sub-task result,
    `runtime.parked_wakeups.resume_parked_work`): it is unparked and starts
    nothing more. Flushes
    only -- the caller's transaction is the lifecycle change's -- and publishes
    each run once that commits. Returns the started runs' ids."""
    from oc8.tenants.activity import tenant_may_run

    rows = (
        await db.execute(
            select(m.Handoff, m.Task)
            .join(m.Task, m.Task.id == m.Handoff.target_task_id)
            .join(m.Department, m.Department.id == m.Task.department_id)
            .where(
                m.Task.assigned_agent_id == lead.id,
                m.Task.state == "backlog",
                m.Task.payload.has_key(PARKED_FOR_PAUSED_LEAD),
                m.Handoff.status == "accepted",
                m.Handoff.target_department_id == m.Task.department_id,
                m.Department.team_lead_agent_id == lead.id,
            )
            .order_by(m.Handoff.created_at)
        )
    ).all()
    if not rows or not await tenant_may_run(lead.tenant_id):
        return []
    started: list[uuid.UUID] = []
    repo = RunRepository(db)
    for handoff, task in rows:
        task.payload = {k: v for k, v in task.payload.items() if k != PARKED_FOR_PAUSED_LEAD}
        if continued and task.id in continued:
            task.state = "in_progress"
            logger.info(
                "handoff %s: task %s continues with a kept sub-task result; no second run",
                handoff.id,
                task.id,
            )
            continue
        handoff_type = await db.get(m.HandoffType, handoff.handoff_type_id)
        type_name = handoff_type.name if handoff_type is not None else "Handoff"
        try:
            async with db.begin_nested():
                run = await repo.create(
                    tenant_id=lead.tenant_id,
                    agent_id=lead.id,
                    context=await _run_context(db, handoff, type_name),
                    source="handoff",
                    idempotency_key=await _handoff_run_key(db, handoff.id),
                    task_id=task.id,
                )
        except IntegrityError:
            # Already has its run: nothing to start twice.
            continue
        task.state = "in_progress"
        run_id, tenant_id = run.id, run.tenant_id
        publish_after_commit(db, partial(publish_run, run_id=run_id, tenant_id=tenant_id))
        started.append(run_id)
        logger.info("handoff %s started on the resume of team lead %s", handoff.id, lead.id)
    await db.flush()
    return started

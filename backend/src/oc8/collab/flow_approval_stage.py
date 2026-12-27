"""Approval stages: a flow stage that asks a department's approvers yes or no
on an approval card and lets the answer drive the flow.

`fire_approval_stage` runs inside the flow engine's locked transaction and
never commits: it raises a `flow_approval` card (no agent asks it, so its
`agent_id` is NULL) in the stage's department and leaves the stage `waiting`
with the card's id. The department's ordinary `approval:decide` holders decide
it in the usual places; `decide_approval` and `expire_approval` ask for the
answer to be recorded once their transaction commits (`after_commit_record`),
in a session of its own, so the deciding transaction never takes the flow
run's lock. Approved is `approved`; rejected and expired are `rejected`.

Housekeeping expires cards past their `expires_at`
(`expire_due_flow_approvals`) and records an answer nobody recorded
(`sweep_flow_approval_stages`).
"""

from __future__ import annotations

import asyncio
import datetime as dt
import logging
import uuid
from collections.abc import Collection
from typing import Any

from sqlalchemy import event, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m
from oc8.collab.flow_context import (
    FLOW_SOURCE,
    FLOW_WITHHELD_KEY,
    TRIGGER_ID_KEY,
    render,
    repeat_overlay,
    set_stage,
    stage_state,
    uses_outside,
)
from oc8.collab.flow_engine import (
    FlowError,
    end_run_without_spec,
    record_outcome,
    repeats,
    stages_still_to_run,
    words_withhold_account,
)
from oc8.collab.flow_spec import FlowSpec, FlowSpecError, Stage, parse_flow_spec
from oc8.connections.access import lent_account
from oc8.data_rights.private_work import PRIVATE_WORDS_KEY
from oc8.db.savepoints import rolled_back_by, staged_inside

logger = logging.getLogger(__name__)

#: The `action_type` of a flow stage's card.
FLOW_APPROVAL = "flow_approval"
CARD_GONE = "The stage's approval card no longer exists"
#: Added to a card whose title or text carries data a trigger brought in.
FROM_OUTSIDE_NOTE = (
    "Note: part of this card comes from outside (the event that started the flow), "
    "not from anyone in your organisation. Check it before deciding."
)
#: How a settled card's status maps to the stage's outcome.
_OUTCOME = {"approved": "approved", "rejected": "rejected", "expired": "rejected"}


async def _rebind(db: AsyncSession, tenant_id: uuid.UUID) -> None:
    """The tenant binding is transaction-local; a commit ends it."""
    await db.execute(
        text("SELECT set_config('app.tenant_id', :tid, true)"), {"tid": str(tenant_id)}
    )


# ------------------------------------------------------------------ firing


async def _flow_name(db: AsyncSession, run: m.FlowRun, spec: FlowSpec) -> str:
    name = await db.scalar(
        select(m.Flow.name)
        .join(m.FlowVersion, m.FlowVersion.flow_id == m.Flow.id)
        .where(m.FlowVersion.id == run.flow_version_id)
    )
    return name or spec.id


async def fire_approval_stage(
    db: AsyncSession, run: m.FlowRun, spec: FlowSpec, stage: Stage
) -> None:
    """The `approval` firer. Runs under the flow run's lock and never commits
    (`raise_approval` only flushes and announces): raises the card in the
    stage's department and stamps its id on the stage, which settle already
    marked `waiting`. A department that is missing or archived fails the
    stage with a readable reason."""
    from oc8.approvals.service import publish_created, raise_approval

    if stage.approval is None:
        raise FlowError(f"stage {stage.id!r} has no approval")
    body = stage.approval
    department = (
        await db.execute(
            select(m.Department).where(
                m.Department.id == body.department_id,
                m.Department.tenant_id == run.tenant_id,
            )
        )
    ).scalar_one_or_none()
    if department is None:
        raise FlowError(f"The department {body.department_id} does not exist")
    if department.deleted_at is not None:
        raise FlowError(f"The department '{department.name}' was archived")
    overlay = repeat_overlay(run.context, spec, stage.id)
    # A person decides the card: its text stays readable, unfenced, and says
    # plainly when part of it came from outside -- the Copilot and an
    # agent's decision follow-up read it too.
    heading = render(body.title, run.context, overlay, fence=False)
    title = f"Flow '{await _flow_name(db, run, spec)}': {heading}"
    detail = render(body.detail, run.context, overlay, fence=False)
    if uses_outside(body.title, run.context) or uses_outside(body.detail, run.context):
        detail = f"{detail}\n\n{FROM_OUTSIDE_NOTE}" if detail else FROM_OUTSIDE_NOTE
    approval = await raise_approval(
        db,
        tenant_id=run.tenant_id,
        agent_id=None,
        action_type=FLOW_APPROVAL,
        title=title,
        detail=detail,
        payload={"flow_run_id": str(run.id), "stage_id": stage.id},
        expires_at=dt.datetime.now(dt.UTC) + dt.timedelta(hours=body.expires_after_hours),
        department_id=department.id,
    )
    await publish_created(db, approval, after_commit=True)
    set_stage(run, stage.id, approval_id=str(approval.id))


# ---------------------------------------------------------------- recording


def _stage_of(approval: m.ApprovalRequest) -> tuple[uuid.UUID, str] | None:
    payload = approval.payload or {}
    stage_id = payload.get("stage_id")
    try:
        flow_run_id = uuid.UUID(str(payload.get("flow_run_id")))
    except ValueError:
        return None
    if not isinstance(stage_id, str) or not stage_id:
        return None
    return flow_run_id, stage_id


def _stage_run(run: m.FlowRun, agent_id: uuid.UUID) -> m.AgentRun:
    """A run like the ones `run`'s agent stages start for that agent -- never
    stored -- for the account it may use (`flow_agent_stage._run_context`)."""
    context = {"on_behalf_of": str(run.started_by)}
    if trigger_id := (run.context or {}).get(TRIGGER_ID_KEY):
        context["trigger_id"] = str(trigger_id)
    return m.AgentRun(
        tenant_id=run.tenant_id, agent_id=agent_id, source=FLOW_SOURCE, context=context
    )


def _agents_of(spec: FlowSpec, stage_ids: Collection[str]) -> set[uuid.UUID]:
    """The agents those stages have work done by, on their own or per item."""
    bodies = [s.agent or s.for_each for s in spec.stages if s.id in stage_ids]
    return {body.agent_id for body in bodies if body is not None}


async def rejection_ends_account(
    db: AsyncSession, approval: m.ApprovalRequest, member_id: uuid.UUID | None
) -> bool:
    """Whether `member_id` rejecting this card takes the account of the member
    who started the flow away from it: a rejection has a reason, and one that
    sends the run back takes it from the whole flow, work beside the round
    included (`flow_engine._go_back`). Only where an agent with work ahead may
    use it: a trigger's flow has its creator's account only when they agreed,
    and only for the trigger's agent."""
    ref = _stage_of(approval)
    if ref is None:
        return False
    flow_run_id, stage_id = ref
    run = await db.get(m.FlowRun, flow_run_id)
    if run is None or run.status != "running" or run.started_by is None:
        return False
    if (run.context or {}).get(FLOW_WITHHELD_KEY) or not words_withhold_account(run, member_id):
        return False
    version = await db.get(m.FlowVersion, run.flow_version_id)
    try:
        spec = parse_flow_spec(version.spec) if version is not None else None
    except FlowSpecError:
        return False
    stage = next((s for s in spec.stages if s.id == stage_id), None) if spec else None
    if spec is None or stage is None or not repeats(stage, "rejected", run):
        return False
    for agent_id in _agents_of(spec, stages_still_to_run(run, spec, stage)):
        if await lent_account(db, _stage_run(run, agent_id)) is not None:
            return True
    return False


async def _fail_unparseable(
    db: AsyncSession, flow_run_id: uuid.UUID, stage_id: str, error: str
) -> None:
    """The stored spec no longer parses, so the engine cannot settle by it:
    the stage fails and, with nothing left to advance the run, so does the
    run; the work its other stages still have open is withdrawn."""
    locked = await db.get(m.FlowRun, flow_run_id, with_for_update=True, populate_existing=True)
    if (
        locked is not None
        and locked.status == "running"
        and stage_state(locked, stage_id).get("status") == "waiting"
    ):
        set_stage(locked, stage_id, status="failed", error=error)
        await end_run_without_spec(db, locked, "failed")


async def _record(
    db: AsyncSession,
    flow_run_id: uuid.UUID,
    stage_id: str,
    outcome: str,
    error: str | None = None,
    *,
    expect: dict[str, str] | None = None,
    reason: str | None = None,
    reason_source: str | None = None,
    decided_by: uuid.UUID | None = None,
    private_words: bool = False,
    repeatable: bool = True,
) -> None:
    try:
        await record_outcome(
            db,
            flow_run_id=flow_run_id,
            stage_id=stage_id,
            outcome=outcome,
            error=error,
            reason=reason,
            reason_source=reason_source,
            decided_by=decided_by,
            private_words=private_words,
            repeatable=repeatable,
            expect=expect,
        )
    except FlowSpecError as exc:
        await _fail_unparseable(db, flow_run_id, stage_id, f"The flow's spec is invalid: {exc}")


async def record_decision(db: AsyncSession, approval: m.ApprovalRequest) -> None:
    """Settle the stage `approval` was raised for from how it was decided:
    approved is `approved`, rejected and expired are `rejected`. A card still
    pending, not a flow stage's card, or no longer the card its stage waits
    for is left alone; a stage already settled stays as it is. Flushes only."""
    if approval.action_type != FLOW_APPROVAL:
        return
    ref = _stage_of(approval)
    outcome = _OUTCOME.get(approval.status)
    if ref is None or outcome is None:
        return
    flow_run_id, stage_id = ref
    run = await db.get(m.FlowRun, flow_run_id, populate_existing=True)
    if run is None or stage_state(run, stage_id).get("approval_id") != str(approval.id):
        return
    # Checked again under the run's lock: the stage may have been sent back
    # for another round (and wait for a new card) meanwhile.
    decided = approval.status != "expired"
    await _record(
        db,
        flow_run_id,
        stage_id,
        outcome,
        expect={"approval_id": str(approval.id)},
        # Only a person's answer has a reason and may send the run back: a card
        # that ran out of time settles `rejected` the normal way.
        reason=approval.reason if decided else None,
        reason_source="approval",
        decided_by=approval.decided_by if decided else None,
        private_words=PRIVATE_WORDS_KEY in (approval.payload or {}),
        repeatable=decided,
    )


def after_commit_record(db: AsyncSession, approval: m.ApprovalRequest) -> None:
    """Record `approval`'s answer on its stage once `db`'s transaction
    commits, in a session of its own (`schedule_decided`): the deciding
    transaction must not take the flow run's lock, nor settle a flow it may
    still roll back. A released savepoint is not the commit, and one rolled
    back takes the decisions made in it along (`db.savepoints`).

    Both listeners are removed once one of them settled it, so a long-lived
    session does not collect a pair per card it decided."""
    tenant_id, approval_id = approval.tenant_id, approval.id
    sync = db.sync_session
    scope = sync.get_nested_transaction()
    done = False

    def _detach() -> None:
        event.remove(sync, "after_commit", _after_commit)
        event.remove(sync, "after_soft_rollback", _after_rollback)

    def _finish() -> None:
        nonlocal done
        done = True
        try:
            # Not now: a listener removed while its event is being dispatched
            # breaks the dispatch ("deque mutated during iteration").
            asyncio.get_running_loop().call_soon(_detach)
        except RuntimeError:
            pass  # no running event loop: they stay, as no-ops

    def _after_commit(session: Any) -> None:
        if done or session.in_nested_transaction():
            return
        _finish()
        try:
            schedule_decided(tenant_id, approval_id)
        except RuntimeError:
            # No running event loop (a synchronous commit): the sweep records it.
            logger.warning("flow approval %s: could not schedule its recording", approval_id)

    def _after_rollback(_session: Any, previous: Any) -> None:
        if not done and staged_inside(scope, rolled_back_by(previous)):
            _finish()  # the decision never happened

    event.listen(sync, "after_commit", _after_commit)
    event.listen(sync, "after_soft_rollback", _after_rollback)


# ------------------------------------------------------------- background

#: Recordings in flight. The event loop holds tasks only weakly; this set
#: keeps them alive until they finish.
_pending: set[asyncio.Task[None]] = set()


def _spawn(coro: Any) -> None:
    task = asyncio.get_running_loop().create_task(coro)
    _pending.add(task)
    task.add_done_callback(_pending.discard)


async def _record_in_own_session(tenant_id: uuid.UUID, approval_id: uuid.UUID) -> None:
    from oc8.db.session import tenant_session

    try:
        async with tenant_session(tenant_id) as db:
            approval = await db.get(m.ApprovalRequest, approval_id)
            if approval is not None:
                await record_decision(db, approval)
    except Exception:
        # Housekeeping records it on its next pass.
        logger.warning("flow: recording approval %s failed", approval_id, exc_info=True)


def schedule_decided(tenant_id: uuid.UUID, approval_id: uuid.UUID) -> None:
    """Record a decided or expired flow card's answer in the background, in a
    session of its own."""
    _spawn(_record_in_own_session(tenant_id, approval_id))


async def wait_idle() -> None:
    """Wait until every recording in flight, and every agent stage start or
    record a recording fired in turn, has finished. For tests and orderly
    shutdown."""
    from oc8.collab import flow_agent_stage

    while _pending:
        await asyncio.gather(*list(_pending), return_exceptions=True)
    await flow_agent_stage.wait_idle()


# ------------------------------------------------------------ housekeeping


async def expire_due_flow_approvals(db: AsyncSession) -> None:
    """Expire this tenant's pending flow cards past their `expires_at`
    through `expire_approval`, which asks for each stage to be recorded as
    `rejected` once the expiry commits. Commits after each card; a card
    another transaction holds is left for the next pass."""
    from oc8.approvals.service import expire_approval

    rows = (
        await db.execute(
            select(m.ApprovalRequest.id, m.ApprovalRequest.tenant_id).where(
                m.ApprovalRequest.action_type == FLOW_APPROVAL,
                m.ApprovalRequest.status == "pending",
                m.ApprovalRequest.expires_at <= dt.datetime.now(dt.UTC),
            )
        )
    ).all()
    for approval_id, tenant_id in rows:
        try:
            approval = (
                await db.execute(
                    select(m.ApprovalRequest)
                    .where(m.ApprovalRequest.id == approval_id)
                    .with_for_update(skip_locked=True)
                    .execution_options(populate_existing=True)
                )
            ).scalar_one_or_none()
            if approval is not None:
                await expire_approval(db, approval)
            await db.commit()
        except Exception:
            logger.exception("flow approval %s: expiring failed", approval_id)
            await db.rollback()
        await _rebind(db, tenant_id)


async def withdraw_run_cards(
    db: AsyncSession, flow_run_id: uuid.UUID, *, stage_ids: Collection[str] | None = None
) -> None:
    """Expire every pending card of a flow run that is stopping (or, given
    `stage_ids`, of those stages, sent back for another round), through
    `expire_approval`. Its recording runs after commit and finds the run no
    longer running, or its stage waiting for another card, so it records
    nothing. Flushes only."""
    from oc8.approvals.service import expire_approval

    query = select(m.ApprovalRequest).where(
        m.ApprovalRequest.action_type == FLOW_APPROVAL,
        m.ApprovalRequest.status == "pending",
        m.ApprovalRequest.payload["flow_run_id"].astext == str(flow_run_id),
    )
    if stage_ids is not None:
        query = query.where(m.ApprovalRequest.payload["stage_id"].astext.in_(list(stage_ids)))
    cards = (
        (await db.execute(query.with_for_update().execution_options(populate_existing=True)))
        .scalars()
        .all()
    )
    for card in cards:
        await expire_approval(db, card)


async def sweep_flow_approval_stages(db: AsyncSession) -> None:
    """Record approval stages of this tenant's running flows whose card was
    decided or expired with nobody recording it, and fail a stage whose card
    vanished. Commits after each stage; one stage's failure does not stop the
    others."""
    rows = (
        await db.execute(
            select(m.FlowRun.id, m.FlowRun.tenant_id, m.FlowRun.context).where(
                m.FlowRun.status == "running"
            )
        )
    ).all()
    due: list[tuple[uuid.UUID, uuid.UUID, str, str]] = []
    for flow_run_id, tenant_id, context in rows:
        stages = (context or {}).get("stages") or {}
        for stage_id, state in stages.items():
            if not isinstance(state, dict) or state.get("kind") != "approval":
                continue
            if state.get("status") != "waiting" or not state.get("approval_id"):
                continue
            due.append((flow_run_id, tenant_id, stage_id, str(state["approval_id"])))
    for flow_run_id, tenant_id, stage_id, approval_id in due:
        try:
            approval = await db.get(
                m.ApprovalRequest, uuid.UUID(approval_id), populate_existing=True
            )
            if approval is None:
                await _record(
                    db,
                    flow_run_id,
                    stage_id,
                    "failed",
                    CARD_GONE,
                    expect={"approval_id": approval_id},
                    repeatable=False,
                )
            elif approval.status in _OUTCOME:
                await record_decision(db, approval)
            else:
                continue
            await db.commit()
        except Exception:
            logger.exception("flow run %s: sweeping stage %s failed", flow_run_id, stage_id)
            await db.rollback()
        await _rebind(db, tenant_id)


async def _each_tenant(name: str, sweep: Any) -> None:
    from oc8.db.session import tenant_session
    from oc8.triggers.scheduler import list_runnable_tenant_ids

    for tenant_id in await list_runnable_tenant_ids():
        try:
            async with tenant_session(tenant_id) as db:
                await sweep(db)
        except Exception:
            logger.warning("flow: %s failed for tenant %s", name, tenant_id, exc_info=True)


async def expire_all_due_flow_approvals() -> None:
    """`expire_due_flow_approvals` in every tenant that may run. One tick of
    the run worker's housekeeping."""
    await _each_tenant("approval expiry", expire_due_flow_approvals)


async def sweep_all_flow_approval_stages() -> None:
    """`sweep_flow_approval_stages` in every tenant that may run. One tick of
    the run worker's housekeeping."""
    await _each_tenant("approval stage sweep", sweep_flow_approval_stages)


__all__ = [
    "CARD_GONE",
    "FLOW_APPROVAL",
    "after_commit_record",
    "expire_all_due_flow_approvals",
    "expire_due_flow_approvals",
    "fire_approval_stage",
    "record_decision",
    "schedule_decided",
    "sweep_all_flow_approval_stages",
    "sweep_flow_approval_stages",
    "wait_idle",
    "withdraw_run_cards",
]

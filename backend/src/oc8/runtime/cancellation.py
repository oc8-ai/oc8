"""Recording an operator's request to stop a run (§7.2), and asking at a step
boundary whether the run must stop.

Shared by the admin `POST /runs/{id}/cancel` (`run:control`) and the chat's
`POST /runs/{id}/stop` (the run's own authority, `oc8.runtime.run_inputs`):
two doors, one cancel. Each door decides WHO may stop; this decides nothing
about that and only writes the signal.

`run_stop` is the other side: the probe a container run's `/step` and the MCP
gateway's `tools/call` both ask before letting the run act again, so the order
of the checks and the kinds they record cannot drift between the two doors.
"""

from __future__ import annotations

import datetime as dt
import logging
import uuid
from collections.abc import Iterable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Final

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m
from oc8.audit.chain import append_event
from oc8.runtime.run_inputs import (
    OWNERSHIP_CHANGED_KIND,
    OWNERSHIP_CHANGED_OUTPUT,
    steering_went_stale,
)
from oc8.tenants.activity import TENANT_INACTIVE_KIND, TENANT_INACTIVE_OUTPUT, tenant_may_run

if TYPE_CHECKING:
    from oc8.auth.principal import Principal

#: The cancellation_kind of a run stopped because its agent was deleted
#: (archived): written by `oc8.agents.retire`, and found by the probes below
#: when a run started at the moment of deletion has no row.
AGENT_ARCHIVED: Final = "agent_archived"
#: What a run stopped because its agent was archived reports as its output.
AGENT_ARCHIVED_OUTPUT: Final = "Cancelled: the agent was deleted"


async def record_operator_cancel(
    db: AsyncSession,
    *,
    run: m.AgentRun,
    principal: Principal | None,
    actor_id: uuid.UUID | None,
    resource_extra: dict[str, Any] | None = None,
    cancellation_kind: str = "operator_interrupted",
    actor_type: str = "operator",
    force: bool = False,
) -> None:
    """Record the cancel on an UNLOCKED row. NEVER write agent_run here: a
    running executor holds that row's lock for the whole run, so a write would
    block until the run ends. The executor is the sole agent_run.state mutator
    and honors this row -- skipping a queued run before start, or stopping a
    running run at its next step boundary. Idempotent: a second cancel adds no
    row, and the first cancel keeps its kind. `cancellation_kind` names who
    asked when it was not an operator stopping this one run (`AGENT_ARCHIVED`);
    `actor_type` is "system" when no person asked at all (the temporary-chat
    purge), so the audit names no operator.
    The caller has already refused a terminal run and commits.

    A parked run is the exception: no executor holds it and nothing would
    ever loop it to a step boundary, so it is woken here -- one parked on an
    approval (`_wake_parked_run`) and one waiting for input
    (`wake_input_wait`, its questions closed: a person who stops the run will
    not be answering them) -- and the before-start check then ends it.

    `force` (`Stopp erzwingen`, the same permission as the stop): the row says
    so, and the executor that owns the run -- on whichever replica -- aborts
    the call in flight within about a second (`oc8.runtime.executor`,
    `_force_watch`). A run nothing owns any more is closed here at once
    (`close_ownerless_forced_run`). A second cancel keeps the row and may
    only add the force, never take it back."""
    existing = (
        await db.execute(select(m.RunCancellation).where(m.RunCancellation.run_id == run.id))
    ).scalar_one_or_none()
    if existing is None:
        db.add(
            m.RunCancellation(
                tenant_id=run.tenant_id,
                run_id=run.id,
                requested_at=dt.datetime.now(tz=dt.UTC),
                cancellation_kind=cancellation_kind,
                force=force,
            )
        )
    elif force and not existing.force:
        existing.force = True

    await append_event(
        db,
        tenant_id=run.tenant_id,
        actor_type=actor_type,
        actor_id=actor_id,
        category="run",
        action="run.cancel",
        resource={
            "run_id": str(run.id),
            "was_state": run.state,
            **({"force": True} if force else {}),
            **(resource_extra or {}),
        },
        decision="allow",
        principal=principal,
    )
    await _wake_parked_run(db, run)
    await wake_input_wait(db, run)
    if force:
        await db.flush()
        await close_ownerless_forced_run(db, run)


logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class StopRequest:
    """A stop asked of a run that has not ended yet (`Wird gestoppt …`): when,
    and whether it was forced. The run_cancellation row is the source of
    truth, so a reload or another viewer sees the stop on its way too."""

    requested_at: dt.datetime
    force: bool


def stop_fields(request: StopRequest | None) -> dict[str, Any]:
    """`stop_requested_at` / `force_requested` of a run DTO."""
    if request is None:
        return {"stop_requested_at": None, "force_requested": False}
    return {
        "stop_requested_at": request.requested_at.isoformat(),
        "force_requested": request.force,
    }


async def stop_requests(
    db: AsyncSession, run_ids: Iterable[uuid.UUID]
) -> dict[uuid.UUID, StopRequest]:
    """The stop asked of each of `run_ids` that has one, in one query."""
    ids = list(set(run_ids))
    if not ids:
        return {}
    rows = await db.execute(
        select(
            m.RunCancellation.run_id, m.RunCancellation.requested_at, m.RunCancellation.force
        ).where(m.RunCancellation.run_id.in_(ids))
    )
    return {
        run_id: StopRequest(requested_at=at, force=bool(force)) for run_id, at, force in rows.all()
    }


#: The holds a run parks on and is resumed from. A `decision` card carries a
#: run id too, but its run never waited for it.
PARKING_ACTIONS: Final = ("tool_send", "direct_access")


async def _parking_cards(
    db: AsyncSession, run: m.AgentRun, *, skip_locked: bool = False
) -> list[m.ApprovalRequest]:
    """The task's open parking cards, locked (read where approvals are read
    for a run, with no person in it: `approval_resume`)."""
    from oc8.runtime.approval_resume import open_parking_cards

    if run.task_id is None:
        return []
    return await open_parking_cards(
        db, task_id=run.task_id, actions=PARKING_ACTIONS, skip_locked=skip_locked
    )


async def _expire_cards_of(
    db: AsyncSession, run: m.AgentRun, cards: list[m.ApprovalRequest]
) -> None:
    """Expire those of `cards` that `run` raised; another run's stay open."""
    from oc8.approvals.service import expire_approval
    from oc8.runtime.approval_resume import run_of_approval

    for approval in cards:
        raiser = await run_of_approval(db, approval)
        if raiser is not None and raiser.id == run.id:
            await expire_approval(db, approval)


async def release_parked_run(db: AsyncSession, run: m.AgentRun) -> None:
    """At the park itself: a run that has a cancel recorded expires the cards
    it is parking on and goes back to queued, so the worker's before-start
    check ends it. `run` was just moved to waiting for approval in this
    session, so its row is ours: a card an Approve is deciding right now is
    skipped rather than waited for (the Approve waits on the run -- a
    deadlock), and that Approve then finds the run queued and leaves it to
    the cancel. The caller publishes the run after commit."""
    from oc8.runtime.repository import RunRepository
    from oc8.runtime.states import RunState

    cards = await _parking_cards(db, run, skip_locked=True)
    await _expire_cards_of(db, run, cards)
    await RunRepository(db).transition(run, RunState.QUEUED)
    await db.flush()


#: How long a Stop waits on a card or a run another writer holds before it
#: leaves the wake to the run itself (its next step, or its park).
_WAKE_LOCK_TIMEOUT: Final = "3s"


async def _wake_parked_run(db: AsyncSession, run: m.AgentRun) -> None:
    """Close the cards a parked run waits on and re-queue it, so the worker's
    before-start check honours the cancel just recorded. Left parked, the run
    waited for a decision nobody had a reason to make any more -- and in a
    chat's second turn, one nobody could make (E2E F6).

    A compare-and-set, in a savepoint: the cards are locked first (the
    Approve's order, approvals/service.py `decide`), then the run moves to
    queued only if it is still waiting for approval -- a run an Approve
    already resumed is left alone. A wait that runs out, or any error, rolls
    back only the wake: the cancel row the caller wrote still commits, and a
    run that is not parked honours it at its next step or at its park
    (executor.py, `release_parked_run`)."""
    # Deferred: the approvals service and the run queue reach the engine,
    # which reaches this module.
    from sqlalchemy import text as sql_text
    from sqlalchemy.exc import DBAPIError

    from oc8.realtime.emit import publish_after_commit
    from oc8.runtime.intake import publish_run
    from oc8.runtime.repository import RunRepository
    from oc8.runtime.states import RunState

    fresh = await db.get(m.AgentRun, run.id, populate_existing=True)
    if fresh is None or fresh.state != RunState.WAITING_FOR_APPROVAL.value:
        return
    previous = (await db.execute(sql_text("SELECT current_setting('lock_timeout')"))).scalar_one()
    woke = False
    try:
        async with db.begin_nested():
            await db.execute(
                sql_text("SELECT set_config('lock_timeout', :t, true)"),
                {"t": _WAKE_LOCK_TIMEOUT},
            )
            pending = await _parking_cards(db, fresh)
            woke = await RunRepository(db).transition_if(
                fresh, RunState.WAITING_FOR_APPROVAL, RunState.QUEUED
            )
            if woke:
                await _expire_cards_of(db, fresh, pending)
            await db.flush()
    except DBAPIError:
        logger.warning(
            "run %s: could not wake it for its cancel now; it ends at its next step or park",
            run.id,
            exc_info=True,
        )
        woke = False
    finally:
        await db.execute(
            sql_text("SELECT set_config('lock_timeout', :t, true)"), {"t": str(previous)}
        )
    if not woke:
        return
    run_id, tenant_id = fresh.id, fresh.tenant_id

    async def _publish() -> None:
        await publish_run(run_id=run_id, tenant_id=tenant_id)

    publish_after_commit(db, _publish)


#: What the question a cancelled run was waiting on is closed with.
INPUT_WAIT_CANCELLED_ANSWER: Final = "Cancelled: nobody will answer this question any more"


async def wake_input_wait(db: AsyncSession, run: m.AgentRun) -> bool:
    """For a run nobody will answer (a stopped run, a skipped batch row): close
    the questions it waits on and re-queue it, so the worker's before-start
    check honours the cancel already recorded and ends it.

    The same pattern as `_wake_parked_run`: in a savepoint, with a lock
    timeout, the questions locked first (/answer's order), then the run moved
    WAITING_FOR_INPUT -> QUEUED only if it still is waiting. True when woken;
    False when the run was not waiting, or a writer held it too long (the
    cancel row still commits). The caller commits; the run is published after
    that."""
    from sqlalchemy import text as sql_text
    from sqlalchemy.exc import DBAPIError

    from oc8.realtime.emit import publish_after_commit
    from oc8.runtime.intake import publish_run
    from oc8.runtime.repository import RunRepository
    from oc8.runtime.states import RunState

    fresh = await db.get(m.AgentRun, run.id, populate_existing=True)
    if fresh is None or fresh.state != RunState.WAITING_FOR_INPUT.value:
        return False
    previous = (await db.execute(sql_text("SELECT current_setting('lock_timeout')"))).scalar_one()
    woke = False
    try:
        async with db.begin_nested():
            await db.execute(
                sql_text("SELECT set_config('lock_timeout', :t, true)"),
                {"t": _WAKE_LOCK_TIMEOUT},
            )
            open_rows = (
                (
                    await db.execute(
                        select(m.Clarification)
                        .where(m.Clarification.run_id == fresh.id, m.Clarification.status == "open")
                        .execution_options(populate_existing=True)
                        .with_for_update()
                    )
                )
                .scalars()
                .all()
            )
            woke = await RunRepository(db).transition_if(
                fresh, RunState.WAITING_FOR_INPUT, RunState.QUEUED
            )
            if woke:
                for clar in open_rows:
                    clar.answer = INPUT_WAIT_CANCELLED_ANSWER
                    clar.status = "answered"
                from oc8.notifications.events import on_clarifications_answered

                await on_clarifications_answered(db, fresh.tenant_id, [c.id for c in open_rows])
                ctx = dict(fresh.context or {})
                ctx.pop("pending_question", None)
                ctx.pop("pending_questions", None)
                fresh.context = ctx
            await db.flush()
    except DBAPIError:
        logger.warning(
            "run %s: could not close its questions for the cancel now", run.id, exc_info=True
        )
        woke = False
    finally:
        await db.execute(
            sql_text("SELECT set_config('lock_timeout', :t, true)"), {"t": str(previous)}
        )
    if not woke:
        return False
    run_id, tenant_id = fresh.id, fresh.tenant_id

    async def _publish() -> None:
        await publish_run(run_id=run_id, tenant_id=tenant_id)

    publish_after_commit(db, _publish)
    return True


#: What an operator's cancel tells the run (and the model, through the gateway).
OPERATOR_CANCEL_OUTPUT: Final = "Run cancelled by operator."


@dataclass(frozen=True)
class RunStop:
    """Why a run must not take another step."""

    #: The cancellation kind the run ends with.
    kind: str
    #: The sentence the run (and the model) is given.
    reason: str
    #: The kind the executor can only learn from the run context: the activity
    #: gate and an ownership change leave no run_cancellation row, so the
    #: caller writes this as `cancellation_kind` on the run context. None for
    #: an operator's cancel, whose row already says so.
    recorded_kind: str | None

    @property
    def context_patch(self) -> dict[str, Any]:
        """What the caller merges into the run context; empty for an operator."""
        return {"cancellation_kind": self.recorded_kind} if self.recorded_kind else {}


async def run_stop(db: AsyncSession, run: m.AgentRun) -> RunStop | None:
    """The per-step cancel probe (§7.2) for a run driven from outside the
    in-process engine, or None when it may go on. In this order, the same as
    the executor's `_cancel_check`:

    1. an operator's run_cancellation row -- an operator cancel always wins;
    2. the run's agent was archived (`agent_archived`), also without a row;
    3. the tenant activity gate (`tenant_inactive`);
    4. the run came to act through someone else's account after it received
       a person's words (`steering_went_stale`, `ownership_changed`).

    Reads only: the caller records `RunStop.context_patch` and commits."""
    operator_kind = (
        await db.execute(
            select(m.RunCancellation.cancellation_kind).where(m.RunCancellation.run_id == run.id)
        )
    ).scalar_one_or_none()
    if operator_kind is not None:
        reason = (
            AGENT_ARCHIVED_OUTPUT if operator_kind == AGENT_ARCHIVED else OPERATOR_CANCEL_OUTPUT
        )
        return RunStop(kind=operator_kind, reason=reason, recorded_kind=None)
    if await agent_archived(db, run.agent_id):
        return RunStop(
            kind=AGENT_ARCHIVED, reason=AGENT_ARCHIVED_OUTPUT, recorded_kind=AGENT_ARCHIVED
        )
    if not await tenant_may_run(run.tenant_id):
        return RunStop(
            kind=TENANT_INACTIVE_KIND,
            reason=TENANT_INACTIVE_OUTPUT,
            recorded_kind=TENANT_INACTIVE_KIND,
        )
    if await steering_went_stale(db, run):
        return RunStop(
            kind=OWNERSHIP_CHANGED_KIND,
            reason=OWNERSHIP_CHANGED_OUTPUT,
            recorded_kind=OWNERSHIP_CHANGED_KIND,
        )
    return None


async def agent_archived(db: AsyncSession, agent_id: uuid.UUID) -> bool:
    """Whether the run's agent has been archived (or is gone) since the run
    started. A fresh column read, not the session's loaded row, so a running
    run's long transaction sees a deletion committed under READ COMMITTED."""
    deleted_at = (
        await db.execute(select(m.Agent.deleted_at).where(m.Agent.id == agent_id))
    ).one_or_none()
    return deleted_at is None or deleted_at[0] is not None


#: What a forced stop says on the run, where a plain stop says
#: `OPERATOR_CANCEL_OUTPUT`: the run did not reach a step boundary, so what
#: was in flight was cut off and never got its result.
FORCE_STOP_OUTPUT: Final = (
    "Run stopped at once by operator: the call in progress was aborted and has no result."
)

#: How long a running run's heartbeat (`oc8.runtime.reconcile.heartbeat`,
#: every 30 s) may be silent before a forced stop takes it for a run nothing
#: executes any more and closes it itself. Three missed beats: far shorter
#: than the reconciler's `ABANDONED_AFTER`, because here a person asked for
#: the run to end -- a live owner that is merely slow to report loses a run
#: it was told to stop anyway, and its own end then finds the run closed and
#: leaves it (`RunRepository.transition`).
FORCE_OWNERLESS_AFTER: Final = dt.timedelta(seconds=90)


#: The audit action written when a forced stop closes a run nothing owns.
CLOSED_OWNERLESS_ACTION: Final = "run.force_stop.closed_ownerless"


async def close_ownerless_forced_run(
    db: AsyncSession, run: m.AgentRun, *, now: dt.datetime | None = None
) -> bool:
    """End a force-stopped run here when nothing owns it any more; True when
    closed. The caller has recorded the forced cancel and commits.

    Who owns a run is read from the run row itself, never from this process
    (a run may be executing on any replica):

    - its row is LOCKED: an executor is in the middle of it -- the in-process
      engine holds the row for the whole run. That owner aborts the call in
      flight itself (`executor._force_watch`); nothing is done here.
    - it is `running` and its heartbeat is fresh: a container runtime's
      executor beats for it, and aborts it the same way.
    - it is `running` with a heartbeat silent for `FORCE_OWNERLESS_AFTER`, or
      `queued` (a run woken from a park, or one whose in-process owner died
      and whose transaction was rolled back): nobody is running it, so it is
      closed here -- `interrupted`, the force's reason on it, its queued
      inputs cancelled, its agent freed -- the way the reconciler closes an
      abandoned run. A delivery that arrives later finds it ended and leaves.

    The row is taken with SKIP LOCKED, never waited for, so a Stop never
    hangs on the run it is stopping."""
    from oc8.runtime.states import TERMINAL, RunState

    row = (
        await db.execute(
            select(m.AgentRun)
            .where(m.AgentRun.id == run.id)
            .with_for_update(skip_locked=True)
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    if row is None:
        return False
    state = RunState(row.state)
    if state in TERMINAL or state not in (RunState.QUEUED, RunState.RUNNING):
        return False
    cutoff = (now or dt.datetime.now(tz=dt.UTC)) - FORCE_OWNERLESS_AFTER
    if state is RunState.RUNNING and row.updated_at >= cutoff:
        return False
    await _close_forced(db, row)
    # No executor ended it, so nothing else records who did: the system.
    from oc8.audit.chain import append_event

    await append_event(
        db,
        tenant_id=row.tenant_id,
        actor_type="system",
        actor_id=None,
        category="run",
        action=CLOSED_OWNERLESS_ACTION,
        resource={"run_id": str(row.id), "agent_id": str(row.agent_id), "state": state.value},
        decision="allow",
        reason="A forced stop found no executor owning the run and closed it.",
    )
    logger.warning("run %s: force-stopped with no owner left, closed here", row.id)
    return True


#: How long `close_forced_run` waits for the run's row.
_CLOSE_LOCK_TIMEOUT: Final = "10s"


async def close_forced_run(
    db: AsyncSession, run_id: uuid.UUID, *, extra: dict[str, Any] | None = None
) -> bool:
    """End a force-stopped run from a session of the caller's own, waiting for
    its row: the executor whose runtime call would not unwind after the force
    (`executor._until_forced`) abandoned the run's own session and closes the
    run here instead. True when closed; False when it had already ended, or
    its row stayed held past `_CLOSE_LOCK_TIMEOUT` (the old transaction not
    yet gone): the force sweep (`reconcile.close_force_stopped_runs`) closes
    it then."""
    from sqlalchemy import text as sql_text
    from sqlalchemy.exc import DBAPIError

    from oc8.runtime.states import TERMINAL, RunState

    # Restored afterwards to what the transaction had, not to '0' (no
    # timeout at all), which is what a plain reset would leave behind.
    previous = (await db.execute(sql_text("SELECT current_setting('lock_timeout')"))).scalar_one()
    try:
        async with db.begin_nested():
            await db.execute(
                sql_text("SELECT set_config('lock_timeout', :t, true)"),
                {"t": _CLOSE_LOCK_TIMEOUT},
            )
            row = (
                await db.execute(
                    select(m.AgentRun)
                    .where(m.AgentRun.id == run_id)
                    .with_for_update()
                    .execution_options(populate_existing=True)
                )
            ).scalar_one_or_none()
    except DBAPIError:
        logger.warning(
            "run %s: its row is still held; the force sweep closes it", run_id, exc_info=True
        )
        return False
    await db.execute(
        sql_text("SELECT set_config('lock_timeout', :t, true)"), {"t": str(previous)}
    )
    if row is None or RunState(row.state) in TERMINAL:
        return False
    await _close_forced(db, row, extra=extra)
    return True


async def _close_forced(
    db: AsyncSession, row: m.AgentRun, *, extra: dict[str, Any] | None = None
) -> None:
    """The writes that end a force-stopped run nobody else ends: `row` is
    locked by the caller, who commits."""
    from oc8.agent.rehearsal import REHEARSAL_SOURCE
    from oc8.chat.carry_over import end_queued_inputs
    from oc8.observability import record_run_outcome
    from oc8.runtime.repository import RunRepository
    from oc8.runtime.run_context import merge_context
    from oc8.runtime.run_inputs import lock_run_inputs
    from oc8.runtime.states import RunState

    kind = (
        await db.execute(
            select(m.RunCancellation.cancellation_kind).where(m.RunCancellation.run_id == row.id)
        )
    ).scalar_one_or_none() or "operator_interrupted"
    await merge_context(
        db,
        row,
        {
            "cancellation_kind": kind,
            "output": FORCE_STOP_OUTPUT,
            "forced": True,
            **(extra or {}),
        },
    )
    if row.source != REHEARSAL_SOURCE:
        # A rehearsal never set its agent running (`leave_status_alone`).
        await _free_agent_nobody_works_for(db, row)
    # No input arrives until this commits; stop means stop, so what was
    # queued for after this run is cancelled with it.
    await lock_run_inputs(db, tenant_id=row.tenant_id, run_id=row.id)
    await end_queued_inputs(db, run=row, carry_over=False)
    await RunRepository(db).transition(row, RunState.INTERRUPTED)
    record_run_outcome(RunState.INTERRUPTED.value)


async def _free_agent_nobody_works_for(db: AsyncSession, run: m.AgentRun) -> None:
    """Set the run's agent idle if it reads `running` and nothing else is
    running for it: no other run of it is `running`, and no executor holds
    its run slot (an in-process run holds it for its whole run). A pause is
    never overwritten. Announced once this commits."""
    from functools import partial

    from sqlalchemy import func, update

    from oc8.realtime.emit import publish_after_commit, publish_agent_status
    from oc8.runtime.agent_status import slot_key
    from oc8.runtime.states import RunState

    other_running = (
        await db.execute(
            select(m.AgentRun.id)
            .where(
                m.AgentRun.agent_id == run.agent_id,
                m.AgentRun.id != run.id,
                m.AgentRun.state == RunState.RUNNING.value,
            )
            .limit(1)
        )
    ).scalar_one_or_none()
    if other_running is not None:
        return
    slot_free = (
        await db.execute(
            select(func.pg_try_advisory_xact_lock(func.hashtextextended(slot_key(run.agent_id), 0)))
        )
    ).scalar_one()
    if not slot_free:
        return
    freed = (
        await db.execute(
            update(m.Agent)
            .where(
                m.Agent.id == run.agent_id,
                m.Agent.status == "running",
                m.Agent.pause_reason.is_(None),
            )
            .values(status="idle")
            .returning(m.Agent.id)
            .execution_options(synchronize_session=False)
        )
    ).first()
    if freed is None:
        return
    agent = await db.get(m.Agent, run.agent_id, populate_existing=True)
    if agent is not None:
        publish_after_commit(db, partial(publish_agent_status, agent))

"""Drive a queued AgentRun through the resolved runtime and persist the
outcome. Runs outside any HTTP request, so it binds the tenant explicitly."""

from __future__ import annotations

import asyncio
import contextlib
import datetime as dt
import logging
import uuid
from collections.abc import Awaitable, Mapping
from dataclasses import dataclass
from typing import Any, Final, NamedTuple, cast

from sqlalchemy import event, func, select
from sqlalchemy import text as sql_text
from sqlalchemy.engine import Engine
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session, aliased
from sqlalchemy.pool import Pool

from oc8 import models as m
from oc8.agent.engine import RunResult
from oc8.agent.harness.wrap_up import fallback_terms, person_language
from oc8.agent.preamble import Resume
from oc8.agent.rehearsal import (
    REHEARSAL_SOURCE,
    is_rehearsal,
    names_batch_row,
    rehearsed_batch,
)
from oc8.agents.pause import (
    AGENT_PAUSED,
    AGENT_PAUSED_OUTPUT,
    is_paused,
    starts_automatically,
)
from oc8.agents.versioning import resolve_version, resolved_payload
from oc8.approvals.changed_system import note_unmade_calls
from oc8.approvals.repo import DIRECT_ACCESS_ACTION
from oc8.authz.pdp import frame_allows_key
from oc8.batches.context import BATCH_SOURCE
from oc8.channels.registry import reaches_one_person
from oc8.chat.digest import build_work_digest
from oc8.chat.replay import chat_replay_of
from oc8.chat.temporary import TEMPORARY_CHAT_KEY, is_temporary_run
from oc8.collab.flow_context import flow_tree_keys
from oc8.connections.acting import (
    ACTING_PERSON_WITHHELD,
    NO_ACTING_PERSON,
    ActingPerson,
    carried_person,
    resolve_acting_person,
)
from oc8.connections.login import login_chosen
from oc8.connections.tool_connection import (
    connection_for_context,
    handed_on,
    note_connected,
    tool_connections,
    unconsolidated_connection,
)
from oc8.data_rights.asker import member_asker, record_text_author
from oc8.data_rights.touched import hand_up, inherit_areas
from oc8.db.session import tenant_session
from oc8.modelrouter.router import (
    LOCAL_MODEL_NEEDED,
    LOCAL_MODEL_NEEDED_DE,
    ClassificationViolation,
)
from oc8.observability import get_tracer, record_run_outcome
from oc8.realtime.emit import (
    keep_off_the_feed,
    publish_agent_status,
    record_activity,
    works_for_run,
)
from oc8.records.registry import link_scope
from oc8.records.sources import without_sources, worded
from oc8.records.vetting import vet_answer_links
from oc8.runtime.adapter import RuntimeAdapter, runs_in_process
from oc8.runtime.agent_status import (
    RunningGuard,
    expected_status,
    leave_status_alone,
    mark_agent_running,
    remember_claimed_status,
    settle_agent_status,
    take_run_slot,
)
from oc8.runtime.busy import has_started, holds_run, is_conversation_key
from oc8.runtime.cancellation import (
    AGENT_ARCHIVED,
    AGENT_ARCHIVED_OUTPUT,
    FORCE_STOP_OUTPUT,
    agent_archived,
)
from oc8.runtime.chat_turn import CHAT_TURN_KEY, wake_context
from oc8.runtime.intake import publish_run
from oc8.runtime.internal_text import answer_only
from oc8.runtime.person import (
    FOR_MEMBER,
    FOR_PERSON,
    SEVERAL_PEOPLE,
    SOMEONE_ELSES_WORDS,
    WORDS_SINCE,
    is_withheld,
    named_member_sql,
    person_behind,
    run_columns,
)
from oc8.runtime.person_mark import marks_of, only_own_marks
from oc8.runtime.queue import RunMessage
from oc8.runtime.reconcile import ABANDONED_AFTER, heartbeat
from oc8.runtime.registry import resolve_runtime, runtime_supports_rehearsal
from oc8.runtime.repository import RunRepository
from oc8.runtime.run_context import LOCAL_MODEL_NEEDED_KEY, merge_context
from oc8.runtime.run_inputs import has_pending_run_inputs, lock_run_inputs
from oc8.runtime.states import TERMINAL, RunState
from oc8.runtime.workspace import sync_run_output
from oc8.tenants.activity import TENANT_INACTIVE_KIND, TENANT_INACTIVE_OUTPUT, tenant_may_run

logger = logging.getLogger(__name__)

_STATUS_TO_STATE: dict[str, RunState] = {
    "done": RunState.DONE,
    "failed": RunState.FAILED,
    "interrupted": RunState.INTERRUPTED,
    "waiting_for_approval": RunState.WAITING_FOR_APPROVAL,
    "budget_exceeded": RunState.WAITING_FOR_APPROVAL,
}


async def _cancellation_kind(db: AsyncSession, run_id: uuid.UUID) -> str | None:
    """The cancellation_kind of the run's run_cancellation row, or None if the
    run has not been cancelled. A light SELECT on the run_cancellation table --
    a row the executor's long transaction does NOT lock -- so it is safe to call
    inside that transaction and observes the cancel endpoint's committed insert
    under READ COMMITTED."""
    return (
        await db.execute(
            select(m.RunCancellation.cancellation_kind).where(m.RunCancellation.run_id == run_id)
        )
    ).scalar_one_or_none()


#: How often the executor of a run asks, while the runtime works, whether a
#: forced stop arrived. One small read of an unlocked row every two seconds
#: per run in flight: the price of `Stopp erzwingen` working from any replica.
FORCE_POLL_SECONDS: Final = 2.0
#: How long a forced stop waits for the run's database statement in flight to
#: end before it cuts it off anyway (`_until_forced`), and how often it looks.
FORCE_STATEMENT_WAIT_SECONDS: Final = 5.0
_FORCE_STATEMENT_STEP_SECONDS: Final = 0.025
#: How long the aborted call may take to unwind (its cleanup: MCP sessions, a
#: sandbox's teardown) before the run is ended without waiting for it.
FORCE_UNWIND_SECONDS: Final = 5.0

#: Where a connection counts the statements it is executing right now: the
#: key in the DBAPI connection's `info` (one session uses a connection at a
#: time, and a connection back in the pool has none in flight).
_IN_STATEMENT_KEY: Final = "oc8_statements_in_flight"
#: Where a session keeps the `info` of the connection its transaction holds
#: now (`_session_connection_info`), so the count read is always this
#: session's own -- also after a commit mid-run moved it to another one.
_SESSION_CONNECTION_KEY: Final = "oc8_connection_info"
#: Set on a run's session once a forced stop abandoned it (`_until_forced`),
#: to the executor's own task: from then on only that task may use the
#: session -- the call that would not unwind, and anything it started, is
#: refused (`_refuse_if_abandoned`).
_ABANDONED_KEY: Final = "oc8_abandoned_by_force"
#: How long an aborted call's cleanup is waited for at most -- a sandbox's
#: last output pass and workspace save included -- before the executor lets
#: it finish on its own (`_detach`) rather than hold the worker for ever.
FORCE_TEARDOWN_SECONDS: Final = 300.0
#: Calls let go of after `FORCE_TEARDOWN_SECONDS`: a strong reference until
#: they end, so they are neither collected mid-teardown nor reported as
#: destroyed while pending.
_DETACHED: set[asyncio.Future[Any]] = set()


def _detach(call: asyncio.Future[Any], run_id: uuid.UUID) -> None:
    """Let `call` finish on its own, held and its outcome logged."""
    _DETACHED.add(call)

    def _done(fut: asyncio.Future[Any]) -> None:
        _DETACHED.discard(fut)
        if not fut.cancelled() and fut.exception() is not None:
            logger.warning(
                "run %s: a detached call ended with an error", run_id, exc_info=fut.exception()
            )

    call.add_done_callback(_done)
    logger.warning(
        "run %s: the aborted call is still unwinding after %ss; letting it finish on its own",
        run_id,
        FORCE_TEARDOWN_SECONDS,
    )


def _abandoned_for_caller(session: Session) -> bool:
    """Whether `session` was abandoned by a forced stop and the caller is not
    the executor that kept it."""
    owner = session.info.get(_ABANDONED_KEY)
    if owner is None:
        return False
    try:
        current = asyncio.current_task()
    except RuntimeError:
        current = None
    return current is not owner


_ABANDONED_REFUSAL: Final = "this run was force-stopped; its session is closed to the call"


def _refuse_if_abandoned(session: Session, *_args: Any) -> None:
    if _abandoned_for_caller(session):
        raise RuntimeError(_ABANDONED_REFUSAL)


def _refuse_orm_execute(state: Any) -> None:
    _refuse_if_abandoned(state.session)


def _statement_started(conn: Any, *_args: Any) -> None:
    conn.info[_IN_STATEMENT_KEY] = conn.info.get(_IN_STATEMENT_KEY, 0) + 1


def _statement_ended(conn: Any, *_args: Any) -> None:
    conn.info[_IN_STATEMENT_KEY] = max(0, conn.info.get(_IN_STATEMENT_KEY, 0) - 1)


def _statement_failed(context: Any) -> None:
    conn = getattr(context, "connection", None)
    if conn is not None:
        _statement_ended(conn)


def _connection_checked_in(_dbapi_conn: Any, record: Any) -> None:
    record.info.pop(_IN_STATEMENT_KEY, None)


def _session_began(session: Session, _transaction: Any, connection: Any) -> None:
    if _abandoned_for_caller(session):
        # The connection is already the transaction's: made unusable, so a
        # second statement on it fails too rather than slipping through.
        connection.invalidate()
        raise RuntimeError(_ABANDONED_REFUSAL)
    session.info[_SESSION_CONNECTION_KEY] = connection.info


def _session_transaction_ended(session: Session, transaction: Any) -> None:
    if transaction.parent is None:
        session.info.pop(_SESSION_CONNECTION_KEY, None)


# Every engine and session, so the run's session is counted whatever engine
# it came from; two dictionary writes per statement.
event.listen(Engine, "before_cursor_execute", _statement_started)
event.listen(Engine, "after_cursor_execute", _statement_ended)
event.listen(Engine, "handle_error", _statement_failed)
event.listen(Pool, "checkin", _connection_checked_in)
event.listen(Session, "after_begin", _session_began)
event.listen(Session, "after_transaction_end", _session_transaction_ended)
# An abandoned session refuses every way in, not only a new transaction.
event.listen(Session, "do_orm_execute", _refuse_orm_execute)
event.listen(Session, "before_flush", _refuse_if_abandoned)
event.listen(Session, "before_commit", _refuse_if_abandoned)


def _statements_in_flight(db: AsyncSession) -> int:
    """The statements the session's current connection is executing; 0 when
    it holds none (no transaction). Best effort: only cursor executions are
    counted -- a COMMIT, a ROLLBACK or a streamed result's fetch is not -- and
    a cancel landing in one of those breaks the transaction all the same; the
    `run.force_stop.leg_discarded` audit event then says so."""
    info = db.sync_session.info.get(_SESSION_CONNECTION_KEY)
    return int(info.get(_IN_STATEMENT_KEY, 0)) if info is not None else 0


class ForcedStop:
    """What `_until_forced` answers when the run was force-stopped mid-call.

    `cut_statement`: the stop could not wait for the run's database statement
    in flight any longer and cut it off -- the leg's writes may be lost.
    `leftover`: the call did not unwind within `FORCE_UNWIND_SECONDS`; the
    run's session was abandoned to it (its connection invalidated, nothing
    may begin on it), and the caller ends the run on a session of its own
    and waits for this to finish before it touches the old one again."""

    def __init__(
        self, *, cut_statement: bool = False, leftover: asyncio.Future[Any] | None = None
    ) -> None:
        self.cut_statement = cut_statement
        self.leftover = leftover


async def _force_requested(tenant_id: uuid.UUID, run_id: uuid.UUID) -> bool:
    """Whether the run's cancellation row says `force`. Its own session, as the
    heartbeat's: the run's session is busy with the runtime call."""
    async with tenant_session(tenant_id) as db:
        forced = (
            await db.execute(
                select(m.RunCancellation.force).where(m.RunCancellation.run_id == run_id)
            )
        ).scalar_one_or_none()
    return bool(forced)


async def _force_watch(tenant_id: uuid.UUID, run_id: uuid.UUID) -> None:
    """Return once a forced stop of the run is recorded. The stop may have
    reached any replica's API: the database row is the signal, so the owner
    learns of it wherever it runs. A failed read is a missed poll, not a stop."""
    while True:
        await asyncio.sleep(FORCE_POLL_SECONDS)
        try:
            if await _force_requested(tenant_id, run_id):
                return
        except Exception:
            logger.debug("force poll missed for run %s", run_id, exc_info=True)


async def _no_statement_in_flight(db: AsyncSession) -> bool:
    """Wait until the run's session executes no statement, up to
    `FORCE_STATEMENT_WAIT_SECONDS`; False when it still does then. The event
    loop runs one task at a time: seen idle here, the call is suspended in an
    await that is no statement -- a model or tool request -- and that is
    where the cancel lands."""
    try:
        async with asyncio.timeout(FORCE_STATEMENT_WAIT_SECONDS):
            # Polled, not an Event: the count is kept by SQLAlchemy's sync
            # cursor hooks, which cannot await anything.
            while True:
                if _statements_in_flight(db) <= 0:
                    break
                await asyncio.sleep(_FORCE_STATEMENT_STEP_SECONDS)
    except TimeoutError:
        return False
    return True


async def _until_forced[T](
    work: Awaitable[T], *, db: AsyncSession, tenant_id: uuid.UUID, run_id: uuid.UUID
) -> T | ForcedStop:
    """Await the runtime call, unless the run is force-stopped first: then the
    call is cancelled -- the model or tool call in flight raises
    CancelledError where it waits, and the runtime's own cleanup (MCP
    sessions, a sandbox's teardown) runs on the way out -- and `ForcedStop`
    is answered. A call that finished in the same instant keeps its result.
    Cancelling the executor itself (a worker shutting down) cancels the call
    too, and still waits for its cleanup, as before.

    Never inside one of the run's own database statements, if it can help
    it: a statement cut off breaks the run's transaction, and its rollback
    would take every audit event and tool record the leg staged with it -- a
    side-effecting call left unaudited. So the cancel waits (up to
    `FORCE_STATEMENT_WAIT_SECONDS`) for the run's session to be idle
    (`_statements_in_flight`, best effort).

    A call that has not unwound `FORCE_UNWIND_SECONDS` after the cancel is
    not cancelled again (that could cut a sandbox's teardown short) nor
    waited for here: the run's session is closed to it -- its connection
    invalidated, so it cannot write on behalf of a stopped run -- and handed
    back as `ForcedStop.leftover` for the caller to end the run without it."""
    call = asyncio.ensure_future(work)
    watch = asyncio.create_task(_force_watch(tenant_id, run_id))
    abandoned = False
    cancelled_once = False
    try:
        await asyncio.wait({call, watch}, return_when=asyncio.FIRST_COMPLETED)
        if call.done():
            return call.result()
        cut_statement = not await _no_statement_in_flight(db)
        if call.done():
            return call.result()
        if cut_statement:
            logger.warning("run %s: force-stopped mid-statement after waiting for it", run_id)
        else:
            logger.warning("run %s: force-stopped, aborting the call in flight", run_id)
        call.cancel()
        cancelled_once = True
        done, _ = await asyncio.wait({call}, timeout=FORCE_UNWIND_SECONDS)
        if not done:
            logger.warning(
                "run %s: the aborted call did not unwind in %ss; abandoning its session",
                run_id,
                FORCE_UNWIND_SECONDS,
            )
            db.sync_session.info[_ABANDONED_KEY] = asyncio.current_task()
            with contextlib.suppress(Exception):
                await db.invalidate()
            abandoned = True
            return ForcedStop(cut_statement=cut_statement, leftover=call)
        if call.cancelled():
            current = asyncio.current_task()
            if current is not None and current.cancelling():
                raise asyncio.CancelledError  # the executor itself is being cancelled
        elif call.exception() is not None:
            # The runtime's cleanup failed on the way out; the run is still
            # stopped, and the stop is what it ends as.
            logger.warning(
                "run %s: the aborted call failed as it unwound",
                run_id,
                exc_info=call.exception(),
            )
        else:
            return call.result()
        return ForcedStop(cut_statement=cut_statement)
    finally:
        watch.cancel()
        with contextlib.suppress(BaseException):
            await watch
        if not abandoned and not call.done():
            # The executor itself was cancelled (a worker shutting down): the
            # call is cancelled with it and its cleanup -- a sandbox's
            # teardown, the session it still uses -- awaited before the
            # executor closes that session.
            # Cancelled once already, it is not cut short a second time.
            if not cancelled_once:
                call.cancel()
            await asyncio.wait({call}, timeout=FORCE_TEARDOWN_SECONDS)
            if not call.done():
                _detach(call, run_id)


async def _session_after_force(db: AsyncSession, tenant_id: uuid.UUID) -> bool:
    """Make the run's session usable after its runtime call was cancelled;
    True when its transaction had to be rolled back.

    Usually the call was cut off in a model or tool request, with the session
    idle, and everything the run wrote stays. Cut off inside a database
    statement, the session's transaction is broken: it is rolled back (the
    run row's lock goes with it) and the tenant re-bound, and the run is then
    closed in a fresh transaction from its committed state."""
    try:
        await db.execute(select(1))
        return False
    except Exception:
        logger.warning(
            "tenant %s: a forced stop cut a statement off; rolling the run's transaction back",
            tenant_id,
            exc_info=True,
        )
    await db.rollback()
    await db.execute(
        sql_text("SELECT set_config('app.tenant_id', :tid, true)"), {"tid": str(tenant_id)}
    )
    return True


#: The audit action written when a queued automatic run of a paused agent is
#: ended before it starts.
AGENT_PAUSED_ACTION: Final = "run.agent_paused"


async def _has_started(db: AsyncSession, run_id: uuid.UUID) -> bool:
    """Whether `run_id` has been running before -- a run parked on an approval
    or a question and re-queued by the answer, rather than a fresh one
    (`runtime.busy.has_started`)."""
    return bool(await db.scalar(select(has_started(run_id))))


async def _audit_paused_drop(db: AsyncSession, run: m.AgentRun, agent: m.Agent) -> None:
    from oc8.audit.chain import append_event

    await append_event(
        db,
        tenant_id=run.tenant_id,
        actor_type="system",
        actor_id=None,
        category="run",
        action=AGENT_PAUSED_ACTION,
        resource={
            "run_id": str(run.id),
            "agent_id": str(agent.id),
            "source": run.source,
            "pause_reason": agent.pause_reason,
        },
        decision="deny",
        reason=AGENT_PAUSED_OUTPUT,
    )


async def _after_paused_drop(
    db: AsyncSession, repo: RunRepository, run: m.AgentRun, agent: m.Agent
) -> None:
    """What a run ended for its paused agent leaves to do, in its transaction.

    A handoff's run: its task goes back to the backlog, parked for the lead's
    resume -- the ending just closed it, and its first run key is spent
    (`collab.intake.start_parked_handoffs` derives the next). A lead's
    wake-up: the sub-run result it carried waits on the lead's task for the
    resume (`oc8.runtime.parked_wakeups`). A delegated sub-run: the lead that
    delegated it is woken with the outcome, as for a failed sub-task, so it
    (and a chat waiting on it) is not left waiting."""
    from functools import partial

    from oc8.realtime.emit import publish_after_commit

    context = run.context or {}
    if run.source == "handoff" and run.task_id is not None:
        from oc8.collab.intake import park_for_paused_lead

        task = await db.get(m.Task, run.task_id)
        if task is not None:
            await park_for_paused_lead(db, task, agent)
    parent_raw = context.get("parent_task_id")
    if not parent_raw or is_rehearsal(run):
        return
    if context.get("wake_of_run_id"):
        await _keep_dropped_wakeup(db, repo, run, agent)
        return
    try:
        wake_id = await wake_parent_for(
            db,
            repo,
            run,
            parent_task_id=uuid.UUID(str(parent_raw)),
            sub_task_label=str(context.get("task", "")),
            delegation_depth=int(context.get("delegation_depth", 0)),
            output=AGENT_PAUSED_OUTPUT,
            succeeded=False,
            restricted=bool(context.get("contains_restricted")),
        )
    except Exception:
        logger.exception("run %s: failed to wake parent after a paused drop", run.id)
        return
    if wake_id is not None:
        publish_after_commit(db, partial(publish_run, run_id=wake_id, tenant_id=run.tenant_id))


async def _keep_dropped_wakeup(
    db: AsyncSession, repo: RunRepository, wake: m.AgentRun, lead: m.Agent
) -> None:
    """A lead's wake-up a pause ended before it started: keep a reference to
    the sub-run it was for on the lead's task, for the resume to hand over
    (`oc8.runtime.parked_wakeups`). A resume that committed meanwhile hands
    it over at once instead. Never fails the drop's transaction: a failure
    is logged and rolled back to a savepoint."""
    from functools import partial

    from oc8.realtime.emit import publish_after_commit
    from oc8.runtime import parked_wakeups

    context = wake.context or {}
    try:
        child_id = uuid.UUID(str(context["wake_of_run_id"]))
        task_id = uuid.UUID(str(context["parent_task_id"]))
    except (KeyError, ValueError):
        return
    try:
        async with db.begin_nested():
            kept = await parked_wakeups.park_wakeup(
                db, task_id=task_id, lead=lead, child_run_id=child_id
            )
            wake_id = (
                None
                if kept
                else await parked_wakeups.hand_over(
                    db, repo, task_id=task_id, child_run_id=child_id
                )
            )
    except Exception:
        logger.exception("run %s: could not keep the sub-task result for the resume", wake.id)
        return
    if wake_id is not None:
        publish_after_commit(db, partial(publish_run, run_id=wake_id, tenant_id=wake.tenant_id))


def _uuid_or_none(value: Any) -> uuid.UUID | None:
    if not value:
        return None
    try:
        return uuid.UUID(str(value))
    except ValueError:
        return None


async def wake_parent_for(
    db: AsyncSession,
    repo: RunRepository,
    run: m.AgentRun,
    *,
    parent_task_id: uuid.UUID,
    sub_task_label: str,
    delegation_depth: int,
    output: str,
    succeeded: bool,
    restricted: bool,
    mcp_connection_id: uuid.UUID | str | None = None,
    idempotency_key: str | None = None,
) -> uuid.UUID | None:
    """`_maybe_wake_parent` for finished sub-run `run`, with everything else
    the wake-up carries read off `run`'s own context, as the executor's own
    call sites do. Used after a paused drop and by a lead's resume
    (`oc8.runtime.parked_wakeups`); `mcp_connection_id` is the sub-run's
    connection, offered to the lead as `_maybe_wake_parent` decides."""
    context = run.context or {}
    conn_id = _uuid_or_none(mcp_connection_id)
    mcp_conn = await db.get(m.McpConnection, conn_id) if conn_id is not None else None
    return await _maybe_wake_parent(
        db,
        repo=repo,
        tenant_id=run.tenant_id,
        parent_task_id=parent_task_id,
        delegation_depth=delegation_depth,
        finished_agent_id=run.agent_id,
        sub_task_label=sub_task_label,
        output=output,
        succeeded=succeeded,
        mcp_conn=mcp_conn,
        chat_session_id=context.get("chat_session_id"),
        chat_channel=context.get("chat_channel"),
        chat_channel_external_id=context.get("chat_channel_external_id"),
        door=context.get("door"),
        followup=context.get("followup"),
        originating_operator=context.get("originating_operator"),
        acting=await _acting_person(db, run),
        trigger_id=context.get("trigger_id"),
        for_person=context.get(FOR_PERSON),
        for_member=context.get(FOR_MEMBER),
        temporary_chat=is_temporary_run(context),
        chat_turn=context.get(CHAT_TURN_KEY),
        restricted=restricted,
        finished_run_id=run.id,
        idempotency_key=idempotency_key,
        flow_tree=flow_tree_keys(context),
    )


#: The audit action written when a forced stop had to roll the run's
#: transaction back, so the leg's own staged audit events are gone.
LEG_DISCARDED_ACTION: Final = "run.force_stop.leg_discarded"


async def _record_discarded_leg(
    db: AsyncSession, *, run: m.AgentRun, agent_id: uuid.UUID, cut_statement: bool
) -> None:
    """Say in the audit chain that this leg's own records were rolled back
    with its transaction -- the tool calls it made, their audit events among
    them -- so the gap is visible rather than silent."""
    from oc8.audit.chain import append_event

    await append_event(
        db,
        tenant_id=run.tenant_id,
        actor_type="system",
        actor_id=None,
        category="run",
        action=LEG_DISCARDED_ACTION,
        resource={"run_id": str(run.id), "agent_id": str(agent_id)},
        decision="allow",
        reason=(
            "A forced stop cut a database statement of the run off after waiting "
            f"{FORCE_STATEMENT_WAIT_SECONDS:g} s for it; the run's transaction was "
            "rolled back, and what this leg recorded -- its tool calls' audit "
            "events included -- was discarded."
            if cut_statement
            else "A forced stop left the run's transaction broken; it was rolled "
            "back, and what this leg recorded -- its tool calls' audit events "
            "included -- was discarded."
        ),
    )


#: The audit action written when a force-stopped run's call would not unwind
#: and the run was ended without it, on a session of its own.
CALL_DID_NOT_UNWIND_ACTION: Final = "run.force_stop.call_did_not_unwind"


async def _end_after_abandoned_call(
    db: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    run_id: uuid.UUID,
    agent_id: uuid.UUID,
    leftover: asyncio.Future[Any],
) -> None:
    """End a force-stopped run whose call did not unwind (`_until_forced`).

    The run's own session was abandoned to that call, its connection
    invalidated -- and the leg's transaction, with what it recorded, gone
    with it. So the run is closed on a fresh session (its row locked again,
    the same closing writes as any forced end, the audit chain told), and
    only then is the call waited for, not cancelled a second time: a
    sandbox's teardown runs to its end (at most `FORCE_TEARDOWN_SECONDS`, then
    it is let go, `_detach`). Its errors are logged. Whatever it
    began on the old session afterwards is refused (`_session_began`) and
    rolled back here. A close that fails leaves the run to the force sweep
    (`reconcile.close_force_stopped_runs`)."""
    from oc8.audit.chain import append_event
    from oc8.runtime.cancellation import close_forced_run

    try:
        async with tenant_session(tenant_id) as fresh:
            if await close_forced_run(fresh, run_id, extra={"call_did_not_unwind": True}):
                await append_event(
                    fresh,
                    tenant_id=tenant_id,
                    actor_type="system",
                    actor_id=None,
                    category="run",
                    action=CALL_DID_NOT_UNWIND_ACTION,
                    resource={"run_id": str(run_id), "agent_id": str(agent_id)},
                    decision="allow",
                    reason=(
                        "A forced stop's call did not unwind within "
                        f"{FORCE_UNWIND_SECONDS:g} s; the run was ended without it, and "
                        "what this leg recorded -- its tool calls' audit events "
                        "included -- was discarded with its transaction."
                    ),
                )
    except Exception:
        logger.exception("run %s: could not end it after its call would not unwind", run_id)
    await asyncio.wait({leftover}, timeout=FORCE_TEARDOWN_SECONDS)
    if not leftover.done():
        _detach(leftover, run_id)
    elif not leftover.cancelled() and leftover.exception() is not None:
        logger.warning(
            "run %s: the abandoned call ended with an error",
            run_id,
            exc_info=leftover.exception(),
        )
    with contextlib.suppress(Exception):
        await db.rollback()


async def _leg_task(db: AsyncSession, run: m.AgentRun, agent_id: uuid.UUID) -> uuid.UUID | None:
    """The task the leg was working that was stopped by force or broke: the
    run's own, else the one its runtime opened for this agent in this
    transaction (a server-set `created_at` is the transaction's start,
    `now()`), so its end closes that task rather than leaving it in progress
    on the board, with a title nobody knows whose words it is."""
    if run.task_id is not None:
        return run.task_id
    opened = (
        (
            await db.execute(
                select(m.Task.id).where(
                    m.Task.assigned_agent_id == agent_id,
                    m.Task.state == "in_progress",
                    m.Task.created_at == func.now(),
                )
            )
        )
        .scalars()
        .all()
    )
    return opened[0] if len(opened) == 1 else None


@dataclass(frozen=True)
class _ChannelReply:
    """What a run has to say on a messenger, and to whom: the member whose chat it
    is, never an account. Which one they have linked is asked when it is sent."""

    tenant_id: uuid.UUID
    channel: str
    member_id: uuid.UUID
    run_id: uuid.UUID
    text: str
    #: It says something of the run's: not one of the fixed sentences here.
    quotes: bool = False
    question: bool = False


async def _tell_channel(reply: _ChannelReply) -> None:
    """Best-effort: a chat channel send failure must never fail the run whose
    answer it is carrying. `say` is not part of the `ApprovalChannel`
    Protocol (it's a duck-typed extra a channel plugin may offer) -- reuses
    `dispatch.tell_sender_gated` rather than calling `impl.say` directly,
    same as every other best-effort reply in `oc8.channels.dispatch` itself.

    To the account the member has linked now: an unlinked one, or a removed
    member's, gets nothing, and the answer waits in the chat in oc8. What
    quotes the run is as sensitive as what it read (`channels.replies`): above
    the channel's `max_classification`, and always when it is restricted, a
    hint with the link to the chat goes out in its place."""
    from oc8.channels.binding import account_of
    from oc8.channels.dispatch import tell_sender_gated
    from oc8.channels.registry import channels_for_tenant
    from oc8.channels.replies import USUAL, classification_of, withheld

    try:
        async with tenant_session(reply.tenant_id) as db:
            impl = (await channels_for_tenant(db, tenant_id=reply.tenant_id)).get(reply.channel)
            if impl is None:
                return
            run = await db.get(m.AgentRun, reply.run_id)
            if run is None:
                return
            classification = await classification_of(db, run) if reply.quotes else USUAL
            hint = withheld(run, question=reply.question)
            external_id = await account_of(
                db, tenant_id=reply.tenant_id, member_id=reply.member_id, channel=reply.channel
            )
    except Exception:
        logger.warning("could not load %s channel to reply", reply.channel, exc_info=True)
        return
    if external_id is None:
        logger.info(
            "run %s: its member has no live link on %s, nothing sent", reply.run_id, reply.channel
        )
        return
    await tell_sender_gated(impl, external_id, reply.text, classification, withheld_text=hint)


#: What a Telegram sender is told when their chat run PARKS rather than
#: finishes. Without these the ack ("Bin dran, melde mich gleich.") was the last
#: thing they ever heard: the reply hook only fired on DONE/FAILED, so a run
#: that stopped to ask a question or to wait for an approval simply went quiet,
#: and the person had no way to know anything was expected of them.
_CHAT_NEEDS_INPUT = "I need more information to continue -- please answer in oc8."
_CHAT_WAITING_FOR_APPROVAL = "This needs an approval before I can continue -- see oc8."
#: The transcript message a crashed chat run leaves behind. Deliberately NOT
#: `repr(exc)`: the exception text is already on the run (`context["error"]`)
#: where an operator can read it, and a chat transcript is the one place it
#: would be shown to whoever happens to be in the conversation.
_CHAT_RUN_FAILED = "That didn't work out \u2013 see the run in oc8 for what happened."
_CHAT_RUN_FAILED_DE = "Das hat nicht geklappt \u2013 im Lauf in oc8 steht, was passiert ist."


def _reads_german(run: m.AgentRun) -> bool:
    """By the person's own words of the turn, as every line a turn ends with."""
    return person_language(fallback_terms(run.context)[0]) == "de"


def _needs_local_model(run: m.AgentRun) -> bool:
    return bool((run.context or {}).get(LOCAL_MODEL_NEEDED_KEY))


def _chat_run_failed_line(run: m.AgentRun) -> str:
    """What a channel sender is told of a crashed chat run: the one cause the
    person can end themselves by name, else `_CHAT_RUN_FAILED`. A follow-up is not named:
    its title may be restricted itself, and any channel shows this line."""
    german = _reads_german(run)
    if not _needs_local_model(run):
        return _CHAT_RUN_FAILED_DE if german else _CHAT_RUN_FAILED
    if isinstance((run.context or {}).get("followup"), dict):
        where = (
            " Welche, steht in Oscars Arbeitsbereich."
            if german
            else " Oscar's work panel shows which one."
        )
        return _followup_refused(None, german=german) + where
    return LOCAL_MODEL_NEEDED_DE if german else LOCAL_MODEL_NEEDED


def _followup_refused(title: str | None, *, german: bool) -> str:
    if german:
        which = f"Die Wiedervorlage „{title}“" if title else "Eine geplante Wiedervorlage"
        return (
            f"{which} wurde nicht erledigt: Es geht um eingeschränkte Inhalte, die nur ein "
            "lokales Modell lesen darf, und es war keines verfügbar. Wähle in oc8 ein lokales "
            "Modell für diesen Chat oder lass sie ohne diese Inhalte neu planen."
        )
    which = f"The follow-up “{title}”" if title else "A planned follow-up"
    return (
        f"{which} was not done: it involves restricted content that only a local model may "
        "read, and none was available. Choose a local model for this chat in oc8, or have it "
        "planned anew without that content."
    )


async def _refused_in_chat(db: AsyncSession, run: m.AgentRun) -> str:
    """The refusal of restricted content in the chat itself, where the person may read
    which follow-up it was: the answer counts as restricted like its run."""
    from oc8.copilot.followups import load_responsibility_for_run
    from oc8.runtime.fencing import one_line

    if not isinstance((run.context or {}).get("followup"), dict):
        return LOCAL_MODEL_NEEDED_DE if _reads_german(run) else LOCAL_MODEL_NEEDED
    duty = await load_responsibility_for_run(db, run=run)
    title = one_line(duty.title, 120) if duty is not None else None
    return _followup_refused(title, german=_reads_german(run))


async def _chat_run_failed_answer(db: AsyncSession, run: m.AgentRun) -> str:
    """The same for the chat transcript, with the run as an object link
    (`oc8://run/<id>`) the web chat opens in place. Channels get the plain
    `_CHAT_RUN_FAILED`: they cannot open an oc8 link."""
    if _needs_local_model(run):
        return await _refused_in_chat(db, run)
    if _reads_german(run):
        return (
            f"Das hat nicht geklappt \u2013 [im Lauf](oc8://run/{run.id}) steht, was passiert ist."
        )
    return f"That didn't work out \u2013 [see the run](oc8://run/{run.id}) for what happened."


def _leg_model(result: Any) -> dict[str, Any]:
    """The window and model a leg ended on, for the run context (the chat
    checkpoint reads them). Nothing for a runtime that reports neither."""
    keys: dict[str, Any] = {}
    window = getattr(result, "context_window_tokens", None)
    if isinstance(window, int) and window > 0:
        keys["context_window_tokens"] = window
    model = getattr(result, "model", None)
    if isinstance(model, str) and model:
        keys["model"] = model
    return keys


async def _apply_entered_mode(db: AsyncSession, run: m.AgentRun) -> None:
    """A chat run that switched its chat into a mode (`enter_agent_mode`)
    writes it to the chat here, at the leg's end, close to the commit and
    after the leg's last network call: the session row is locked behind the
    tenant's audit lock (`chat.tree`), which must not be held while the model
    is called. No-op for any other run."""
    if run.source != "chat":
        return
    from oc8.chat.service import apply_entered_mode

    await apply_entered_mode(db, run=run)


def _all_legs_calls(
    earlier: list[dict[str, Any]], leg: list[dict[str, Any]]
) -> dict[str, list[dict[str, Any]]]:
    """The `toolCalls` patch a leg's terminal write makes: the earlier legs'
    calls, then this leg's. A runtime that reports none (the isolated one
    keeps them on the run's context as it goes) leaves the stored list as
    it stands."""
    if not leg:
        return {}
    return {"toolCalls": [*earlier, *leg]}


async def _resumed_leg_calls(
    db: AsyncSession,
    run: m.AgentRun,
    *,
    earlier: list[dict[str, Any]],
    decided: dict[str, str],
    leg: list[dict[str, Any]],
    leg_from: int | None,
) -> list[Any]:
    """`_merge_leg_calls` for a resumed leg's terminal write.

    A runtime that reports no calls (the isolated one appends them to the
    run's context as it goes) has this leg's calls only in the stored list,
    past where the leg began: they are read back fresh and merged as the
    leg's own, so the leg-start snapshot never overwrites them."""
    if leg:
        return _merge_leg_calls(earlier, decided, leg, leg_from=leg_from)
    stored = await db.scalar(select(m.AgentRun.context["toolCalls"]).where(m.AgentRun.id == run.id))
    calls = list(stored) if isinstance(stored, list) else []
    start = leg_from if leg_from is not None else len(earlier)
    start = min(max(start, 0), len(calls))
    return _merge_leg_calls(calls[:start], decided, calls[start:])


async def answer_failed_chat_end(db: AsyncSession, run: m.AgentRun) -> None:
    """The transcript side of a chat turn that FAILED without an output of its
    own: the canned failure line as the run's answer, then its queued
    (`next_turn`) inputs as the next turn after it (published after commit).
    For whoever ended the run -- this executor, the reconciler, a reclaim --
    and only for them: the caller holds `lock_run_inputs` and has made the
    FAILED transition itself. No-op for other runs."""
    if run.source != "chat":
        return
    from oc8.chat.carry_over import end_queued_inputs
    from oc8.chat.service import record_assistant_reply

    await record_assistant_reply(db, run=run, output=await _chat_run_failed_answer(db, run))
    await end_queued_inputs(db, run=run, carry_over=True)


async def _answer_failed_chat_run(
    db: AsyncSession,
    run: m.AgentRun,
    channel_replies: list[_ChannelReply],
    *,
    ended_here: bool,
) -> None:
    """A chat turn that FAILED without an output of its own still answers:
    `answer_failed_chat_end`, the plain line to a channel sender, and the
    unread follow-ups told they were not read. No-op for other runs. The
    caller holds `lock_run_inputs`.

    `ended_here` is `run_still_open`, asked under that lock BEFORE the FAILED
    transition: False when somebody else (the reconciler) ended the run
    meanwhile -- the transition then leaves their verdict standing, and their
    end already answered and carried over, so the transcript gets nothing
    more. The channel sender still hears it: no other end tells them."""
    if run.source != "chat":
        return
    if ended_here:
        await answer_failed_chat_end(db, run)
    await _reply_on_channel(db, run, channel_replies, _chat_run_failed_line(run))
    await _tell_unread_inputs(db, run, channel_replies)


async def _current_chat_sender(db: AsyncSession, run: m.AgentRun) -> tuple[str, uuid.UUID] | None:
    """The channel a `source="chat"` run was written to on, and the member whose
    chat it answers in. None for a web chat turn and for every other source --
    both of which have their own surface to read the outcome on -- and for a chat
    that is gone. The account that wrote is on the run too
    (`chat_channel_external_id`) and is never where a reply goes: by then it may
    be unlinked, or somebody else's (`_tell_channel`)."""
    from oc8.channels.replies import member_of_chat

    context = run.context or {}
    channel = context.get("chat_channel")
    if run.source != "chat" or not channel or not context.get("chat_channel_external_id"):
        return None
    member_id = await member_of_chat(db, run)
    return (str(channel), member_id) if member_id is not None else None


async def _reply_on_channel(
    db: AsyncSession,
    run: m.AgentRun,
    channel_replies: list[_ChannelReply],
    text: str,
    *,
    quotes: bool = False,
    question: bool = False,
) -> None:
    """Have `text` said on the run's messenger once this transaction committed;
    nothing for a run without one."""
    sender = await _current_chat_sender(db, run)
    if sender is None:
        return
    channel, member_id = sender
    channel_replies.append(
        _ChannelReply(
            tenant_id=run.tenant_id,
            channel=channel,
            member_id=member_id,
            run_id=run.id,
            text=text,
            quotes=quotes,
            question=question,
        )
    )


#: Told once to a messenger sender whose failed run never read what they
#: wrote to it (Ruling 59): it is not carried over, so they must know.
_UNREAD_AFTER_FAILURE = "Your last message did not get through. Please send it again."


async def _run_still_open(db: AsyncSession, run: m.AgentRun) -> bool:
    from oc8.chat.carry_over import run_still_open

    return await run_still_open(db, run_id=run.id)


async def _end_queued_inputs(db: AsyncSession, run: m.AgentRun, *, carry_over: bool) -> None:
    from oc8.chat.carry_over import end_queued_inputs

    await end_queued_inputs(db, run=run, carry_over=carry_over)


async def _tell_unread_inputs(
    db: AsyncSession, run: m.AgentRun, channel_replies: list[_ChannelReply]
) -> None:
    """A failed messenger turn with inputs it never read: say so, once, on the
    run's channel (gated, like every reply). The inputs stay unread."""
    if not await has_pending_run_inputs(db, run_id=run.id, delivery=None):
        return
    await _reply_on_channel(db, run, channel_replies, _UNREAD_AFTER_FAILURE)


def _merge_leg_calls(
    raw: Any, decided: dict[str, str], leg_calls: list[Any], *, leg_from: int | None = None
) -> list[Any]:
    """A run's tool calls after a resumed leg: the earlier legs' calls, then
    this leg's, numbered on from the earlier steps (each leg counts its own
    steps from 1).

    A call held for a person is settled by its decision: an approved call
    this leg carried out is listed once, as this leg's; one it did not is kept
    as `approved`; a rejected one never ran and stays, `denied`. An entry this
    leg recorded again is listed once.

    Only an unfinished earlier attempt of THIS leg can have stored such
    repeats (a runtime that commits as it goes leaves them behind), and only
    from `leg_from` on: the stored list's length when this leg first began,
    which the executor marks (`legCallsFrom`). Without that marker nothing is
    a repeat -- an earlier leg's read and this leg's same read are two reads.
    Within the marked part, the repeats are the longest tail that repeats
    the START of this leg, step for step, compared by step, call and state
    and never by timing (a rerun takes its own time). The same call made
    twice is two entries."""
    from oc8.runtime.approval_resume import call_signature

    def signature(call: dict[str, Any]) -> str:
        arguments = call.get("arguments")
        return call_signature(
            str(call.get("tool", "")), arguments if isinstance(arguments, dict) else {}
        )

    def identity(call: Any) -> Any:
        if not isinstance(call, dict):
            return call
        return (call.get("step"), signature(call), call.get("state"))

    leg = list(leg_calls)
    stored = list(raw) if isinstance(raw, list) else []
    own = len(stored) - leg_from if leg_from is not None and 0 <= leg_from <= len(stored) else 0
    repeated = 0
    for size in range(min(own, len(leg)), 0, -1):
        tail, head = stored[-size:], leg[:size]
        if all(identity(a) == identity(b) for a, b in zip(tail, head, strict=True)):
            repeated = size
            break
    stored = stored[: len(stored) - repeated]
    replayed = {signature(c) for c in leg if isinstance(c, dict)}
    calls: list[Any] = []
    for call in stored:
        if isinstance(call, dict) and call.get("state") == "awaiting_approval":
            sig = signature(call)
            verdict = decided.get(sig)
            if verdict == "approve":
                if sig in replayed:
                    continue
                call = {**call, "state": "approved"}
            elif verdict == "reject":
                call = {**call, "state": "denied"}
        calls.append(call)
    offset = max(
        (c["step"] for c in calls if isinstance(c, dict) and isinstance(c.get("step"), int)),
        default=0,
    )
    return calls + [
        {**c, "step": c["step"] + offset}
        if isinstance(c, dict) and isinstance(c.get("step"), int)
        else c
        for c in leg
    ]


async def requeue_if_already_decided(db: AsyncSession, *, run: m.AgentRun) -> bool:
    """Re-queue a just-parked run whose decision has already been made.

    `resolve_tool_approval` only re-queues a run that is ALREADY parked, and the
    park is not instantaneous: the gateway writes its marker, the adapter notices
    on its next poll, the container is torn down, and the transition happens after
    that. An operator deciding inside that window recorded the decision against a
    RUNNING run, nothing re-queued it, and the run then waited forever for a
    decision that had already been made -- while the held action may well have
    executed already.

    `resolved_tool_approvals` accumulates across every approval cycle a run goes
    through, so a run parking for a SECOND, still-undecided call already carries
    the first call's entry. Re-queuing on mere presence of that list would wake
    the run before anyone decided the new call -- wrongly winning the very race
    this function exists to close. So match the signature of the call THIS park
    is actually holding (the ApprovalRequest tied to the run's task, tool_send,
    most recently created) against the recorded entries, rather than asking only
    "is anything recorded at all".

    This covers only the HALF of the parking race where the decision was already
    committed by the time this transition runs (this function's own SELECT then
    sees it). The other half -- a decision whose write blocks on THIS
    transition's row lock and lands the instant it releases -- cannot be caught
    from here, because by the time our caller reaches this point the transition
    is already committed and there is nothing left in this transaction to race
    against. That half is closed on the other side, by the re-read in
    `resolve_tool_approval` (approval_resume.py) after ITS flush unblocks.
    Together the two leave no window: every decision is either visible here
    already, or the operator's own re-read sees the park it was blocked behind.
    """
    context = run.context or {}
    entries = context.get("resolved_tool_approvals") or []
    if run.task_id is None:
        return False
    if entries or isinstance(context.get("resolved_direct_access"), dict):
        # A Copilot run may be parked on its direct-access offer
        # (`offer_direct_access`) instead: when the latest hold on the task is
        # this run's offer, THIS park waits for it -- decided already, the run
        # must not wait; still pending, an earlier leg's decided write must
        # not wake it. Another run's offer says nothing about this park.
        latest = (
            await db.execute(
                select(m.ApprovalRequest)
                .where(
                    m.ApprovalRequest.task_id == run.task_id,
                    m.ApprovalRequest.action_type.in_(
                        ("tool_send", "memory_write", DIRECT_ACCESS_ACTION)
                    ),
                )
                .order_by(m.ApprovalRequest.created_at.desc())
                .limit(1)
            )
        ).scalar_one_or_none()
        if (
            latest is not None
            and latest.action_type == DIRECT_ACCESS_ACTION
            and latest.payload.get("run_id") == str(run.id)
        ):
            if latest.status == "pending":
                return False
            await RunRepository(db).transition(run, RunState.QUEUED)
            return True
    if not entries:
        return False

    from oc8.runtime.approval_resume import call_signature

    current = (
        await db.execute(
            select(m.ApprovalRequest)
            .where(
                m.ApprovalRequest.task_id == run.task_id,
                m.ApprovalRequest.action_type == "tool_send",
            )
            .order_by(m.ApprovalRequest.created_at.desc())
            .limit(1)
        )
    ).scalar_one_or_none()
    # A card still pending is decided by nobody yet. Under one approval per
    # call an identical repeat of a call whose approval was used up parks on
    # a NEW card with the same signature: matching it against the old entry
    # would re-queue the run at once, park again, raise another card -- a
    # loop that also kept an always-allow rule from answering the card.
    if current is None or current.status == "pending":
        return False
    sig = call_signature(
        str(current.payload.get("tool", "")), current.payload.get("arguments") or {}
    )

    def _decides_current(entry: dict[str, Any]) -> bool:
        # The entry names its card (`approval_id`); one recorded before
        # entries did is matched by its signature.
        if entry.get("approval_id"):
            return entry.get("approval_id") == str(current.id)
        return entry.get("sig") == sig

    if not any(isinstance(e, dict) and _decides_current(e) for e in entries):
        return False

    await RunRepository(db).transition(run, RunState.QUEUED)
    return True


async def _auto_decide_by_rules(db: AsyncSession, run: m.AgentRun) -> list[uuid.UUID]:
    """`approvals.allow_rules.auto_decide_by_rules` on a just-parked run, in a
    savepoint: whatever goes wrong rolls back to here, the cards stay pending
    and the park stands. Returns the runs to publish after the commit.

    Only a chat run can hold a person's own card (`direct_access_run`), so
    every other run parks exactly as before, without a query."""
    if run.task_id is None or run.source != "chat":
        return []
    run_id = run.id
    resumed: list[uuid.UUID] = []
    try:
        from oc8.approvals.allow_rules import auto_decide_by_rules

        # The park's own writes first: the decision re-reads this run row.
        await db.flush()
        async with db.begin_nested():
            resumed = await auto_decide_by_rules(db, run=run)
    except Exception:
        logger.warning(
            "run %s: always-allow rules could not be checked; the run waits", run_id, exc_info=True
        )
        resumed = []
    # A rolled-back savepoint expires what it touched; the park reads the run
    # again below (requeue_if_already_decided), so read it fresh now.
    await db.refresh(run)
    return resumed


async def agent_has_own_login_binding(db: AsyncSession, agent: m.Agent) -> bool:
    """Whether this agent's OWN narrowing already claims a tool key that an
    inherited connection must never be allowed to shadow.

    True when any of the agent's ENABLED tool keys either (a) already carries a
    pinned connection_id, or (b) names a Credential-backed login even if
    unpinned -- in both cases the agent must resolve that key for itself (find
    its own pin, or fail loudly for the want of one) rather than silently
    inheriting a department connection propagated from a delegating lead or a
    finishing sub-agent.

    Why (b) matters as much as (a): `_resolve_mcp_connection` reads
    `run_context["mcp_connection_id"]` FIRST and returns on it, so an inherited
    id short-circuits the whole per-agent resolution -- including the loud
    "needs a login but none is assigned" error. A department connection is
    harmless to inherit only for an agent that claims nothing of its own.

    Used by control_tools._delegate and executor._maybe_wake_parent to decide
    whether to propagate an inherited mcp_conn at all. Deliberately public: the
    other call site lives in another module.
    """
    raw_tools = (agent.narrowing or {}).get("tools") or {}
    tools: dict[str, Any] = raw_tools if isinstance(raw_tools, dict) else {}
    enabled = [
        key for key, policy in tools.items() if isinstance(policy, dict) and policy.get("enabled")
    ]
    if not enabled:
        return False
    if any(tools[key].get("connection_id") for key in enabled):
        return True
    # Same query `_resolve_mcp_connection` runs for its own needs_login set: any
    # enabled key that names a login is a key this agent has to resolve itself.
    needs_login = (
        (
            await db.execute(
                select(m.McpConnection.name).where(
                    m.McpConnection.tenant_id == agent.tenant_id,
                    m.McpConnection.name.in_(enabled),
                    m.McpConnection.credential_id.is_not(None),
                )
            )
        )
        .scalars()
        .all()
    )
    return bool(needs_login)


async def _delegating_context(
    db: AsyncSession, *, finished_run_id: uuid.UUID | None
) -> Mapping[str, Any]:
    """The context of the run that delegated the finishing sub-run (its
    `parent_run_id`), for whether it carries restricted material and whether it
    was told to act for nobody; empty when there is none. Only that run, not
    every run of the lead's task: the Copilot's task is its chat's, and an earlier
    restricted turn's content never reaches a wake-up, which replays no
    transcript (`chat.replay.chat_replay_of`) and reads only the result."""
    if finished_run_id is None:
        return {}
    finished = await db.get(m.AgentRun, finished_run_id)
    raw = ((finished.context if finished is not None else None) or {}).get("parent_run_id")
    parent_id = _uuid_or_none(raw)
    if parent_id is None:
        return {}
    # As stored now: this session may have loaded the run before it was answered.
    stored = await db.scalar(select(m.AgentRun.context).where(m.AgentRun.id == parent_id))
    return stored or {}


async def _context_of(db: AsyncSession, run_id: uuid.UUID | None) -> Mapping[str, Any]:
    run = await db.get(m.AgentRun, run_id) if run_id is not None else None
    return (run.context if run is not None else None) or {}


async def _person_of_task_runs(
    db: AsyncSession, *, tenant_id: uuid.UUID, task_id: uuid.UUID
) -> dict[str, str]:
    """Whose work a task is, as the context keys that say so: the person its
    runs name, or -- for a task from before its root run carried one -- the live
    member in `payload["requested_by_member_id"]`. People are told apart by
    member id; a run that has only a name is one more person, whose id nobody
    knows. Several different people give `SEVERAL_PEOPLE`, never a guess; nobody
    gives no key."""
    people: dict[uuid.UUID | str, str] = {}
    rows = await db.execute(
        select(m.AgentRun.context, named_member_sql(run_columns()))
        .where(m.AgentRun.tenant_id == tenant_id, m.AgentRun.task_id == task_id)
        .order_by(m.AgentRun.created_at.desc())
        .limit(50)
    )
    for ctx, member in rows:
        person = person_behind(ctx)
        if person is not None:
            people.setdefault(member or person, person)
    task = await db.get(m.Task, task_id)
    raw = (task.payload or {}).get("requested_by_member_id") if task is not None else None
    if raw:
        try:
            member_id = uuid.UUID(str(raw))
        except ValueError:
            member_id = None
        if member_id is not None:
            subject = (
                await db.execute(
                    select(m.OrgMember.subject).where(
                        m.OrgMember.id == member_id,
                        m.OrgMember.tenant_id == tenant_id,
                        m.OrgMember.deleted_at.is_(None),
                    )
                )
            ).scalar_one_or_none()
            if subject:
                people.setdefault(member_id, subject)
    if len(people) > 1:
        return {FOR_PERSON: SEVERAL_PEOPLE}
    keys: dict[str, str] = {}
    for who, name in people.items():
        keys[FOR_PERSON] = name
        if isinstance(who, uuid.UUID):
            keys[FOR_MEMBER] = str(who)
    return keys


def _rehearses_a_suite(run: m.AgentRun) -> bool:
    """Whether a rehearsal-source run's context names a test suite -- the only
    rehearsal the judge grades -- and no batch row."""
    rehearsal = (run.context or {}).get("rehearsal")
    return (
        isinstance(rehearsal, dict)
        and bool(rehearsal.get("suite_run_id"))
        and not rehearsal.get("batch_row_id")
    )


async def _act_as_rehearsing_member(
    db: AsyncSession, run: m.AgentRun, agent: m.Agent
) -> str | None:
    """A rehearsal runs as the member who started its suite, exactly as a
    member's own chat turn does: `originating_operator` (their subject) and
    `on_behalf_of` (their member id, so their personal connections resolve).

    Who that is comes from the suite row (`started_by`), never from the run's
    context. Returns why the run cannot go on -- no such suite for this agent,
    a frozen runtime that cannot rehearse, or nobody to act as -- or None once
    the person is stamped.

    The runtime is checked here again, against the ref the suite froze (what
    `resolve_version` will hand the run), before any runtime is resolved: the
    check at suite start saw the draft of that moment, and only a runtime that
    simulates side effects may ever get a rehearsal.

    A batch's trial row (`batch_row_id`) runs the same way as the member who
    created the batch, on the version the batch froze."""
    if names_batch_row(run):
        return await _act_as_batch_creator(db, run, agent)
    raw = ((run.context or {}).get("rehearsal") or {}).get("suite_run_id")
    try:
        suite_id = uuid.UUID(str(raw))
    except ValueError:
        return "rehearsal suite not found"
    suite = await db.get(m.AgentTestSuiteRun, suite_id)
    if suite is None or suite.tenant_id != run.tenant_id or suite.agent_id != run.agent_id:
        return "rehearsal suite not found"
    # Same gap-filling as `resolve_version`: a payload without the key runs
    # on the live row's runtime.
    frozen_ref = (suite.payload or {}).get("runtime_ref", agent.runtime_ref)
    if not await runtime_supports_rehearsal(db, agent, runtime_ref=frozen_ref):
        return "runtime cannot rehearse"
    member = await db.get(m.OrgMember, suite.started_by) if suite.started_by else None
    if member is None or member.tenant_id != run.tenant_id:
        return "rehearsal suite has no member to run as"
    await merge_context(
        db, run, {"originating_operator": member.subject, "on_behalf_of": str(member.id)}
    )
    return None


async def _act_as_batch_creator(db: AsyncSession, run: m.AgentRun, agent: m.Agent) -> str | None:
    """`_act_as_rehearsing_member` for a batch's trial row: the batch comes
    from the row the context names, and only if it is this agent's
    (`rehearsed_batch`); the person is the batch's creator; the runtime is
    checked against the version the batch froze."""
    batch = await rehearsed_batch(db, run)
    if batch is None:
        return "rehearsal batch not found"
    frozen = await resolved_payload(db, agent, batch.agent_version_id)
    frozen_ref = (frozen or {}).get("runtime_ref", agent.runtime_ref)
    if not await runtime_supports_rehearsal(db, agent, runtime_ref=frozen_ref):
        return "runtime cannot rehearse"
    member = await db.get(m.OrgMember, batch.created_by) if batch.created_by else None
    if member is None or member.deleted_at is not None or member.tenant_id != run.tenant_id:
        return "rehearsal batch has no member to run as"
    await merge_context(
        db, run, {"originating_operator": member.subject, "on_behalf_of": str(member.id)}
    )
    return None


async def _acting_person(db: AsyncSession, run: m.AgentRun) -> ActingPerson:
    """The person a wake-up should keep acting for. A failed lookup must never
    stop a finished sub-run from waking its lead, so it only costs the person."""
    try:
        return await resolve_acting_person(db, run)
    except Exception:
        logger.exception("run %s: could not resolve the acting person", run.id)
        return ActingPerson(None, NO_ACTING_PERSON)


async def _maybe_wake_parent(
    db: AsyncSession,
    *,
    repo: RunRepository,
    tenant_id: uuid.UUID,
    parent_task_id: uuid.UUID | None,
    delegation_depth: int,
    finished_agent_id: uuid.UUID,
    sub_task_label: str,
    output: str,
    succeeded: bool,
    mcp_conn: m.McpConnection | None,
    chat_session_id: str | None = None,
    chat_channel: str | None = None,
    chat_channel_external_id: str | None = None,
    door: str | None = None,
    followup: dict[str, Any] | None = None,
    originating_operator: str | None = None,
    acting: ActingPerson | None = None,
    trigger_id: str | None = None,
    for_person: str | None = None,
    for_member: str | None = None,
    finished_run_id: uuid.UUID | None = None,
    temporary_chat: bool = False,
    chat_turn: dict[str, Any] | None = None,
    restricted: bool = False,
    idempotency_key: str | None = None,
    flow_tree: Mapping[str, Any] | None = None,
) -> uuid.UUID | None:
    """Create a follow-up run for the team lead that delegated this sub-run, so
    it can react to the outcome (§7). Returns the new run's id for the caller to
    publish after committing, or None when nothing should be woken. Does NOT
    commit or publish -- it runs inside execute_run's still-bound transaction.

    Driven entirely by the sub-run's own context (parent_task_id, delegation_depth)
    and its agent id, so it works identically whether the sub-run finished
    normally or died with an exception (run_agent signals real failure by
    raising, never via status="failed"). A failed sub-task wakes the lead with
    the failure text, so the lead's model decides whether to re-delegate -- that
    is spec §7 reassignment, with no dedicated mechanism.
    """
    if parent_task_id is None:
        return None
    if finished_run_id is not None:
        finished_run = await db.get(m.AgentRun, finished_run_id)
        if finished_run is not None:
            await hand_up(db, finished_run)
    if temporary_chat and chat_session_id and not await _chat_still_there(db, chat_session_id):
        # The person left the temporary chat (it was deleted and its runs
        # stopped): nobody is there to continue for.
        return None
    parent = await db.get(m.Task, parent_task_id)
    if parent is None or parent.assigned_agent_id is None:
        return None
    # A team lead's own wake-up task is parented to its earlier task, and both
    # are assigned to the lead. Without this guard that would wake it forever,
    # and delegation_depth -- which a wake-up carries unchanged, being a
    # continuation rather than a new hop -- would never rise to stop it.
    # Self-delegation, the other way to produce this shape, is denied in the
    # engine's _authorize. finished_agent_id is the sub-run's own agent, i.e.
    # the sub-task's assigned agent.
    if parent.assigned_agent_id == finished_agent_id:
        return None
    # Past that guard the parent is a real, different agent, so its row is worth
    # loading: the propagation decision below depends on what IT claims.
    parent_agent = await db.get(m.Agent, parent.assigned_agent_id)
    # A paused lead is started by nothing automatic, its wake-up included
    # (a chat's wake-up is the person's own turn, unless it is a Copilot
    # follow-up). The result is not dropped: it waits on the lead's task and
    # the resume hands it over (`oc8.runtime.parked_wakeups`).
    if (
        parent_agent is not None
        and is_paused(parent_agent)
        and finished_run_id is not None
        and (not chat_session_id or followup is not None)
    ):
        from oc8.runtime import parked_wakeups

        try:
            async with db.begin_nested():
                kept = await parked_wakeups.park_wakeup(
                    db, task_id=parent.id, lead=parent_agent, child_run_id=finished_run_id
                )
        except Exception:
            # Woken as usual instead: the executor ends that wake-up
            # `agent_paused` and keeps its result then (`_keep_dropped_wakeup`).
            logger.exception("run %s: could not keep the result for paused lead", finished_run_id)
            kept = False
        if kept:
            return None

    outcome = "completed" if succeeded else "failed"
    context: dict[str, Any] = {
        "task": f'Sub-task "{sub_task_label[:80]}" {outcome}.\n\nResult: {output}',
        "parent_task_id": str(parent.id),
        "delegation_depth": delegation_depth,
    }
    # The result above is the sub-run's own text: when the sub-run read
    # restricted material (`restricted`), or the run that delegated it is
    # restricted, the wake-up is restricted from its first call -- one-way,
    # like every leg -- so its model stays local and Web stays off. On the
    # failure paths the flag is still readable: the executor does not roll
    # its session back, so an engine's merge_context of it survives.
    delegating = await _delegating_context(db, finished_run_id=finished_run_id)
    restricted = restricted or bool(delegating.get("contains_restricted"))
    if restricted:
        context["contains_restricted"] = True
    if finished_run_id is not None:
        # The causal link back: wake-up -> the sub-run that finished -> its
        # `parent_run_id`, the run that delegated. The only way a turn without
        # a token reaches the role claim of the person's own web turn
        # (`control_tools.person_token_role`); never the claim itself.
        context["wake_of_run_id"] = str(finished_run_id)
    # The lead's wake-up acts for the same person as the sub-run (connections
    # design), whether or not the chain started in a chat -- and for nobody
    # when the sub-run acted for nobody, or the trigger and chat keys carried
    # alongside would resolve someone the chain deliberately withheld. Nor for
    # anybody when the run it goes on for was told so since it delegated
    # (somebody else wrote into it, R61).
    if is_withheld(delegating):
        acting = ActingPerson(None, NO_ACTING_PERSON)
    if acting is not None:
        context.update(carried_person(acting))
    if is_withheld(context):
        # Whose words they were goes with it: a colleague's turn stays theirs
        # to answer, a person's own request the person's (R63).
        ended = delegating if is_withheld(delegating) else await _context_of(db, finished_run_id)
        if (reason := ended.get(ACTING_PERSON_WITHHELD)) in (SOMEONE_ELSES_WORDS, WORDS_SINCE):
            context[ACTING_PERSON_WITHHELD] = reason
    if trigger_id:
        context["trigger_id"] = trigger_id
    # The finished sub-run's flow tree (`flow_context.flow_tree_keys`): a
    # wake-up within a flow's tree never fires a finished-event. Read off the
    # sub-run itself when the caller did not hand it over.
    if flow_tree is None and finished_run_id is not None:
        finished = await db.get(m.AgentRun, finished_run_id)
        flow_tree = flow_tree_keys(finished.context) if finished is not None else None
    context.update(flow_tree_keys(flow_tree))
    # Two reasons the sub-run's connection is withheld from the lead's wake-up,
    # and both end the same way: the lead resolves for itself.
    #
    # A Credential-backed LOGIN is never propagated. It belongs to the sub-agent
    # that just finished, and putting its id in the lead's context would win over
    # the lead's own pin (an explicit context id outranks a narrowing pin) and
    # suppress the missing-pin error too -- the lead would act in the external
    # system as the sub-agent.
    #
    # A department connection normally IS propagated: it is shared by
    # construction, so it is the same connection the lead would have found for
    # itself. The exception is a lead whose own narrowing already claims one of
    # its tool keys -- pinned, or naming a login it never pinned. There the
    # inherited id would be read first and returned, so a lead missing its pin
    # would quietly borrow the department's connection instead of failing loudly.
    # Withhold it and let the lead's own resolution have the last word.
    if (
        mcp_conn is not None
        and mcp_conn.credential_id is None
        and parent_agent is not None
        and not await agent_has_own_login_binding(db, parent_agent)
    ):
        context.update(await handed_on(db, mcp_conn, by=finished_run_id))
    # A wake-up whose delegation chain traces back to a chat turn is treated
    # as a chat turn itself: source="chat" is what the terminal-state path
    # below reads (record_assistant_reply, and _tell_channel) to decide
    # whether an outcome is user-facing at all. Without this the lead's real
    # conclusion after a delegated sub-task -- the only part of "ask the
    # Assistant something, it delegates, you get the answer" a human
    # actually cares about -- was created with source="delegation" and never
    # reached either. chat_session_id/chat_channel/chat_channel_external_id
    # ride along unchanged from the finishing sub-run's own context (itself
    # carried forward from delegate_task, see control_tools._delegate)
    # rather than being re-derived here, so a delegation chain several hops
    # deep keeps pointing at the SAME original conversation, on the SAME
    # channel, at every hop.
    # Whose work this continues (Ruling 18): the finishing child's person, or
    # else the lead's own run's. Marks the wake-up as that person's run on the
    # Live timeline; grants nothing -- `originating_operator` is set only in
    # the chat branch below, exactly as before. The child's own id goes with
    # its own name; a name without one stays nobody's.
    person = person_behind({"originating_operator": originating_operator, FOR_PERSON: for_person})
    if person is not None:
        context[FOR_PERSON] = person
        if for_member:
            context[FOR_MEMBER] = for_member
    else:
        context.update(await _person_of_task_runs(db, tenant_id=tenant_id, task_id=parent.id))
    wake_source = "chat" if chat_session_id else "delegation"
    if chat_session_id:
        context["chat_session_id"] = chat_session_id
        if chat_channel and chat_channel_external_id:
            context["chat_channel"] = chat_channel
            context["chat_channel_external_id"] = chat_channel_external_id
        # The Copilot's follow-up restrictions key off these two; a wake-up that
        # processes a delegated result must not shed them (it may be reading
        # injected content), so they ride along like the channel does.
        if door is not None:
            context["door"] = door
        if followup is not None:
            context["followup"] = followup
        # So the Copilot's oversight check (_resolve_agent_actor) still sees
        # an operator posting in a colleague's session. Never operator_role.
        if originating_operator is not None:
            context["originating_operator"] = originating_operator
        # A temporary chat's wake-up keeps no notes either (`chat.temporary`).
        if temporary_chat:
            context[TEMPORARY_CHAT_KEY] = True
        # Web only if the turn had it, and the turn's fetch count, so the
        # wake-up answers under the turn's terms (`oc8.runtime.chat_turn`).
        context.update(wake_context(chat_turn, restricted=restricted))
    wake = await repo.create(
        tenant_id=tenant_id,
        agent_id=parent.assigned_agent_id,
        context=context,
        source=wake_source,
        idempotency_key=idempotency_key,
    )
    return wake.id


async def _chat_still_there(db: AsyncSession, chat_session_id: str) -> bool:
    try:
        session_id = uuid.UUID(str(chat_session_id))
    except ValueError:
        return False
    return await db.get(m.ChatSession, session_id) is not None


class RunDeferred(Exception):
    """Not now: this agent already has a run in flight.

    Not an error, and deliberately not a failure state on the run -- the work is
    real and still wanted. The worker leaves the stream entry unacked, so the
    same message comes back after the idle window and is tried again.
    """


class _ConnectionChoice(NamedTuple):
    """The outcome of resolving a run's McpConnection.

    `pinned` says the choice came from an EXPLICIT selection -- the agent's
    own narrowing, or the department's own default-login setting for that
    tool -- rather than from an inherited run context or the untargeted
    legacy department fallback. The caller needs that distinction: only an
    explicit choice is stamped onto the run context (see `execute_run`),
    because only an explicit choice is an identity the container runtime
    would otherwise resolve differently (its own, independent department_id
    lookup would not know a department chose a DIFFERENT connection than
    the one that lookup would guess).

    `connections` is every pin that resolved (one or several). `.connection`
    is the first of those (alphabetically by tool key) so callers that still
    read a single row -- control tools, the in-process `mcp_conn` argument --
    keep a stable primary. A second pin used to be dropped here; it is now
    carried through and stamped as `mcp_connection_ids`.
    """

    connection: m.McpConnection | None
    error: str | None
    pinned: bool = False
    connections: tuple[m.McpConnection, ...] = ()


async def _resolve_mcp_connection(
    db: AsyncSession,
    *,
    agent: m.Agent,
    run_context: dict[str, Any],
    narrowing: dict[str, Any] | None = None,
) -> _ConnectionChoice:
    """Which McpConnection this agent's run uses, and why it can't have one.

    Exactly one of `connection`/`error` is ever set, except for the legitimate
    both-None: an agent that reaches no system at all, which has always been
    allowed and still runs. `connections` may hold several pins when the agent
    was assigned more than one login; `.connection` is still the first of
    those. A non-None `error` is a HARD failure -- the caller fails the run
    with it rather than starting a runtime that would act through the wrong
    login.

    Priority:

    1. An explicit `run.context["mcp_connection_id"]` -- a delegation, or an
       operator's "run against THIS connection". Today's escape hatch, first as
       it has always been, and its unresolvable case keeps its own message.
    2. The agent's own narrowing-pinned login (agent tool login selection
       design), OR -- if the agent has no pin of its own -- the department's
       own `default_connection_id` for that tool (`frame["tools"][key]`,
       `set_department_tools`). An operator assigned this agent (or its
       department) this login for this tool; a pin still always wins over the
       department default when both are set, which is the whole point of
       letting an agent override it.
    3. ANY tool the agent has ENABLED which needs a login, with nothing pinned
       to it AND no department default set for it: an error, never a guess --
       checked across every enabled key BEFORE step 2 can succeed, so a
       correct pin (or default) on one tool cannot mask a missing one on
       another. `PUT /agents/{id}/narrowing` refuses to write this state, so
       reaching it means something bypassed that check (a tool pack that
       gained a login requirement after the agent was configured, a
       department cascade, a direct DB edit). The runtime defends the invariant
       itself rather than trusting the writer.
    4. Otherwise the legacy, department-scoped lookup -- unchanged for every
       connection that predates this design and every department that never
       set an explicit default, and narrowed only by `credential_id IS NULL`
       so it can never hand over a login nobody pinned or defaulted to.
       A login is tenant-global today (`POST /mcp/logins` sets no
       department_id), so that filter changes no live row; it is there so the
       guarantee survives a login that ever does get a department.
    """
    mcp_id = run_context.get("mcp_connection_id")
    if mcp_id:
        # Follows a row consolidation retired or folded (a run queued or
        # suspended before it keeps working).
        conn = await connection_for_context(db, mcp_id)
        if conn is None:
            return _ConnectionChoice(None, f"unknown MCP connection: {mcp_id}")
        return _ConnectionChoice(conn, None)

    # `narrowing` is the run's pinned version (`resolve_version`), so the login
    # a run acts through is the one its version names; the live-row fallback
    # is for a caller with no run behind it.
    if narrowing is None:
        narrowing = agent.narrowing or {}
    raw_tools = narrowing.get("tools") or {}
    tools: dict[str, Any] = raw_tools if isinstance(raw_tools, dict) else {}
    # Sorted so two runs of the same agent always decide identically. Keys are
    # connection NAMES (the frame keys tools by name, not id) -- the same shape
    # `PUT /agents/{id}/narrowing` validates against.
    # A closed frame (a personal department's) grants only what it lists, so a
    # pinned key it lacks selects no login -- the PDP's rule (`frame_allows_key`).
    dept = (
        await db.get(m.Department, agent.department_id) if agent.department_id is not None else None
    )
    frame = (dept.frame or {}) if dept is not None else None
    enabled = sorted(
        key
        for key, policy in tools.items()
        if isinstance(policy, dict) and policy.get("enabled") and frame_allows_key(frame, key)
    )

    #: Which of this agent's enabled tool keys name a Credential-backed login.
    #: One query for the whole set, because the check below has to consider
    #: EVERY enabled key, not just the first one that happens to carry a pin.
    needs_login: set[str] = set()
    if enabled:
        needs_login = set(
            (
                await db.execute(
                    select(m.McpConnection.name).where(
                        m.McpConnection.tenant_id == agent.tenant_id,
                        m.McpConnection.name.in_(enabled),
                        m.McpConnection.credential_id.is_not(None),
                    )
                )
            )
            .scalars()
            .all()
        )

    # The department's own per-tool defaults (department-scoped-agent-authority
    # design's `frame["tools"]`, the same JSONB `set_department_tools` writes).
    # Fetched once, ahead of both loops below: an operator can set
    # `default_connection_id` on a tool to name a specific McpConnection this
    # department's agents use unless they have their own narrowing pin --
    # deliberately checked in BOTH loops below (the missing-pin error and the
    # pin-resolution loop), the same way an agent's own pin is, so a
    # department default satisfies a `needs_login` tool exactly as a pin
    # would, and wins over the untargeted legacy department lookup exactly
    # like a pin does.
    dept_tools: dict[str, Any] = {}
    if enabled and frame is not None:
        raw_dept_tools = frame.get("tools")
        if isinstance(raw_dept_tools, dict):
            dept_tools = raw_dept_tools

    def _dept_default(key: str) -> str | None:
        entry = dept_tools.get(key)
        if isinstance(entry, dict):
            value = entry.get("default_connection_id")
            if isinstance(value, str) and value:
                return value
        return None

    # An unpinned login-requiring tool fails the run even when some OTHER tool
    # is pinned correctly -- UNLESS the department itself named a default
    # connection for this key, which stands in for a pin exactly as the loop
    # below treats it. Returning the other tool's connection here would let
    # a half-configured agent run as though it were fully configured, which is
    # exactly the silent fallback this design forbids -- and it is the promise
    # `set_department_tools` already makes on this function's behalf ("an agent
    # cascaded to enabled without a connection_id is caught at runtime
    # resolution"). That promise has to hold for every enabled key.
    # A login tool the agent chose a login for another way -- its access row
    # (what a consolidated login pin became) or a login enabled for its
    # department -- needs no pin: the login resolver picks it per call.
    for key in sorted(needs_login):
        if await login_chosen(
            db, agent_id=agent.id, department_id=agent.department_id, tool_key=key
        ):
            needs_login.discard(key)

    for key in enabled:
        if key in needs_login and not tools[key].get("connection_id") and not _dept_default(key):
            return _ConnectionChoice(
                None,
                f"tool {key!r} needs a login but none is assigned to this agent: "
                "set connection_id on the agent's narrowing for this tool",
            )

    pinned_conns: list[m.McpConnection] = []
    for key in enabled:
        # The agent's own pin always wins over the department's default --
        # that is the whole point of letting an agent override it.
        pinned_id = tools[key].get("connection_id") or _dept_default(key)
        if not pinned_id:
            continue
        try:
            pinned_uuid = uuid.UUID(str(pinned_id))
        except ValueError:
            # narrowing is operator-supplied JSONB; a malformed pin must fail
            # this run loudly, not raise out of execute_run's pre-try section
            # and take the worker's message handling with it.
            return _ConnectionChoice(
                None, f"tool {key!r} has an unreadable pinned login: {pinned_id!r}"
            )
        # As the gateway reads the run's connections: a row consolidation
        # retired or folded leads to the tool row in its place.
        conn = await connection_for_context(db, pinned_uuid)
        if conn is None:
            return _ConnectionChoice(
                None, f"tool {key!r} is pinned to a login that no longer exists: {pinned_id}"
            )
        # A pin names an id, but a tool key names a CONNECTION NAME -- nothing
        # upstream checks the two agree, so an operator who pastes the wrong id
        # would otherwise have this agent act in a system it was never assigned.
        # Same by-name convention Task 3/4 established; treated as a missing pin.
        if conn.name != key:
            return _ConnectionChoice(
                None,
                f"tool {key!r} is pinned to connection {conn.name!r}, which is a "
                "different tool: re-assign this agent's login for this tool",
            )
        if key in needs_login and conn.credential_id is None and conn.id == pinned_uuid:
            # This key HAS logins; a pin here must select one of them. A shared,
            # department-scoped connection is not a login, and substituting it
            # would be the identity swap the pin exists to prevent.
            return _ConnectionChoice(
                None,
                f"tool {key!r} needs a login, but its pinned connection {pinned_id} "
                "is not one: re-assign this agent's login for this tool",
            )
        pinned_conns.append(conn)
    if pinned_conns:
        # A pin must not silently drop the agent's OTHER enabled tools. Before
        # this, an agent that pinned one login (say `odoo`) and also enabled a
        # department-scoped connection (say `microsoft365`, configured once for
        # the department through its capa form) got only the pinned login: the
        # stamp below is "use exactly these", so the department connection never
        # reached the gateway, and the operator's UI showed it enabled.
        #
        # Only keys the agent itself ENABLED, only keys that need no login
        # (those were already forced to resolve to a pin or a department default
        # above), and only connections of the agent's own department -- the
        # same three filters the legacy lookup below applies, so nothing is
        # reachable here that an unpinned agent would not already have reached.
        pinned_names = {c.name for c in pinned_conns}
        shared_keys = [k for k in enabled if k not in pinned_names and k not in needs_login]
        if shared_keys and agent.department_id is not None:
            # The tool's row (`tool_connection`). A shared row of an
            # integration is left out here: it reaches the run through the
            # policy and the login resolver (`integration_connections`, in
            # both runtimes), exactly as for an unpinned agent.
            for row in await tool_connections(
                db, names=shared_keys, department_id=agent.department_id
            ):
                if row.department_id is not None:
                    pinned_conns.append(row)
        return _ConnectionChoice(
            pinned_conns[0], None, pinned=True, connections=tuple(pinned_conns)
        )

    # Department-scoped integrations are the normal plugin path: an operator
    # configures a tool pack once, then every agent in that department can use
    # its tested connection without the caller knowing an internal MCP
    # connection id. An explicit run context above still wins for
    # advanced/manual use cases.
    legacy = await unconsolidated_connection(db, department_id=agent.department_id)
    return _ConnectionChoice(legacy, None)


async def _nudge_next_of_conversation(tenant_id: uuid.UUID, run: m.AgentRun) -> None:
    """A conversation's run has ended: publish the conversation's next queued
    run now. It was held behind this one (`runtime.busy.holds_run`) and its
    deferred entry would only come back after the redelivery window. A
    duplicate entry is harmless: only a run found `queued` starts. Never
    raises; the redelivery still covers a failure here."""
    if run.state not in {s.value for s in TERMINAL} or not is_conversation_key(run.coalesce_key):
        return
    try:
        async with tenant_session(tenant_id) as db:
            next_id = await db.scalar(
                select(m.AgentRun.id)
                .where(
                    m.AgentRun.agent_id == run.agent_id,
                    m.AgentRun.coalesce_key == run.coalesce_key,
                    m.AgentRun.state == RunState.QUEUED.value,
                )
                .order_by(m.AgentRun.created_at, m.AgentRun.id)
                .limit(1)
            )
        if next_id is not None:
            await publish_run(run_id=next_id, tenant_id=tenant_id)
    except Exception:
        logger.warning("run %s: next run of its conversation not nudged", run.id, exc_info=True)


async def execute_run(message: RunMessage, *, runtime: RuntimeAdapter | None = None) -> None:
    run_id = uuid.UUID(message["run_id"])
    tenant_id = uuid.UUID(message["tenant_id"])
    pending_runs: list[uuid.UUID] = []
    #: Every messenger reply this run's terminal state earned. Collected here
    #: and sent only AFTER the `tenant_session` block below commits -- same reason `pending_runs`
    #: is published only after commit (see the comment at that loop): a
    #: reply sent before the transition/record_assistant_reply write is
    #: durable would hand the user an answer the system never recorded, and
    #: a redelivery would then send it a second time.
    channel_replies: list[_ChannelReply] = []

    with get_tracer().start_as_current_span("run.execute") as span, marks_of(run_id):
        span.set_attribute("run_id", str(run_id))
        span.set_attribute("tenant_id", str(tenant_id))
        # The guard is entered first, so it exits after the session has rolled
        # back: "running" is committed on its own (`mark_agent_running`), and a
        # run whose transaction never commits must not leave it behind.
        async with RunningGuard(tenant_id) as running_guard, tenant_session(tenant_id) as db:
            repo = RunRepository(db)
            run = await repo.get(run_id)
            if run is None or run.state != RunState.QUEUED.value:
                return

            # Claim the run before ANY path below may end it. The agent's run
            # slot first, then the run row -- the order every executor takes
            # them (see the one-run-per-agent check further down for why the
            # slot exists at all). Then the run is read again, under its own
            # lock: two deliveries of ONE run (a republished stranded run whose
            # first entry turned up after all, a reclaim racing the original)
            # both read `queued` above, and the second waits on the slot for the
            # first's commit. Unchecked, it went on to start the run a second
            # time -- the busy check skips this run's own id -- or, on the early
            # exits below (agent missing, hire gate, cancel drain, organisation
            # inactive), recorded the same ending and activity event twice.
            #
            # The slot is an advisory lock, not the agent ROW: on the in-process
            # runtime this transaction lasts the whole run, model calls
            # included, and a row lock here made every write to the agent (a
            # model switch, a pause, the Copilot's own sync) wait for the run to
            # end (`oc8.runtime.agent_status`).
            await take_run_slot(db, run.agent_id)
            claimed = await db.get(m.AgentRun, run_id, with_for_update=True, populate_existing=True)
            if claimed is None or claimed.state != RunState.QUEUED.value:
                logger.info(
                    "run %s is %s, taken by another delivery; leaving it",
                    run_id,
                    claimed.state if claimed is not None else "gone",
                )
                return
            run = claimed
            # Gated on the server-set source alone: a rehearsal-source run
            # whose context names no suite is no ordinary run either -- it
            # fails below (`_act_as_rehearsing_member`), never runs for real.
            if run.source in (REHEARSAL_SOURCE, BATCH_SOURCE):
                # A test run leaves no line in the activity feed, whichever
                # way it ends (`keep_off_the_feed`); nor does a batch row,
                # whose thousand runs would bury every other line there.
                keep_off_the_feed(db)
            works_for_run(db, run.id)
            # Whatever it is told of other runs may have grown since it was made.
            await inherit_areas(db, run)

            span.set_attribute("agent_id", str(run.agent_id))
            agent = await db.get(m.Agent, run.agent_id)
            if agent is None:
                error = "agent not found"
                await merge_context(db, run, {"error": error})
                # Its next turn could not run either: cancelled, not carried.
                await _end_queued_inputs(db, run, carry_over=False)
                await repo.transition(run, RunState.FAILED)
                await record_activity(
                    db,
                    tenant_id=tenant_id,
                    agent_id=run.agent_id,
                    status="error",
                    message=f"Run failed: {error}",
                )
                logger.warning("run %s marked FAILED: %s", run_id, error)
                logger.info("run %s finished in state %s", run_id, RunState.FAILED.value)
                record_run_outcome(RunState.FAILED.value)
                return
            # The status this run may overwrite from here on: every later write
            # is a compare-and-set against it (`oc8.runtime.agent_status`).
            remember_claimed_status(db, agent)
            if run.source == REHEARSAL_SOURCE:
                # A test run is not the agent at work: its status stays as it
                # is. It runs as the member who started the suite -- or not at
                # all: never unattributed.
                leave_status_alone(db, agent)
                unattributed = await _act_as_rehearsing_member(db, run, agent)
                if unattributed is not None:
                    await merge_context(db, run, {"error": unattributed})
                    await _end_queued_inputs(db, run, carry_over=False)
                    await repo.transition(run, RunState.FAILED)
                    logger.warning("run %s marked FAILED: %s", run_id, unattributed)
                    record_run_outcome(RunState.FAILED.value)
                    return

            if agent.deleted_at is not None:
                # An archived agent does no more work. Deleting it cancels its
                # open runs (`oc8.agents.retire`), but a run can still be queued
                # for it afterwards -- a delegation, a handoff, a channel, a
                # trigger from before -- and every one of them passes through here.
                await merge_context(
                    db,
                    run,
                    {"cancellation_kind": AGENT_ARCHIVED, "output": AGENT_ARCHIVED_OUTPUT},
                )
                # Compare-and-set, as on the cancel drain below: an archived
                # agent does not stay "running" once its last run is drained.
                await settle_agent_status(db, agent, "idle")
                await _end_queued_inputs(db, run, carry_over=False)
                await repo.transition(run, RunState.INTERRUPTED)
                await record_activity(
                    db,
                    tenant_id=tenant_id,
                    agent_id=agent.id,
                    status="error",
                    message=f"{agent.name}: {AGENT_ARCHIVED_OUTPUT}",
                )
                logger.info("run %s interrupted before start (agent archived)", run_id)
                record_run_outcome(RunState.INTERRUPTED.value)
                return

            if agent.status == "pending_approval":
                # Hire gate (§5.5 A4): a pending agent must not run via ANY enqueue
                # path (delegation, cron/triggers, HTTP). The executor is the single
                # choke point all run sources funnel through, so enforce the invariant
                # here, not only at the HTTP /run endpoint.
                error = "agent awaiting hire approval"
                await merge_context(db, run, {"error": error})
                # Its next turn would meet the same gate: cancelled.
                await _end_queued_inputs(db, run, carry_over=False)
                await repo.transition(run, RunState.FAILED)
                await record_activity(
                    db,
                    tenant_id=tenant_id,
                    agent_id=agent.id,
                    status="error",
                    message=f"{agent.name} could not run: {error}",
                )
                logger.warning("run %s marked FAILED: %s", run_id, error)
                logger.info("run %s finished in state %s", run_id, RunState.FAILED.value)
                record_run_outcome(RunState.FAILED.value)
                return

            # Honor a cancel recorded while queued (§7.2): the endpoint records a
            # run_cancellation row rather than writing agent_run (a running executor
            # holds that row's lock). The executor is the sole state mutator, so it
            # applies the cancel here -- BEFORE the runtime is ever invoked. Normal
            # return acks the stream entry, draining it.
            cancel_kind = await _cancellation_kind(db, run_id)
            if cancel_kind is not None:
                await merge_context(db, run, {"cancellation_kind": cancel_kind})
                # Free the agent -- UNLESS it is deliberately paused (budget hard-stop
                # or supervision). A budget hard-stop (§15.4 A2) freezes an idle agent
                # AND cancels its queued run; draining that run here must NOT un-freeze
                # the agent (it would also orphan pause_reason="budget", poisoning the
                # scope's idempotency check). An operator-cancelled run of a normal
                # (unpaused) agent still frees it, as before. Compare-and-set, and
                # never over a pause: the agent row is not locked, so a hard-stop
                # may have paused it since the claim read it.
                await settle_agent_status(db, agent, "idle")
                # Stop means stop: what was queued for after this run is
                # cancelled with it.
                await _end_queued_inputs(db, run, carry_over=False)
                await repo.transition(run, RunState.INTERRUPTED)
                logger.info("run %s interrupted before start (cancelled while queued)", run_id)
                record_run_outcome(RunState.INTERRUPTED.value)
                return

            # The organisation may not run background work: a run that was
            # already queued (or re-published without going through
            # enqueue_run) stops here, before the runtime is ever invoked.
            if not await tenant_may_run(tenant_id):
                await merge_context(
                    db,
                    run,
                    {"cancellation_kind": TENANT_INACTIVE_KIND, "output": TENANT_INACTIVE_OUTPUT},
                )
                await settle_agent_status(db, agent, "idle")
                # Its next turn could not run either: cancelled.
                await _end_queued_inputs(db, run, carry_over=False)
                await repo.transition(run, RunState.INTERRUPTED)
                await record_activity(
                    db,
                    tenant_id=tenant_id,
                    agent_id=agent.id,
                    status="error",
                    message=f"{agent.name}: {TENANT_INACTIVE_OUTPUT}",
                )
                logger.info("run %s interrupted before start (organisation not active)", run_id)
                record_run_outcome(RunState.INTERRUPTED.value)
                return

            # Paused: nothing starts the agent automatically -- nor a run an
            # automatic source queued before the pause (`oc8.agents.pause`).
            # A run that already started and parked is re-queued by a
            # person's answer, not by its source: it goes on. A person's own
            # runs (manual, chat, a decision) run as before.
            if (
                is_paused(agent)
                and starts_automatically(run)
                and not await _has_started(db, run_id)
            ):
                await merge_context(
                    db,
                    run,
                    {"cancellation_kind": AGENT_PAUSED, "output": AGENT_PAUSED_OUTPUT},
                )
                # Never over the pause: compare-and-set keeps it.
                await settle_agent_status(db, agent, "idle")
                await _end_queued_inputs(db, run, carry_over=False)
                await repo.transition(run, RunState.INTERRUPTED)
                await _audit_paused_drop(db, run, agent)
                await _after_paused_drop(db, repo, run, agent)
                await record_activity(
                    db,
                    tenant_id=tenant_id,
                    agent_id=agent.id,
                    status="error",
                    message=f"{agent.name}: {AGENT_PAUSED_OUTPUT}",
                )
                logger.info("run %s interrupted before start (agent paused)", run_id)
                record_run_outcome(RunState.INTERRUPTED.value)
                return

            # ONE run per agent at a time. Nothing enforced this: the executor
            # set agent.status = "running" and never asked whether it already
            # was -- which is why two containers named for one agent were seen
            # working the same queue, each reaching for the same ticket. The
            # coalescer folds a repeat of the SAME trigger; this covers the rest
            # (a manual start during a cron run, two triggers, a redelivery).
            #
            # Deferred, not dropped: the work is real, it is merely not this
            # agent's turn yet. Leaving the stream entry unacked redelivers it
            # after the idle window, which is a retry with backoff for free.
            #
            # The agent's run slot is taken first, and that lock is what makes
            # this correct with more than one worker. Without it the check and
            # the transition are two statements with a gap between them: two
            # workers both find nothing running, both start, and the agent has
            # two containers again -- the exact bug this guard exists to
            # prevent, reintroduced by the fix for it. An isolated run releases
            # the slot with the commit before its container runs; after the
            # transition, RUNNING is its own guard. An in-process run holds it
            # to the end, so a second run of the agent waits rather than defers.
            # (The slot is already taken: see "Claim the run" above.)
            #
            # A run of a conversation also waits for every earlier run of the
            # same conversation that has not ended -- a held reply, or one
            # queued again after its approval -- so the customer's next
            # message never answers first (`runtime.busy`, shared with the
            # stranded-run sweep).
            this, other = aliased(m.AgentRun), aliased(m.AgentRun)
            busy = (
                await db.execute(
                    select(other.id)
                    .select_from(this)
                    .join(other, holds_run(this, other))
                    .where(this.id == run.id)
                    .limit(1)
                )
            ).scalar_one_or_none()
            if busy is not None:
                logger.info(
                    "run %s deferred: agent %s is already working on run %s",
                    run_id,
                    run.agent_id,
                    busy,
                )
                raise RunDeferred(str(run_id))

            await repo.transition(run, RunState.RUNNING)
            # Reflect the in-flight run on the agent so the office view stays live
            # (the old inline endpoint did this; the durable path must too) --
            # committed on its own, so this transaction never holds the row, and
            # only over the status the claim read (never over a pause or a stop
            # that landed since). From here a failure that rolls this
            # transaction back puts the status back (`RunningGuard`).
            claimed_status = expected_status(db, agent)
            if await mark_agent_running(tenant_id, db, agent) and claimed_status is not None:
                running_guard.arm(agent.id, claimed_status)

            pinned = await resolve_version(db, run, agent)
            # The chat's model choice (spec §2.3): resolve_version already fell
            # back to the default if it is not a chat-enabled model; this writes
            # the one audit line saying so.
            from oc8.chat.model_choice import audit_model_override

            await audit_model_override(db, run=run, agent=agent)
            choice = await _resolve_mcp_connection(
                db,
                agent=agent,
                run_context=run.context,
                narrowing=pinned["narrowing"] or {},
            )
            mcp_conn, mcp_error = choice.connection, choice.error
            if mcp_error is not None:
                # Loud on purpose: acting through the wrong login is worse than
                # not acting. The run FAILS with the reason on it and an error
                # activity event, exactly as an unresolvable explicit
                # mcp_connection_id has always done.
                error = mcp_error
                await merge_context(db, run, {"error": error})
                await note_unmade_calls(db, run)
                await settle_agent_status(db, agent, "idle")
                # No input arrives until this commits; asked before the
                # transition, as at every other end.
                await lock_run_inputs(db, tenant_id=tenant_id, run_id=run.id)
                ended_here = await _run_still_open(db, run)
                await repo.transition(run, RunState.FAILED)
                if ended_here:
                    # The chat's answer, then what was queued for after it.
                    # Its messenger sender is not told here, as before.
                    await answer_failed_chat_end(db, run)
                await record_activity(
                    db,
                    tenant_id=tenant_id,
                    agent_id=agent.id,
                    status="error",
                    message=f"{agent.name} failed: {error}",
                )
                logger.warning("run %s marked FAILED: %s", run_id, error)
                logger.info("run %s finished in state %s", run_id, RunState.FAILED.value)
                record_run_outcome(RunState.FAILED.value)
                return

            if choice.pinned:
                # Container parity. The isolated runtime never reads `mcp_conn`;
                # its container resolves connections for itself, through
                # mcp_gateway._connections and internal_agent._load -- and the
                # only per-run signal either of those honours is this context
                # key, which both already treat as "use exactly this, nothing
                # else". Without the stamp a pinned agent silently reached its
                # DEPARTMENT's shared connection under OC8_AGENT_ISOLATION while
                # the operator's UI showed a login assigned: precisely the silent
                # borrowing this design forbids, and a break of the standing
                # in-process/container parity rule.
                #
                # ONLY for a pin. Stamping a department connection would collapse
                # _connections()'s deliberate multi-connection list back to one,
                # undoing the fix its own docstring records.
                #
                # Two pins cannot share a single mcp_connection_id -- that is
                # exactly how the second login used to vanish. The list is what
                # `_connections` reads; the single id stays as the stable
                # primary for control tools that still load one row.
                pinned_rows = choice.connections or ((mcp_conn,) if mcp_conn is not None else ())
                if pinned_rows:
                    stamp: dict[str, Any] = {
                        "mcp_connection_id": str(pinned_rows[0].id),
                        "mcp_connection_ids": [str(c.id) for c in pinned_rows],
                    }
                    await merge_context(db, run, stamp)
            await note_connected(db, run)

            # Raw {bucket_key, content_type} pointers only (Task 6) -- the actual
            # bytes are fetched one layer down, at run-preamble time, so this
            # module (which drives runs generically) never has to import
            # oc8.storage.s3 itself.
            task_images_raw = run.context.get("task_images", [])
            clarifications = run.context.get("clarifications", [])

            # Resume after a value-gated tool approval: tell the leg to perform
            # exactly the approved calls (and skip the rejected ones), and hand
            # the engine the per-call verdicts so it executes them instead of
            # suspending again.
            approvals = run.context.get("resolved_tool_approvals", [])
            pre_decided = None
            from oc8.runtime.approval_resume import (
                live_decisions,
                pre_decided_map,
                resume_told,
                with_decisions,
            )

            if approvals:
                # Each approval covers one run of its call: what earlier legs
                # used up is no longer a decision (`claim_approval`).
                pre_decided = await live_decisions(
                    db, context=run.context, tenant_id=run.tenant_id, task_id=run.task_id
                )
            # What is left to do of them, None when nothing is: told now, before
            # this leg uses any up.
            decided_text = resume_told(pre_decided) if pre_decided is not None else None
            decided_so_far = with_decisions("", pre_decided)
            # A person's answer woke this leg: it goes on with the task and the
            # answer, and the decisions stand beside them.
            answered = False
            if decided_text is not None and clarifications:
                from oc8.runtime.clarification import woken_by_an_answer

                answered = await woken_by_an_answer(db, run.id)
            # The calls the legs before this one recorded: this leg's final
            # write replaces `toolCalls` with its own, so a resumed run would
            # lose the reads that led up to its held write (E2E F10).
            resumed_leg = bool(
                approvals or clarifications or run.context.get("resolved_direct_access")
            )
            # Every leg keeps them (`_all_legs_calls`), not only a resumed one.
            earlier_calls = list(run.context.get("toolCalls") or [])
            # Where this leg's own calls begin in the stored list. Set when
            # the leg first starts and cleared by its final write, so a mark
            # found here was left by an attempt of this leg that never
            # finished: its calls, stored as it went, may come again in this
            # leg's result (`_merge_leg_calls`).
            leg_from: int | None = None
            if resumed_leg:
                marked = run.context.get("legCallsFrom")
                if isinstance(marked, int) and not isinstance(marked, bool):
                    leg_from = marked
                else:
                    await merge_context(
                        db,
                        run,
                        {
                            "legCallsFrom": len(earlier_calls)
                            if isinstance(earlier_calls, list)
                            else 0
                        },
                    )
            # The resume text tells only the answer that woke this leg. Both
            # lists accumulate over the run, so an unconsumed offer answer is
            # the waker: the run carries on with the request (a held write's
            # instruction would tell it to stop). Consumed here, so the next
            # leg -- woken by a held write -- is not told it again.
            resolved_access = run.context.get("resolved_direct_access")
            if isinstance(resolved_access, dict):
                from oc8.runtime.run_context import take_direct_access_answer

                await take_direct_access_answer(db, run)

            def _with_clarifications(task_text: str) -> str:
                """The task with the clarifications answered so far."""
                if not clarifications:
                    return task_text
                from oc8.runtime.run_inputs import format_clarification_answers

                return (
                    f"{task_text}\n\nClarifications:\n"
                    f"{format_clarification_answers(clarifications)}"
                )

            def _with_resume(task_text: str) -> str:
                """The task as this leg tells it: clarifications answered so
                far, then what woke it -- a held call's decision in place of
                the task, unless it was an answer."""
                task_text = _with_clarifications(task_text)
                if isinstance(resolved_access, dict):
                    from oc8.copilot.direct_access import direct_access_resume_text

                    return direct_access_resume_text(task_text, resolved_access)
                if decided_text is not None and not answered:
                    return decided_text
                return f"{task_text}{decided_so_far}"

            def _chat_resume(context: dict[str, Any]) -> Resume | None:
                """A chat turn's leg woken by a decision, as the in-process
                engine is told it: the conversation and the turn stay, the
                run's own work so far and the decision follow them. None for
                any other leg, which keeps today's text."""
                try:
                    is_chat_turn = chat_replay_of(context) is not None
                except (TypeError, ValueError):
                    is_chat_turn = False
                if not is_chat_turn:
                    return None
                if isinstance(resolved_access, dict):
                    from oc8.copilot.direct_access import direct_access_resume_note

                    instruction = direct_access_resume_note(resolved_access)
                elif decided_text is not None:
                    instruction = decided_text
                else:
                    return None
                digest: str | None = None
                try:
                    digest = build_work_digest(
                        context.get("toolCalls") or [],
                        run_id=run_id,
                        restricted=bool(context.get("contains_restricted")),
                    )
                except Exception:
                    # Never fail the turn over its digest.
                    logger.warning("resume digest for run %s failed", run_id, exc_info=True)
                return Resume(own_work_digest=digest, instruction=instruction)

            # The run's own task, which is the in-process engine's; another
            # runtime gets it flattened once the runtime is known, below. A
            # chat turn's resumed leg keeps its turn (`chat_resume`).
            chat_resume = _chat_resume(run.context or {})
            own_task = str(run.context.get("task", ""))
            task_text = (
                _with_clarifications(own_task)
                if chat_resume is not None
                else _with_resume(own_task)
            )

            # Set by delegate_task (§7) when this run is a delegated sub-task, and by
            # the wake-up when a team lead is re-queued. Absent for an ordinary run.
            parent_raw = run.context.get("parent_task_id")
            # A rehearsal wakes no lead, whatever its context says.
            parent_task_id = (
                uuid.UUID(str(parent_raw)) if parent_raw and not is_rehearsal(run) else None
            )
            delegation_depth = int(run.context.get("delegation_depth", 0))
            originating_operator = run.context.get("originating_operator")
            # Where the answer's record links were issued (`link_scope`); read
            # here, while `run` is live.
            links_context = {"chat_session_id": run.context.get("chat_session_id")}

            stopped_by_gate = False
            stopped_by_owner_change = False
            stopped_by_archive = False
            forced_stop = False

            async def _cancel_check() -> bool:
                nonlocal stopped_by_gate, stopped_by_owner_change, stopped_by_archive
                # Per-step cancel probe (§7.2). Reads the run_cancellation table --
                # a row this transaction does NOT lock -- so under READ COMMITTED it
                # sees the cancel endpoint's committed insert at the next step
                # boundary. Signalling off the locked agent_run row is the deadlock
                # fix; see RunCancellation.
                #
                # The organisation's activity gate is asked at the same step
                # boundary; when it is what stopped the run, the kind written
                # below is "tenant_inactive" rather than an operator interrupt.
                if await _cancellation_kind(db, run_id) is not None:
                    return True
                # The agent was deleted while this run was going: retiring it
                # wrote a cancel row, unless the run started at that very moment.
                if await agent_archived(db, agent.id):
                    stopped_by_archive = True
                    return True
                if not await tenant_may_run(tenant_id):
                    stopped_by_gate = True
                    return True
                # Words the run already received, now under another person's
                # account: stop rather than act on them (run_inputs).
                from oc8.runtime.run_inputs import steering_went_stale

                if await steering_went_stale(db, run):
                    stopped_by_owner_change = True
                    return True
                return False

            async def _inbox_check() -> list[str]:
                # Per-step operator-message probe (live steering). Same unlocked
                # append-only table + READ COMMITTED pattern as _cancel_check.
                # Returns undelivered messages oldest-first and marks them
                # delivered so each is injected exactly once.
                rows = (
                    (
                        await db.execute(
                            select(m.RunMessage)
                            .where(
                                m.RunMessage.run_id == run_id,
                                m.RunMessage.delivered.is_(False),
                            )
                            .order_by(m.RunMessage.created_at)
                        )
                    )
                    .scalars()
                    .all()
                )
                bodies: list[str] = []
                for row in rows:
                    bodies.append(row.body)
                    row.delivered = True
                    if run is not None:
                        author = await member_asker(db, tenant_id, row.author)
                        await record_text_author(db, run, author.member_id)
                if rows:
                    await db.flush()
                return bodies

            run_error: str | None = None
            local_model_needed = False
            #: The answer with its numbers.
            chat_answer = ""
            try:
                # The pinned runtime_ref, so a runtime assignment not yet
                # published cannot move a run already in flight (or resumed)
                # onto a different runtime.
                runtime_adapter = runtime or await resolve_runtime(
                    db, tenant_id=tenant_id, agent=agent, runtime_ref=pinned["runtime_ref"]
                )
                if not runs_in_process(runtime_adapter):
                    # A chat run carries its turn, not its transcript: the
                    # in-process engine reads the conversation itself, every
                    # other runtime gets it as one text -- by the same rule:
                    # what is restricted goes to a local model only.
                    from oc8.agent.control_tools import pinned_model_locality
                    from oc8.chat.turn_context import flattened_task_text_for_model

                    flattened, restricted = await flattened_task_text_for_model(
                        db, run, model_locality=await pinned_model_locality(db, agent, pinned)
                    )
                    if restricted:
                        # Before its first model call, and so that its answer
                        # is stored as restricted.
                        await merge_context(db, run, {"contains_restricted": True})
                    task_text = _with_resume(only_own_marks(flattened))
                # Only the in-process engine reads a conversation, so only it
                # is told a resume after one; its signature alone takes it.
                in_process_only: dict[str, Any] = (
                    {"resume": chat_resume}
                    if chat_resume is not None and runs_in_process(runtime_adapter)
                    else {}
                )
                # One heartbeat for every runtime, wrapped here rather than
                # inside each adapter: there are three of them, and a liveness
                # signal one of them forgets does not read as "unknown", it
                # reads as a death.
                agent_id = agent.id
                async with heartbeat(tenant_id=tenant_id, run_id=run_id):
                    # Watched for a forced stop the whole time it works: one
                    # aborts the call in flight rather than waiting for the
                    # next step boundary (`_until_forced`).
                    outcome = await _until_forced(
                        runtime_adapter.execute(
                            db,
                            agent=agent,
                            task_text=task_text,
                            tenant_id=tenant_id,
                            run_id=run_id,
                            mcp_conn=mcp_conn,
                            parent_task_id=parent_task_id,
                            delegation_depth=delegation_depth,
                            cancel_check=_cancel_check,
                            inbox_check=_inbox_check,
                            pre_decided=pre_decided,
                            originating_operator=(
                                str(originating_operator) if originating_operator else None
                            ),
                            task_images_raw=task_images_raw,
                            **in_process_only,
                        ),
                        db=db,
                        tenant_id=tenant_id,
                        run_id=run_id,
                    )
                if isinstance(outcome, ForcedStop) and outcome.leftover is not None:
                    # The call would not unwind and has the run's session: the
                    # run ends on a session of its own, and nothing below
                    # touches the old one.
                    await _end_after_abandoned_call(
                        db,
                        tenant_id=tenant_id,
                        run_id=run_id,
                        agent_id=agent_id,
                        leftover=outcome.leftover,
                    )
                    return
                if isinstance(outcome, ForcedStop):
                    # Ended as an operator's stop, below, like one seen at a
                    # step boundary -- with what was in flight cut off. The
                    # leg's tool calls lived in the engine and end with it.
                    forced_stop = True
                    rolled_back = await _session_after_force(db, tenant_id)
                    if rolled_back:
                        await db.refresh(agent)
                    # Rolled back, the row lock went with the transaction:
                    # taken again before this executor decides the ending.
                    stopped_run = await repo.get(run_id, for_update=rolled_back)
                    if rolled_back and stopped_run is not None:
                        await _record_discarded_leg(
                            db,
                            run=stopped_run,
                            agent_id=agent_id,
                            cut_statement=outcome.cut_statement,
                        )
                    if stopped_run is not None:
                        run = stopped_run
                    result = RunResult(
                        # None only on a first leg cut off before its task
                        # existed: the run then keeps the task it had.
                        task_id=cast(uuid.UUID, await _leg_task(db, run, agent_id)),
                        agent_id=agent_id,
                        status="interrupted",
                        output=FORCE_STOP_OUTPUT,
                    )
                else:
                    result = outcome
                    # An outside runtime's answer passed no gate of oc8's yet.
                    result.output = answer_only(result.output)
                    # One check for every runtime and every destination: the
                    # saved run output, the chat message, messenger doors and a
                    # parent's wake all read `result.output` after this line
                    # (spec §5). Scoped like the run's tool calls were: by its
                    # conversation, else its task chain (the result's task; the
                    # row gets it only further down). The context was read
                    # before the runtime ran: the isolated runtime's commit
                    # expires `run`.
                    scope = await link_scope(db, context=links_context, task_id=result.task_id)
                    chat_answer = await vet_answer_links(
                        db, tenant_id=tenant_id, scope=scope, text=result.output
                    )
                    # Only the chat message lists what its numbers stand for. Checked
                    # once more: a source has an address and a name of its own.
                    said = await worded(db, await repo.get(run_id), chat_answer)
                    result.output = (
                        await vet_answer_links(db, tenant_id=tenant_id, scope=scope, text=said)
                        if said != chat_answer
                        else chat_answer
                    )
            except Exception as exc:  # persist failure, never crash the worker
                run_error = repr(exc)
                local_model_needed = isinstance(exc, ClassificationViolation)

            # The isolated runtime commits this session while its container runs
            # (to release the agent_run row lock), which expires `run`. Re-fetch a
            # live object so the transitions below don't lazy-load in a sync path.
            refreshed = await repo.get(run_id)
            if refreshed is not None:
                run = refreshed

            if run_error is not None:
                # A runtime that broke before it told the run which task it opened.
                run.task_id = await _leg_task(db, run, agent.id)
                noted = {LOCAL_MODEL_NEEDED_KEY: True} if local_model_needed else {}
                await merge_context(db, run, {"error": run_error, **noted})
                await settle_agent_status(db, agent, "idle")
                # Failure-reassignment (§7): a genuinely failed sub-task (an
                # exception in run_agent -- the first-party runtime signals failure
                # this way, never via status="failed") must still wake its team lead
                # so the lead can re-delegate. Best-effort and defensively wrapped:
                # a wake failure must never stop the run being marked FAILED or
                # crash the worker.
                try:
                    wake_id = await _maybe_wake_parent(
                        db,
                        repo=repo,
                        tenant_id=tenant_id,
                        parent_task_id=parent_task_id,
                        delegation_depth=delegation_depth,
                        finished_agent_id=run.agent_id,
                        sub_task_label=task_text,
                        output=run_error,
                        succeeded=False,
                        mcp_conn=mcp_conn,
                        chat_session_id=(run.context or {}).get("chat_session_id"),
                        chat_channel=(run.context or {}).get("chat_channel"),
                        chat_channel_external_id=(run.context or {}).get(
                            "chat_channel_external_id"
                        ),
                        door=(run.context or {}).get("door"),
                        followup=(run.context or {}).get("followup"),
                        originating_operator=(run.context or {}).get("originating_operator"),
                        acting=await _acting_person(db, run),
                        trigger_id=(run.context or {}).get("trigger_id"),
                        for_person=(run.context or {}).get(FOR_PERSON),
                        for_member=(run.context or {}).get(FOR_MEMBER),
                        temporary_chat=is_temporary_run(run.context),
                        chat_turn=(run.context or {}).get(CHAT_TURN_KEY),
                        restricted=bool((run.context or {}).get("contains_restricted")),
                        finished_run_id=run.id,
                        flow_tree=flow_tree_keys(run.context),
                    )
                    if wake_id is not None:
                        pending_runs.append(wake_id)
                except Exception:
                    logger.exception("run %s: failed to wake parent after sub-task failure", run_id)
                await sync_run_output(db, tenant_id=tenant_id, run_id=run_id)
                # As at every end: no input arrives until this commits.
                await lock_run_inputs(db, tenant_id=tenant_id, run_id=run.id)
                # Asked before the transition, which leaves a run somebody
                # else ended as they left it: only an end of ours answers.
                ended_here = await _run_still_open(db, run)
                await repo.transition(run, RunState.FAILED)
                await record_activity(
                    db,
                    tenant_id=tenant_id,
                    agent_id=agent.id,
                    status="error",
                    message=f"{agent.name} failed: {task_text[:80]}",
                    detail=run_error[:500],
                )
                logger.warning("run %s marked FAILED: %s", run_id, run_error)
                logger.info("run %s finished in state %s", run_id, RunState.FAILED.value)
                record_run_outcome(RunState.FAILED.value)
                # This path -- an exception out of the runtime -- reached
                # FAILED without ever calling `record_assistant_reply`, so a
                # chat turn whose run crashed left the transcript with the
                # user's message and nothing after it, on every surface, for
                # ever. The generic status branch below has always recorded
                # one; this one now does too.
                await _answer_failed_chat_run(db, run, channel_replies, ended_here=ended_here)
            else:
                pending_runs.extend(result.pending_runs)
                if result.status == "waiting_for_input":
                    from oc8.runtime.clarification import (
                        RepeatedClarification,
                        request_clarification,
                    )

                    # A clarification ask must write the open Clarification AND
                    # stash pending_question -- not just flip state -- so handle it
                    # in a dedicated branch rather than via _STATUS_TO_STATE (which
                    # only ever flips state). request_clarification itself performs
                    # the WAITING_FOR_INPUT transition; adding waiting_for_input to
                    # _STATUS_TO_STATE too would attempt a second transition on an
                    # already-transitioned run and fail the state guard.
                    # A park ends this leg: the sandbox is gone, so what it
                    # left in /workspace/output must be stored now, like on
                    # every other way a leg ends.
                    await sync_run_output(db, tenant_id=tenant_id, run_id=run_id)
                    run.task_id = result.task_id
                    await merge_context(
                        db,
                        run,
                        {
                            "output": result.output,
                            # A resumed leg settles its held calls and numbers on from the
                            # earlier legs (`_merge_leg_calls`); any other leg keeps the
                            # earlier legs' calls ahead of its own (`_all_legs_calls`).
                            **(
                                {
                                    "toolCalls": await _resumed_leg_calls(
                                        db,
                                        run,
                                        earlier=earlier_calls,
                                        decided=pre_decided_map(approvals),
                                        leg=result.tool_calls,
                                        leg_from=leg_from,
                                    ),
                                    "legCallsFrom": None,
                                }
                                if resumed_leg
                                else _all_legs_calls(earlier_calls, result.tool_calls)
                            ),
                            "contains_restricted": bool(run.context.get("contains_restricted"))
                            or result.contains_restricted,
                            **_leg_model(result),
                            "steps": result.steps,
                            "stepTimings": result.step_timings,
                            "pending_question": result.output,
                            "rendered_components": result.rendered_components,
                            "todos": result.todos,
                        },
                    )
                    try:
                        # Mirror the waiting_for_approval path: the run is
                        # suspended, not finished, so the agent is NOT idled
                        # here. (Unlike waiting_for_approval, the engine's
                        # ask_user path doesn't set agent.status itself either
                        # -- it's simply left as "running".)
                        from oc8.chat.questions import (
                            QuestionError,
                            format_for_messenger,
                            questions_from_json,
                        )

                        try:
                            parked_questions = (
                                questions_from_json(result.pending_questions)
                                if result.pending_questions
                                else None
                            )
                        except QuestionError:
                            # Validated when asked; a verdict that no longer
                            # parses parks as the plain readable question.
                            logger.warning("run %s: unreadable pending questions", run_id)
                            parked_questions = None
                        await request_clarification(
                            db, run=run, question=result.output, questions=parked_questions
                        )
                        await _apply_entered_mode(db, run)
                        from oc8.copilot.followups import load_responsibility_for_run

                        # Only the Copilot's own turns (source chat) wait on the
                        # person; a delegated worker's question is not theirs.
                        parked_resp = (
                            await load_responsibility_for_run(db, run=run)
                            if run.source == "chat"
                            else None
                        )
                        if parked_resp is not None and parked_resp.state == "active":
                            parked_resp.state = "waiting"
                        logger.info("run %s waiting for input", run_id)
                        record_run_outcome(RunState.WAITING_FOR_INPUT.value)
                        # A park is not an outcome, so `record_assistant_reply`
                        # is deliberately NOT called here -- the question lives
                        # on the Clarification, and the Chat UI reads it there.
                        # The Telegram sender has no such screen in front of
                        # them, though, so without a word here their last
                        # message is answered by "Bin dran" and then silence,
                        # for ever.
                        # A door without buttons: structured questions go out
                        # numbered, and the reply ("1,3") answers them
                        # (channels/dispatch.py).
                        await _reply_on_channel(
                            db,
                            run,
                            channel_replies,
                            format_for_messenger(parked_questions)
                            if parked_questions
                            else _CHAT_NEEDS_INPUT,
                            quotes=bool(parked_questions),
                            question=True,
                        )
                    except RepeatedClarification as exc:
                        # The agent asked the identical question twice on this
                        # run without acting on the answer in between. Parking
                        # a THIRD time would just hand the human the same
                        # question again -- fail loud instead, the same shape
                        # as any other run_error, so this reads in the UI and
                        # the audit trail exactly like one.
                        run_error = str(exc)
                        await merge_context(db, run, {"error": run_error})
                        await settle_agent_status(db, agent, "idle")
                        try:
                            wake_id = await _maybe_wake_parent(
                                db,
                                repo=repo,
                                tenant_id=tenant_id,
                                parent_task_id=parent_task_id,
                                delegation_depth=delegation_depth,
                                finished_agent_id=run.agent_id,
                                sub_task_label=task_text,
                                output=run_error,
                                succeeded=False,
                                mcp_conn=mcp_conn,
                                chat_session_id=(run.context or {}).get("chat_session_id"),
                                chat_channel=(run.context or {}).get("chat_channel"),
                                chat_channel_external_id=(run.context or {}).get(
                                    "chat_channel_external_id"
                                ),
                                door=(run.context or {}).get("door"),
                                followup=(run.context or {}).get("followup"),
                                originating_operator=(run.context or {}).get(
                                    "originating_operator"
                                ),
                                acting=await _acting_person(db, run),
                                trigger_id=(run.context or {}).get("trigger_id"),
                                for_person=(run.context or {}).get(FOR_PERSON),
                                for_member=(run.context or {}).get(FOR_MEMBER),
                                temporary_chat=is_temporary_run(run.context),
                                chat_turn=(run.context or {}).get(CHAT_TURN_KEY),
                                restricted=bool((run.context or {}).get("contains_restricted")),
                                finished_run_id=run.id,
                                flow_tree=flow_tree_keys(run.context),
                            )
                            if wake_id is not None:
                                pending_runs.append(wake_id)
                        except Exception:
                            logger.exception(
                                "run %s: failed to wake parent after sub-task failure", run_id
                            )
                        await sync_run_output(db, tenant_id=tenant_id, run_id=run_id)
                        # As at every end: no input arrives until this commits.
                        await lock_run_inputs(db, tenant_id=tenant_id, run_id=run.id)
                        ended_here = await _run_still_open(db, run)
                        await repo.transition(run, RunState.FAILED)
                        await _apply_entered_mode(db, run)
                        await record_activity(
                            db,
                            tenant_id=tenant_id,
                            agent_id=agent.id,
                            status="error",
                            message=f"{agent.name} failed: {task_text[:80]}",
                            detail=run_error[:500],
                        )
                        logger.warning("run %s marked FAILED: %s", run_id, run_error)
                        logger.info("run %s finished in state %s", run_id, RunState.FAILED.value)
                        record_run_outcome(RunState.FAILED.value)
                        # Same gap the crash path had: without this the member's
                        # answer stays the chat's last line for ever.
                        await _answer_failed_chat_run(
                            db, run, channel_replies, ended_here=ended_here
                        )
                else:
                    run.task_id = result.task_id
                    await merge_context(
                        db,
                        run,
                        {
                            "output": result.output,
                            # A resumed leg settles its held calls and numbers on from the
                            # earlier legs (`_merge_leg_calls`); any other leg keeps the
                            # earlier legs' calls ahead of its own (`_all_legs_calls`).
                            **(
                                {
                                    "toolCalls": await _resumed_leg_calls(
                                        db,
                                        run,
                                        earlier=earlier_calls,
                                        decided=pre_decided_map(approvals),
                                        leg=result.tool_calls,
                                        leg_from=leg_from,
                                    ),
                                    "legCallsFrom": None,
                                }
                                if resumed_leg
                                else _all_legs_calls(earlier_calls, result.tool_calls)
                            ),
                            "contains_restricted": bool(run.context.get("contains_restricted"))
                            or result.contains_restricted,
                            **_leg_model(result),
                            "steps": result.steps,
                            "stepTimings": result.step_timings,
                            "rendered_components": result.rendered_components,
                            "todos": result.todos,
                        },
                    )
                    new_state = _STATUS_TO_STATE.get(result.status)
                    if new_state is None:
                        unknown = f"unknown run status: {result.status!r}"
                        await merge_context(db, run, {"error": unknown})
                        new_state = RunState.FAILED
                        await record_activity(
                            db,
                            tenant_id=tenant_id,
                            agent_id=agent.id,
                            status="error",
                            message=f"{agent.name} failed: {unknown}",
                        )
                        logger.warning("run %s marked FAILED: %s", run_id, unknown)
                    if new_state is RunState.INTERRUPTED:
                        # Carry the cancel kind onto the run so consumers see why it
                        # stopped, uniformly with the queued-skip path above.
                        # An operator's run_cancellation row wins. Otherwise the
                        # gate stopped it: seen by _cancel_check in-process, or
                        # recorded on the run context by a container's /step.
                        from oc8.runtime.run_inputs import (
                            OWNERSHIP_CHANGED_KIND,
                            OWNERSHIP_CHANGED_OUTPUT,
                        )

                        kind = await _cancellation_kind(db, run_id)
                        if kind is None:
                            recorded = (run.context or {}).get("cancellation_kind")
                            if stopped_by_archive or recorded == AGENT_ARCHIVED:
                                kind = AGENT_ARCHIVED
                            elif stopped_by_gate or recorded == TENANT_INACTIVE_KIND:
                                kind = TENANT_INACTIVE_KIND
                            elif stopped_by_owner_change or recorded == OWNERSHIP_CHANGED_KIND:
                                kind = OWNERSHIP_CHANGED_KIND
                            else:
                                kind = "operator_interrupted"
                        stop: dict[str, Any] = {"cancellation_kind": kind}
                        if forced_stop:
                            # Said on the run: what was in flight was cut off.
                            stop["output"] = FORCE_STOP_OUTPUT
                            stop["forced"] = True
                        if kind == AGENT_ARCHIVED:
                            # The engine's interrupted result names the operator;
                            # this run was stopped because its agent was deleted.
                            stop["output"] = AGENT_ARCHIVED_OUTPUT
                        if kind == OWNERSHIP_CHANGED_KIND:
                            stop["output"] = OWNERSHIP_CHANGED_OUTPUT
                            await record_activity(
                                db,
                                tenant_id=tenant_id,
                                agent_id=agent.id,
                                status="error",
                                message=f"{agent.name}: {OWNERSHIP_CHANGED_OUTPUT}",
                            )
                        if kind == TENANT_INACTIVE_KIND:
                            # The engine's interrupted result names the operator;
                            # this run was not stopped by one.
                            stop["output"] = TENANT_INACTIVE_OUTPUT
                            await record_activity(
                                db,
                                tenant_id=tenant_id,
                                agent_id=agent.id,
                                status="error",
                                message=f"{agent.name}: {TENANT_INACTIVE_OUTPUT}",
                            )
                        await merge_context(db, run, stop)
                    # done/failed/interrupted => the agent is free again; the engine
                    # already sets "waiting_for_approval" itself when it suspends for
                    # HITL, so don't clobber it.
                    if new_state in (RunState.DONE, RunState.FAILED, RunState.INTERRUPTED):
                        await settle_agent_status(db, agent, "idle")
                    # Wake the delegating lead only on a real task OUTCOME (done/failed).
                    # An interrupt is an operator action, not an outcome -- never wake,
                    # so an interrupted delegated sub-run does not re-spend its lead.
                    if new_state in (RunState.DONE, RunState.FAILED):
                        wake_id = await _maybe_wake_parent(
                            db,
                            repo=repo,
                            tenant_id=tenant_id,
                            parent_task_id=parent_task_id,
                            delegation_depth=delegation_depth,
                            finished_agent_id=run.agent_id,
                            sub_task_label=task_text,
                            output=result.output,
                            succeeded=new_state is RunState.DONE,
                            mcp_conn=mcp_conn,
                            chat_session_id=(run.context or {}).get("chat_session_id"),
                            chat_channel=(run.context or {}).get("chat_channel"),
                            chat_channel_external_id=(run.context or {}).get(
                                "chat_channel_external_id"
                            ),
                            door=(run.context or {}).get("door"),
                            followup=(run.context or {}).get("followup"),
                            originating_operator=(run.context or {}).get("originating_operator"),
                            acting=await _acting_person(db, run),
                            trigger_id=(run.context or {}).get("trigger_id"),
                            for_person=(run.context or {}).get(FOR_PERSON),
                            for_member=(run.context or {}).get(FOR_MEMBER),
                            temporary_chat=is_temporary_run(run.context),
                            chat_turn=(run.context or {}).get(CHAT_TURN_KEY),
                            restricted=bool((run.context or {}).get("contains_restricted"))
                            or bool(getattr(result, "contains_restricted", False)),
                            finished_run_id=run.id,
                            flow_tree=flow_tree_keys(run.context),
                        )
                        if wake_id is not None:
                            pending_runs.append(wake_id)
                    await sync_run_output(db, tenant_id=tenant_id, run_id=run_id)
                    carry_over = False
                    # Did THIS executor end the run? False when somebody else
                    # (the reconciler, a reclaim) ended it while the runtime
                    # was still working: the transition then leaves their
                    # verdict standing, and their end already answered the
                    # chat and carried its inputs over -- nothing more is
                    # written or sent for this turn.
                    ended_here = True
                    if new_state in TERMINAL:
                        # No input is written to this run from here until the
                        # end below commits (`add_run_input` asks again under
                        # this lock, taken after the tenant's audit lock --
                        # Ruling 60): each is either read, carried over, or
                        # refused to its writer -- never silently lost.
                        await lock_run_inputs(db, tenant_id=tenant_id, run_id=run.id)
                        # Ruling 59: what the person wrote and a DONE run never
                        # read becomes the chat's next turn -- unless somebody
                        # else ended the run meanwhile. A failed run carries
                        # over only what was queued for after it (spec §5.5):
                        # its failure is the answer to what it was steered
                        # with, those inputs stay "not read". Not for a
                        # stopped run (stop means stop): its queued inputs
                        # are cancelled.
                        ended_here = await _run_still_open(db, run)
                        carry_over = (
                            new_state in (RunState.DONE, RunState.FAILED)
                            and run.source == "chat"
                            and ended_here
                        )
                        if new_state is RunState.INTERRUPTED:
                            await _end_queued_inputs(db, run, carry_over=False)
                    await repo.transition(run, new_state)
                    await _apply_entered_mode(db, run)
                    logger.info("run %s finished in state %s", run_id, new_state.value)
                    record_run_outcome(new_state.value)
                    if (
                        run.source == "chat"
                        and new_state in (RunState.DONE, RunState.FAILED)
                        and ended_here
                    ):
                        # A chat turn IS a run (see oc8.chat.service) so it gets the
                        # exact same guardrail/approval suspend-resume for free; this
                        # is the one place that turns its outcome back into the
                        # durable transcript message the Chat UI actually reads.
                        from oc8.chat.service import record_assistant_reply
                        from oc8.copilot.followups import (
                            is_quiet_followup,
                            load_responsibility_for_run,
                        )

                        refused = new_state is RunState.FAILED and _needs_local_model(run)
                        if refused:
                            # In place of a harness's words for the refusal.
                            chat_answer = await _refused_in_chat(db, run)
                            result.output = _chat_run_failed_line(run)
                        await record_assistant_reply(
                            db, run=run, output=chat_answer or result.output
                        )
                        done_sender = await _current_chat_sender(db, run)
                        if done_sender is not None and is_quiet_followup(
                            run, await load_responsibility_for_run(db, run=run)
                        ):
                            # A follow-up with nothing to report stays silent on
                            # the messenger too (design §7a.3).
                            done_sender = None
                        if done_sender is not None:
                            done_channel = done_sender[0]
                            answer = result.output
                            if (
                                not refused
                                and answer != chat_answer
                                and not await reaches_one_person(db, run.tenant_id, done_channel)
                            ):
                                answer = await without_sources(db, run, chat_answer)
                            # The refusal is oc8's own sentence: any channel may show it.
                            await _reply_on_channel(
                                db, run, channel_replies, answer, quotes=not refused
                            )
                    elif run.source == "chat" and new_state in (RunState.DONE, RunState.FAILED):
                        # Ended elsewhere (the reconciler, a reclaim) while the
                        # runtime worked: that end answered the transcript but
                        # tells no messenger, so the sender hears it failed
                        # here, as on the crash path.
                        await _reply_on_channel(
                            db, run, channel_replies, _chat_run_failed_line(run)
                        )
                    if carry_over:
                        from oc8.chat.carry_over import stage_carried_over_turn

                        # After the answer is recorded, in this transaction
                        # (Ruling 61): the turn, its run and the inputs' stamp
                        # commit together; the run is published below.
                        carried_run = await stage_carried_over_turn(
                            db,
                            run=run,
                            deliveries=(
                                ("steer", "next_turn")
                                if new_state is RunState.DONE
                                else ("next_turn",)
                            ),
                        )
                        if carried_run is not None:
                            pending_runs.append(carried_run)
                    if run.source == "chat" and new_state is RunState.FAILED:
                        await _tell_unread_inputs(db, run, channel_replies)
                    if new_state is RunState.WAITING_FOR_APPROVAL:
                        stopped = False
                        requeued = False
                        # Close the parking race (see requeue_if_already_decided):
                        # an operator may have decided the held call while this run
                        # was still parking. Publish only after the transition
                        # below commits, mirroring the approvals endpoint.
                        if await requeue_if_already_decided(db, run=run):
                            pending_runs.append(run.id)
                            requeued = True
                            logger.info(
                                "run %s: decision for the held call arrived while "
                                "parking, re-queued immediately",
                                run_id,
                            )
                        elif await _cancellation_kind(db, run_id) is not None:
                            # A Stop that landed while the run still ran found
                            # nothing parked to wake; the park must honour it,
                            # or the run waits for ever on a card nobody needs.
                            from oc8.runtime.cancellation import release_parked_run

                            await release_parked_run(db, run)
                            pending_runs.append(run.id)
                            stopped = True
                            logger.info("run %s: stopped while parking, re-queued to end", run_id)
                        # The person's own "always allow" rule answers their
                        # card now, as they would (approvals.allow_rules). It
                        # never fails the park: on any error the card stays
                        # pending and the run waits, as without a rule. Only a
                        # card still pending: not one already decided, nor a
                        # stopped run's closed one.
                        auto_resumed = (
                            [] if requeued or stopped else await _auto_decide_by_rules(db, run)
                        )
                        if auto_resumed:
                            pending_runs.extend(auto_resumed)
                            logger.info(
                                "run %s: an always-allow rule decided the held call, re-queued",
                                run_id,
                            )
                        # Same reason as the waiting_for_input park above: the
                        # run is suspended, not finished, so nothing else tells
                        # the Telegram sender that their request is now sitting
                        # in somebody's approval queue. Not a stopped one: its
                        # card is already closed and it ends on its next start;
                        # nor a rule-approved call, which is not waiting.
                        if not (stopped or requeued or auto_resumed):
                            await _reply_on_channel(
                                db, run, channel_replies, _CHAT_WAITING_FOR_APPROVAL
                            )

        # The session committed on block exit. Only now is it safe to publish:
        # the worker's XREADGROUP can return the instant a stream entry lands, so
        # every run row must be durably visible first.
        for pending_id in pending_runs:
            await publish_run(run_id=pending_id, tenant_id=tenant_id)
        await _nudge_next_of_conversation(tenant_id, run)

        if run.source == REHEARSAL_SOURCE and _rehearses_a_suite(run):
            # A test run's ending is graded by the judge -- a model call, so
            # in the background and in a session of its own, never inside
            # this run's committed transaction. A no-op for a run that has
            # not ended; housekeeping grades one whose grading never ran.
            # A batch's trial row has no expectation: nothing to grade.
            from oc8.agent_tests.suites import schedule_grading

            schedule_grading(tenant_id=tenant_id, run_id=run.id)

        # Same reasoning as the publish loop above: a chat reply is sent
        # only once the record_assistant_reply write it reports on is
        # durably committed, never from inside the still-open transaction.
        for reply in channel_replies:
            await _tell_channel(reply)


async def recover_reclaimed(message: RunMessage) -> None:
    """A redelivered entry: the previous worker claimed it and never acked.

    queued -> never started, execute normally. running -> that worker died
    mid-run; fail it and free the agent (visibly failed beats invisibly
    stuck). Terminal/missing -> duplicate delivery, nothing to do.

    "Died" needs TWO facts that agree, and until 2026-08-02 it took only one.
    The queue signal alone is not evidence of death: it says a consumer stopped
    renewing, which is also what a worker whose Redis is unreachable looks like
    while its database heartbeat runs perfectly. That worker's run is alive, in
    a container, working -- and this function would fail it as "lease lost"
    without ever asking the row. So the row is asked: a heartbeat inside
    ABANDONED_AFTER means the executor is demonstrably alive and the queue
    signal is the one that is wrong. The entry is then acked (we return
    normally), and the run keeps the reconciler as its remaining decider --
    which is the right way round, because a heartbeat that stops is the fact
    that the work stopped, and a claim that stops is only a fact about Redis.

    Resume-from-cursor is deliberately out of scope: re-executing a partially
    run agent loop without tool-call idempotency keys (§8.3) risks duplicated
    side effects.
    """
    run_id = uuid.UUID(message["run_id"])
    tenant_id = uuid.UUID(message["tenant_id"])
    async with tenant_session(tenant_id) as db:
        repo = RunRepository(db)
        # Locked, because the reconciler's sweep is the other decider and shares
        # this window: whichever of the two gets the row first writes the ending,
        # and the other waits here and then reads it. Unlocked, both read
        # `running`, both wrote, and the run was counted failed twice with the
        # second error message erasing the first.
        run = await repo.get(run_id, for_update=True)
        if run is None or run.state in (RunState.DONE.value, RunState.FAILED.value):
            return
        if run.source in (REHEARSAL_SOURCE, BATCH_SOURCE):
            # A test run or a batch row leaves no line in the activity feed,
            # however it ends.
            keep_off_the_feed(db)
        works_for_run(db, run.id)
        if run.state == RunState.RUNNING.value:
            # Read before anything writes this row: `updated_at` carries
            # onupdate=now(), so our own merge_context would refresh the very
            # fact we are about to consult.
            last_beat = run.updated_at
            if last_beat.tzinfo is None:
                last_beat = last_beat.replace(tzinfo=dt.UTC)
            if last_beat > dt.datetime.now(tz=dt.UTC) - ABANDONED_AFTER:
                logger.warning(
                    "run %s: entry reclaimed but the run is still beating "
                    "(last heartbeat %s); leaving it to its executor",
                    run_id,
                    last_beat.isoformat(),
                )
                return
            await merge_context(db, run, {"error": "lease lost: worker died mid-run"})
            agent = await db.get(m.Agent, run.agent_id)
            # A rehearsal never showed its agent running: nothing to free.
            if agent is not None and not is_rehearsal(run):
                agent.status = "idle"
                await publish_agent_status(agent)
            # No input arrives until this commits. The run is ours to end:
            # read `running` under its row lock above.
            await lock_run_inputs(db, tenant_id=tenant_id, run_id=run.id)
            await repo.transition(run, RunState.FAILED)
            # The chat's failure answer, then what was queued for after it --
            # never at the cost of closing the run (rolled back to its
            # savepoint on failure).
            try:
                async with db.begin_nested():
                    await answer_failed_chat_end(db, run)
            except Exception:
                logger.exception("run %s: lease lost, closed without its answer", run_id)
            await record_activity(
                db,
                tenant_id=tenant_id,
                agent_id=run.agent_id,
                status="error",
                message=f"{agent.name if agent else 'Agent'} failed: worker died mid-run",
            )
            logger.warning("run %s marked FAILED: lease lost", run_id)
            record_run_outcome(RunState.FAILED.value)
            return
    # queued (or a waiting_* run re-queued): the session above closes here so
    # execute_run opens its own — one tenant_session per unit of work (1f55c82).
    await execute_run(message)

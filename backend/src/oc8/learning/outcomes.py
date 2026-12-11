"""Outcome signals on runs: what people (and the run itself) said about it.

One `run_outcome` row per signal, written beside the code path that already
handles it:

* a thumbs rating of a chat answer (`api/v1/chat.message_feedback`),
* a decision on a held tool call (`approvals.service.decide_approval`),
* a run ending in a failure the agent caused (`runtime.repository`, the one
  funnel every run passes through on its way to an end).

A bad signal schedules a reflection on its run once committed, a thumbs up a
check for a corrected success (`learning.reflect`).

Nothing here may break its caller: `record_run_signal` writes in a SAVEPOINT
and only logs a failure. Rehearsals (test runs) and temporary chats never
leave a signal -- nothing is learnt from them.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Awaitable, Callable
from typing import Literal

from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m
from oc8.chat.temporary import in_temporary_chat
from oc8.runtime.ended import NO_PROGRESS_OUTPUT

logger = logging.getLogger(__name__)

OutcomeKind = Literal[
    "feedback_down",
    "feedback_up",
    "approval_rejected",
    "approval_approved",
    "chat_correction",
    "run_failed",
    "judge",
]
Verdict = Literal["bad", "good", "neutral"]

#: The longest note, reason or correction kept on an outcome.
DETAIL_MAX = 1000

#: `AgentRun.source` of a rehearsal (`oc8.agent.rehearsal.REHEARSAL_SOURCE`,
#: not imported: that module pulls in the control tools). The source alone
#: decides -- it is server-set, and no rehearsal-sourced run ever teaches.
_REHEARSAL_SOURCE = "rehearsal"
_NO_LEARNING_SOURCES = frozenset({_REHEARSAL_SOURCE})

#: Sources whose failed runs are not the agent's run-end outcome: a batch
#: row's failure is its batch's, a flow stage's is the flow's
#: (`oc8.batches.context.BATCH_SOURCE`, `oc8.collab.flow_context.FLOW_SOURCE`).
_NO_RUN_END_SOURCES = frozenset({"batch", "flow"})

#: Approval kinds that are a verdict on something the agent chose to do: a
#: held tool call. A budget incident, a hire or a memory tier write is a
#: decision about the organisation, not about the run's quality.
_LEARNING_APPROVALS = frozenset({"tool_send"})

#: Failures the agent's own choices caused, as the run's `context["error"]`
#: starts (a raised exception is stored as its `repr`, see
#: `notifications.events` for the full map of failure sites): a tool rejecting
#: what the agent sent, an invalid component or file reference, delegating
#: past the depth limit, asking a question it already had answered. Every
#: other error -- provider outages and rate limits, budget and quota stops,
#: infrastructure timeouts, a lost lease, a missing login, anything unknown --
#: is the platform's and teaches the agent nothing.
_AGENT_ERRORS = (
    "McpToolError(",
    "ComponentPropsError(",
    "FileReferenceError(",
    "DelegationDepthExceeded(",
    "The agent asked this exact question again",
)


def _trimmed(detail: str | None) -> str | None:
    text = (detail or "").strip()
    return text[:DETAIL_MAX] or None


def is_learning_failure(run: m.AgentRun) -> bool:
    """Whether `run` ended in a failure the agent should learn from.

    True for a failed run whose error is one of the agent's own (see
    `_AGENT_ERRORS`), and for a run stopped for going round in circles (the
    same call repeated without progress, which ends `done` on the fixed
    line). False for everything else: a cancel, a provider outage, a budget
    or quota stop, a timeout, a missing connection, an unknown error."""
    ctx = run.context or {}
    if run.state not in ("failed", "done"):
        return False
    # Exactly the fixed line the engine stops with: the output is otherwise
    # the model's answer, and an answer that merely starts with the phrase
    # (a prompt-injected one, say) must not forge a failure.
    if ctx.get("output") == NO_PROGRESS_OUTPUT:
        return True
    if run.state != "failed" or ctx.get("connection_required"):
        return False
    error = ctx.get("error")
    return isinstance(error, str) and error.startswith(_AGENT_ERRORS)


async def record_outcome(
    db: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    run_id: uuid.UUID,
    agent_id: uuid.UUID,
    kind: OutcomeKind,
    verdict: Verdict,
    detail: str | None,
    actor_member_id: uuid.UUID | None,
) -> m.RunOutcome:
    """Add one outcome row and flush it. The detail is trimmed to
    `DETAIL_MAX` characters; an empty one is stored as None."""
    row = m.RunOutcome(
        id=uuid.uuid4(),
        tenant_id=tenant_id,
        run_id=run_id,
        agent_id=agent_id,
        kind=kind,
        verdict=verdict,
        detail=_trimmed(detail),
        actor_member_id=actor_member_id,
    )
    db.add(row)
    await db.flush()
    return row


async def record_run_signal(
    db: AsyncSession,
    resolve: Callable[[], Awaitable[m.AgentRun | None]],
    *,
    kind: OutcomeKind,
    verdict: Verdict,
    detail: str | None,
    actor_member_id: uuid.UUID | None,
) -> None:
    """Record a signal on the run `resolve` finds, unless there is none or it
    teaches nothing (a rehearsal, a temporary chat). Never raises.

    The caller's pending rows are flushed first and outside the guard (as in
    `notifications.events._guarded`): a business write that fails there must
    raise from the caller, not be logged here. Everything of the outcome's
    own -- finding the run included -- runs in the SAVEPOINT, so a failing
    read or write rolls back just that and leaves the caller's transaction
    usable."""
    await db.flush()
    run_id: uuid.UUID | None = None
    try:
        async with db.begin_nested():
            run = await resolve()
            if run is None or run.source in _NO_LEARNING_SOURCES:
                return
            run_id = run.id
            if await in_temporary_chat(db, run.context):
                return
            await record_outcome(
                db,
                tenant_id=run.tenant_id,
                run_id=run.id,
                agent_id=run.agent_id,
                kind=kind,
                verdict=verdict,
                detail=detail,
                actor_member_id=actor_member_id,
            )
            # Imported here: reflecting reaches the memory router and the
            # chat digest, which this module's callers must not pull in.
            from oc8.learning.reflect import after_signal

            after_signal(db, run=run, kind=kind, verdict=verdict)
    except Exception:
        logger.warning("learning: could not record %s on run %s", kind, run_id, exc_info=True)


async def record_feedback(
    db: AsyncSession,
    *,
    message: m.ChatMessage,
    rating: str,
    note: str | None,
    actor_member_id: uuid.UUID,
) -> None:
    """A thumbs rating of a chat answer, on the run that wrote it. An answer
    without a run (written before runs were linked, or no run at all) is
    skipped. Never raises."""
    run_id = message.run_id
    if run_id is None:
        return

    async def _run() -> m.AgentRun | None:
        run = await db.get(m.AgentRun, run_id)
        return run if run is not None and run.tenant_id == message.tenant_id else None

    down = rating == "down"
    await record_run_signal(
        db,
        _run,
        kind="feedback_down" if down else "feedback_up",
        verdict="bad" if down else "good",
        detail=note,
        actor_member_id=actor_member_id,
    )


async def record_approval_decision(
    db: AsyncSession,
    *,
    approval: m.ApprovalRequest,
    decision: str,
    reason: str | None,
    actor_member_id: uuid.UUID,
) -> None:
    """A person's decision on a held tool call, on the run that held it:
    a rejection (with its reason) is bad, an approval good. Never raises."""
    if approval.action_type not in _LEARNING_APPROVALS:
        return
    # Imported here, as `approvals.service` does: the runtime package is heavy,
    # and the run repository it pulls in reaches back here at a run's end.
    from oc8.runtime.approval_resume import run_of_approval

    async def _run() -> m.AgentRun | None:
        return await run_of_approval(db, approval)

    rejected = decision == "reject"
    await record_run_signal(
        db,
        _run,
        kind="approval_rejected" if rejected else "approval_approved",
        verdict="bad" if rejected else "good",
        detail=reason if rejected else None,
        actor_member_id=actor_member_id,
    )


async def record_run_end(db: AsyncSession, run: m.AgentRun) -> None:
    """A run that just ended: a failure the agent caused is a bad outcome
    carrying its error (or the fixed no-progress line -- never the model's
    answer); any other end records nothing. Batch rows and flow stages are
    left out, as `runtime.repository` leaves them out of the failure notice:
    their failure belongs to the batch or the flow. Never raises."""
    if run.source in _NO_RUN_END_SOURCES or not is_learning_failure(run):
        return
    ctx = run.context or {}
    error = ctx.get("error")
    detail = (
        NO_PROGRESS_OUTPUT
        if ctx.get("output") == NO_PROGRESS_OUTPUT or not isinstance(error, str)
        else error
    )

    async def _run() -> m.AgentRun | None:
        return run

    await record_run_signal(
        db, _run, kind="run_failed", verdict="bad", detail=detail, actor_member_id=None
    )

"""Outcome signals on runs: what people (and the run itself) said about it.

One `run_outcome` row per signal, written beside the code path that already
handles it:

* a thumbs rating of a chat answer (`api/v1/chat.message_feedback`),
* a decision on a held tool call (`approvals.service.decide_approval`),
* a run ending in a failure the agent caused (`runtime.repository`, the one
  funnel every run passes through on its way to an end).

A bad signal schedules a reflection on its run once committed, a thumbs up a
check for a corrected success (`learning.reflect`).

Nothing here may break its caller: a caller's signal is written after its
commit, in the background on a session of its own (`record_run_signal`,
`learn_from_run_end`), never in the caller's transaction -- not even in a
SAVEPOINT, whose release would fire the caller's `after_commit` hooks early.
A rolled-back caller records nothing. Rehearsals (test runs) and temporary
chats never leave a signal -- nothing is learnt from them.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Awaitable, Callable, Iterable
from typing import Literal

from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m
from oc8.chat.temporary import in_temporary_chat
from oc8.db.session import tenant_session
from oc8.ids import uuid_or_none
from oc8.learning import background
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


#: Signals whose detail is a colleague's words: the note of a rating, the reason of a
#: refusal. A correction in the chat may be of whoever asked; the rest nobody wrote.
_BY_A_COLLEAGUE = frozenset({"feedback_down", "approval_rejected"})


async def of_a_colleague(
    db: AsyncSession, run: m.AgentRun, outcomes: Iterable[m.RunOutcome]
) -> bool:
    """Whether what is worded from the `outcomes` of `run` is of a colleague's words
    (`data_rights.touched.COLLEAGUES`). A correction is, if somebody else wrote it than the
    turn `run` answered: a colleague may write into a member's chat."""
    from oc8.chat.told import turn_writer

    said = [one for one in outcomes if one.detail]
    if any(one.kind in _BY_A_COLLEAGUE for one in said):
        return True
    corrected = [one for one in said if one.kind == "chat_correction"]
    if not corrected:
        return False
    context = run.context or {}
    session_id = uuid_or_none(context.get("chat_session_id"))
    session = await db.get(m.ChatSession, session_id) if session_id is not None else None
    if session is None or session.tenant_id != run.tenant_id:
        return True
    writer = await turn_writer(db, context, session=session)
    # One that names nobody is the member's.
    return any((one.actor_member_id or session.member_id) != writer for one in corrected)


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


async def teaches(db: AsyncSession, run: m.AgentRun) -> bool:
    """Whether anything may be learnt from `run`: it is no rehearsal and
    works for no temporary chat."""
    if run.source in _NO_LEARNING_SOURCES:
        return False
    return not await in_temporary_chat(db, run.context)


async def write_signal(
    db: AsyncSession,
    run: m.AgentRun,
    *,
    kind: OutcomeKind,
    verdict: Verdict,
    detail: str | None,
    actor_member_id: uuid.UUID | None,
) -> bool:
    """Record a signal on `run` in `db` -- a learning job's session of its
    own, never a caller's -- unless it teaches nothing (a rehearsal, a
    temporary chat); once `db` commits, a bad one schedules a reflection, a
    thumbs up a corrected-success check. Returns whether it was recorded.
    Raises on a database error: the job logs it."""
    if not await teaches(db, run):
        return False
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
    # Imported here: reflecting reaches the memory router and the chat
    # digest, which this module's callers must not pull in.
    from oc8.learning.reflect import after_signal

    after_signal(db, run=run, kind=kind, verdict=verdict)
    return True


Resolve = Callable[[AsyncSession], Awaitable[m.AgentRun | None]]


def record_run_signal(
    db: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    resolve: Resolve,
    kind: OutcomeKind,
    verdict: Verdict,
    detail: str | None,
    actor_member_id: uuid.UUID | None,
) -> None:
    """Once the caller's transaction commits, record a signal on the run
    `resolve` finds -- in the background, on a session of its own. Never
    raises, and never touches the caller's transaction: no read, no write, no
    SAVEPOINT (releasing one fires the caller's `after_commit` hooks before
    its commit). A rolled-back caller records nothing."""

    async def _job() -> None:
        try:
            async with tenant_session(tenant_id) as own:
                run = await resolve(own)
                if run is None or run.tenant_id != tenant_id:
                    return
                await write_signal(
                    own,
                    run,
                    kind=kind,
                    verdict=verdict,
                    detail=detail,
                    actor_member_id=actor_member_id,
                )
        except Exception:
            logger.warning("learning: could not record %s", kind, exc_info=True)

    background.after_commit(db, _job, what=f"recording {kind}")


def record_feedback(
    db: AsyncSession,
    *,
    message: m.ChatMessage,
    rating: str,
    note: str | None,
    actor_member_id: uuid.UUID,
) -> None:
    """A thumbs rating of a chat answer, on the run that wrote it, once the
    rating commits. An answer without a run (written before runs were linked,
    or no run at all) is skipped. Never raises."""
    run_id = message.run_id
    if run_id is None:
        return

    async def _run(own: AsyncSession) -> m.AgentRun | None:
        return await own.get(m.AgentRun, run_id)

    down = rating == "down"
    record_run_signal(
        db,
        tenant_id=message.tenant_id,
        resolve=_run,
        kind="feedback_down" if down else "feedback_up",
        verdict="bad" if down else "good",
        detail=note,
        actor_member_id=actor_member_id,
    )


def record_approval_decision(
    db: AsyncSession,
    *,
    approval: m.ApprovalRequest,
    decision: str,
    reason: str | None,
    actor_member_id: uuid.UUID,
    via: str | None = None,
) -> None:
    """A person's decision on a held tool call, on the run that held it, once
    the decision commits: a rejection (with its reason) is bad, an approval
    good. Then the decision as a signal for rule suggestions
    (`rule_signals`; `via` is the channel that carried it). Never raises."""
    if approval.action_type not in _LEARNING_APPROVALS:
        return
    approval_id = approval.id

    async def _run(own: AsyncSession) -> m.AgentRun | None:
        # Imported here, as `approvals.service` does: the runtime package is
        # heavy, and the run repository it pulls in reaches back here.
        from oc8.runtime.approval_resume import run_of_decided_approval

        return await run_of_decided_approval(own, approval_id)

    rejected = decision == "reject"
    record_run_signal(
        db,
        tenant_id=approval.tenant_id,
        resolve=_run,
        kind="approval_rejected" if rejected else "approval_approved",
        verdict="bad" if rejected else "good",
        detail=reason if rejected else None,
        actor_member_id=actor_member_id,
    )
    from oc8.learning import rule_signals

    rule_signals.schedule_rule_signal(db, approval=approval, via=via)


def _failure_detail(run: m.AgentRun) -> str:
    ctx = run.context or {}
    error = ctx.get("error")
    if ctx.get("output") == NO_PROGRESS_OUTPUT or not isinstance(error, str):
        return NO_PROGRESS_OUTPUT
    return error


def learn_from_run_end(db: AsyncSession, run: m.AgentRun) -> None:
    """A run that just ended failed or done, in `runtime.repository`'s
    transition: once that commits, in ONE background job on a session of its
    own, a failure the agent caused is recorded as a bad outcome carrying its
    error (or the fixed no-progress line -- never the model's answer), the
    bad signals from while it ran (a tool call rejected mid-run) are reflected
    on, and an unattended run that ended done is judged when drawn for the
    sample (drawn here, before any session opens).

    Nothing touches the transition's session -- it holds the run's row lock,
    and a SAVEPOINT's release would fire the transition's own `after_commit`
    hooks (the run's state deleted, a flow stage recorded) before the end is
    committed. A rolled-back end learns nothing. Batch rows and flow stages
    record no failure (as `runtime.repository` leaves them out of the failure
    notice: theirs is the batch's or the flow's); rehearsals nothing at all.
    Never raises."""
    try:
        if run.source in _NO_LEARNING_SOURCES:
            return
        detail = (
            _failure_detail(run)
            if run.source not in _NO_RUN_END_SOURCES and is_learning_failure(run)
            else None
        )
        from oc8.learning import judge

        judged = run.state == "done" and run.source in judge.JUDGED_SOURCES and judge.sampled()
        tenant_id, run_id = run.tenant_id, run.id

        async def _job() -> None:
            await _after_run_end(tenant_id, run_id, failure=detail, judged=judged)

        background.after_commit(db, _job, what=f"learning from the end of run {run_id}")
    except Exception:
        logger.warning("learning: could not follow up the end of run %s", run.id, exc_info=True)


async def _after_run_end(
    tenant_id: uuid.UUID, run_id: uuid.UUID, *, failure: str | None, judged: bool
) -> None:
    from oc8.learning.reflect import after_signal, has_bad_signal

    try:
        async with tenant_session(tenant_id) as own:
            run = await own.get(m.AgentRun, run_id)
            if run is None or run.tenant_id != tenant_id:
                return
            written = failure is not None and await write_signal(
                own, run, kind="run_failed", verdict="bad", detail=failure, actor_member_id=None
            )
            # A recorded failure schedules its reflection, which reads every
            # bad signal on the run; otherwise the ones from while it ran do.
            if not written and await has_bad_signal(own, run):
                after_signal(own, run=run, kind="run_end", verdict="bad")
    except Exception:
        logger.warning("learning: could not learn from the end of run %s", run_id, exc_info=True)
    if judged:
        from oc8.learning.judge import judge_ended_run

        await judge_ended_run(tenant_id=tenant_id, run_id=run_id)

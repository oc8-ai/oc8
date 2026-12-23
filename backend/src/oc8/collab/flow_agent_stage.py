"""Agent stages: a flow stage that runs a named agent and records its
structured result on the flow run.

Firing happens in two steps. `fire_agent_stage` runs inside the flow engine's
locked transaction and never commits: it leaves the stage `running` and asks
for the stage's run to be started once that transaction commits
(`schedule_start`). The start, in a session of its own, re-checks the agent
and the starter's reach, renders the instruction, enqueues the run (which
commits) and stamps the run's id on the stage under the flow run's lock. Any
refusal fails the stage with a readable reason.

The run repository asks for a stage run's end to be recorded once it is
committed (`schedule_record`); only a terminal state settles the stage, a run
waiting for an approval or an answer records nothing. Housekeeping
(`sweep_all_flow_agent_stages`) restarts a stage whose start was lost and
records a run end nobody recorded. Starting is idempotent: the run's key is
`flow:<flow run>:<stage>` for the first attempt and
`flow:<flow run>:<stage>:<n>` for attempt n >= 2; in round r >= 2 of a stage
a repeat sent back, `flow:<flow run>:<stage>:r<r>` and
`flow:<flow run>:<stage>:r<r>:<n>`.

Retries and timeouts: a failed attempt (the run failed, ended without a
result, was stopped or timed out) with attempts left (`attempt <= retries`)
starts the next one instead of failing the stage; it is checked, rendered and
reach-checked afresh. Only the current round's current attempt's run is
recorded, so a stale attempt (or a round sent back) ending late changes
nothing. Housekeeping stops a run that spent longer than `timeout_minutes`
in state `running` since it last entered it (waiting for an approval or an
answer does not count): it asks the run to stop (`FLOW_TIMEOUT_KIND`) and
counts the attempt as failed right away.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import logging
import uuid
from collections.abc import Awaitable, Callable, Mapping
from typing import Any

from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m
from oc8.batches.template import ResultColumnsInvalid, parse_result_columns
from oc8.collab.flow_context import (
    FLOW_ROOT_KEY,
    FLOW_SOURCE,
    FLOW_STAGE_KEY,
    STARTER_TOKEN_ROLE_KEY,
    TRIGGER_DEPTH_KEY,
    TRIGGER_ID_KEY,
    attempt_of,
    flow_stage_of,
    render,
    repeat_overlay,
    round_of,
    set_stage,
    stage_state,
)
from oc8.collab.flow_engine import (
    FLOW_CANCELLED_KIND,
    FLOW_TIMEOUT_KIND,
    FlowError,
    end_run_without_spec,
    record_outcome,
)
from oc8.collab.flow_spec import (
    FlowSpec,
    FlowSpecError,
    Stage,
    instruction_limit,
    parse_flow_spec,
)
from oc8.data_rights.asker import flow_person_keys, narrow_flow
from oc8.modelrouter.sampling import budget_exhausted_tokens, refusal_message
from oc8.realtime.emit import call_after_commit
from oc8.runtime.ended import NO_PROGRESS_OUTPUT, STEP_LIMIT_OUTPUT, TOKEN_LIMIT_OUTPUT
from oc8.runtime.states import TERMINAL, RunState

logger = logging.getLogger(__name__)

#: The context key `submit_result` stores a stage run's result under.
RESULT_KEY = "result"
FINISH_LINE = "When you are done, call submit_result once with the result for this stage."
NO_RESULT = "No result submitted"
NO_STARTER = "The flow run has no member who started it"
STARTER_GONE = "The member who started the flow is no longer a member"
RUN_VANISHED = "The stage's run no longer exists"
RUN_STOPPED = "The stage's run was stopped"
RUN_FAILED = "The stage's run failed"
VERSION_GONE = "The flow's version no longer exists"
STAGE_GONE = "The stage is no longer part of the flow"
#: A stage `running` without a run this long after firing lost its start;
#: housekeeping starts it again.
START_GRACE = dt.timedelta(minutes=2)
#: Stage-state key naming the run a timeout already stopped and counted as a
#: failed attempt, so a later sweep does not count it twice.
TIMED_OUT_KEY = "timed_out_run_id"
#: Stage-state key holding why the previous attempt failed while a retry
#: runs; `error` is only set once the stage itself fails.
LAST_ATTEMPT_ERROR_KEY = "last_attempt_error"
#: Its code (`failure_of`), beside it.
LAST_ATTEMPT_FAILURE_KEY = "last_attempt_failure"
#: Stage-state key naming the runs of the round's earlier attempts, as
#: `[{"run_id": ...}]`: what they read still decides who may see the stage, whose
#: last error is theirs (`data_rights.touched.named_runs`).
EARLIER_ATTEMPTS_KEY = "earlier_attempts"

#: Why a stage's run ended without a result, as a code the UI words in the
#: reader's language, and the English line the stage's `error` keeps. Mapped
#: from the run's own end only -- never its raw error, which may be a repr.
_DONE_WITHOUT_RESULT = {
    TOKEN_LIMIT_OUTPUT: ("token_limit", "The stage's run reached its token limit"),
    STEP_LIMIT_OUTPUT: ("step_limit", "The stage's run reached its step limit"),
    NO_PROGRESS_OUTPUT: (
        "no_progress",
        "The stage's run kept repeating the same call without progress",
    ),
}

_TERMINAL_STATES = frozenset(state.value for state in TERMINAL)


def run_key(flow_run_id: uuid.UUID, stage_id: str, attempt: int = 1, round_no: int = 1) -> str:
    """The idempotency key of a stage's run: one run per attempt at a stage
    of a flow run, per round. Attempt 1 of round 1 keeps the key runs had
    before retries existed, and round 1 the keys before repeats existed."""
    key = f"flow:{flow_run_id}:{stage_id}"
    if round_no > 1:
        key += f":r{round_no}"
    if attempt > 1:
        key += f":{attempt}"
    return key


def timed_out_error(minutes: int) -> str:
    return f"Timed out after {minutes} minute{'' if minutes == 1 else 's'}"


async def _rebind(db: AsyncSession, tenant_id: uuid.UUID) -> None:
    """The tenant binding is transaction-local; a commit ends it."""
    await db.execute(
        text("SELECT set_config('app.tenant_id', :tid, true)"), {"tid": str(tenant_id)}
    )


# ------------------------------------------------------------------ checks


#: Whether the reader of a refusal may see an agent's name. The engine and
#: publishing name every agent; the Copilot names only the agents the person
#: behind it may see (the agent list's rule) and words the rest by id.
SeesAgent = Callable[[m.Agent], Awaitable[bool]]


def _agent_words(agent: m.Agent, named: bool) -> str:
    return f"'{agent.name}'" if named else str(agent.id)


async def trigger_refusal(db: AsyncSession, run: m.FlowRun, agent: m.Agent) -> str | None:
    """Why `agent` may not run a stage of `run` because a trigger started it,
    or None. A personal ChatGPT subscription is licensed for runs a person
    starts only: the trigger routes refuse such an agent in the flow's
    current version (`modelrouter.subscription_guard`), and this refuses it
    in any version a triggered run executes -- an older one included, or a
    model bound since."""
    from oc8.modelrouter.subscription_guard import agent_on_subscription

    if not run.context.get(TRIGGER_ID_KEY):
        return None
    if await agent_on_subscription(db, agent):
        return (
            f"The agent {_agent_words(agent, True)} signs in with a personal ChatGPT "
            "subscription, which may only serve runs a person starts; a trigger "
            "started this flow"
        )
    return None


async def _agent_refusal(
    db: AsyncSession, agent: m.Agent | None, agent_id: uuid.UUID, *, named: bool = True
) -> str | None:
    """Why `agent` cannot run a stage, or None. Cheap: no reach involved.
    `named` False words the agent by its id instead of its name."""
    from oc8.agents.pause import is_paused
    from oc8.runtime.registry import runtime_supports_rehearsal

    if agent is None:
        return f"The agent {agent_id} does not exist"
    which = _agent_words(agent, named)
    if agent.deleted_at is not None:
        return f"The agent {which} was archived"
    if agent.is_tenant_assistant:
        # Checked here, not in `in_start_reach`, which lets every-agent reach
        # start the assistant for the run route and the Copilot.
        return "Oscar cannot run as a flow stage"
    if agent.status == "pending_approval":
        return f"The agent {which} is awaiting hire approval"
    if is_paused(agent):
        return f"The agent {which} is paused"
    if agent.current_version_id is None:
        return f"The agent {which} has no published version"
    if not await runtime_supports_rehearsal(db, agent):
        return f"The agent {which} does not run on a built-in runtime"
    return None


async def check_start_reach(
    db: AsyncSession,
    *,
    member_id: uuid.UUID,
    agent_ids: list[uuid.UUID],
    token_role: str | None = None,
    sees_agent: SeesAgent | None = None,
) -> list[str]:
    """Why the member `member_id` may not start each of `agent_ids`; empty
    when they may start them all. `sees_agent` keeps an agent's name out of
    a reason its reader may not see it in; without it every agent is named.

    The member's authority and departments are rebuilt from their stored row,
    then asked the question the run route asks: `agents.repo.agent_runnable_in`
    on their `run:start` reach. `token_role` is the one term storage cannot
    answer (a member with no assigned role holds what their token's role
    grants); pass it only when it is THIS member's token, captured when they
    started the flow. Without it the row terms alone apply -- fail closed.
    """
    from oc8.agents.repo import agent_runnable_in, start_reach
    from oc8.authz.authority import authority_for_member
    from oc8.authz.scope import scope_for_member

    member = await db.get(m.OrgMember, member_id, populate_existing=True)
    if member is None or member.deleted_at is not None:
        return [STARTER_GONE]
    authority = await authority_for_member(db, member, token_role=token_role)
    scope = await scope_for_member(db, member, token_role=token_role)
    reach = await start_reach(db, authority=authority, scope=scope)
    reasons: list[str] = []
    for agent_id in agent_ids:
        agent = await db.get(m.Agent, agent_id, populate_existing=True)
        named = agent is None or sees_agent is None or await sees_agent(agent)
        refusal = await _agent_refusal(db, agent, agent_id, named=named)
        if refusal is not None:
            reasons.append(refusal)
        elif not agent_runnable_in(reach, agent):
            assert agent is not None  # _agent_refusal
            reasons.append(
                "The member who started the flow may not start the agent "
                f"{_agent_words(agent, named)}"
            )
    return reasons


# ------------------------------------------------------------------ firing


def _after_commit_start(
    db: AsyncSession, *, tenant_id: uuid.UUID, flow_run_id: uuid.UUID, stage_id: str
) -> None:
    def _start_stage() -> None:
        try:
            schedule_start(tenant_id=tenant_id, flow_run_id=flow_run_id, stage_id=stage_id)
        except RuntimeError:
            # No running event loop (a synchronous commit): the sweep starts it.
            logger.warning("flow run %s: could not schedule stage %s", flow_run_id, stage_id)

    call_after_commit(db, _start_stage)


async def fire_agent_stage(db: AsyncSession, run: m.FlowRun, spec: FlowSpec, stage: Stage) -> None:
    """The `agent` firer. Runs under the flow run's lock and never commits:
    the stage stays `running` (settle marked it) and its run is started once
    the caller's transaction commits. If that transaction rolls back, nothing
    was fired and the start finds no running stage."""
    if stage.agent is None:
        raise FlowError(f"stage {stage.id!r} has no agent")
    set_stage(run, stage.id, fired_at=dt.datetime.now(dt.UTC).isoformat(), attempt=1)
    _after_commit_start(db, tenant_id=run.tenant_id, flow_run_id=run.id, stage_id=stage.id)


async def _fail(
    db: AsyncSession,
    tenant_id: uuid.UUID,
    flow_run_id: uuid.UUID,
    stage_id: str,
    error: str,
    *,
    round_no: int,
    attempt: int | None = None,
    expect: Mapping[str, str] | None = None,
) -> None:
    """Fail a `running` stage with `error` (a refusal or a lost start, run
    or batch). The refusal is about the stage's round `round_no` (and
    `attempt`, and what `expect` names): a stage that moved on meanwhile --
    sent back for another round, retried, or no longer running -- is left
    alone, so a late refusal never fails a later round. COMMITS and re-binds
    the tenant."""
    locked = await db.get(m.FlowRun, flow_run_id, with_for_update=True, populate_existing=True)
    state = stage_state(locked, stage_id) if locked is not None else {}
    if (
        locked is None
        or locked.status != "running"
        or state.get("status") != "running"
        or round_of(state) != round_no
        or (attempt is not None and attempt_of(state) != attempt)
        or any(state.get(key) != value for key, value in (expect or {}).items())
    ):
        await db.commit()
        await _rebind(db, tenant_id)
        return
    try:
        await record_outcome(
            db,
            flow_run_id=flow_run_id,
            stage_id=stage_id,
            outcome="failed",
            error=error,
            reason=error,
            reason_source="error",
        )
    except FlowSpecError:
        # The stored spec no longer parses: the engine cannot settle by it,
        # so the spec-less path below ends the run.
        pass
    locked = await db.get(m.FlowRun, flow_run_id, with_for_update=True, populate_existing=True)
    after = stage_state(locked, stage_id) if locked is not None else {}
    if (
        locked is not None
        and locked.status == "running"
        and after.get("status") == "running"
        and round_of(after) == round_no
        and attempt_of(after) == attempt_of(state)
    ):
        # The engine could not settle it (the same round and attempt still
        # runs; a stage a repeat re-armed is not unsettled): without its
        # version, or with the stage gone from it, there is no spec to
        # settle by. Nothing can advance the run any more, so it ends as
        # failed rather than hang, and the work its other stages still have
        # open is withdrawn.
        set_stage(locked, stage_id, status="failed", error=error)
        await end_run_without_spec(db, locked, "failed")
    await db.commit()
    await _rebind(db, tenant_id)


async def _flow_name(db: AsyncSession, version: m.FlowVersion, spec: FlowSpec) -> str:
    name = await db.scalar(select(m.Flow.name).where(m.Flow.id == version.flow_id))
    return name or spec.id


async def _run_context(
    db: AsyncSession,
    run: m.FlowRun,
    version: m.FlowVersion,
    spec: FlowSpec,
    stage: Stage,
    attempt: int,
    round_no: int = 1,
) -> dict[str, Any] | str:
    """The stage run's context, or why the stage cannot run."""
    from oc8.agent.result_request import RESULT_REQUEST_KEY, request_context

    assert stage.agent is not None
    agent = await db.get(m.Agent, stage.agent.agent_id, populate_existing=True)
    refusal = await _agent_refusal(db, agent, stage.agent.agent_id)
    if refusal is None:
        assert agent is not None
        refusal = await trigger_refusal(db, run, agent)
    if refusal is not None:
        return refusal
    if run.started_by is None:
        return NO_STARTER
    token_role = run.context.get(STARTER_TOKEN_ROLE_KEY)
    reasons = await check_start_reach(
        db,
        member_id=run.started_by,
        agent_ids=[stage.agent.agent_id],
        token_role=token_role if isinstance(token_role, str) else None,
    )
    if reasons:
        return reasons[0]
    member = await db.get(m.OrgMember, run.started_by)
    assert member is not None  # check_start_reach
    instruction = render(
        stage.agent.instruction, run.context, repeat_overlay(run.context, spec, stage.id)
    )
    limit = instruction_limit(spec, stage)
    if len(instruction) > limit:
        return f"The instruction is {len(instruction)} characters long; at most {limit} are allowed"
    try:
        columns = parse_result_columns(
            stage.agent.result_fields, source_columns=[], allow_list=True
        )
    except ResultColumnsInvalid as exc:
        return str(exc)
    label = f"Flow '{await _flow_name(db, version, spec)}', stage {stage.id}"
    ref: dict[str, Any] = {"flow_run_id": str(run.id), "stage_id": stage.id, "attempt": attempt}
    if round_no > 1:
        # Round 1 names none, as runs did before repeats existed.
        ref["round"] = round_no
    context: dict[str, Any] = {
        "task": instruction + "\n\n" + FINISH_LINE,
        "originating_operator": member.subject,
        "on_behalf_of": str(member.id),
        RESULT_REQUEST_KEY: request_context(columns, label=label, result_key=RESULT_KEY),
        FLOW_STAGE_KEY: ref,
        # Its tree: what it delegates, and every wake-up, carries this on, so
        # none of it fires a finished-event (`flow_context.FLOW_ROOT_KEY`).
        FLOW_ROOT_KEY: str(run.id),
        TRIGGER_DEPTH_KEY: run.context.get(TRIGGER_DEPTH_KEY, 0),
    }
    trigger_id = run.context.get(TRIGGER_ID_KEY)
    if isinstance(trigger_id, str) and trigger_id:
        # A trigger started the flow: its stage runs carry it, so a person's
        # own account is lent only on the trigger's terms
        # (`connections.access.schedule_confirmed`), never on the strength of
        # acting as its creator; and its chain depth travels on.
        context["trigger_id"] = trigger_id
    # Last, so nothing above can stand in for it: whose data rights it has, and
    # whether it may use anybody's account.
    return {**context, **await flow_person_keys(db, run)}


async def _start_stage(
    db: AsyncSession, *, tenant_id: uuid.UUID, flow_run_id: uuid.UUID, stage_id: str
) -> None:
    """Start the run of a stage that is `running` without one. COMMITS
    (`enqueue_run` does) and re-binds the tenant afterwards. A stage no longer
    running, or one that already has its run, is left alone."""
    from oc8.runtime.intake import enqueue_run
    from oc8.tenants.activity import TenantInactive

    run = await db.get(m.FlowRun, flow_run_id, populate_existing=True)
    if run is None or run.status != "running":
        return
    state = stage_state(run, stage_id)
    if state.get("status") != "running" or state.get("run_id"):
        return
    attempt, round_no = attempt_of(state), round_of(state)
    version = await db.get(m.FlowVersion, run.flow_version_id)
    if version is None:
        await _fail(
            db, tenant_id, flow_run_id, stage_id, VERSION_GONE, round_no=round_no, attempt=attempt
        )
        return
    try:
        spec = parse_flow_spec(version.spec)
    except FlowSpecError as exc:
        await _fail(
            db,
            tenant_id,
            flow_run_id,
            stage_id,
            f"The flow's spec is invalid: {exc}",
            round_no=round_no,
            attempt=attempt,
        )
        return
    stage = next((s for s in spec.stages if s.id == stage_id), None)
    if stage is None or stage.agent is None:
        await _fail(
            db, tenant_id, flow_run_id, stage_id, STAGE_GONE, round_no=round_no, attempt=attempt
        )
        return
    context = await _run_context(db, run, version, spec, stage, attempt, round_no)
    if isinstance(context, str):
        await _fail(
            db, tenant_id, flow_run_id, stage_id, context, round_no=round_no, attempt=attempt
        )
        return
    agent = await db.get(m.Agent, stage.agent.agent_id)
    assert agent is not None  # _run_context
    # Pinned to the version published now: a version published while the
    # run waits in the queue must not change what this stage runs.
    agent_id, version_id = agent.id, agent.current_version_id
    key = run_key(flow_run_id, stage_id, attempt, round_no)
    try:
        agent_run, _published = await enqueue_run(
            db,
            tenant_id=tenant_id,
            agent_id=agent_id,
            context=context,
            source=FLOW_SOURCE,
            idempotency_key=key,
            agent_version_id=version_id,
        )
        agent_run_id = agent_run.id
    except TenantInactive:
        # The organisation may not run work now; the sweep, which only visits
        # organisations that may, starts the stage later.
        return
    except Exception as exc:
        logger.warning("flow run %s: could not start stage %s", flow_run_id, stage_id)
        await db.rollback()
        await _rebind(db, tenant_id)
        # The run may exist all the same (committed, not yet on the queue: the
        # reconciler re-publishes it).
        found = await db.scalar(select(m.AgentRun.id).where(m.AgentRun.idempotency_key == key))
        if found is None:
            await _fail(
                db,
                tenant_id,
                flow_run_id,
                stage_id,
                f"Could not start the stage's run: {type(exc).__name__}",
                round_no=round_no,
                attempt=attempt,
            )
            return
        agent_run_id = found
    await _rebind(db, tenant_id)
    await _stamp(
        db,
        flow_run_id=flow_run_id,
        stage_id=stage_id,
        agent_run_id=agent_run_id,
        attempt=attempt,
        round_no=round_no,
    )
    await db.commit()
    await _rebind(db, tenant_id)


async def _stamp(
    db: AsyncSession,
    *,
    flow_run_id: uuid.UUID,
    stage_id: str,
    agent_run_id: uuid.UUID,
    attempt: int = 1,
    round_no: int = 1,
) -> None:
    """Note the stage's run on the stage, under the flow run's lock, unless
    the stage moved on to another attempt or round meanwhile. A flow run that
    stopped, or a repeat that sent the stage back for another round, while
    the run was being created found no run to stop: it is cancelled here."""
    locked = await db.get(m.FlowRun, flow_run_id, with_for_update=True, populate_existing=True)
    if locked is None:
        return
    state = stage_state(locked, stage_id)
    if state.get("run_id") is None and attempt_of(state) == attempt and round_of(state) == round_no:
        set_stage(locked, stage_id, run_id=str(agent_run_id))
    if locked.status != "running" or round_of(state) != round_no:
        from oc8.runtime.cancellation import record_operator_cancel

        agent_run = await db.get(m.AgentRun, agent_run_id, populate_existing=True)
        if agent_run is not None and agent_run.state not in _TERMINAL_STATES:
            await record_operator_cancel(
                db,
                run=agent_run,
                principal=None,
                actor_id=None,
                actor_type="system",
                resource_extra={"flow_run_id": str(flow_run_id)},
                cancellation_kind=FLOW_CANCELLED_KIND,
            )
    await db.flush()


# ---------------------------------------------------------------- recording


def failure_of(run: m.AgentRun) -> tuple[str, dict[str, Any]] | None:
    """Why `run` ended without a result, when its end says so: an English
    line and a code (`{"code": ..., ...}`) the UI words. None otherwise."""
    output = (run.context or {}).get("output")
    if run.state == RunState.DONE.value:
        known = _DONE_WITHOUT_RESULT.get(output) if isinstance(output, str) else None
        if known is None:
            return None
        code, line = known
        return line, {"code": code}
    if run.state != RunState.FAILED.value:
        return None
    tokens = budget_exhausted_tokens(output)
    if tokens is not None:
        return (
            f"The stage's run ran out of its token budget ({tokens:,}) before it answered",
            {"code": "answer_budget", "tokens": tokens},
        )
    if output == refusal_message():
        return "The model declined the stage's request", {"code": "refused"}
    return None


def _outcome_of(
    run: m.AgentRun,
) -> tuple[str, dict[str, Any] | None, str | None, dict[str, Any] | None]:
    ctx = run.context or {}
    if run.state == RunState.DONE.value:
        result = ctx.get(RESULT_KEY)
        if isinstance(result, dict):
            return "completed", result, None, None
    known = failure_of(run)
    if known is not None:
        return "failed", None, known[0], known[1]
    if run.state == RunState.DONE.value:
        return "failed", None, NO_RESULT, None
    if run.state == RunState.FAILED.value:
        error = ctx.get("error")
        return "failed", None, (str(error)[:500] if error else RUN_FAILED), None
    return "failed", None, RUN_STOPPED, None


async def _retries_of(db: AsyncSession, run: m.FlowRun, stage_id: str) -> int:
    """How many attempts after a failed one the stage's spec allows; 0 when
    its spec cannot be read (the engine then settles, or ends, the run)."""
    stage = await _spec_stage(db, run.flow_version_id, stage_id)
    return stage.agent.retries if stage is not None and stage.agent is not None else 0


async def _spec_of(db: AsyncSession, version_id: uuid.UUID) -> FlowSpec | None:
    version = await db.get(m.FlowVersion, version_id)
    if version is None:
        return None
    try:
        return parse_flow_spec(version.spec)
    except FlowSpecError:
        return None


async def _spec_stage(db: AsyncSession, version_id: uuid.UUID, stage_id: str) -> Stage | None:
    spec = await _spec_of(db, version_id)
    if spec is None:
        return None
    return next((s for s in spec.stages if s.id == stage_id), None)


async def _settle_attempt(
    db: AsyncSession,
    *,
    flow_run_id: uuid.UUID,
    stage_id: str,
    outcome: str,
    result: dict[str, Any] | None = None,
    error: str | None = None,
    failure: dict[str, Any] | None = None,
    expected_run_id: str | None = None,
) -> None:
    """Record how the stage's current attempt ended. A failed attempt with
    attempts left starts the next one: under the flow run's lock the stage
    stays `running` with its attempt counted up, its run cleared, its firing
    time reset, the failure kept as `last_attempt_error` and its run among
    the `earlier_attempts`, and the new
    attempt's run is started once the caller's transaction commits.
    Anything else settles the stage (`record_outcome`). With
    `expected_run_id`, nothing happens unless the stage still names that run
    under the lock. Flushes only."""
    locked = await db.get(m.FlowRun, flow_run_id, with_for_update=True, populate_existing=True)
    if locked is None or locked.status != "running":
        return
    state = stage_state(locked, stage_id)
    if expected_run_id is not None and state.get("run_id") != expected_run_id:
        return
    attempt = attempt_of(state)
    if (
        outcome == "failed"
        and state.get("status") == "running"
        and attempt <= await _retries_of(db, locked, stage_id)
    ):
        earlier = list(state.get(EARLIER_ATTEMPTS_KEY) or [])
        if state.get("run_id") is not None:
            earlier.append({"run_id": state["run_id"]})
        set_stage(
            locked,
            stage_id,
            attempt=attempt + 1,
            run_id=None,
            fired_at=dt.datetime.now(dt.UTC).isoformat(),
            **{
                LAST_ATTEMPT_ERROR_KEY: error,
                LAST_ATTEMPT_FAILURE_KEY: failure,
                EARLIER_ATTEMPTS_KEY: earlier,
            },
        )
        await db.flush()
        _after_commit_start(
            db, tenant_id=locked.tenant_id, flow_run_id=flow_run_id, stage_id=stage_id
        )
        return
    await record_outcome(
        db,
        flow_run_id=flow_run_id,
        stage_id=stage_id,
        outcome=outcome,
        result=result,
        error=error,
        failure=failure,
        reason=error,
        reason_source="error",
    )


async def record_agent_run(db: AsyncSession, run: m.AgentRun) -> None:
    """Settle the stage `run` works for from how it ended: DONE with a
    submitted result is `completed` with it, anything else a failed attempt
    with a readable error (retried while attempts are left). A run not yet
    ended, not a flow stage's run, or the run of an attempt or round the
    stage has moved past is left alone; a stage already settled stays as it
    is. Flushes only."""
    ref = flow_stage_of(run.context)
    if ref is None or run.source != FLOW_SOURCE:
        return
    if run.idempotency_key != run_key(ref.flow_run_id, ref.stage_id, ref.attempt, ref.round):
        return
    fresh = await db.get(m.AgentRun, run.id, populate_existing=True)
    if fresh is None or fresh.state not in _TERMINAL_STATES:
        return
    flow_run = await db.get(
        m.FlowRun, ref.flow_run_id, with_for_update=True, populate_existing=True
    )
    if flow_run is None:
        return
    state = stage_state(flow_run, ref.stage_id)
    if (
        round_of(state) != ref.round
        or attempt_of(state) != ref.attempt
        or state.get(TIMED_OUT_KEY) == str(fresh.id)
    ):
        # A stale attempt (the stage retried, a repeat sent it back for
        # another round, or a timeout already counted this run as failed)
        # ending late: its end decides nothing.
        logger.debug(
            "flow run %s: ignoring the end of stage %s round %s attempt %s "
            "(stage is at round %s attempt %s)",
            ref.flow_run_id,
            ref.stage_id,
            ref.round,
            ref.attempt,
            round_of(state),
            attempt_of(state),
        )
        return
    if state.get("run_id") is None:
        # The run ended before its start noted it on the stage. First of all:
        # what settling sends out asks whose data the flow run holds.
        set_stage(flow_run, ref.stage_id, run_id=str(fresh.id))
        await db.flush()
    await narrow_flow(db, flow_run, [fresh])
    outcome, result, error, failure = _outcome_of(fresh)
    await _settle_attempt(
        db,
        flow_run_id=ref.flow_run_id,
        stage_id=ref.stage_id,
        outcome=outcome,
        result=result,
        error=error,
        failure=failure,
    )


# ------------------------------------------------------------- background

#: Start and record tasks in flight. The event loop holds tasks only weakly;
#: this set keeps them alive until they finish.
_pending: set[asyncio.Task[None]] = set()


def _spawn(coro: Any) -> None:
    task = asyncio.get_running_loop().create_task(coro)
    _pending.add(task)
    task.add_done_callback(_pending.discard)


async def _start_in_own_session(
    tenant_id: uuid.UUID, flow_run_id: uuid.UUID, stage_id: str
) -> None:
    from oc8.db.session import tenant_session

    try:
        async with tenant_session(tenant_id) as db:
            await _start_stage(db, tenant_id=tenant_id, flow_run_id=flow_run_id, stage_id=stage_id)
    except Exception:
        # Housekeeping starts it on a later pass.
        logger.warning(
            "flow run %s: starting stage %s failed", flow_run_id, stage_id, exc_info=True
        )


async def _record_in_own_session(tenant_id: uuid.UUID, run_id: uuid.UUID) -> None:
    from oc8.db.session import tenant_session

    try:
        async with tenant_session(tenant_id) as db:
            run = await db.get(m.AgentRun, run_id)
            if run is not None:
                await record_agent_run(db, run)
    except Exception:
        # Housekeeping records it on its next pass.
        logger.warning("flow: recording run %s failed", run_id, exc_info=True)


def schedule_start(*, tenant_id: uuid.UUID, flow_run_id: uuid.UUID, stage_id: str) -> None:
    """Start a fired stage's run in the background, in a session of its own:
    enqueueing commits, and the flow engine's transaction must not."""
    _spawn(_start_in_own_session(tenant_id, flow_run_id, stage_id))


def schedule_record(*, tenant_id: uuid.UUID, run_id: uuid.UUID) -> None:
    """Record a stage run's end in the background, in a session of its own:
    settling the flow must not wait on, or roll back with, the worker's
    transaction."""
    _spawn(_record_in_own_session(tenant_id, run_id))


async def wait_idle() -> None:
    """Wait until every start and record in flight, and every one they
    scheduled in turn, has finished. For tests and orderly shutdown."""
    while _pending:
        await asyncio.gather(*list(_pending), return_exceptions=True)


# ------------------------------------------------------------ housekeeping


def _start_due(fired_at: Any, now: dt.datetime) -> bool:
    if not isinstance(fired_at, str):
        return True
    try:
        fired = dt.datetime.fromisoformat(fired_at)
    except ValueError:
        return True
    return now - fired >= START_GRACE


async def running_since(db: AsyncSession, run_ids: list[uuid.UUID]) -> dict[uuid.UUID, dt.datetime]:
    """When each run last entered state `running`, from its recorded state
    changes, in one query; a run with none recorded is absent."""
    if not run_ids:
        return {}
    rows = (
        await db.execute(
            select(m.RunStateTransition.run_id, func.max(m.RunStateTransition.at))
            .where(
                m.RunStateTransition.run_id.in_(run_ids),
                m.RunStateTransition.to_state == RunState.RUNNING.value,
            )
            .group_by(m.RunStateTransition.run_id)
        )
    ).all()
    return {run_id: at for run_id, at in rows if at is not None}


def past_limit(since: dt.datetime | None, minutes: int, now: dt.datetime) -> bool:
    return since is not None and now - since >= dt.timedelta(minutes=minutes)


async def _time_out(
    db: AsyncSession,
    *,
    flow_run_id: uuid.UUID,
    stage_id: str,
    run_id: uuid.UUID,
    minutes: int,
) -> bool:
    """Stop the stage's run at its time limit and count its attempt as
    failed (retried while attempts are left). Under the flow run's lock, and
    only once per run: the stage remembers the run it timed out. The run is
    re-read under the lock, so one that ended (or left `running`) right at
    the deadline keeps its own outcome. It is asked to stop and does so at
    its next step boundary; its own end, later, is a stale attempt's and is
    ignored. Flushes only; True when it timed the run out."""
    from oc8.runtime.cancellation import record_operator_cancel

    locked = await db.get(m.FlowRun, flow_run_id, with_for_update=True, populate_existing=True)
    if locked is None or locked.status != "running":
        return False
    state = stage_state(locked, stage_id)
    if (
        state.get("status") != "running"
        or state.get("run_id") != str(run_id)
        or state.get(TIMED_OUT_KEY) == str(run_id)
    ):
        return False
    agent_run = await db.get(m.AgentRun, run_id, populate_existing=True)
    if agent_run is None or agent_run.state != RunState.RUNNING.value:
        return False
    since = (await running_since(db, [run_id])).get(run_id)
    if not past_limit(since, minutes, dt.datetime.now(dt.UTC)):
        return False
    # Only a running run is timed out, so there is no answer wait to wake.
    await record_operator_cancel(
        db,
        run=agent_run,
        principal=None,
        actor_id=None,
        actor_type="system",
        resource_extra={"flow_run_id": str(flow_run_id), "stage_id": stage_id},
        cancellation_kind=FLOW_TIMEOUT_KIND,
    )
    set_stage(locked, stage_id, **{TIMED_OUT_KEY: str(run_id)})
    await db.flush()
    await _settle_attempt(
        db,
        flow_run_id=flow_run_id,
        stage_id=stage_id,
        outcome="failed",
        error=timed_out_error(minutes),
    )
    return True


async def sweep_flow_agent_stages(db: AsyncSession) -> None:
    """Catch up on agent stages of this tenant's running flows: start a stage
    whose start was lost (running, no run, fired over `START_GRACE` ago),
    record a run that ended with nobody recording it, fail a stage whose run
    vanished, and stop a run past its stage's `timeout_minutes` (`_time_out`).
    Commits after each stage; one stage's failure does not stop the
    others."""
    rows = (
        await db.execute(
            select(
                m.FlowRun.id, m.FlowRun.tenant_id, m.FlowRun.flow_version_id, m.FlowRun.context
            ).where(m.FlowRun.status == "running")
        )
    ).all()
    now = dt.datetime.now(dt.UTC)
    due: list[tuple[uuid.UUID, uuid.UUID, uuid.UUID, str, Any]] = []
    for flow_run_id, tenant_id, version_id, context in rows:
        stages = (context or {}).get("stages") or {}
        for stage_id, state in stages.items():
            if not isinstance(state, dict) or state.get("kind") != "agent":
                continue
            if state.get("status") != "running":
                continue
            run_id = state.get("run_id")
            if run_id is None and not _start_due(state.get("fired_at"), now):
                continue
            due.append((flow_run_id, tenant_id, version_id, stage_id, run_id))
    # Each flow version's spec is parsed once per sweep, and when the stage
    # runs that have a time limit last entered `running` is read in one query.
    specs: dict[uuid.UUID, FlowSpec | None] = {}
    limits: dict[tuple[uuid.UUID, str], int] = {}
    for _flow_run_id, _tenant_id, version_id, stage_id, run_id in due:
        if version_id not in specs:
            specs[version_id] = await _spec_of(db, version_id)
        spec = specs[version_id]
        stage = next((s for s in spec.stages if s.id == stage_id), None) if spec else None
        if run_id is not None and stage is not None and stage.agent is not None:
            if stage.agent.timeout_minutes is not None:
                limits[(version_id, stage_id)] = stage.agent.timeout_minutes
    since = await running_since(
        db,
        [
            uuid.UUID(str(run_id))
            for _f, _t, version_id, stage_id, run_id in due
            if (version_id, stage_id) in limits
        ],
    )
    for flow_run_id, tenant_id, version_id, stage_id, run_id in due:
        try:
            if run_id is None:
                await _start_stage(
                    db, tenant_id=tenant_id, flow_run_id=flow_run_id, stage_id=stage_id
                )
                continue
            agent_run_id = uuid.UUID(str(run_id))
            agent_run = await db.get(m.AgentRun, agent_run_id, populate_existing=True)
            if agent_run is None:
                await _settle_attempt(
                    db,
                    flow_run_id=flow_run_id,
                    stage_id=stage_id,
                    outcome="failed",
                    error=RUN_VANISHED,
                    expected_run_id=str(run_id),
                )
            elif agent_run.state in _TERMINAL_STATES:
                await record_agent_run(db, agent_run)
            else:
                minutes = limits.get((version_id, stage_id))
                if (
                    minutes is None
                    or agent_run.state != RunState.RUNNING.value
                    or not past_limit(since.get(agent_run_id), minutes, now)
                ):
                    continue
                if not await _time_out(
                    db,
                    flow_run_id=flow_run_id,
                    stage_id=stage_id,
                    run_id=agent_run_id,
                    minutes=minutes,
                ):
                    await db.rollback()
                    await _rebind(db, tenant_id)
                    continue
            await db.commit()
            await _rebind(db, tenant_id)
        except Exception:
            logger.exception("flow run %s: sweeping stage %s failed", flow_run_id, stage_id)
            await db.rollback()
            await _rebind(db, tenant_id)


async def sweep_all_flow_agent_stages() -> None:
    """`sweep_flow_agent_stages` in every tenant that may run; one tenant's
    failure does not stop the others. One tick of the run worker's
    housekeeping."""
    from oc8.db.session import tenant_session
    from oc8.triggers.scheduler import list_runnable_tenant_ids

    for tenant_id in await list_runnable_tenant_ids():
        try:
            async with tenant_session(tenant_id) as db:
                await sweep_flow_agent_stages(db)
        except Exception:
            logger.warning("flow: agent stage sweep failed for tenant %s", tenant_id, exc_info=True)


__all__ = [
    "EARLIER_ATTEMPTS_KEY",
    "FINISH_LINE",
    "LAST_ATTEMPT_ERROR_KEY",
    "LAST_ATTEMPT_FAILURE_KEY",
    "NO_RESULT",
    "RESULT_KEY",
    "START_GRACE",
    "TIMED_OUT_KEY",
    "check_start_reach",
    "fire_agent_stage",
    "past_limit",
    "record_agent_run",
    "run_key",
    "running_since",
    "schedule_record",
    "schedule_start",
    "sweep_all_flow_agent_stages",
    "sweep_flow_agent_stages",
    "timed_out_error",
    "wait_idle",
]

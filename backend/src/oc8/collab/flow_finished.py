"""Finished-events: a flow starts when another run ends.

Two core events a flow's trigger may listen on (`kind='event'`,
`event_source='core'`, no listening agent, `oc8.automation.catalogue`):

* `agent_run.finished` -- a run of `event_config["source_agent_id"]` ended.
  `outcome` (`completed` | `failed`, absent or `any`: both) filters it. A run
  ending `done` is completed, `failed` failed; an interrupted (stopped) run
  never fires. Nor does a run whose source is a rehearsal, a batch row or a
  flow stage: a flow that runs the agent it listens to would otherwise start
  itself again through its own stage run. The event is the run's structured
  result when it has one, else `{run_id, agent_id, state, text}` with the
  answer (or the error) cut at `TEXT_LIMIT` characters. A run that touched
  restricted material (`contains_restricted` in its context) hands on no
  result and no text: only `{run_id, agent_id, state, restricted: true}`.
* `flow_run.finished` -- a run of `event_config["source_flow_id"]` ended on
  its own (`completed`, `failed`, `rejected`; a cancel never fires). `status`
  filters it, `condition` (a stage condition's form, `$.path op literal`,
  never an engine `__` key) is checked against the run's final context --
  the whole of it, stage results included, not only what the event carries
  (`read_path` still refuses every `__` key). The
  event is `{flow_run_id, flow_id, flow_name, status, context, stages}`: the
  context without engine keys and stage states, and each stage's status. A
  context past `CONTEXT_LIMIT` bytes is left out (`context_truncated`).

A flow never listens on itself: refused on save, and skipped at fire time.
The trigger's creator must be able to read the runs it listens on
(`creator_sees_source`: run reach on the agent, `may_view_flow` for
flows): refused on save, and checked again at every fire, where a creator
who lost it pauses the trigger (`flow_triggers.SOURCE_NOT_VISIBLE`). A chat
turn's run never fires: it is its member's own conversation.
Each start is one deeper than the run that ended (`__trigger_depth`), and
`flow_triggers` stops a chain past `MAX_TRIGGER_DEPTH`.

Delivery. The ending's transaction registers an after-commit hook when an
enabled trigger listens (`fire_after_agent_run_commit` from
`RunRepository.transition`, `fire_after_flow_run_commit` from
`flow_engine.end_run`), through `realtime.emit.call_after_commit`, so a
released SAVEPOINT never fires it early; the hook fires in a tenant session
of its own, never inside the ending's transaction. Its lookup never fails
the ending: an error is logged and the sweep fires it. A process that dies
between the commit and the hook loses it: housekeeping's
`sweep_finished_triggers` reads the recorded endings (`RunStateTransition.at`
for agent runs, `FlowRun.finished_at` for flows, both written once as the run
ends) since each trigger's cursor and fires what is due. Both are
exactly-once through `FlowRun.trigger_key` (`agent_run:{run}:{trigger}`,
`flow_run:{run}:{trigger}`).

The sweep's cursor is the trigger's `EventSourceCursor` row (`cursor =
{"at", "id"}`, the last ending it looked at). It starts where the trigger was
made or last reset (switched on again), so it never catches up a backlog from
before, and resumes from the stored cursor however long housekeeping was
down, `SWEEP_TRIGGER_LIMIT` endings per trigger a tick. It reads only endings
before `now - SWEEP_GRACE` (the hook's turn) and before the oldest
transaction still open that has written (`pg_stat_activity.xact_start` with a
`backend_xid`): an ending's time is taken inside its transaction, after that
transaction's start, so an ending that commits late is never passed by the
cursor before it is visible. `pg_stat_activity` shows a session's
`xact_start` to its own role: the app's sessions share one role, so every
ending is seen; a session of another role (a migration) is not, and the
grace covers it. A fire the hook skipped (`flow_triggers.Skip`, e.g. a full
flood cap) keeps its key in `skipped_event_keys`, so the sweep does not try
it again.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import json
import logging
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Final

from sqlalchemy import literal, select, text, tuple_
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m
from oc8.collab.flow_context import (
    ENGINE_KEYS,
    FLOW_ROOT_KEY,
    FLOW_SOURCE,
    TRIGGER_DEPTH_KEY,
    flow_stage_of,
)
from oc8.collab.flow_spec import condition_form_refusal
from oc8.collab.flow_triggers import (
    DUPLICATE,
    SOURCE_AGENT_KEY,
    SOURCE_FLOW_KEY,
    SOURCE_NOT_VISIBLE,
    START_DATA_KEY,
    Skip,
    pause_trigger,
    skip_fire,
    start_flow_from_trigger,
)
from oc8.data_rights.asker import Asker, flow_run_asker, resolve_asker
from oc8.data_rights.touched import NO_MARK, Mark, flow_mark, runs_mark
from oc8.ids import uuid_or_none
from oc8.runtime.states import RunState

logger = logging.getLogger(__name__)

CORE_SOURCE: Final = "core"
AGENT_RUN_FINISHED: Final = "agent_run.finished"
FLOW_RUN_FINISHED: Final = "flow_run.finished"
FINISHED_EVENT_TYPES: frozenset[str] = frozenset({AGENT_RUN_FINISHED, FLOW_RUN_FINISHED})

#: `event_config` keys of the filters (the catalogue's settings).
OUTCOME_KEY: Final = "outcome"
STATUS_KEY: Final = "status"
CONDITION_KEY: Final = "condition"
#: A filter's value that lets every ending through (as does none).
ANY: Final = "any"

#: What a finished agent run's state counts as; any other state never fires.
AGENT_OUTCOMES: dict[str, str] = {
    RunState.DONE.value: "completed",
    RunState.FAILED.value: "failed",
}
#: The source of a chat turn's run; never fires (`counts`).
CHAT_SOURCE: Final = "chat"
#: The flow run statuses that fire: a run ending on its own (a cancel never).
FLOW_STATUSES: frozenset[str] = frozenset({"completed", "failed", "rejected"})

#: The most characters of a run's answer the event carries.
TEXT_LIMIT: Final = 4000
#: The largest structured result (JSON-encoded) carried as the event; a
#: bigger one is replaced by the run's summary form.
RESULT_LIMIT: Final = 32 * 1024
#: The largest flow context (JSON-encoded) carried in the event.
CONTEXT_LIMIT: Final = 32 * 1024
MAX_CONDITION_CHARS: Final = 500

#: The sweep leaves endings younger than this to their hook.
SWEEP_GRACE = dt.timedelta(minutes=2)
#: At most this many endings per trigger, and per tenant, a tick looks at.
SWEEP_TRIGGER_LIMIT: Final = 50
SWEEP_TENANT_LIMIT: Final = 200
#: At most this many skipped keys a trigger keeps (`events.sources` likewise).
SKIPPED_KEYS_LIMIT: Final = 200

_AGENT_KEYS = frozenset({SOURCE_AGENT_KEY, OUTCOME_KEY, START_DATA_KEY})
_FLOW_KEYS = frozenset({SOURCE_FLOW_KEY, STATUS_KEY, CONDITION_KEY, START_DATA_KEY})


# ------------------------------------------------------------------ settings


def finished_config_refusal(
    event_type: str, config: Mapping[str, Any] | None, *, flow_id: uuid.UUID | None
) -> str | None:
    """Why `config` is not a finished-event trigger's settings for the flow
    `flow_id` (module docstring), judged without the database; None when it
    is. Start data is checked by `flow_triggers.start_data_refusal`."""
    config = config or {}
    if event_type == AGENT_RUN_FINISHED:
        allowed, source_key = _AGENT_KEYS, SOURCE_AGENT_KEY
    elif event_type == FLOW_RUN_FINISHED:
        allowed, source_key = _FLOW_KEYS, SOURCE_FLOW_KEY
    else:
        return f"unknown finished-event {event_type!r}"
    unknown = sorted(set(config) - allowed)
    if unknown:
        return f"this event takes no setting {unknown[0]!r}"
    source = uuid_or_none(config.get(source_key))
    if source is None:
        return "choose the agent or flow whose finished runs start the flow"
    if event_type == FLOW_RUN_FINISHED and source == flow_id:
        return "a flow cannot start itself when it finishes"
    if event_type == AGENT_RUN_FINISHED:
        if config.get(OUTCOME_KEY) not in (None, "", ANY, *AGENT_OUTCOMES.values()):
            return "the outcome is completed, failed or any"
        return None
    if config.get(STATUS_KEY) not in (None, "", ANY, *FLOW_STATUSES):
        return "the status is completed, failed, rejected or any"
    condition = config.get(CONDITION_KEY)
    if condition in (None, ""):
        return None
    if not isinstance(condition, str) or len(condition) > MAX_CONDITION_CHARS:
        return f"a condition is a text of at most {MAX_CONDITION_CHARS} characters"
    return condition_form_refusal(condition.strip())


#: A source flow that is missing, archived, or one the creator may not see.
_NO_SUCH_FLOW: Final = "the flow does not exist or you may not see its runs"


async def finished_trigger_refusal(db: AsyncSession, trigger: m.Trigger) -> str | None:
    """`finished_config_refusal`, and the agent or flow it listens on is a
    live one of this organisation. None for a trigger on any other event."""
    if trigger.event_source != CORE_SOURCE or trigger.event_type not in FINISHED_EVENT_TYPES:
        return None
    config = trigger.event_config or {}
    refusal = finished_config_refusal(trigger.event_type, config, flow_id=trigger.flow_id)
    if refusal is not None:
        return refusal
    if trigger.event_type == AGENT_RUN_FINISHED:
        agent = await db.get(m.Agent, uuid_or_none(config[SOURCE_AGENT_KEY]))
        if agent is None or agent.tenant_id != trigger.tenant_id or agent.deleted_at is not None:
            return "the agent does not exist"
    else:
        flow = await db.get(m.Flow, uuid_or_none(config[SOURCE_FLOW_KEY]))
        if flow is None or flow.tenant_id != trigger.tenant_id or flow.archived_at is not None:
            return _NO_SUCH_FLOW
    creator = await _live_creator(db, trigger)
    if creator is None:
        return "the trigger needs the member who sets it up"
    if not await creator_sees_source(db, trigger, creator):
        if trigger.event_type == AGENT_RUN_FINISHED:
            return "you may not see the runs of that agent"
        # The same words as a missing flow: never tell that one exists in a
        # department the creator may not see.
        return _NO_SUCH_FLOW
    return None


async def creator_sees_run(
    db: AsyncSession, member: m.OrgMember, department_id: uuid.UUID | None
) -> bool:
    """Whether `member` may read a flow run owned by `department_id` -- its
    own version's -- as `GET /flow-runs/{id}` judges it (`may_view_flow`).
    `creator_sees_source` judges the flow as it is now; after a move an
    older run still belongs to the department it ran for."""
    from oc8.authz.authority import authority_for_member
    from oc8.authz.flow_access import may_view_flow
    from oc8.authz.scope import scope_for_member

    authority = await authority_for_member(db, member)
    scope = await scope_for_member(db, member)
    return may_view_flow(authority, scope, department_id)


async def _live_creator(db: AsyncSession, trigger: m.Trigger) -> m.OrgMember | None:
    if trigger.created_by_member_id is None:
        return None
    member = await db.get(m.OrgMember, trigger.created_by_member_id)
    if member is None or member.deleted_at is not None or member.tenant_id != trigger.tenant_id:
        return None
    return member


async def creator_sees_source(db: AsyncSession, trigger: m.Trigger, member: m.OrgMember) -> bool:
    """Whether `member` may read the runs the trigger listens on, as the
    run doors judge it: an agent's runs by run reach (`GET /runs/{id}`,
    `chat.reach.member_reaches_agent_runs`), another flow's by `may_view_flow`
    (`GET /flows`, its runs: `flow:view` tenant-wide, or a seat in the
    flow's owning department). The event hands the started
    flow what those runs say, so nobody reads through a trigger what they
    could not open. The member's stored role only: no token stands behind a
    fire."""
    from oc8.authz.authority import authority_for_member
    from oc8.authz.flow_access import flow_department, may_view_flow
    from oc8.authz.scope import scope_for_member
    from oc8.chat.reach import member_reaches_agent_runs

    config = trigger.event_config or {}
    if trigger.event_type == AGENT_RUN_FINISHED:
        agent = await db.get(m.Agent, uuid_or_none(config.get(SOURCE_AGENT_KEY)))
        if agent is None or agent.tenant_id != trigger.tenant_id:
            return False
        return await member_reaches_agent_runs(db, member=member, agent=agent)
    flow = await db.get(m.Flow, uuid_or_none(config.get(SOURCE_FLOW_KEY)))
    if flow is None or flow.tenant_id != trigger.tenant_id:
        return False
    authority = await authority_for_member(db, member)
    scope = await scope_for_member(db, member)
    return may_view_flow(authority, scope, await flow_department(db, flow))


# ------------------------------------------------------------------ endings


#: The run-context flag the router and executor set once a run has read
#: restricted material.
RESTRICTED_KEY: Final = "contains_restricted"


@dataclass(frozen=True)
class Finished:
    """One run's ending, as its triggers see it."""

    event_type: str
    #: The agent or flow the run belongs to.
    source_id: uuid.UUID
    run_id: uuid.UUID
    #: `completed` / `failed` (agents); the flow run's status (flows).
    outcome: str
    payload: dict[str, Any]
    #: The depth a run it starts has.
    depth: int
    #: Who the run answers to, and so does whatever it starts.
    asker: Asker
    #: What it read, and so does what goes on with its result.
    mark: Mark = NO_MARK
    #: A flow run's final context, for `condition`.
    context: Mapping[str, Any] | None = None
    #: A flow run's owning department: its OWN version's, which after a move
    #: is not the flow's current one (`creator_sees_run`).
    run_department_id: uuid.UUID | None = None

    def key(self, trigger_id: uuid.UUID) -> str:
        return f"{_KEY_PREFIX[self.event_type]}:{self.run_id}:{trigger_id}"


#: What `Finished.key` begins with.
_KEY_PREFIX: Final = {AGENT_RUN_FINISHED: "agent_run", FLOW_RUN_FINISHED: "flow_run"}


def run_behind(trigger_key: str | None) -> tuple[str, uuid.UUID] | None:
    """The event and the run whose ending started a flow run, by its
    `trigger_key`; None: something else did."""
    prefix, _, rest = (trigger_key or "").partition(":")
    run_id = uuid_or_none(rest.partition(":")[0])
    event = next((event for event, own in _KEY_PREFIX.items() if own == prefix), None)
    return (event, run_id) if event is not None and run_id is not None else None


def _depth(context: Any) -> int:
    value = context.get(TRIGGER_DEPTH_KEY) if isinstance(context, Mapping) else None
    return (value if isinstance(value, int) and value >= 0 else 0) + 1


def _encoded_size(value: Any) -> int:
    return len(json.dumps(value, default=str).encode())


def counts(run: m.AgentRun) -> bool:
    """Whether `run`'s ending may fire `agent_run.finished` at all: a run
    that is no rehearsal, batch row or flow stage (module docstring), nor
    anything spawned within a flow's tree (a stage run's delegated sub-run,
    a lead's wake-up, an approval's follow-up: `flow_context.FLOW_ROOT_KEY`),
    and no turn of a chat. A chat is its member's own conversation, which run reach
    on the agent does not open to a colleague (`chat.reach`), so it never
    feeds anybody's flow."""
    from oc8.agent.rehearsal import REHEARSAL_SOURCE
    from oc8.batches.context import BATCH_SOURCE, batch_of

    ctx = run.context if isinstance(run.context, Mapping) else {}
    return (
        run.source not in (REHEARSAL_SOURCE, BATCH_SOURCE, FLOW_SOURCE, CHAT_SOURCE)
        and not ctx.get("chat_session_id")
        and not ctx.get(FLOW_ROOT_KEY)
        and batch_of(run.context) is None
        and flow_stage_of(run.context) is None
    )


async def agent_run_finished(db: AsyncSession, run: m.AgentRun) -> Finished | None:
    """`run`'s ending as an `agent_run.finished`; None when it fires nothing
    (not ended completed or failed, or from an excluded source)."""
    outcome = AGENT_OUTCOMES.get(run.state)
    if outcome is None or not counts(run):
        return None
    ctx = run.context or {}
    result = ctx.get("result")
    payload: dict[str, Any]
    if ctx.get(RESTRICTED_KEY):
        # A run that read restricted material hands none of it on: a flow's
        # stages may run on any model, and its creator may lack the reach.
        payload = {
            "run_id": str(run.id),
            "agent_id": str(run.agent_id),
            "state": outcome,
            "restricted": True,
        }
    elif (
        outcome == "completed"
        and isinstance(result, dict)
        and _encoded_size(result) <= RESULT_LIMIT
    ):
        payload = result
    else:
        answer = ctx.get("output") if outcome == "completed" else ctx.get("error")
        if not answer and outcome == "failed":
            answer = ctx.get("output")
        payload = {
            "run_id": str(run.id),
            "agent_id": str(run.agent_id),
            "state": outcome,
            "text": str(answer or "")[:TEXT_LIMIT],
        }
    return Finished(
        event_type=AGENT_RUN_FINISHED,
        source_id=run.agent_id,
        run_id=run.id,
        outcome=outcome,
        payload=payload,
        depth=_depth(ctx),
        asker=await resolve_asker(db, run),
        mark=await runs_mark(db, [run.id]),
    )


async def flow_run_finished(db: AsyncSession, run: m.FlowRun) -> Finished | None:
    """`run`'s ending as a `flow_run.finished`; None when it fires nothing
    (still open, or cancelled)."""
    if run.status not in FLOW_STATUSES:
        return None
    row = (
        await db.execute(
            select(m.Flow.id, m.Flow.name, m.FlowVersion.department_id)
            .join(m.FlowVersion, m.FlowVersion.flow_id == m.Flow.id)
            .where(m.FlowVersion.id == run.flow_version_id)
        )
    ).first()
    if row is None:
        return None
    flow_id, flow_name, run_department_id = row
    ctx = run.context or {}
    stages = ctx.get("stages")
    summary = {
        str(stage_id): state.get("status")
        for stage_id, state in (stages.items() if isinstance(stages, Mapping) else ())
        if isinstance(state, Mapping)
    }
    data = {
        key: value
        for key, value in ctx.items()
        if not str(key).startswith("__") and key not in ENGINE_KEYS
    }
    payload: dict[str, Any] = {
        "flow_run_id": str(run.id),
        "flow_id": str(flow_id),
        "flow_name": flow_name,
        "status": run.status,
        "context": data,
        "stages": summary,
    }
    if _encoded_size(data) > CONTEXT_LIMIT:
        payload["context"] = {}
        payload["context_truncated"] = True
    return Finished(
        event_type=FLOW_RUN_FINISHED,
        source_id=flow_id,
        run_id=run.id,
        outcome=run.status,
        payload=payload,
        depth=_depth(ctx),
        asker=await flow_run_asker(db, run),
        mark=await flow_mark(db, run),
        context=ctx,
        run_department_id=run_department_id,
    )


def matches(trigger: m.Trigger, finished: Finished) -> bool:
    """Whether `trigger` wants `finished`: it listens on that agent or flow,
    its filters let the ending through, and it is no flow's own ending."""
    from oc8.collab.flow_engine import FlowError, condition_ok

    if trigger.event_source != CORE_SOURCE or trigger.event_type != finished.event_type:
        return False
    config = trigger.event_config or {}
    if finished.event_type == AGENT_RUN_FINISHED:
        if uuid_or_none(config.get(SOURCE_AGENT_KEY)) != finished.source_id:
            return False
        wanted = config.get(OUTCOME_KEY)
        return wanted in (None, "", ANY) or wanted == finished.outcome
    if uuid_or_none(config.get(SOURCE_FLOW_KEY)) != finished.source_id:
        return False
    if trigger.flow_id == finished.source_id:
        return False  # never itself, whatever got stored
    wanted = config.get(STATUS_KEY)
    if wanted not in (None, "", ANY) and wanted != finished.outcome:
        return False
    condition = config.get(CONDITION_KEY)
    if not condition:
        return True
    if not isinstance(condition, str) or condition_form_refusal(condition.strip()) is not None:
        return False
    try:
        return condition_ok(condition.strip(), dict(finished.context or {}))
    except (FlowError, TypeError, ValueError):
        return False


# ------------------------------------------------------------------ firing


def _inline(value: str) -> Any:
    """`value` written into the statement, not bound: the partial indexes of
    migration 0180 match only a literal key and a literal predicate."""
    return literal(value, literal_execute=True)


def _listening(event_type: str, source_id: uuid.UUID) -> Any:
    """The enabled flow triggers listening on `source_id`'s endings, by the
    partial indexes of migration 0180 (`ix_trigger_core_source_agent`,
    `ix_trigger_core_source_flow`): `(event_config->>'<key>')` where
    `event_source = 'core' AND event_type = '<type>'`, all written inline."""
    key = SOURCE_AGENT_KEY if event_type == AGENT_RUN_FINISHED else SOURCE_FLOW_KEY
    return (
        select(m.Trigger.id)
        .where(
            m.Trigger.event_source == _inline(CORE_SOURCE),
            m.Trigger.event_type == _inline(event_type),
            m.Trigger.event_config.op("->>")(_inline(key)) == str(source_id),
            m.Trigger.kind == "event",
            m.Trigger.flow_id.is_not(None),
            m.Trigger.enabled.is_(True),
        )
        .order_by(m.Trigger.created_at, m.Trigger.id)
    )


async def listened(db: AsyncSession, event_type: str, source_id: uuid.UUID) -> bool:
    return (await db.scalar(_listening(event_type, source_id).limit(1))) is not None


async def _cursor_row(db: AsyncSession, trigger: m.Trigger) -> m.EventSourceCursor:
    """The trigger's cursor row, locked, its position set: a row that has
    none (new, or reset when the trigger was switched on again) starts where
    it was made or reset, never further back."""
    await db.execute(
        insert(m.EventSourceCursor)
        .values(
            id=uuid.uuid4(),
            tenant_id=trigger.tenant_id,
            trigger_id=trigger.id,
            failures=0,
            cursor={"at": trigger.created_at.isoformat(), "id": None},
        )
        .on_conflict_do_nothing(index_elements=["trigger_id"])
    )
    row = await db.scalar(
        select(m.EventSourceCursor)
        .where(m.EventSourceCursor.trigger_id == trigger.id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    assert row is not None
    if not isinstance(row.cursor, Mapping) or not isinstance(row.cursor.get("at"), str):
        row.cursor = {"at": row.updated_at.isoformat(), "id": None}
    return row


def _keep_skipped(row: m.EventSourceCursor, key: str) -> None:
    kept = [k for k in (row.skipped_event_keys or []) if k != key]
    row.skipped_event_keys = [*kept, key][-SKIPPED_KEYS_LIMIT:]


async def fire_finished(
    db: AsyncSession, trigger_id: uuid.UUID, finished: Finished
) -> m.FlowRun | Skip | None:
    """Fire one trigger for one ending: the started run, the skip, or None
    when the trigger does not want it (off, filtered, its own flow, or a
    skip of this ending already kept). Locks the trigger's row, then its
    cursor row (the sweep's order). Never commits."""
    trigger = await db.get(m.Trigger, trigger_id, with_for_update=True, populate_existing=True)
    if trigger is None or not trigger.enabled or not matches(trigger, finished):
        return None
    key = finished.key(trigger.id)
    row = await db.scalar(
        select(m.EventSourceCursor).where(m.EventSourceCursor.trigger_id == trigger.id)
    )
    if row is not None and key in (row.skipped_event_keys or []):
        return None
    started: m.FlowRun | Skip
    creator = await _live_creator(db, trigger)
    if (
        creator is not None
        and creator.role_id is not None
        and not await creator_sees_source(db, trigger, creator)
    ):
        # Lost since saving. (No creator, or one with a token's role only:
        # the start refuses and pauses for that reason itself.)
        started = await pause_trigger(db, trigger, SOURCE_NOT_VISIBLE, creator)
    elif (
        finished.event_type == FLOW_RUN_FINISHED
        and creator is not None
        and creator.role_id is not None
        and not await creator_sees_run(db, creator, finished.run_department_id)
    ):
        # A run of a version owned by a department the creator cannot see
        # (the flow moved since): this ending only. The trigger stays on --
        # it still stands for runs of the flow as it is now.
        started = await skip_fire(db, trigger, SOURCE_NOT_VISIBLE)
    else:
        started = await start_flow_from_trigger(
            db,
            trigger,
            finished.payload,
            key,
            finished.depth,
            asker=finished.asker,
            mark=finished.mark,
        )
    if isinstance(started, Skip) and started.reason != DUPLICATE:
        # Kept, so the sweep does not try the ending again later.
        _keep_skipped(await _cursor_row(db, trigger), key)
        await db.flush()
    return started


async def _rebind(db: AsyncSession, tenant_id: uuid.UUID) -> None:
    """The tenant binding is transaction-local; a commit ends it."""
    await db.execute(
        text("SELECT set_config('app.tenant_id', :tid, true)"), {"tid": str(tenant_id)}
    )


async def _fire_all(db: AsyncSession, tenant_id: uuid.UUID, finished: Finished) -> int:
    """Fire every trigger listening on `finished`, each in a transaction of
    its own; the number of runs started."""
    trigger_ids = list(
        (await db.execute(_listening(finished.event_type, finished.source_id))).scalars()
    )
    started = 0
    for trigger_id in trigger_ids:
        try:
            if isinstance(await fire_finished(db, trigger_id, finished), m.FlowRun):
                started += 1
            await db.commit()
        except Exception:
            logger.warning("finished-event: trigger %s failed to fire", trigger_id, exc_info=True)
            await db.rollback()
        await _rebind(db, tenant_id)
    return started


async def _fire_in_own_session(tenant_id: uuid.UUID, event_type: str, run_id: uuid.UUID) -> None:
    from oc8.db.session import tenant_session

    try:
        async with tenant_session(tenant_id) as db:
            finished: Finished | None
            if event_type == AGENT_RUN_FINISHED:
                run = await db.get(m.AgentRun, run_id)
                finished = await agent_run_finished(db, run) if run is not None else None
            else:
                flow_run = await db.get(m.FlowRun, run_id)
                finished = await flow_run_finished(db, flow_run) if flow_run else None
            if finished is not None:
                await _fire_all(db, tenant_id, finished)
    except Exception:
        # Housekeeping's sweep fires it on a later pass.
        logger.warning("finished-event: firing for run %s failed", run_id, exc_info=True)


_pending: set[asyncio.Task[None]] = set()


def _spawn(coro: Any) -> None:
    task = asyncio.get_running_loop().create_task(coro)
    _pending.add(task)
    task.add_done_callback(_pending.discard)


def schedule_fire(*, tenant_id: uuid.UUID, event_type: str, run_id: uuid.UUID) -> None:
    """Fire the triggers listening on a committed ending in the background,
    in a session of their own: never inside, nor rolled back with, the
    transaction that ended the run."""
    _spawn(_fire_in_own_session(tenant_id, event_type, run_id))


def _fire_after_commit(
    session: AsyncSession, tenant_id: uuid.UUID, event_type: str, run_id: uuid.UUID
) -> None:
    from oc8.realtime.emit import call_after_commit

    def _fire() -> None:
        try:
            schedule_fire(tenant_id=tenant_id, event_type=event_type, run_id=run_id)
        except RuntimeError:
            # No running event loop (a synchronous commit): the sweep fires it.
            logger.warning("run %s: could not schedule firing its %s", run_id, event_type)

    call_after_commit(session, _fire)


async def fire_after_agent_run_commit(session: AsyncSession, run: m.AgentRun) -> None:
    """Called in the transaction that ends the agent `run`
    (`RunRepository.transition`): once it commits, fire the flow triggers
    listening on its agent, in a session of their own. Nothing is registered
    when the ending cannot fire or nothing listens. Never raises: a failed
    lookup is logged, and the sweep fires what it missed. (No SAVEPOINT
    around it: its release would fire the caller's plain `after_commit`
    hooks early. A database error has aborted the transaction either way.)"""
    try:
        if AGENT_OUTCOMES.get(run.state) is None or not counts(run):
            return
        if not await listened(session, AGENT_RUN_FINISHED, run.agent_id):
            return
        _fire_after_commit(session, run.tenant_id, AGENT_RUN_FINISHED, run.id)
    except Exception:
        logger.warning(
            "run %s: could not look up the flow triggers listening on its end; "
            "the sweep fires them",
            run.id,
            exc_info=True,
        )


async def fire_after_flow_run_commit(session: AsyncSession, run: m.FlowRun) -> None:
    """As `fire_after_agent_run_commit`, for a flow run that ended
    (`flow_engine.end_run`)."""
    try:
        if run.status not in FLOW_STATUSES:
            return
        flow_id = await session.scalar(
            select(m.FlowVersion.flow_id).where(m.FlowVersion.id == run.flow_version_id)
        )
        if flow_id is None or not await listened(session, FLOW_RUN_FINISHED, flow_id):
            return
        _fire_after_commit(session, run.tenant_id, FLOW_RUN_FINISHED, run.id)
    except Exception:
        logger.warning(
            "flow run %s: could not look up the flow triggers listening on its end; "
            "the sweep fires them",
            run.id,
            exc_info=True,
        )


async def wait_idle() -> None:
    """Wait until every fire in flight has finished. For tests and orderly
    shutdown."""
    while _pending:
        await asyncio.gather(*list(_pending), return_exceptions=True)


# ------------------------------------------------------------------ the sweep


def _position(row: m.EventSourceCursor) -> tuple[dt.datetime, uuid.UUID]:
    cursor = row.cursor or {}
    at = dt.datetime.fromisoformat(cursor["at"])
    last = uuid_or_none(cursor.get("id")) or uuid.UUID(int=0)
    return at, last


async def _open_since(db: AsyncSession) -> dt.datetime | None:
    """When the oldest transaction still open that has written began (other
    than this session's): no ending it may yet commit is older. None when
    there is none (module docstring)."""
    oldest: dt.datetime | None = await db.scalar(
        text(
            "SELECT min(xact_start) FROM pg_stat_activity "
            "WHERE backend_xid IS NOT NULL AND datname = current_database() "
            "AND pid <> pg_backend_pid()"
        )
    )
    return oldest


async def _agent_endings(
    db: AsyncSession,
    agent_id: uuid.UUID,
    after: tuple[dt.datetime, uuid.UUID],
    before: dt.datetime,
    limit: int,
) -> list[tuple[dt.datetime, uuid.UUID, uuid.UUID]]:
    """`(at, transition id, run id)` of the agent's runs that ended done or
    failed after `after` and before `before`, oldest first."""
    t = m.RunStateTransition
    rows = await db.execute(
        select(t.at, t.id, t.run_id)
        .join(m.AgentRun, m.AgentRun.id == t.run_id)
        .where(
            t.to_state.in_(tuple(AGENT_OUTCOMES)),
            m.AgentRun.agent_id == agent_id,
            tuple_(t.at, t.id) > tuple_(literal(after[0]), literal(after[1])),
            t.at < before,
        )
        .order_by(t.at, t.id)
        .limit(limit)
    )
    return [(at, row_id, run_id) for at, row_id, run_id in rows.all()]


async def _flow_endings(
    db: AsyncSession,
    flow_id: uuid.UUID,
    after: tuple[dt.datetime, uuid.UUID],
    before: dt.datetime,
    limit: int,
) -> list[tuple[dt.datetime, uuid.UUID, uuid.UUID]]:
    """`(finished_at, id, id)` of the flow's runs that ended on their own
    after `after` and before `before`, oldest first. `finished_at` is set
    once as the run ends: a later write to the row never brings it back."""
    r = m.FlowRun
    rows = await db.execute(
        select(r.finished_at, r.id)
        .join(m.FlowVersion, m.FlowVersion.id == r.flow_version_id)
        .where(
            m.FlowVersion.flow_id == flow_id,
            r.status.in_(tuple(FLOW_STATUSES)),
            r.finished_at.is_not(None),
            tuple_(r.finished_at, r.id) > tuple_(literal(after[0]), literal(after[1])),
            r.finished_at < before,
        )
        .order_by(r.finished_at, r.id)
        .limit(limit)
    )
    return [(at, run_id, run_id) for at, run_id in rows.all() if at is not None]


async def _sweep_trigger(
    db: AsyncSession, trigger_id: uuid.UUID, now: dt.datetime, budget: int
) -> tuple[int, int]:
    """Look at the trigger's endings since its cursor; `(endings looked
    at, runs started)`. The caller commits."""
    trigger = await db.get(m.Trigger, trigger_id, with_for_update=True, populate_existing=True)
    if trigger is None or not trigger.enabled or trigger.event_type not in FINISHED_EVENT_TYPES:
        return 0, 0
    config = trigger.event_config or {}
    agent = trigger.event_type == AGENT_RUN_FINISHED
    source = uuid_or_none(config.get(SOURCE_AGENT_KEY if agent else SOURCE_FLOW_KEY))
    if source is None:
        return 0, 0
    row = await _cursor_row(db, trigger)
    # From the stored cursor, however far back (bounded per tick, not by
    # age); up to the grace and the oldest transaction still open.
    before = now - SWEEP_GRACE
    open_since = await _open_since(db)
    if open_since is not None and open_since < before:
        before = open_since
    endings = await (_agent_endings if agent else _flow_endings)(
        db, source, _position(row), before, min(budget, SWEEP_TRIGGER_LIMIT)
    )
    started = 0
    for at, row_id, run_id in endings:
        finished: Finished | None
        if agent:
            run = await db.get(m.AgentRun, run_id)
            finished = await agent_run_finished(db, run) if run is not None else None
        else:
            flow_run = await db.get(m.FlowRun, run_id)
            finished = await flow_run_finished(db, flow_run) if flow_run else None
        if finished is not None:
            fired = await fire_finished(db, trigger.id, finished)
            if isinstance(fired, m.FlowRun):
                started += 1
                logger.info("finished-event sweep: trigger %s fired a missed ending", trigger.id)
        row.cursor = {"at": at.isoformat(), "id": str(row_id)}
    await db.flush()
    return len(endings), started


async def sweep_finished_triggers(
    db: AsyncSession, tenant_id: uuid.UUID, *, now: dt.datetime | None = None
) -> int:
    """Fire the finished-events whose hook was lost (module docstring), in
    the tenant `db` is bound to: each enabled trigger in a transaction of its
    own, at most `SWEEP_TENANT_LIMIT` endings a tick. The number of runs
    started."""
    from oc8.tenants.activity import TenantInactive

    now = now or dt.datetime.now(dt.UTC)
    trigger_ids = list(
        (
            await db.execute(
                select(m.Trigger.id)
                .where(
                    m.Trigger.kind == "event",
                    m.Trigger.event_source == CORE_SOURCE,
                    m.Trigger.event_type.in_(tuple(FINISHED_EVENT_TYPES)),
                    m.Trigger.flow_id.is_not(None),
                    m.Trigger.enabled.is_(True),
                )
                .order_by(m.Trigger.created_at, m.Trigger.id)
            )
        ).scalars()
    )
    budget, started = SWEEP_TENANT_LIMIT, 0
    for trigger_id in trigger_ids:
        if budget <= 0:
            break
        try:
            looked, fired = await _sweep_trigger(db, trigger_id, now, budget)
            await db.commit()
            budget -= looked
            started += fired
        except TenantInactive:
            await db.rollback()
            break
        except Exception:
            logger.warning("finished-event sweep: trigger %s failed", trigger_id, exc_info=True)
            await db.rollback()
        await _rebind(db, tenant_id)
    return started


async def sweep_all_finished_triggers() -> None:
    """`sweep_finished_triggers` in every tenant that may run; one tenant's
    failure does not stop the others. One tick of the run worker's
    housekeeping."""
    from oc8.db.session import tenant_session
    from oc8.triggers.scheduler import list_runnable_tenant_ids

    for tenant_id in await list_runnable_tenant_ids():
        try:
            async with tenant_session(tenant_id) as db:
                await sweep_finished_triggers(db, tenant_id)
        except Exception:
            logger.warning("finished-event sweep failed for tenant %s", tenant_id, exc_info=True)


__all__ = [
    "AGENT_RUN_FINISHED",
    "FINISHED_EVENT_TYPES",
    "FLOW_RUN_FINISHED",
    "Finished",
    "agent_run_finished",
    "creator_sees_source",
    "finished_config_refusal",
    "finished_trigger_refusal",
    "fire_after_agent_run_commit",
    "fire_after_flow_run_commit",
    "fire_finished",
    "flow_run_finished",
    "matches",
    "schedule_fire",
    "sweep_all_finished_triggers",
    "sweep_finished_triggers",
    "wait_idle",
]

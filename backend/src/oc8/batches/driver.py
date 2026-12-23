"""The batch driver: a batch's rows run one after another on the version the
batch was frozen to, each recorded as its run ends.

A batch moves on in two ways: the run repository asks for a row to be
recorded once a batch run's ending (or its wait for a person) is committed
(`schedule_record`), and housekeeping (`sweep_all_batches`) records any run
nobody recorded -- a worker can die in between -- and fails a row whose run
vanished, so no batch stays `running` for ever.

A row whose run waits for an approval or an answer is set aside (`waiting`)
and the next row starts: the one-run-per-agent guard counts only running
runs. The batch completes once every row has ended.

Every function that changes a batch locks its row first, so the run-end hook
and the sweep recording the same run take turns and start one next row.
Several functions here COMMIT the session they are given: starting a row is
`enqueue_run`, which commits. They re-bind the tenant afterwards, so the
caller's session stays usable."""

from __future__ import annotations

import asyncio
import datetime as dt
import logging
import uuid
from collections.abc import Collection
from typing import TYPE_CHECKING, Any, Literal

from sqlalchemy import delete, func, or_, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m
from oc8.agent.rehearsal import REHEARSAL_SOURCE
from oc8.agent.run_limits import run_tokens
from oc8.agents.pause import is_paused
from oc8.batches.context import BATCH_KEY, BATCH_SOURCE, RESULT_KEY, batch_context, batch_of
from oc8.batches.template import unknown_placeholders
from oc8.data_rights.asker import UNIDENTIFIED, asker_stamp, flow_person_keys
from oc8.notifications.service import notify
from oc8.realtime.bus import get_event_bus
from oc8.realtime.emit import call_after_commit
from oc8.runtime.intake import enqueue_run
from oc8.runtime.registry import runtime_supports_rehearsal
from oc8.runtime.states import TERMINAL, RunState
from oc8.tenants.activity import TenantInactive

if TYPE_CHECKING:
    from oc8.auth.principal import Principal

logger = logging.getLogger(__name__)

BATCH_EVENT = "agent_batch.changed"
#: Rows a rehearsal tries before the real run.
REHEARSAL_ROWS = 3
#: Runs a row gets at most, the first included.
MAX_ATTEMPTS = 3
#: A running row whose run is gone and whose batch made no progress for this
#: long is failed by housekeeping.
STALL_AFTER = dt.timedelta(minutes=30)
NO_RESULT = "No result submitted"
STALLED = "The row's run never finished"
TOKEN_CAP = "token_cap"
#: Pause reason of a batch whose organisation may not run work right now.
TENANT_INACTIVE = "tenant_inactive"
NO_FROZEN_VERSION = "batch has no frozen version"
NO_CREATOR = "the batch's creator is no longer a member"
#: Pause reason of a batch whose agent is paused -- by a person, or for its
#: budget, when every row started now would only park on the budget stop.
AGENT_PAUSED = "agent_paused"
AGENT_ARCHIVED = "The agent was archived"
BUDGET_STOPPED = "The agent's budget is used up"
#: The cancellation kind of a queued run a hard budget stop cancelled
#: (`oc8.metering.budget.trigger_budget_hard_stop`).
BUDGET_HARD_STOP = "budget_hard_stop"
#: Why a flow's batch failed on its token cap: a flow batch is never left
#: paused for a person to raise the cap.
TOKEN_CAP_REACHED = "token cap reached"
#: `BatchStateError` status of an action a flow's batch does not take: it
#: cannot be paused, resumed or retried by hand (cancel only).
FLOW_BATCH = "flow_batch"
#: Pause reasons a flow's batch resumes from by itself once the cause is gone.
_SELF_RESUMING = (AGENT_PAUSED, TENANT_INACTIVE)

_TERMINAL_STATES = tuple(state.value for state in TERMINAL)
_WAITING_STATES = (RunState.WAITING_FOR_APPROVAL.value, RunState.WAITING_FOR_INPUT.value)
_OPEN_ROWS = ("queued", "running", "waiting")
_ENDED_BATCHES = ("completed", "cancelled", "failed")


class BatchUnavailable(Exception):
    """The agent cannot run a batch: its runtime does not rehearse, it has
    no published version, or it is paused (`oc8.agents.pause`)."""

    def __init__(self, reason: Literal["runtime", "unpublished", "paused"]) -> None:
        super().__init__(reason)
        self.reason = reason


class BatchStateError(Exception):
    """The batch is in a state the action does not apply to (`status`), or
    -- for resume -- still over its token cap (`"token_cap"`)."""

    def __init__(self, status: str) -> None:
        super().__init__(status)
        self.status = status


class VersionChanged(Exception):
    """A version was published after the rehearsal: the caller must choose."""

    def __init__(self, rehearsed_version_id: uuid.UUID, current_version_id: uuid.UUID) -> None:
        super().__init__(f"{rehearsed_version_id} -> {current_version_id}")
        self.rehearsed_version_id = rehearsed_version_id
        self.current_version_id = current_version_id


class BatchIncomplete(Exception):
    """The batch lacks what a row needs: an instruction that only names known
    columns, and at least one result column."""

    def __init__(self, errors: list[str]) -> None:
        super().__init__("; ".join(errors))
        self.errors = errors


# ------------------------------------------------------------------ helpers


async def _rebind(db: AsyncSession, tenant_id: uuid.UUID) -> None:
    """The tenant binding is transaction-local; a commit ends it."""
    await db.execute(
        text("SELECT set_config('app.tenant_id', :tid, true)"), {"tid": str(tenant_id)}
    )


async def _commit(db: AsyncSession, batch: m.AgentBatch) -> None:
    """Commit, re-bind, then tell the Batch tab."""
    await db.commit()
    await _rebind(db, batch.tenant_id)
    await get_event_bus().publish_event(
        batch.tenant_id,
        BATCH_EVENT,
        {"agent_id": str(batch.agent_id), "batch_id": str(batch.id), "status": batch.status},
        source=f"oc8/agent-batch/{batch.id}",
    )


async def _lock_batch(db: AsyncSession, batch_id: uuid.UUID) -> m.AgentBatch | None:
    return await db.get(m.AgentBatch, batch_id, with_for_update=True, populate_existing=True)


async def _lock_row(db: AsyncSession, row_id: uuid.UUID) -> m.AgentBatchRow | None:
    return await db.get(m.AgentBatchRow, row_id, with_for_update=True, populate_existing=True)


def is_flow_batch(batch: m.AgentBatch) -> bool:
    """A batch a flow's for-each stage created and owns."""
    return batch.flow_run_id is not None


def _run_key(batch: m.AgentBatch, row: m.AgentBatchRow) -> str:
    """One run per start of a row: a second start of the same one (two
    recorders racing) reuses the first run. Counted by `runs_started`, not
    `attempts`: a run the budget stopped gives its attempt back, and its
    successor must not be taken for it."""
    return _key_of_start(row, row.runs_started)


def _key_of_start(row: m.AgentBatchRow, start: int) -> str:
    return f"batch:{row.batch_id}:{row.id}:{start}"


async def earlier_runs(
    db: AsyncSession, rows: Collection[m.AgentBatchRow]
) -> dict[uuid.UUID, uuid.UUID]:
    """By run, the row it was an earlier start of: those of the `rows` that are
    tried again and still show why the last try failed."""
    keys = {
        _key_of_start(row, start): row.id
        for row in rows
        if row.error and row.status in ("queued", "running", "waiting")
        for start in range(1, row.runs_started + 1)
    }
    if not keys:
        return {}
    found = await db.execute(
        select(m.AgentRun.id, m.AgentRun.idempotency_key).where(
            m.AgentRun.idempotency_key.in_(keys)
        )
    )
    return {run_id: keys[key] for run_id, key in found}


async def _counts(db: AsyncSession, batch_id: uuid.UUID, *, rehearsal: bool) -> dict[str, int]:
    rows = await db.execute(
        select(m.AgentBatchRow.status, func.count())
        .where(m.AgentBatchRow.batch_id == batch_id, m.AgentBatchRow.rehearsal.is_(rehearsal))
        .group_by(m.AgentBatchRow.status)
    )
    return {status: int(count) for status, count in rows.all()}


async def tokens_used(db: AsyncSession, batch_id: uuid.UUID) -> int:
    """Tokens the batch's real rows used; the token cap counts these."""
    used = await db.scalar(
        select(func.coalesce(func.sum(m.AgentBatchRow.tokens), 0)).where(
            m.AgentBatchRow.batch_id == batch_id, m.AgentBatchRow.rehearsal.is_(False)
        )
    )
    return int(used or 0)


async def _check_available(db: AsyncSession, agent: m.Agent) -> None:
    if is_paused(agent):
        raise BatchUnavailable("paused")
    if agent.current_version_id is None:
        raise BatchUnavailable("unpublished")
    if not await runtime_supports_rehearsal(db, agent):
        raise BatchUnavailable("runtime")


def _check_complete(batch: m.AgentBatch) -> None:
    errors: list[str] = []
    if not batch.instruction.strip():
        errors.append("The instruction is empty.")
    unknown = unknown_placeholders(batch.instruction, list(batch.columns))
    if unknown:
        errors.append("Unknown columns: " + ", ".join(unknown))
    if not batch.result_columns:
        errors.append("Define at least one result column.")
    if errors:
        raise BatchIncomplete(errors)


async def _notify_end(db: AsyncSession, batch: m.AgentBatch) -> None:
    """The one notification a batch sends its creator, as it ends -- not when
    its creator cancelled it, who knows already. A flow's batch sends none:
    its flow tells the starter (`flow.finished`)."""
    if is_flow_batch(batch):
        return
    if batch.status == "cancelled" and batch.cancelled_by == batch.created_by:
        return
    counts = await _counts(db, batch.id, rehearsal=False)
    done, failed, skipped = (counts.get(s, 0) for s in ("done", "failed", "skipped"))
    verb = {
        "completed": ("finished", "beendet"),
        "cancelled": ("cancelled", "abgebrochen"),
        "failed": ("failed", "fehlgeschlagen"),
    }[batch.status]
    await notify(
        db,
        tenant_id=batch.tenant_id,
        member_ids=[batch.created_by],
        kind="batch.finished",
        subject_id=batch.id,
        title=(
            f"Batch '{batch.name}' {verb[0]}",
            f"Batch ‚{batch.name}‘ {verb[1]}",  # noqa: RUF001
        ),
        body=(
            f"{done} done, {failed} failed, {skipped} skipped",
            f"{done} erledigt, {failed} fehlgeschlagen, {skipped} übersprungen",
        ),
        link=f"/agents/{batch.agent_id}?tab=batch&batchId={batch.id}",
    )


def _agent_paused(agent: m.Agent) -> bool:
    """Paused by a person or for its budget (`oc8.agents.pause`): a row
    started now would run a paused agent automatically, or only park on the
    budget stop."""
    return is_paused(agent)


async def _stopped_by_budget(db: AsyncSession, run: m.AgentRun) -> bool:
    """The run waits on a hard budget stop, not for a person: its own task
    says so (`budget_exceeded`). Nothing ever wakes such a run (raising the
    budget only un-pauses the agent). An agent paused for its budget says
    nothing about this run: a row waiting for a real approval keeps waiting,
    its card open."""
    if run.state != RunState.WAITING_FOR_APPROVAL.value or run.task_id is None:
        return False
    task = await db.get(m.Task, run.task_id, populate_existing=True)
    return task is not None and task.state == "budget_exceeded"


def _cancelled_by_budget(run: m.AgentRun) -> bool:
    """The run ended because a hard budget stop (`trigger_budget_hard_stop`)
    cancelled it while it was queued: interrupted, with the kind the executor
    writes onto its context. Not the cancellation row alone: the hard stop
    picks queued runs without a lock and writes the row afterwards, so a run
    claimed in between may have finished all the same."""
    return (
        run.state == RunState.INTERRUPTED.value
        and (run.context or {}).get("cancellation_kind") == BUDGET_HARD_STOP
    )


async def _end_batch(
    db: AsyncSession,
    batch: m.AgentBatch,
    status: Literal["completed", "cancelled", "failed"],
    *,
    error: str | None = None,
) -> None:
    """Every way a batch ends goes through here. A flow's batch tells its
    stage once the transaction commits (`_tell_flow_after_commit`)."""
    batch.status = status
    batch.error = error
    batch.finished_at = dt.datetime.now(dt.UTC)
    await db.flush()
    await _notify_end(db, batch)
    if is_flow_batch(batch):
        _tell_flow_after_commit(db, batch)


def _tell_flow_after_commit(db: AsyncSession, batch: m.AgentBatch) -> None:
    """Settle the for-each stage that owns `batch` once the caller's
    transaction commits, in a session of its own. A commit that never comes
    (or a lost task) leaves it to the flow's sweep, which settles a stage
    whose batch has ended; settling twice is harmless."""
    tenant_id, batch_id = batch.tenant_id, batch.id

    def _tell() -> None:
        from oc8.collab.flow_for_each_stage import schedule_batch_end

        try:
            schedule_batch_end(tenant_id=tenant_id, batch_id=batch_id)
        except RuntimeError:
            # No running event loop (a synchronous commit): the sweep settles it.
            logger.warning("batch %s: could not tell its flow it ended", batch_id)

    call_after_commit(db, _tell)


async def _end_flow_batch_failed(db: AsyncSession, batch: m.AgentBatch, error: str) -> None:
    """End a flow's batch as failed where a manual one would pause and wait
    for a person: every run still going is stopped (a waiting one woken),
    every row not ended skipped. Flushes only."""
    from oc8.collab.flow_engine import FLOW_CANCELLED_KIND

    await _cancel_runs(
        db, batch, await _live_runs(db, batch), kind=FLOW_CANCELLED_KIND, actor_type="system"
    )
    await _skip_open_rows(db, batch)
    batch.pause_reason = None
    await _end_batch(db, batch, "failed", error=error)


async def _retry_flow_row(db: AsyncSession, batch: m.AgentBatch, row: m.AgentBatchRow) -> None:
    """A flow's batch starts a failed row again while it has attempts left
    (1 + its stage's `retries`; their own limit, not `MAX_ATTEMPTS`). The
    row is queued with its last failure kept as its error; its next run gets
    a key of its own (`runs_started`). A manual batch's rows never retry by
    themselves."""
    if not is_flow_batch(batch) or row.rehearsal or row.status != "failed":
        return
    from oc8.collab.flow_for_each_stage import item_limits

    retries, _timeout = await item_limits(db, batch)
    if row.attempts < 1 + retries:
        row.status = "queued"
        row.result = None


# ------------------------------------------------------------- advancing


async def _enqueue(db: AsyncSession, batch: m.AgentBatch, row: m.AgentBatchRow) -> bool:
    """Start the next attempt of `row`. The caller holds the batch's lock.
    COMMITS twice: first the row as `running` -- with whatever the caller
    recorded, so a row that just ended stays recorded whatever starting the
    next one does -- then its run (`enqueue_run`). A row that is `running`
    stops any other recorder from starting a row meanwhile; `record_run` and
    the sweep adopt a run that ends before the row learns its id.

    True when the batch stops here (a row started, or the batch paused or
    ended); False when this row could not start and was failed, so the
    caller moves on to the next one."""
    if batch.agent_version_id is None:
        # Never run an unpinned version: the rows would run whatever is
        # published at that moment, not what the batch was started with.
        row.status = "failed"
        row.error = NO_FROZEN_VERSION
        await _end_batch(db, batch, "failed", error=NO_FROZEN_VERSION)
        return True
    context = batch_context(batch=batch, row=row)
    if row.rehearsal:
        context = {"rehearsal": {"batch_row_id": str(row.id)}, **context}
        source = REHEARSAL_SOURCE
    else:
        member = await db.get(m.OrgMember, batch.created_by)
        if member is None or member.deleted_at is not None:
            row.status = "failed"
            row.error = NO_CREATOR
            await _end_batch(db, batch, "failed", error=NO_CREATOR)
            return True
        refusal = await _flow_reach_refusal(db, batch) if is_flow_batch(batch) else None
        if refusal is not None:
            row.status = "failed"
            row.error = refusal
            await _end_flow_batch_failed(db, batch, refusal)
            return True
        context = context | {
            "originating_operator": member.subject,
            "on_behalf_of": str(member.id),
            **(await _flow_trigger_keys(db, batch) if is_flow_batch(batch) else {}),
        }
        source = BATCH_SOURCE
    row.status = "running"
    row.attempts += 1
    row.runs_started += 1
    row.agent_run_id = None
    key = _run_key(batch, row)
    await db.commit()
    await _rebind(db, batch.tenant_id)
    try:
        run, _published = await enqueue_run(
            db,
            tenant_id=batch.tenant_id,
            agent_id=batch.agent_id,
            context=context,
            source=source,
            idempotency_key=key,
            agent_version_id=batch.agent_version_id,
        )
    except TenantInactive:
        # Raised before any query: the organisation may not run work now. The
        # row goes back unchanged; a running batch pauses with the reason so
        # its page says why, and a rehearsal waits for the sweep, which only
        # visits organisations that may run.
        return await _put_back(db, batch, row)
    except Exception as exc:
        ids = {"tenant_id": batch.tenant_id, "batch_id": batch.id, "row_id": row.id}
        logger.warning("batch %s: could not start row %s", ids["batch_id"], ids["row_id"])
        await db.rollback()
        return await _start_failed(db, **ids, key=key, exc=exc)
    await _rebind(db, batch.tenant_id)
    locked = await _lock_batch(db, batch.id)
    row.agent_run_id = run.id
    await db.flush()
    if locked is not None and locked.status == "cancelled":
        # Cancelled while the run was being created: it found no run to stop.
        if is_flow_batch(locked) and locked.cancelled_by is None:
            from oc8.collab.flow_engine import FLOW_CANCELLED_KIND

            await _cancel_runs(db, locked, [run], kind=FLOW_CANCELLED_KIND, actor_type="system")
        else:
            await _cancel_runs(db, locked, [run])
    return True


async def _flow_trigger_keys(db: AsyncSession, batch: m.AgentBatch) -> dict[str, Any]:
    """What an item run of a flow a trigger started carries of that trigger,
    as the flow's agent stages' runs do (`flow_agent_stage._run_context`):
    its id, so a person's own account is lent only on the trigger's terms
    (`connections.access.schedule_confirmed`); and, for every flow batch,
    the flow-tree marker, the chain depth and who is behind the flow
    (`data_rights.asker`)."""
    from oc8.collab.flow_context import FLOW_ROOT_KEY, TRIGGER_DEPTH_KEY, TRIGGER_ID_KEY

    flow_run = await db.get(m.FlowRun, batch.flow_run_id) if batch.flow_run_id else None
    if flow_run is None:
        return asker_stamp(UNIDENTIFIED)
    context = flow_run.context or {}
    # Its flow's tree, whoever started the flow: what an item run leads to
    # never fires a finished-event (`flow_context.FLOW_ROOT_KEY`).
    keys: dict[str, Any] = {
        FLOW_ROOT_KEY: str(flow_run.id),
        TRIGGER_DEPTH_KEY: context.get(TRIGGER_DEPTH_KEY, 0),
        **await flow_person_keys(db, flow_run),
    }
    trigger_id = context.get(TRIGGER_ID_KEY)
    if isinstance(trigger_id, str) and trigger_id:
        keys["trigger_id"] = trigger_id
    return keys


async def _flow_reach_refusal(db: AsyncSession, batch: m.AgentBatch) -> str | None:
    """Why the member who started a flow batch's flow may no longer start its
    agent, or None. Asked before each row of the batch starts, as the flow's
    agent stages ask before each attempt: a for-each never runs more than
    its starter could run by hand. The starter's token role captured at the
    flow's start answers what storage cannot. A flow a trigger started also
    never runs an item on a personal ChatGPT subscription, however late the
    model was bound (`flow_agent_stage.trigger_refusal`)."""
    from oc8.collab.flow_agent_stage import check_start_reach, trigger_refusal
    from oc8.collab.flow_context import STARTER_TOKEN_ROLE_KEY

    flow_run = await db.get(m.FlowRun, batch.flow_run_id) if batch.flow_run_id else None
    token_role = (flow_run.context or {}).get(STARTER_TOKEN_ROLE_KEY) if flow_run else None
    reasons = await check_start_reach(
        db,
        member_id=batch.created_by,
        agent_ids=[batch.agent_id],
        token_role=token_role if isinstance(token_role, str) else None,
    )
    if reasons:
        return reasons[0]
    agent = await db.get(m.Agent, batch.agent_id, populate_existing=True)
    if flow_run is not None and agent is not None:
        return await trigger_refusal(db, flow_run, agent)
    return None


async def _put_back(db: AsyncSession, batch: m.AgentBatch, row: m.AgentBatchRow) -> bool:
    locked = await _lock_batch(db, batch.id)
    fresh = await _lock_row(db, row.id)
    if locked is None or fresh is None:
        return True
    if fresh.status == "running" and fresh.agent_run_id is None:
        fresh.status = "queued"
        fresh.attempts -= 1
        fresh.runs_started -= 1
    if locked.status == "running":
        locked.status = "paused"
        locked.pause_reason = TENANT_INACTIVE
    await db.flush()
    return True


async def _start_failed(
    db: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    batch_id: uuid.UUID,
    row_id: uuid.UUID,
    key: str,
    exc: Exception,
) -> bool:
    """Starting a row raised, and the session was rolled back (so the ids
    come as plain values: the rollback expired every loaded object). The run
    may exist all the same (committed, but not put on the queue: the
    reconciler re-publishes it), and then the row keeps it; otherwise the row
    fails, so one bad row never wedges the batch."""
    await _rebind(db, tenant_id)
    locked = await _lock_batch(db, batch_id)
    fresh = await _lock_row(db, row_id)
    if locked is None or fresh is None or fresh.status != "running":
        return True
    run_id = await db.scalar(select(m.AgentRun.id).where(m.AgentRun.idempotency_key == key))
    if run_id is not None:
        fresh.agent_run_id = run_id
        await db.flush()
        return True
    fresh.status = "failed"
    fresh.error = f"Could not start the row: {type(exc).__name__}"
    await db.flush()
    return locked.status not in ("running", "rehearsing")


async def _next_queued(
    db: AsyncSession, batch_id: uuid.UUID, *, rehearsal: bool
) -> m.AgentBatchRow | None:
    row: m.AgentBatchRow | None = await db.scalar(
        select(m.AgentBatchRow)
        .where(
            m.AgentBatchRow.batch_id == batch_id,
            m.AgentBatchRow.rehearsal.is_(rehearsal),
            m.AgentBatchRow.status == "queued",
        )
        .order_by(m.AgentBatchRow.row_index)
        .limit(1)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    return row


async def _agent_archived(db: AsyncSession, batch: m.AgentBatch) -> bool:
    agent = await db.get(m.Agent, batch.agent_id, populate_existing=True)
    return agent is None or agent.deleted_at is not None


async def _end_archived(db: AsyncSession, batch: m.AgentBatch) -> None:
    """The batch's agent was archived: cancel every run of the batch still
    going -- a run waiting for an approval or an answer is woken, so it ends
    and nobody is left asked -- skip every row not ended and fail the batch.
    Flushes only."""
    from oc8.runtime.cancellation import AGENT_ARCHIVED as ARCHIVED_KIND

    await _cancel_runs(
        db, batch, await _live_runs(db, batch), kind=ARCHIVED_KIND, actor_type="system"
    )
    await _skip_open_rows(db, batch)
    batch.pause_reason = None
    await _end_batch(db, batch, "failed", error=AGENT_ARCHIVED)


async def _agent_stops(db: AsyncSession, batch: m.AgentBatch) -> bool:
    """Before a row starts: an archived agent ends the batch `failed` (its
    rows not yet started are skipped), and an agent paused for its budget
    pauses a running batch. True when the batch stopped here."""
    agent = await db.get(m.Agent, batch.agent_id, populate_existing=True)
    if agent is None or agent.deleted_at is not None:
        await _end_archived(db, batch)
        return True
    if batch.status == "running" and _agent_paused(agent):
        batch.status = "paused"
        batch.pause_reason = AGENT_PAUSED
        await db.flush()
        return True
    return False


async def _fail_queued_trial_rows(db: AsyncSession, batch: m.AgentBatch) -> None:
    """The budget stopped a trial row: every trial row not started yet would
    only be stopped too, so each fails with the budget's reason, unrun."""
    await db.execute(
        update(m.AgentBatchRow)
        .where(
            m.AgentBatchRow.batch_id == batch.id,
            m.AgentBatchRow.rehearsal.is_(True),
            m.AgentBatchRow.status == "queued",
        )
        .values(status="failed", error=BUDGET_STOPPED)
    )


async def _stop_if_archived(db: AsyncSession, batch: m.AgentBatch) -> bool:
    """Only rows waiting for a person are left: no row start will notice an
    archived agent, so check here. True when the batch ended."""
    if not await _agent_archived(db, batch):
        return False
    await _end_archived(db, batch)
    return True


async def _advance(db: AsyncSession, batch: m.AgentBatch) -> bool:
    """Start the next row, or end the stage with none left. The caller holds
    the batch's row lock. Rows `waiting` for a person never hold up the next
    row; the batch completes only once they have ended too. A row that could
    not start is failed and the next one tried. True when it changed
    anything."""
    changed = False
    while True:
        if batch.status == "rehearsing":
            counts = await _counts(db, batch.id, rehearsal=True)
            if counts.get("running"):
                return changed
            row = await _next_queued(db, batch.id, rehearsal=True)
            if row is not None:
                if await _agent_stops(db, batch) or await _enqueue(db, batch, row):
                    return True
                changed = True
                continue
            if counts.get("waiting"):
                return await _stop_if_archived(db, batch) or changed
            batch.status = "ready"
            await db.flush()
            return True
        if batch.status != "running":
            return changed
        counts = await _counts(db, batch.id, rehearsal=False)
        if counts.get("running"):
            return changed
        if counts.get("queued"):
            if await tokens_used(db, batch.id) >= batch.token_cap:
                if is_flow_batch(batch):
                    await _end_flow_batch_failed(db, batch, TOKEN_CAP_REACHED)
                    return True
                batch.status = "paused"
                batch.pause_reason = TOKEN_CAP
                await db.flush()
                return True
            row = await _next_queued(db, batch.id, rehearsal=False)
            if row is None:
                return changed
            if await _agent_stops(db, batch) or await _enqueue(db, batch, row):
                return True
            changed = True
            continue
        if counts.get("waiting"):
            return await _stop_if_archived(db, batch) or changed
        await _end_batch(db, batch, "completed")
        return True


# ----------------------------------------------------------------- actions


async def rehearse(db: AsyncSession, *, batch: m.AgentBatch, agent: m.Agent) -> None:
    """Try the batch on its first rows as rehearsals, on the version current
    now, which the batch is frozen to. Commits."""
    locked = await _lock_batch(db, batch.id)
    assert locked is not None
    batch = locked
    if batch.status not in ("draft", "ready"):
        raise BatchStateError(batch.status)
    await _check_available(db, agent)
    _check_complete(batch)
    batch.agent_version_id = agent.current_version_id
    await db.execute(
        delete(m.AgentBatchRow).where(
            m.AgentBatchRow.batch_id == batch.id, m.AgentBatchRow.rehearsal.is_(True)
        )
    )
    firsts = (
        (
            await db.execute(
                select(m.AgentBatchRow)
                .where(m.AgentBatchRow.batch_id == batch.id, m.AgentBatchRow.rehearsal.is_(False))
                .order_by(m.AgentBatchRow.row_index)
                .limit(min(REHEARSAL_ROWS, batch.row_count))
            )
        )
        .scalars()
        .all()
    )
    db.add_all(
        [
            m.AgentBatchRow(
                tenant_id=batch.tenant_id,
                batch_id=batch.id,
                row_index=row.row_index,
                rehearsal=True,
                input=dict(row.input),
            )
            for row in firsts
        ]
    )
    batch.status = "rehearsing"
    batch.error = None
    await db.flush()
    await _advance(db, batch)
    await _commit(db, batch)


async def start(
    db: AsyncSession,
    *,
    batch: m.AgentBatch,
    agent: m.Agent,
    keep_rehearsed_version: bool = False,
) -> None:
    """Run the batch's rows. A batch rehearsed on a version since replaced
    raises `VersionChanged` unless `keep_rehearsed_version`. Commits."""
    locked = await _lock_batch(db, batch.id)
    assert locked is not None
    batch = locked
    if batch.status not in ("draft", "ready"):
        raise BatchStateError(batch.status)
    await _check_available(db, agent)
    _check_complete(batch)
    current = agent.current_version_id
    assert current is not None  # _check_available
    if batch.agent_version_id is None:
        batch.agent_version_id = current
    elif batch.agent_version_id != current and not keep_rehearsed_version:
        raise VersionChanged(batch.agent_version_id, current)
    batch.status = "running"
    batch.pause_reason = None
    batch.error = None
    batch.started_at = dt.datetime.now(dt.UTC)
    await db.flush()
    await _advance(db, batch)
    await _commit(db, batch)


async def record_run(db: AsyncSession, run_id: uuid.UUID) -> None:
    """Record the run `run_id` on its row -- ended, or waiting for a person --
    and start the next row. Safe to call more than once and from several
    sessions at once: a row already recorded is left alone. Commits."""
    run = await db.get(m.AgentRun, run_id, populate_existing=True)
    if run is None:
        return
    ref = batch_of(run.context)
    if ref is None:
        return
    batch = await _lock_batch(db, ref.batch_id)
    if batch is None or batch.agent_id != run.agent_id:
        return
    row = await _lock_row(db, ref.row_id)
    if row is None or row.batch_id != batch.id or row.status not in ("running", "waiting"):
        return
    if run.source != (REHEARSAL_SOURCE if row.rehearsal else BATCH_SOURCE):
        return
    if row.agent_run_id not in (None, run.id) or run.idempotency_key != _run_key(batch, row):
        return
    # The run's state as it is now, under the batch lock.
    run = await db.get(m.AgentRun, run_id, populate_existing=True)
    assert run is not None
    row.agent_run_id = run.id
    ctx = run.context or {}
    # A fresh start, not a waiting row's run resumed after its decision:
    # only a fresh start is the budget's to give back.
    fresh_start = row.status == "running"
    parked_on_budget = await _stopped_by_budget(db, run)
    if parked_on_budget or (fresh_start and _cancelled_by_budget(run)):
        # The budget's doing, not the row's: a run parked on a hard budget
        # stop (nothing ever wakes it, so the row would wait for ever) is
        # stopped; a run a hard stop elsewhere in its scope cancelled before
        # it started has ended already. A fresh start then starts over on a
        # fresh run once the budget allows, without using up an attempt
        # (`runs_started` still gives the next run a key of its own); a trial
        # row, or a resumed one, fails.
        if parked_on_budget:
            from oc8.runtime.cancellation import record_operator_cancel

            await record_operator_cancel(
                db, run=run, principal=None, actor_id=None, actor_type="system"
            )
        row.tokens += run_tokens(ctx.get("stepTimings") or [])
        if row.rehearsal or not fresh_start:
            row.status = "failed"
            row.error = BUDGET_STOPPED
            if row.rehearsal:
                await _fail_queued_trial_rows(db, batch)
        else:
            row.agent_run_id = None
            row.status = "queued"
            row.attempts -= 1
            if batch.status == "running":
                batch.status = "paused"
                batch.pause_reason = AGENT_PAUSED
            await db.flush()
            await _commit(db, batch)
            return
    elif run.state in _WAITING_STATES:
        if row.status == "waiting":
            await db.flush()
            return
        row.status = "waiting"
    elif run.state == RunState.DONE.value:
        result = ctx.get(RESULT_KEY)
        if isinstance(result, dict):
            row.status = "done"
            row.result = result
            row.error = None
        else:
            output = ctx.get("output")
            row.status = "failed"
            row.error = f"{NO_RESULT}: {(output if isinstance(output, str) else '')[:500]}"
        row.tokens += run_tokens(ctx.get("stepTimings") or [])
    elif run.state in _TERMINAL_STATES:
        row.status = "failed"
        row.error = _failure(run)
        row.tokens += run_tokens(ctx.get("stepTimings") or [])
    else:
        # Resumed already (queued or running again): its end records it.
        await db.flush()
        return
    await _retry_flow_row(db, batch, row)
    await db.flush()
    await _advance(db, batch)
    await _commit(db, batch)


def _failure(run: m.AgentRun) -> str:
    """Why a run that ended without its result failed, for its row: its
    error, or -- a run the engine ended `failed` says why in its output --
    that output, or how it was cancelled; its state only when it says
    nothing else."""
    ctx = run.context or {}
    if ctx.get("error"):
        return str(ctx["error"])
    output = ctx.get("output")
    if run.state == RunState.FAILED.value and isinstance(output, str) and output.strip():
        return output.strip()[:500]
    return str(ctx.get("cancellation_kind") or run.state)


async def pause(db: AsyncSession, batch: m.AgentBatch) -> None:
    """Stop starting rows. Rows already running or waiting still finish and
    are recorded. Commits."""
    locked = await _lock_batch(db, batch.id)
    assert locked is not None
    if is_flow_batch(locked):
        raise BatchStateError(FLOW_BATCH)
    if locked.status != "running":
        raise BatchStateError(locked.status)
    locked.status = "paused"
    locked.pause_reason = "manual"
    await db.flush()
    await _commit(db, locked)


async def resume(db: AsyncSession, batch: m.AgentBatch) -> None:
    """Start rows again. A batch still over its token cap stays paused
    (`BatchStateError("token_cap")`): raise the cap first. Commits."""
    locked = await _lock_batch(db, batch.id)
    assert locked is not None
    if is_flow_batch(locked):
        raise BatchStateError(FLOW_BATCH)
    if locked.status != "paused":
        raise BatchStateError(locked.status)
    if await tokens_used(db, locked.id) >= locked.token_cap:
        raise BatchStateError(TOKEN_CAP)
    locked.status = "running"
    locked.pause_reason = None
    await db.flush()
    await _advance(db, locked)
    await _commit(db, locked)


async def _cancel_runs(
    db: AsyncSession,
    batch: m.AgentBatch,
    runs: list[m.AgentRun],
    *,
    principal: Principal | None = None,
    member_id: uuid.UUID | None = None,
    kind: str = "operator_interrupted",
    actor_type: str = "operator",
) -> None:
    """Stop each run. A run waiting on a question is ended too: its row is
    skipped, so nobody will answer, and left parked it would keep its question
    in My work and its agent "waiting for input" for ever."""
    from oc8.runtime.cancellation import record_operator_cancel, wake_input_wait

    for run in runs:
        await record_operator_cancel(
            db,
            run=run,
            principal=principal,
            actor_id=member_id or batch.cancelled_by,
            cancellation_kind=kind,
            actor_type=actor_type,
        )
        await wake_input_wait(db, run)


async def _live_runs(db: AsyncSession, batch: m.AgentBatch) -> list[m.AgentRun]:
    """Every run of the batch not ended yet. By the batch named in the run's
    context, not the row's `agent_run_id`: a run enqueued a moment ago may
    not carry its row's stamp yet."""
    runs = await db.execute(
        select(m.AgentRun).where(
            m.AgentRun.agent_id == batch.agent_id,
            m.AgentRun.source.in_((BATCH_SOURCE, REHEARSAL_SOURCE)),
            m.AgentRun.context[BATCH_KEY]["batch_id"].astext == str(batch.id),
            m.AgentRun.state.notin_(_TERMINAL_STATES),
        )
    )
    return list(runs.scalars().all())


async def _skip_open_rows(db: AsyncSession, batch: m.AgentBatch) -> None:
    open_rows = await db.execute(
        select(m.AgentBatchRow)
        .where(m.AgentBatchRow.batch_id == batch.id, m.AgentBatchRow.status.in_(_OPEN_ROWS))
        .with_for_update()
    )
    for row in open_rows.scalars().all():
        row.status = "skipped"


async def cancel(
    db: AsyncSession,
    batch: m.AgentBatch,
    *,
    member_id: uuid.UUID,
    principal: Principal | None,
) -> None:
    """Stop the batch: cancel every run of it still going (waiting ones too)
    and skip every row that has not ended. Commits."""
    locked = await _lock_batch(db, batch.id)
    assert locked is not None
    batch = locked
    if batch.status in _ENDED_BATCHES:
        raise BatchStateError(batch.status)
    await _stop(db, batch, member_id=member_id, principal=principal)
    await _commit(db, batch)


async def _stop(
    db: AsyncSession,
    batch: m.AgentBatch,
    *,
    member_id: uuid.UUID | None,
    principal: Principal | None,
    kind: str = "operator_interrupted",
) -> None:
    """`cancel` on a batch locked and not ended yet. Without `member_id` it
    is the system's stop (a flow stopping its own batch). Flushes only."""
    await _cancel_runs(
        db,
        batch,
        await _live_runs(db, batch),
        principal=principal,
        member_id=member_id,
        kind=kind,
        actor_type="operator" if member_id is not None else "system",
    )
    await _skip_open_rows(db, batch)
    batch.cancelled_by = member_id
    batch.pause_reason = None
    await _end_batch(db, batch, "cancelled")


def _publish_after_commit(db: AsyncSession, batch: m.AgentBatch) -> None:
    """Tell the Batch tab once the caller's transaction commits."""
    from oc8.realtime.emit import publish_after_commit

    tenant_id = batch.tenant_id
    event = {"agent_id": str(batch.agent_id), "batch_id": str(batch.id), "status": batch.status}

    async def _publish(data: dict[str, str] = event) -> None:
        await get_event_bus().publish_event(
            tenant_id, BATCH_EVENT, data, source=f"oc8/agent-batch/{data['batch_id']}"
        )

    publish_after_commit(db, _publish)


async def stop_flow_batches(
    db: AsyncSession,
    *,
    flow_run_id: uuid.UUID,
    stage_ids: Collection[str] | None = None,
) -> None:
    """The flow run `flow_run_id` stops (cancelled, archived, or ended with
    stages open), or sends `stage_ids` back for another round: cancel each
    of its batches (of those stages only, given `stage_ids`) not ended yet,
    as the system, with no notification -- every run still going is stopped
    (one waiting for a person woken) and every row not ended skipped. In the
    caller's transaction (the flow's): flushes only; the Batch tab hears of
    it once that commits."""
    from oc8.collab.flow_engine import FLOW_CANCELLED_KIND

    query = select(m.AgentBatch.id).where(
        m.AgentBatch.flow_run_id == flow_run_id,
        m.AgentBatch.status.notin_(_ENDED_BATCHES),
    )
    if stage_ids is not None:
        query = query.where(m.AgentBatch.flow_stage_id.in_(list(stage_ids)))
    ids = (await db.execute(query.order_by(m.AgentBatch.id))).scalars().all()
    for batch_id in ids:
        batch = await _lock_batch(db, batch_id)
        if batch is None or batch.status in _ENDED_BATCHES:
            continue
        await _stop(db, batch, member_id=None, principal=None, kind=FLOW_CANCELLED_KIND)
        _publish_after_commit(db, batch)


async def end_archived_agent_batches(db: AsyncSession, *, agent_id: uuid.UUID) -> None:
    """The agent is being archived: end each of its batches that started
    (rehearsing, running or paused) -- failed, its runs cancelled and its
    open rows skipped -- even one whose rows left all wait for a person, which
    no row start would ever stop. In the caller's transaction (the
    archive's): flushes only; the Batch tab hears of it once that commits."""
    ids = (
        (
            await db.execute(
                select(m.AgentBatch.id)
                .where(
                    m.AgentBatch.agent_id == agent_id,
                    m.AgentBatch.status.in_(("rehearsing", "running", "paused")),
                )
                .order_by(m.AgentBatch.id)
            )
        )
        .scalars()
        .all()
    )
    for batch_id in ids:
        batch = await _lock_batch(db, batch_id)
        if batch is None or batch.status not in ("rehearsing", "running", "paused"):
            continue
        await _end_archived(db, batch)
        _publish_after_commit(db, batch)


async def cancel_member_batches(
    db: AsyncSession, *, tenant_id: uuid.UUID, member_id: uuid.UUID
) -> None:
    """Cancel every open batch `member_id` created: every row acts as them,
    and they are leaving. In the caller's transaction (offboarding's, with
    the member's soft delete): flushes only; the Batch tab hears of it once
    that commits."""
    ids = (
        (
            await db.execute(
                select(m.AgentBatch.id)
                .where(
                    m.AgentBatch.tenant_id == tenant_id,
                    m.AgentBatch.created_by == member_id,
                    m.AgentBatch.status.notin_(_ENDED_BATCHES),
                )
                .order_by(m.AgentBatch.id)
            )
        )
        .scalars()
        .all()
    )
    for batch_id in ids:
        batch = await _lock_batch(db, batch_id)
        if batch is None or batch.status in _ENDED_BATCHES:
            continue
        await _stop(db, batch, member_id=member_id, principal=None)
        _publish_after_commit(db, batch)


async def retry_failed(db: AsyncSession, batch: m.AgentBatch) -> int:
    """Queue the failed rows again that have runs left (`MAX_ATTEMPTS`); a
    completed batch runs again. Returns how many rows were queued. Commits."""
    locked = await _lock_batch(db, batch.id)
    assert locked is not None
    batch = locked
    if is_flow_batch(batch):
        raise BatchStateError(FLOW_BATCH)
    if batch.status not in ("running", "paused", "completed"):
        raise BatchStateError(batch.status)
    rows = (
        (
            await db.execute(
                select(m.AgentBatchRow)
                .where(
                    m.AgentBatchRow.batch_id == batch.id,
                    m.AgentBatchRow.rehearsal.is_(False),
                    m.AgentBatchRow.status == "failed",
                    m.AgentBatchRow.attempts < MAX_ATTEMPTS,
                )
                .with_for_update()
            )
        )
        .scalars()
        .all()
    )
    for row in rows:
        row.status = "queued"
        row.error = None
        row.result = None
    if rows and batch.status == "completed":
        batch.status = "running"
        batch.finished_at = None
    await db.flush()
    await _advance(db, batch)
    await _commit(db, batch)
    return len(rows)


# --------------------------------------------------------------- the sweep


async def _record_quietly(db: AsyncSession, tenant_id: uuid.UUID, run_id: uuid.UUID) -> None:
    try:
        await record_run(db, run_id)
    except Exception:
        logger.exception("batches: recording run %s failed in the sweep", run_id)
        await db.rollback()
        await _rebind(db, tenant_id)


async def _fail_stalled(db: AsyncSession, row_id: uuid.UUID, cutoff: dt.datetime) -> None:
    """Fail a running row whose run is gone, re-checked under the locks."""
    row = await db.get(m.AgentBatchRow, row_id)
    if row is None:
        return
    batch = await _lock_batch(db, row.batch_id)
    row = await _lock_row(db, row_id)
    if batch is None or row is None or row.status != "running":
        return
    run = await db.get(m.AgentRun, row.agent_run_id) if row.agent_run_id else None
    if run is not None and run.state not in _TERMINAL_STATES:
        return
    last = await db.scalar(
        select(func.max(m.AgentBatchRow.updated_at)).where(m.AgentBatchRow.batch_id == batch.id)
    )
    if last is not None and last >= cutoff:
        return
    row.status = "failed"
    row.error = STALLED
    if run is not None:
        row.tokens += run_tokens((run.context or {}).get("stepTimings") or [])
    await _retry_flow_row(db, batch, row)
    await db.flush()
    logger.warning("batch %s: row %s failed, its run never finished", batch.id, row.row_index)
    await _advance(db, batch)
    await _commit(db, batch)


async def _time_out_row(
    db: AsyncSession, *, row_id: uuid.UUID, run_id: uuid.UUID, minutes: int
) -> bool:
    """Stop a flow batch row's run at its item time limit and count the
    attempt as failed (retried while attempts are left), re-checked under
    the batch's and the row's locks: a run that ended, or left `running`,
    right at the deadline keeps its own outcome. The run stops at its next
    step boundary; its own end, later, belongs to a start the row has moved
    past and is ignored. Flushes and moves the batch on; True when it timed
    the run out (the caller commits)."""
    from oc8.collab.flow_agent_stage import past_limit, running_since, timed_out_error
    from oc8.collab.flow_engine import FLOW_TIMEOUT_KIND
    from oc8.runtime.cancellation import record_operator_cancel

    row = await db.get(m.AgentBatchRow, row_id)
    if row is None:
        return False
    batch = await _lock_batch(db, row.batch_id)
    row = await _lock_row(db, row_id)
    if batch is None or row is None or not is_flow_batch(batch):
        return False
    if row.status != "running" or row.agent_run_id != run_id:
        return False
    run = await db.get(m.AgentRun, run_id, populate_existing=True)
    if run is None or run.state != RunState.RUNNING.value:
        return False
    since = (await running_since(db, [run_id])).get(run_id)
    if not past_limit(since, minutes, dt.datetime.now(dt.UTC)):
        return False
    await record_operator_cancel(
        db,
        run=run,
        principal=None,
        actor_id=None,
        actor_type="system",
        resource_extra={"batch_id": str(batch.id), "row_id": str(row.id)},
        cancellation_kind=FLOW_TIMEOUT_KIND,
    )
    row.status = "failed"
    row.error = timed_out_error(minutes)
    row.tokens += run_tokens((run.context or {}).get("stepTimings") or [])
    await _retry_flow_row(db, batch, row)
    await db.flush()
    logger.info("batch %s: row %s timed out after %s minutes", batch.id, row.row_index, minutes)
    await _advance(db, batch)
    return True


async def _time_out_flow_rows(db: AsyncSession, tenant_id: uuid.UUID) -> None:
    """Stop each flow batch row whose run spent longer than its stage's
    `timeout_minutes` in state `running` since it last entered it (waiting
    for a person does not count)."""
    from oc8.collab.flow_agent_stage import past_limit, running_since
    from oc8.collab.flow_for_each_stage import item_limits

    candidates = (
        await db.execute(
            select(m.AgentBatchRow.id, m.AgentBatchRow.agent_run_id, m.AgentBatch.id)
            .join(m.AgentBatch, m.AgentBatch.id == m.AgentBatchRow.batch_id)
            .join(m.AgentRun, m.AgentRun.id == m.AgentBatchRow.agent_run_id)
            .where(
                m.AgentBatch.flow_run_id.is_not(None),
                m.AgentBatchRow.status == "running",
                m.AgentBatchRow.rehearsal.is_(False),
                m.AgentRun.state == RunState.RUNNING.value,
            )
        )
    ).all()
    if not candidates:
        return
    # Each batch's limit is read from its flow's spec once per sweep, and
    # when the rows' runs last entered `running` in one query.
    limits: dict[uuid.UUID, int | None] = {}
    for _row_id, _run_id, batch_id in candidates:
        if batch_id not in limits:
            batch = await db.get(m.AgentBatch, batch_id)
            limits[batch_id] = (await item_limits(db, batch))[1] if batch is not None else None
    timed = [(r, run, b) for r, run, b in candidates if limits.get(b) is not None]
    since = await running_since(db, [run for _r, run, _b in timed if run is not None])
    now = dt.datetime.now(dt.UTC)
    for row_id, run_id, batch_id in timed:
        minutes = limits[batch_id]
        assert minutes is not None and run_id is not None
        if not past_limit(since.get(run_id), minutes, now):
            continue
        try:
            if await _time_out_row(db, row_id=row_id, run_id=run_id, minutes=minutes):
                batch = await db.get(m.AgentBatch, batch_id)
                assert batch is not None
                await _commit(db, batch)
            else:
                await db.rollback()
                await _rebind(db, tenant_id)
        except Exception:
            logger.exception("batches: timing out row %s failed", row_id)
            await db.rollback()
            await _rebind(db, tenant_id)


async def _resume_flow_batches(db: AsyncSession, tenant_id: uuid.UUID) -> None:
    """A flow's batch paused because its agent was paused for its budget, or
    its organisation could not run work, runs on by itself once the cause is
    gone: nobody resumes a flow's batch by hand. The sweep only visits
    organisations that may run."""
    ids = (
        (
            await db.execute(
                select(m.AgentBatch.id)
                .where(
                    m.AgentBatch.flow_run_id.is_not(None),
                    m.AgentBatch.status == "paused",
                    m.AgentBatch.pause_reason.in_(_SELF_RESUMING),
                )
                .order_by(m.AgentBatch.id)
            )
        )
        .scalars()
        .all()
    )
    for batch_id in ids:
        try:
            batch = await _lock_batch(db, batch_id)
            if (
                batch is None
                or batch.status != "paused"
                or batch.pause_reason not in _SELF_RESUMING
            ):
                continue
            agent = await db.get(m.Agent, batch.agent_id, populate_existing=True)
            if agent is None or agent.deleted_at is not None or _agent_paused(agent):
                # Still paused (an archived agent's batch is ended below).
                await db.rollback()
                await _rebind(db, tenant_id)
                continue
            batch.status = "running"
            batch.pause_reason = None
            await db.flush()
            await _advance(db, batch)
            await _commit(db, batch)
        except Exception:
            logger.exception("batches: resuming flow batch %s failed", batch_id)
            await db.rollback()
            await _rebind(db, tenant_id)


async def sweep_batches(db: AsyncSession) -> None:
    """One housekeeping pass over the session's tenant: record every batch
    run that ended (or started waiting) with nobody recording it, fail a
    running row whose run is gone once its batch made no progress for
    `STALL_AFTER`, and move on every open batch with no running row. A row
    waiting for a person is never stalled: its approval or question bounds
    it. A flow's batch also has its rows stopped at their item time limit
    and resumes by itself from a pause whose cause is gone. One failure is
    logged and skipped. Commits."""
    tenant_id = uuid.UUID(str(await db.scalar(text("SELECT current_setting('app.tenant_id')"))))

    missed = (
        (
            await db.execute(
                select(m.AgentRun.id)
                .join(m.AgentBatchRow, m.AgentBatchRow.agent_run_id == m.AgentRun.id)
                .where(
                    or_(
                        m.AgentBatchRow.status.in_(("running", "waiting"))
                        & m.AgentRun.state.in_(_TERMINAL_STATES),
                        (m.AgentBatchRow.status == "running")
                        & m.AgentRun.state.in_(_WAITING_STATES),
                    )
                )
            )
        )
        .scalars()
        .all()
    )
    # Rows started a moment before a crash, whose run never got its stamp.
    unstamped = (
        (
            await db.execute(
                select(m.AgentRun.id)
                .join(
                    m.AgentBatchRow,
                    m.AgentRun.idempotency_key
                    == func.concat(
                        "batch:",
                        m.AgentBatchRow.batch_id,
                        ":",
                        m.AgentBatchRow.id,
                        ":",
                        m.AgentBatchRow.runs_started,
                    ),
                )
                .where(
                    m.AgentBatchRow.status == "running",
                    m.AgentBatchRow.agent_run_id.is_(None),
                )
            )
        )
        .scalars()
        .all()
    )
    for run_id in [*missed, *unstamped]:
        await _record_quietly(db, tenant_id, run_id)
    if unstamped:
        await db.commit()
        await _rebind(db, tenant_id)

    cutoff = dt.datetime.now(dt.UTC) - STALL_AFTER
    stalled = (
        (
            await db.execute(
                select(m.AgentBatchRow.id)
                .outerjoin(m.AgentRun, m.AgentRun.id == m.AgentBatchRow.agent_run_id)
                .where(
                    m.AgentBatchRow.status == "running",
                    or_(m.AgentRun.id.is_(None), m.AgentRun.state.in_(_TERMINAL_STATES)),
                )
            )
        )
        .scalars()
        .all()
    )
    for row_id in stalled:
        try:
            await _fail_stalled(db, row_id, cutoff)
        except Exception:
            logger.exception("batches: failing stalled row %s failed", row_id)
            await db.rollback()
            await _rebind(db, tenant_id)

    await _time_out_flow_rows(db, tenant_id)
    await _resume_flow_batches(db, tenant_id)

    running_row = (
        select(m.AgentBatchRow.id)
        .where(m.AgentBatchRow.batch_id == m.AgentBatch.id, m.AgentBatchRow.status == "running")
        .exists()
    )
    idle = (
        (
            await db.execute(
                select(m.AgentBatch.id).where(
                    m.AgentBatch.status.in_(("running", "rehearsing")), ~running_row
                )
            )
        )
        .scalars()
        .all()
    )
    for batch_id in idle:
        try:
            batch = await _lock_batch(db, batch_id)
            if batch is None or batch.status not in ("running", "rehearsing"):
                continue
            if await _advance(db, batch):
                await _commit(db, batch)
            else:
                await db.commit()
                await _rebind(db, tenant_id)
        except Exception:
            logger.exception("batches: moving on batch %s failed", batch_id)
            await db.rollback()
            await _rebind(db, tenant_id)

    # Paused batches of an agent archived before archiving ended them: no
    # resume will ever start a row of them again.
    orphaned = (
        (
            await db.execute(
                select(m.AgentBatch.id)
                .outerjoin(m.Agent, m.Agent.id == m.AgentBatch.agent_id)
                .where(
                    m.AgentBatch.status == "paused",
                    or_(m.Agent.id.is_(None), m.Agent.deleted_at.is_not(None)),
                )
                .order_by(m.AgentBatch.id)
            )
        )
        .scalars()
        .all()
    )
    for batch_id in orphaned:
        try:
            batch = await _lock_batch(db, batch_id)
            if batch is None or batch.status != "paused" or not await _agent_archived(db, batch):
                continue
            await _end_archived(db, batch)
            await _commit(db, batch)
        except Exception:
            logger.exception("batches: ending batch %s of an archived agent failed", batch_id)
            await db.rollback()
            await _rebind(db, tenant_id)


async def sweep_all_batches() -> None:
    """`sweep_batches` in every active tenant; one tenant's failure does not
    stop the others. One tick of the run worker's housekeeping."""
    from oc8.db.session import tenant_session
    from oc8.triggers.scheduler import list_runnable_tenant_ids

    # Only organisations that may run: starting a row elsewhere would refuse.
    for tenant_id in await list_runnable_tenant_ids():
        try:
            async with tenant_session(tenant_id) as db:
                await sweep_batches(db)
        except Exception:
            logger.warning("batches: sweep failed for tenant %s", tenant_id, exc_info=True)


#: Recording tasks in flight. The event loop holds tasks only weakly; this
#: set keeps them alive until they finish.
_recording: set[asyncio.Task[None]] = set()


async def _record_in_own_session(tenant_id: uuid.UUID, run_id: uuid.UUID) -> None:
    from oc8.db.session import tenant_session

    try:
        async with tenant_session(tenant_id) as db:
            await record_run(db, run_id)
    except Exception:
        # Housekeeping records it on its next pass.
        logger.warning("batches: recording run %s failed", run_id, exc_info=True)


def schedule_record(*, tenant_id: uuid.UUID, run_id: uuid.UUID) -> None:
    """Record a batch run's ending in the background, in a session of its
    own: starting the next row must not wait on, or roll back with, the
    worker's transaction."""
    task = asyncio.get_running_loop().create_task(_record_in_own_session(tenant_id, run_id))
    _recording.add(task)
    task.add_done_callback(_recording.discard)


__all__ = [
    "AGENT_ARCHIVED",
    "AGENT_PAUSED",
    "BATCH_EVENT",
    "BUDGET_STOPPED",
    "FLOW_BATCH",
    "MAX_ATTEMPTS",
    "NO_RESULT",
    "REHEARSAL_ROWS",
    "STALLED",
    "STALL_AFTER",
    "TENANT_INACTIVE",
    "TOKEN_CAP",
    "TOKEN_CAP_REACHED",
    "BatchIncomplete",
    "BatchStateError",
    "BatchUnavailable",
    "VersionChanged",
    "cancel",
    "cancel_member_batches",
    "end_archived_agent_batches",
    "is_flow_batch",
    "pause",
    "record_run",
    "rehearse",
    "resume",
    "retry_failed",
    "schedule_record",
    "start",
    "stop_flow_batches",
    "sweep_all_batches",
    "sweep_batches",
]

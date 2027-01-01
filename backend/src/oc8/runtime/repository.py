"""Persistence + guarded state transitions for AgentRun rows."""

from __future__ import annotations

import datetime as dt
import logging
import uuid
from typing import Any

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm.attributes import set_committed_value

from oc8 import models as m
from oc8.models import RunStateTransition
from oc8.models.core import Agent
from oc8.models.run import AgentRun
from oc8.notifications.events import on_run_failed
from oc8.runtime.states import TERMINAL, RunState, assert_transition

logger = logging.getLogger(__name__)

#: Task states that already say how the work ended. `budget_exceeded` is the one
#: that matters: it is a REASON, not just an ending, and coarsening it to
#: `failed` would destroy the single word telling an operator to raise a budget
#: rather than debug an agent.
_TASK_SETTLED = frozenset({"done", "failed", "budget_exceeded"})

#: What a run's ending means for the task it was working. `interrupted` is an
#: operator stopping the work, which did not complete -- and `task` has no
#: `cancelled` state to be more precise with.
_TASK_STATE_FOR = {
    RunState.DONE: "done",
    RunState.FAILED: "failed",
    RunState.INTERRUPTED: "failed",
}


async def _close_task_of(session: AsyncSession, *, run: AgentRun, dst: RunState) -> None:
    """Close the task this run was working, unless something still is.

    Sits beside the claim release, and for the identical reason: this is the one
    funnel every run passes through on its way to an end, and only the
    in-process engine ever closed a task itself. Every run that went through a
    container runtime, and every run failed by the reconciler or by the executor
    catching an exception, left its task open for ever -- 66 of them on the live
    system when this was found, the oldest four days old. The board then claims
    work is being done that nobody is doing, which is the expensive direction to
    be wrong in: a lead reads it and holds other work back.

    Two things it will not do:

    - **Overwrite a settled task.** The engine says `done` or `budget_exceeded`
      first, and those are more specific than anything derivable from a run
      state.
    - **Close a task another run is still working.** A task may have several
      runs; one of them ending is not the work ending. Every task on the live
      system has exactly one run today, which is precisely why this would have
      gone unnoticed until the day it did not.
    """
    if run.task_id is None:
        return
    task = await session.get(m.Task, run.task_id)
    if task is None or task.state in _TASK_SETTLED:
        return
    still_working = (
        await session.execute(
            select(AgentRun.id)
            .where(
                AgentRun.tenant_id == run.tenant_id,
                AgentRun.task_id == run.task_id,
                AgentRun.id != run.id,
                AgentRun.state.notin_([s.value for s in TERMINAL]),
            )
            .limit(1)
        )
    ).first()
    if still_working is not None:
        return
    task.state = _TASK_STATE_FOR.get(dst, "failed")
    await session.flush()


def _delete_state_after_commit(
    session: AsyncSession, *, tenant_id: uuid.UUID, run_id: uuid.UUID
) -> None:
    from oc8.realtime.emit import call_after_commit
    from oc8.runtime.run_state import delete_run_state_soon

    def _delete() -> None:
        try:
            delete_run_state_soon(tenant_id, run_id)
        except RuntimeError:
            # No running event loop (a synchronous commit): nothing to
            # schedule on. The state stays until the tenant is removed.
            logger.warning("run %s: could not schedule deleting its state", run_id)

    call_after_commit(session, _delete)


def _record_after_commit(session: AsyncSession, run: AgentRun, dst: RunState) -> None:
    """Once a run's transition is committed, hand it to whatever waits on it.
    Best-effort; housekeeping catches up on a miss.

    - A batch row's run, ended or waiting for a person: the batch records the
      row and starts its next one (`batches.driver.sweep_batches` backs it).
    - A flow agent stage's run, ended only: the flow settles the stage. A run
      waiting for a person has not ended the stage
      (`collab.flow_agent_stage.sweep_flow_agent_stages` backs it).
    """
    from oc8.batches.context import batch_of
    from oc8.collab.flow_context import flow_stage_of
    from oc8.realtime.emit import call_after_commit

    if batch_of(run.context) is not None:
        target = "batch"
    elif dst in TERMINAL and flow_stage_of(run.context) is not None:
        target = "flow"
    else:
        return
    tenant_id, run_id = run.tenant_id, run.id

    def _record() -> None:
        try:
            if target == "batch":
                from oc8.batches import driver

                driver.schedule_record(tenant_id=tenant_id, run_id=run_id)
            else:
                from oc8.collab import flow_agent_stage

                flow_agent_stage.schedule_record(tenant_id=tenant_id, run_id=run_id)
        except RuntimeError:
            # No running event loop (a synchronous commit): the sweep records it.
            logger.warning("run %s: could not schedule recording its %s", run_id, target)

    call_after_commit(session, _record)


class RunRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._s = session

    async def create(
        self,
        *,
        tenant_id: uuid.UUID,
        agent_id: uuid.UUID,
        context: dict[str, Any],
        source: str = "manual",
        idempotency_key: str | None = None,
        coalesce_key: str | None = None,
        task_id: uuid.UUID | None = None,
        agent_version_id: uuid.UUID | None = None,
    ) -> AgentRun:
        """Insert a queued run. The one funnel every run row is created
        through -- intake, a delegated sub-run, a lead's wake-up -- so it is
        also where the run is pinned to the agent version current right now.

        Pinning here rather than at each call site means a new creation path
        cannot forget it: an unpinned run falls back to the agent's CURRENT
        version on every read, so a publish landing mid-run would reach it.
        A publish after this point gives the run the version it replaced,
        never a mixture, because a version is immutable. `None` (an agent
        with no version yet, or an id this tenant cannot see) leaves the run
        unpinned, and `resolve_version` falls back as before.

        `agent_version_id` pins the run to that version instead: a batch row
        runs the version its batch was frozen to, whatever was published since."""
        if agent_version_id is None:
            agent_version_id = (
                await self._s.execute(select(Agent.current_version_id).where(Agent.id == agent_id))
            ).scalar_one_or_none()
        from oc8.connections.confirmation import SEEN_KEY
        from oc8.data_rights.touched import (
            AREAS_KEY,
            READ_BY_KEY,
            SAYS_KNOWLEDGE_KEY,
            UNASKED_KEY,
            inherit_areas,
        )

        run = AgentRun(
            tenant_id=tenant_id,
            agent_id=agent_id,
            state=RunState.QUEUED.value,
            # What it read is told by the runs it comes from, never by a caller.
            context={
                k: v
                for k, v in context.items()
                if k not in (AREAS_KEY, READ_BY_KEY, UNASKED_KEY, SEEN_KEY)
            }
            | {SAYS_KNOWLEDGE_KEY: True},
            source=source,
            idempotency_key=idempotency_key,
            coalesce_key=coalesce_key,
            task_id=task_id,
            agent_version_id=agent_version_id,
            # `inherit_areas` looks, below. Not set after it: a second UPDATE would
            # expire what callers read of the run.
            says_private_words=True,
        )
        self._s.add(run)
        await self._s.flush()
        await inherit_areas(self._s, run)
        return run

    async def get(self, run_id: uuid.UUID, *, for_update: bool = False) -> AgentRun | None:
        """Load a run. `for_update` locks the row and re-reads it from the
        database rather than the identity map -- which is what a caller about to
        DECIDE this run's ending needs, since another process may be deciding it
        at the same instant and only a lock makes the two take turns."""
        if for_update:
            return await self._s.get(AgentRun, run_id, with_for_update=True)
        return await self._s.get(AgentRun, run_id)

    async def transition_if(self, run: AgentRun, src: RunState, dst: RunState) -> bool:
        """Move `run` from `src` to `dst` only if its state is still `src`
        (compare-and-set), as one conditional UPDATE: a writer that holds the
        row is waited for and its committed state decides, and no stale copy
        is ever written over a newer state. False when the run had moved on."""
        moved = (
            await self._s.execute(
                update(AgentRun)
                .where(AgentRun.id == run.id, AgentRun.state == src.value)
                .values(state=dst.value)
                .returning(AgentRun.id)
                .execution_options(synchronize_session=False)
            )
        ).scalar_one_or_none()
        if moved is None:
            return False
        # The row now says `dst`; let the one funnel write the history and
        # tell the UI, from the state the row really left.
        set_committed_value(run, "state", src.value)
        await self.transition(run, dst)
        return True

    async def transition(self, run: AgentRun, dst: RunState) -> None:
        src = RunState(run.state)
        if dst in TERMINAL:
            # Re-read the state under a row lock, because `run.state` is only
            # what THIS session read, possibly minutes ago. Two closers now
            # legitimately agree about the same run -- the reconciler's sweep
            # and the queue's reclaim share one window since 2026-08-02 -- and
            # they run in different processes, so the check below was comparing
            # a stale copy. Both would pass it, both would commit (the UPDATE
            # carries no state predicate), and the run would be counted failed
            # twice, have its claims released twice, its task closed twice, and
            # whichever error message landed second would erase the other.
            #
            # The lock also SERIALISES them: the second waits here, then reads
            # the terminal state the first committed and leaves. No new lock
            # order is introduced -- every caller that reaches a terminal
            # transition has already written this row (merge_context), so this
            # session holds the row exclusively before it asks.
            committed = (
                await self._s.execute(
                    select(AgentRun.state).where(AgentRun.id == run.id).with_for_update()
                )
            ).scalar_one_or_none()
            if committed is not None:
                src = RunState(committed)
        if src in TERMINAL and dst in TERMINAL:
            # Somebody else finished this run first. The reconciler can close a
            # run whose heartbeat lapsed while its worker is still inside the
            # runtime call; when that worker returns and marks the run failed,
            # the transition is failed -> failed, which is not allowed and
            # raised straight out of the worker loop -- leaving the message
            # unacked and redelivered for ever. A race between two writers who
            # AGREE is not an error, and the first verdict stands.
            logger.info(
                "run %s is already %s; leaving it rather than marking it %s",
                run.id,
                src.value,
                dst.value,
            )
            return
        assert_transition(src, dst)
        if dst in (RunState.WAITING_FOR_APPROVAL, RunState.WAITING_FOR_INPUT):
            # The one way into waiting, whatever the run waits for.
            from oc8.connections.confirmation import keep_seen

            await keep_seen(self._s, run)
        run.state = dst.value
        await self._s.flush()
        self._s.add(
            RunStateTransition(
                id=uuid.uuid4(),
                tenant_id=run.tenant_id,
                run_id=run.id,
                from_state=src.value,
                to_state=dst.value,
                at=dt.datetime.now(dt.UTC),
            )
        )
        if dst in TERMINAL or dst in (RunState.WAITING_FOR_APPROVAL, RunState.WAITING_FOR_INPUT):
            _record_after_commit(self._s, run, dst)
        if dst in TERMINAL:
            # A flow trigger listening on this run's agent starts once this
            # commits, never inside it (`collab.flow_finished`); a lookup that
            # fails only logs, and the sweep fires it.
            from oc8.collab.flow_finished import fire_after_agent_run_commit

            await fire_after_agent_run_commit(self._s, run)
            # Whatever records this run was working, it is no longer working
            # them. Released HERE because this is the single funnel every run
            # passes through on its way to an end -- releasing at the end of the
            # happy path would leave a failed run holding a ticket for ever.
            from oc8.agent.claims import release_run_claims

            await release_run_claims(self._s, tenant_id=run.tenant_id, run_id=run.id)
            # And the task it was working, for the same reason and in the same
            # place. See _close_task_of.
            await _close_task_of(self._s, run=run, dst=dst)
            from oc8.world.touches import note_run_ended

            await note_run_ended(self._s, run)
            # Its saved state (a CLI home, a workspace) goes too, but only once
            # the terminal state is COMMITTED: a rolled-back transition leaves
            # a run that may still resume. Best-effort; see delete_run_state.
            _delete_state_after_commit(self._s, tenant_id=run.tenant_id, run_id=run.id)
            # The images a paused leg kept for its resume (up to a few MB of
            # base64): an ended run never resumes. Same transaction.
            # So does what its person had seen when it stopped.
            from oc8.agent.view_images import CARRIED_KEY, PENDING_KEY
            from oc8.connections.confirmation import SEEN_KEY
            from oc8.runtime.run_context import drop_context_keys

            await drop_context_keys(self._s, run, [CARRIED_KEY, PENDING_KEY, SEEN_KEY])
        from oc8.agent.rehearsal import REHEARSAL_SOURCE
        from oc8.batches.context import BATCH_SOURCE
        from oc8.collab.flow_context import FLOW_SOURCE

        if dst is RunState.FAILED and run.source not in (
            REHEARSAL_SOURCE,
            BATCH_SOURCE,
            FLOW_SOURCE,
        ):
            # Past the already-terminal return above, so once per run that
            # FAILS, whichever of the executor's sites or closers got here,
            # and in the same transaction as the ending itself. A rehearsal
            # (test run) notifies nobody: its result is on the Tests tab. Nor
            # does a batch row: its failure is on its batch, and a thousand
            # rows must not become a thousand notifications. Nor a flow
            # stage's run: its failure is the stage's, and the flow tells its
            # starter once when it finishes.
            await on_run_failed(self._s, run)
        if dst in (RunState.FAILED, RunState.DONE):
            # What the agent learns from its end -- a failure it caused, the
            # signals from while it ran, a judge's verdict on a sample of
            # unattended runs -- once per run whichever site ended it, in the
            # background once this commits. Nothing in this transaction: no
            # read under the row lock. Never fails the transition.
            from oc8.learning.outcomes import learn_from_run_end

            learn_from_run_end(self._s, run)
        from oc8.realtime.bus import get_event_bus

        await get_event_bus().publish_event(
            run.tenant_id,
            "run.status",
            {
                "run_id": str(run.id),
                "agent_id": str(run.agent_id),
                "state": run.state,
                "phase": run.phase,
                # A chat's run ends in that chat: the client toasts only
                # background runs.
                "source": run.source,
            },
            source=f"oc8/run/{run.id}",
        )

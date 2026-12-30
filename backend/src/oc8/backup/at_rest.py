"""What was under way when the backup was made does not go on after a restore.

Nobody can know what happened since: a request approved after the backup is open again in the
archive, and a second yes would carry it out twice. A run waiting for anything would start by
itself (`runtime.reconcile`), and a flow or a list goes on with its next step once a run of it
ended. So a restore brings all of that back as ended, and whoever still needs it asks again.
Schedules and triggers are no work under way and go on, from now: a flow that starts when
something else ended does not start for what ended before."""

from __future__ import annotations

import datetime as dt
import uuid
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any, Final

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m
from oc8.agents.hire import create_hire_request
from oc8.batches.driver import _ENDED_BATCHES, _OPEN_ROWS
from oc8.collab.flow_engine import CANCELLABLE, OPEN
from oc8.collab.flow_finished import FINISHED_EVENT_TYPES
from oc8.events.sources import reset_cursor
from oc8.runtime.parked_wakeups import SYSTEM_TASK_KEYS
from oc8.runtime.run_inputs import CANCELLED_STEP
from oc8.runtime.states import TERMINAL

#: Said on each of them. The page knows it, for its own languages (`failure-text.ts`).
REASON: Final = (
    "Restored from a backup: it may already have been carried out, so ask for it again if you "
    "still need it."
)
_WAITING_TASKS: Final = ("waiting_for_approval", "waiting_for_input")


@dataclass
class AtRest:
    """Ends what one archive had under way, row by row as it is written."""

    #: The tasks of the runs that end, and the lists that do.
    tasks: frozenset[str]
    batches: frozenset[str]
    now: dt.datetime = field(default_factory=lambda: dt.datetime.now(dt.UTC))
    requests: int = 0
    runs: int = 0
    #: Agents whose hire nobody decided.
    hires: list[uuid.UUID] = field(default_factory=list)

    @classmethod
    def of(cls, tables: Mapping[str, Iterable[Mapping[str, Any]]]) -> AtRest:
        """`tables`: the archive's rows as they were read."""
        return cls(
            frozenset(str(run["task_id"]) for run in tables.get("agent_run", ()) if _goes_on(run)),
            frozenset(str(b["id"]) for b in tables.get("agent_batch", ()) if _batch_goes_on(b)),
        )

    def end(self, table: str, row: dict[str, Any]) -> None:
        """Changes `row` if it is one that would go on."""
        if table == "approval_request" and row["status"] == "pending":
            row.update(status="expired", decided_at=self.now, reason=REASON)
            self.requests += 1
            if row["action_type"] == "hire_agent":
                self.hires.append(row["agent_id"])
        elif table == "handoff" and row["status"] == "pending":
            row["status"] = "expired"
            self.requests += 1
        elif table == "agent_run" and _goes_on(row):
            said = {key: value for key, value in row["context"].items() if key != "output"}
            row.update(state="failed", context={**said, "error": REASON})
            self.runs += 1
        elif table == "agent" and row["status"] in ("running", "waiting_for_approval"):
            row["status"] = "idle"
        elif table == "run_input" and row["consumed_at"] is None:
            row.update(consumed_at=self.now, consumed_step=CANCELLED_STEP)
        elif table == "clarification" and row["status"] == "open":
            row.update(status="answered", answer=REASON)
        elif table == "task":
            if row["state"] in _WAITING_TASKS or str(row["id"]) in self.tasks:
                row["state"] = "failed"
            # What waits for its paused agent starts when that one is resumed.
            row["payload"] = {k: v for k, v in row["payload"].items() if k not in SYSTEM_TASK_KEYS}
        elif table == "flow_run" and row["status"] in CANCELLABLE:
            # Not "failed": flows that wait for the end of this one would start.
            context = {**row["context"], "stages": _stages(row["context"].get("stages") or {})}
            row.update(status="cancelled", current_stages=[], finished_at=self.now, context=context)
        elif table == "agent_batch" and _batch_goes_on(row):
            row.update(status="failed", pause_reason=None, error=REASON, finished_at=self.now)
        elif table == "agent_batch_row" and str(row["batch_id"]) in self.batches:
            if row["status"] in _OPEN_ROWS:
                row["status"] = "skipped"
        elif table == "agent_test_suite_run" and row["state"] in ("queued", "running"):
            row.update(state="failed", finished_at=self.now)
        elif table == "agent_test_result" and row["verdict"] == "pending":
            row.update(verdict="error", reason=REASON)

    async def after(self, db: AsyncSession, tenant_id: uuid.UUID) -> None:
        """Once the rows are written."""
        # Nobody else can ask for it again: the agent would wait for its hire for ever.
        for agent_id in self.hires:
            agent = await db.get(m.Agent, agent_id)
            if agent is not None and agent.status == "pending_approval":
                await create_hire_request(db, agent=agent)
        # Where it left off is not in the archive, and without it one starts at its creation.
        listening = select(m.Trigger).where(
            m.Trigger.tenant_id == tenant_id,
            m.Trigger.kind == "event",
            m.Trigger.event_type.in_(tuple(FINISHED_EVENT_TYPES)),
        )
        for trigger in (await db.scalars(listening)).all():
            await reset_cursor(db, trigger)


def _goes_on(run: Mapping[str, Any]) -> bool:
    return run["state"] not in TERMINAL


def _batch_goes_on(batch: Mapping[str, Any]) -> bool:
    """A paused one too: it may have been resumed and finished since, and one click would do
    every row again. One not started yet stays as it is."""
    if batch["flow_run_id"] is not None:
        return batch["status"] not in _ENDED_BATCHES
    return batch["status"] in ("rehearsing", "running", "paused")


def _stages(stages: Mapping[str, Any]) -> dict[str, Any]:
    return {
        name: {**state, "status": "skipped", "error": REASON}
        if isinstance(state, dict) and state.get("status") in OPEN
        else state
        for name, state in stages.items()
    }

"""Pausing an agent: nothing starts it automatically while it is paused.

A person pauses an agent (`POST /agents/{id}/lifecycle` `pause`, or `stop`,
which behaves the same for automatic starts) and the pause is recorded as
`pause_reason = "manual"`, next to the budget's own `"budget"`. A recorded
reason is what keeps the pause: a run of the agent never writes its status
over one (`oc8.runtime.agent_status`), so a person may still chat with or run
a paused agent by hand and it stays paused afterwards.

Automatic starts ask `is_paused` and skip: a schedule moves on without firing
(`last_skip_reason = "agent_paused"`, nothing caught up on resume), a webhook
or an event is dropped, a Copilot follow-up is skipped, and a batch or flow
stage is refused. Resuming clears a manual pause only; a budget pause stays
until the budget allows the agent again (`oc8.metering.budget`). A person's
pause always wins over the budget's: it takes a budget pause over, and the
budget never overwrites it.
"""

from __future__ import annotations

import datetime as dt
import uuid
from collections.abc import Iterable
from typing import TYPE_CHECKING, Any, Literal

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m

if TYPE_CHECKING:
    from oc8.auth import Principal

#: `Agent.pause_reason` of a pause a person set.
MANUAL = "manual"
#: `Agent.pause_reason` of a hard budget stop (`oc8.metering.budget`).
BUDGET = "budget"
#: `Trigger.last_skip_reason` of a fire skipped because its agent is paused.
AGENT_PAUSED = "agent_paused"

#: What a lifecycle action shows: `stop` stays a display value of its own but
#: is a pause for automatic starts.
_PAUSED_STATUS = {"pause": "paused", "stop": "stopped"}

LifecycleAction = Literal["start", "pause", "stop"]


class BudgetPaused(Exception):
    """Resume asked of an agent paused for its budget: only the budget lifts it."""


def is_paused(agent: m.Agent) -> bool:
    """Whether nothing may start `agent` automatically: a recorded pause (a
    person's or the budget's), or a status of "paused" from before pauses
    were recorded. A plain "stopped" -- the status a new agent row starts
    with -- is not a pause."""
    return agent.pause_reason is not None or agent.status == "paused"


async def paused_agent_ids(db: AsyncSession, agent_ids: Iterable[uuid.UUID]) -> set[uuid.UUID]:
    """Those of `agent_ids` that are paused (`is_paused`)."""
    ids = list(set(agent_ids))
    if not ids:
        return set()
    rows = await db.execute(
        select(m.Agent.id).where(
            m.Agent.id.in_(ids),
            or_(m.Agent.pause_reason.is_not(None), m.Agent.status == "paused"),
        )
    )
    return set(rows.scalars().all())


def note_paused_skip(trigger: m.Trigger) -> None:
    """Record on `trigger` that a fire was skipped because its agent is paused
    -- unless it already carries a reason of its own (a pending confirmation,
    incomplete settings), which says more and must not be lost."""
    if trigger.last_skip_reason is None:
        trigger.last_skip_reason = AGENT_PAUSED


def clear_paused_skip(trigger: m.Trigger) -> None:
    """The trigger fired again: its "agent paused" skip is over."""
    if trigger.last_skip_reason == AGENT_PAUSED:
        trigger.last_skip_reason = None


def apply_lifecycle(agent: m.Agent, action: LifecycleAction) -> None:
    """Pause (`pause`/`stop`) or resume (`start`) `agent`. Raises
    `BudgetPaused` for a resume of an agent the budget paused.

    A person's pause always wins: pausing an agent paused for its budget makes
    the pause theirs (`manual`), which the budget's resume never lifts. Their
    resume then frees it; still over budget, its next run freezes it again."""
    if action == "start":
        if agent.pause_reason == BUDGET:
            raise BudgetPaused()
        agent.status = "idle"
        agent.pause_reason = None
        agent.paused_at = None
        return
    agent.status = _PAUSED_STATUS[action]
    if agent.pause_reason != MANUAL:
        agent.pause_reason = MANUAL
        agent.paused_at = dt.datetime.now(tz=dt.UTC)


async def set_lifecycle(
    db: AsyncSession,
    agent: m.Agent,
    action: LifecycleAction,
    *,
    tenant_id: uuid.UUID,
    actor_id: uuid.UUID | None,
    category: str,
    by: str | None = None,
    principal: Principal | None = None,
) -> None:
    """`apply_lifecycle`, audited as `agent.<action>` and shown at once -- the
    one path the lifecycle route and the Copilot's `agent.lifecycle.set` take.
    Raises `BudgetPaused` as `apply_lifecycle` does. Flushes only."""
    from oc8.audit import append_event
    from oc8.realtime.emit import publish_agent_status

    apply_lifecycle(agent, action)
    await db.flush()
    resource: dict[str, Any] = {
        "agent_id": str(agent.id),
        "status": agent.status,
        "pause_reason": agent.pause_reason,
    }
    if by is not None:
        resource["by"] = by
    await append_event(
        db,
        tenant_id=tenant_id,
        actor_type="operator",
        actor_id=actor_id,
        category=category,
        action=f"agent.{action}",
        resource=resource,
        principal=principal,
    )
    await publish_agent_status(agent)

"""Triggers that are a watch on the map of the records (`oc8.world.watch`): their creator's
alone, who makes and ends them at `/world/watches`. No list of triggers has them."""

from __future__ import annotations

import uuid
from typing import Final

from sqlalchemy import ColumnElement, or_

from oc8.models.triggers import Trigger
from oc8.world.watch.contract import WORLD_CHANGED

#: `Trigger.event_source`, as `collab.flow_finished.CORE_SOURCE`, which reaches back here.
_CORE: Final = "core"
#: `Trigger.last_skip_reason`: its creator saw what happened, the agent may not.
FINDS_NOTHING: Final = "agent_finds_nothing"


def is_watch(trigger: Trigger) -> bool:
    return (trigger.event_source, trigger.event_type) == (_CORE, WORLD_CHANGED)


def not_a_watch() -> ColumnElement[bool]:
    return or_(
        Trigger.event_source.is_distinct_from(_CORE),
        Trigger.event_type.is_distinct_from(WORLD_CHANGED),
    )


def start_key(trigger_id: uuid.UUID, hit_id: uuid.UUID | str) -> str:
    """The `AgentRun.idempotency_key` of a run that a watch started, which nothing else that
    begins one writes: the run's context is no proof, others copy it."""
    return f"world:{trigger_id}:{hit_id}"


__all__ = ["FINDS_NOTHING", "is_watch", "not_a_watch", "start_key"]

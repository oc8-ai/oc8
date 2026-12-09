"""What a flow run puts on the runs, approvals and handoffs its stages create."""

from __future__ import annotations

import json
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from oc8.batches.template import PLACEHOLDER

FLOW_SOURCE = "flow"
#: Context key naming the flow run and stage an agent-stage run works for.
FLOW_STAGE_KEY = "flow_stage"
#: Reserved flow-run context key holding the starter's token role, captured
#: by the start route from the starter's own live token. Agent stages pass it
#: to the reach check: a member without an assigned role holds only what
#: their token's role grants, and storage cannot answer that.
STARTER_TOKEN_ROLE_KEY = "__starter_token_role"

#: The longest rendered instruction; callers fail the stage past it.
MAX_INSTRUCTION_CHARS = 2000
#: The longest rendered instruction of an agent stage that runs after a
#: for-each stage: room for the table it reads (`flow_spec.instruction_limit`).
MAX_INSTRUCTION_CHARS_AFTER_FOR_EACH = 12_000


def read_path(context: Mapping[str, Any], path: str) -> Any:
    """Read `$.a.b` or `a.b` from a flow run's context; None when absent."""
    cleaned = path[2:] if path.startswith("$.") else path.lstrip("$.")
    value: Any = context
    for part in cleaned.split("."):
        if isinstance(value, Mapping) and part in value:
            value = value[part]
        else:
            return None
    return value


def _text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, list) and value and all(isinstance(v, Mapping) for v in value):
        # A list result: one line per item, compact enough for an instruction.
        return "\n".join(
            "; ".join(f"{key}: {_text(field)}" for key, field in item.items()) for item in value
        )
    if isinstance(value, (dict, list)):
        return json.dumps(value, separators=(",", ":"), ensure_ascii=False)
    return str(value)


def render(template: str, context: Mapping[str, Any]) -> str:
    """Fill `{{path}}` placeholders from the context; missing values become "".

    The result is not truncated: callers enforce `flow_spec.instruction_limit`.
    """
    return PLACEHOLDER.sub(lambda m: _text(read_path(context, m.group(1).strip())), template)


def stage_state(run: Any, stage_id: str) -> dict[str, Any]:
    """The recorded state of one stage (`{}` before it has any)."""
    stages = (run.context or {}).get("stages")
    state = stages.get(stage_id) if isinstance(stages, Mapping) else None
    return dict(state) if isinstance(state, Mapping) else {}


def set_stage(run: Any, stage_id: str, **fields: Any) -> None:
    """Merge fields into a stage's state, reassigning `run.context` so the
    JSONB change is detected."""
    context = dict(run.context or {})
    stages = dict(context.get("stages") or {})
    stages[stage_id] = {**(stages.get(stage_id) or {}), **fields}
    context["stages"] = stages
    run.context = context


def attempt_of(state: Mapping[str, Any]) -> int:
    """The attempt a stage's state (or a run's `flow_stage`) names; 1 when it
    names none, as a stage fired before retries existed does."""
    attempt = state.get("attempt")
    if isinstance(attempt, int) and not isinstance(attempt, bool) and attempt >= 1:
        return attempt
    return 1


@dataclass(frozen=True)
class FlowStageRef:
    flow_run_id: uuid.UUID
    stage_id: str
    #: Which attempt at the stage the run is; 1 for a run that names none.
    attempt: int = 1


def flow_stage_of(context: Any) -> FlowStageRef | None:
    """The flow stage a run's context names, or None if absent or malformed."""
    if not isinstance(context, Mapping):
        return None
    raw = context.get(FLOW_STAGE_KEY)
    if not isinstance(raw, Mapping):
        return None
    run_id, stage_id = raw.get("flow_run_id"), raw.get("stage_id")
    if not isinstance(run_id, str) or not isinstance(stage_id, str) or not stage_id:
        return None
    try:
        return FlowStageRef(uuid.UUID(run_id), stage_id, attempt_of(raw))
    except ValueError:
        return None

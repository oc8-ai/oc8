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
#: their token's role grants, and storage cannot answer that. Read by
#: `runtime.person.starter_role` alone, which tells when it ends.
STARTER_TOKEN_ROLE_KEY = "__starter_token_role"
#: Reserved flow-run context keys of a run a trigger started
#: (`oc8.collab.flow_triggers`): how many finished-runs chained up to it (0
#: for a schedule, webhook or capa event), and the trigger's id, which its
#: stage runs carry on.
TRIGGER_DEPTH_KEY = "__trigger_depth"
TRIGGER_ID_KEY = "__trigger_id"
#: Reserved flow-run context key of a run a trigger started: the stamp of who
#: is behind the event that fired it (`data_rights.asker.asker_stamp`), written
#: by `flow_triggers.start_flow_from_trigger` alone.
FLOW_ASKER_KEY = "__asker"
#: Reserved flow-run context key: somebody else's own words went into one of its
#: stages, so no later one uses a personal account (`data_rights.asker.
#: narrow_flow`).
FLOW_WITHHELD_KEY = "__acting_person_withheld"
#: Agent-run context key marking a run spawned within a flow's tree: a
#: stage's run, a for-each item's run, and every run they lead to (a
#: delegated sub-run, a lead's wake-up, an approval's follow-up). Its value
#: is the flow run's id. Such a run never fires `agent_run.finished`
#: (`collab.flow_finished.counts`), however many hops down it is.
FLOW_ROOT_KEY = "__flow_run_root"
#: The agent-run context keys every run spawned within a flow's tree carries
#: on (`flow_tree_keys`).
FLOW_TREE_KEYS = (FLOW_ROOT_KEY, TRIGGER_DEPTH_KEY)
#: The start-data key a trigger's event arrives under (`{{event.x}}`), and
#: the reserved key naming the start fields a trigger mapped from it: both
#: are data from outside, fenced wherever `render` writes them.
EVENT_KEY = "event"
EVENT_FIELDS_KEY = "__event_fields"
#: Start-data keys the engine owns; a caller's values for them are dropped.
ENGINE_KEYS = frozenset({"stages"})
#: Reserved flow-run context keys of repeat rules (engine-internal; start data
#: cannot set `__` keys): per rule stage its current `round`, `reason` and
#: `from`; per stage its archived earlier rounds, oldest first.
REPEAT_KEY = "__repeat"
HISTORY_KEY = "__history"
#: The placeholder root a stage inside a round set reads its repeat from.
REPEAT_PLACEHOLDER = "repeat"

#: The longest rendered instruction; callers fail the stage past it.
MAX_INSTRUCTION_CHARS = 2000
#: The longest rendered instruction of an agent stage that runs after a
#: for-each stage: room for the table it reads (`flow_spec.instruction_limit`).
MAX_INSTRUCTION_CHARS_AFTER_FOR_EACH = 12_000


def clean_start_data(context: Mapping[str, Any]) -> dict[str, Any]:
    """Start data without the keys the engine owns: `stages` and every
    reserved `__` key (the starter's token role, a trigger's markers)."""
    return {
        key: value
        for key, value in context.items()
        if key not in ENGINE_KEYS and not key.startswith("__")
    }


def is_engine_path(path: str) -> bool:
    """Whether `path` (`$.a.b` or `a.b`) reads an engine-owned `__` key."""
    cleaned = path[2:] if path.startswith("$.") else path.lstrip("$.")
    return cleaned.startswith("__")


def read_path(context: Mapping[str, Any], path: str) -> Any:
    """Read `$.a.b` or `a.b` from a flow run's context; None when absent,
    and for an engine-owned `__` key (a repeat's reason, the run's history,
    the starter's role), which no flow may read."""
    if is_engine_path(path):
        return None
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


def from_outside(path: str, context: Mapping[str, Any]) -> bool:
    """Whether `path` reads data a trigger brought in: its event, or a start
    field it mapped from the event (`EVENT_FIELDS_KEY`)."""
    cleaned = path[2:] if path.startswith("$.") else path.lstrip("$.")
    root = cleaned.split(".", 1)[0]
    mapped = context.get(EVENT_FIELDS_KEY)
    return root == EVENT_KEY or (isinstance(mapped, list) and root in mapped)


def uses_outside(template: str, context: Mapping[str, Any]) -> bool:
    """Whether rendering `template` writes any value a trigger brought in
    (`from_outside`), present and not empty."""
    for match in PLACEHOLDER.finditer(template):
        path = match.group(1).strip()
        if from_outside(path, context) and _text(read_path(context, path)):
            return True
    return False


def render(
    template: str,
    context: Mapping[str, Any],
    overlay: Mapping[str, Any] | None = None,
    *,
    fence: bool = True,
) -> str:
    """Fill `{{path}}` placeholders from the context; missing values become "".

    With an `overlay` (`repeat_overlay`), `repeat.*` paths read from it instead
    of the context: inside a round set `repeat` is the stage's repeat, not a
    start data key. The result is not truncated: callers enforce
    `flow_spec.instruction_limit`.

    A value a trigger brought in (`from_outside`) is written inside a block
    of its own that marks it as data from outside, never instructions, as an
    agent trigger's event is (`events.sources.event_block`), labelled with
    its path: one block per value, so no value can close another's. `fence`
    False writes them plain, for a person's card (`uses_outside` tells the
    caller to mark it). The fences are part of the result, so a caller's
    length limit counts them: each adds about 110 characters.
    """
    shadow = {REPEAT_PLACEHOLDER: overlay} if overlay is not None else None

    def fill(match: Any) -> str:
        path = match.group(1).strip()
        source = context
        if shadow is not None and (
            path == REPEAT_PLACEHOLDER or path.startswith(REPEAT_PLACEHOLDER + ".")
        ):
            source = shadow
        text = _text(read_path(source, path))
        if fence and text and source is context and from_outside(path, context):
            # Deferred: the event sources reach the runtime, which reaches this.
            from oc8.events.sources import event_block

            return event_block(path, text)
        return text

    return PLACEHOLDER.sub(fill, template)


def repeat_overlay(context: Mapping[str, Any], spec: Any, stage_id: str) -> dict[str, Any] | None:
    """What `{{repeat.*}}` means for `stage_id`: the round and reason of the
    rule whose round set holds the stage, and the stage's result in the
    previous round (compact text). None for a stage outside every round set,
    where `repeat.*` stays start data."""
    # Imported here: flow_spec imports this module's limits.
    from oc8.collab.flow_spec import repeat_rule_of

    rule = repeat_rule_of(spec, stage_id)
    if rule is None:
        return None
    rules = context.get(REPEAT_KEY)
    current = rules.get(rule.id) if isinstance(rules, Mapping) else None
    current = current if isinstance(current, Mapping) else {}
    round_no = current.get("round")
    if not isinstance(round_no, int) or isinstance(round_no, bool) or round_no < 1:
        round_no = 1
    reason = current.get("reason")
    histories = context.get(HISTORY_KEY)
    history = histories.get(stage_id) if isinstance(histories, Mapping) else None
    last = history[-1] if isinstance(history, list) and history else None
    previous = _text(last.get("result")) if isinstance(last, Mapping) else ""
    return {
        "round": round_no,
        "reason": reason if isinstance(reason, str) else "",
        "previous": previous,
    }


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


def replace_stage(run: Any, stage_id: str, state: dict[str, Any]) -> None:
    """Replace a stage's whole state (`set_stage` only merges), reassigning
    `run.context` so the JSONB change is detected."""
    context = dict(run.context or {})
    stages = dict(context.get("stages") or {})
    stages[stage_id] = dict(state)
    context["stages"] = stages
    run.context = context


def _count(state: Mapping[str, Any], key: str) -> int:
    value = state.get(key)
    if isinstance(value, int) and not isinstance(value, bool) and value >= 1:
        return value
    return 1


def attempt_of(state: Mapping[str, Any]) -> int:
    """The attempt a stage's state (or a run's `flow_stage`) names; 1 when it
    names none, as a stage fired before retries existed does."""
    return _count(state, "attempt")


def round_of(state: Mapping[str, Any]) -> int:
    """The round a stage's state (or a run's `flow_stage`) names; 1 when it
    names none, as a stage never sent back (or fired before repeats existed)
    does."""
    return _count(state, "round")


@dataclass(frozen=True)
class FlowStageRef:
    flow_run_id: uuid.UUID
    stage_id: str
    #: Which attempt at the stage the run is; 1 for a run that names none.
    attempt: int = 1
    #: Which round of a repeating stage the run is; 1 for a run that names none.
    round: int = 1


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
        return FlowStageRef(uuid.UUID(run_id), stage_id, attempt_of(raw), round_of(raw))
    except ValueError:
        return None


def flow_tree_keys(context: Any) -> dict[str, Any]:
    """The flow-tree keys (`FLOW_TREE_KEYS`) of an agent run's `context`, for
    a run it spawns to carry on: empty for a run outside every flow."""
    if not isinstance(context, Mapping):
        return {}
    return {key: context[key] for key in FLOW_TREE_KEYS if context.get(key) is not None}

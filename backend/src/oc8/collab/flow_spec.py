"""Declarative flow spec (validated). A flow orchestrates cross-department
handoffs across stages; it executes no work itself (§14a.4). Since v2 a stage
may also run an agent or ask a department for approval, and later stages can
read the result of earlier ones."""

from __future__ import annotations

import operator
import re
import uuid
from collections.abc import Callable
from typing import Annotated, Any, Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    ValidationError,
    ValidationInfo,
    model_validator,
)

from oc8.batches.template import (
    LIST_TYPE,
    PLACEHOLDER,
    ResultColumn,
    ResultColumnsInvalid,
    parse_result_columns,
)
from oc8.collab.flow_context import (
    MAX_INSTRUCTION_CHARS,
    MAX_INSTRUCTION_CHARS_AFTER_FOR_EACH,
    is_engine_path,
)

_STAGE_ID = re.compile(r"[\w-]+")

#: The comparisons a stage condition may use: `<path> <op> <literal>`.
CONDITION_OPS: dict[str, Callable[[Any, Any], bool]] = {
    ">": operator.gt,
    "<": operator.lt,
    ">=": operator.ge,
    "<=": operator.le,
    "==": operator.eq,
    "!=": operator.ne,
}
CONDITION_FORM = "'$.<path> <operator> <value>'"


class FlowSpecError(ValueError):
    """A flow spec failed validation."""


#: What a stage can end as, per kind. `skipped` is valid for every kind.
OUTCOMES: dict[str, frozenset[str]] = {
    "handoff": frozenset({"completed", "rejected", "skipped"}),
    "agent": frozenset({"completed", "failed", "skipped"}),
    "approval": frozenset({"approved", "rejected", "skipped"}),
    "for_each": frozenset({"completed", "failed", "skipped"}),
}

#: What a for-each stage hands later stages: its table and its counts.
FOR_EACH_RESULT = frozenset({"rows", "done", "failed", "total"})
#: The part of it a condition may compare (the table is no scalar).
FOR_EACH_COUNTS = frozenset({"done", "failed", "total"})
#: The placeholder a for-each instruction reads the current item from.
ITEM = "item"
#: The column of a for-each stage's batch that holds each item's rendered
#: instruction; no result field of the stage may take its name.
TASK_COLUMN = "task"
MAX_RETRIES = 3
MAX_TIMEOUT_MINUTES = 1440
#: Tokens one item of a for-each stage may spend: its batch's token cap is
#: this times the items (at most the batch route's ceiling). A tool-using
#: agent spends 150k-200k on an ordinary item.
DEFAULT_TOKENS_PER_ITEM = 400_000
MIN_TOKENS_PER_ITEM = 10_000
MAX_TOKENS_PER_ITEM = 2_000_000
#: How often a stage may send its flow back to an earlier stage (per run).
DEFAULT_REPEAT_MAX = 3
MAX_REPEAT_MAX = 5
#: The placeholder a stage inside a round set reads its repeat from, and the
#: fields it has (`flow_context.repeat_overlay`).
REPEAT = "repeat"
REPEAT_FIELDS = frozenset({"reason", "round", "previous"})


class StageAgent(BaseModel):
    model_config = ConfigDict(extra="forbid")

    agent_id: uuid.UUID
    instruction: str
    result_fields: list[dict[str, Any]]
    #: Attempts after a failed one before the stage fails.
    retries: int = Field(default=0, ge=0, le=MAX_RETRIES)
    #: Per attempt: minutes its run may spend running.
    timeout_minutes: int | None = Field(default=None, ge=1, le=MAX_TIMEOUT_MINUTES)


class StageForEach(BaseModel):
    """Run an agent once per item of a list: an earlier agent stage's list
    result (`stages.<id>.result.<field>`) or a start data key."""

    model_config = ConfigDict(extra="forbid")

    agent_id: uuid.UUID
    items: str
    instruction: str
    result_fields: list[dict[str, Any]]
    #: Attempts per item after a failed one.
    retries: int = Field(default=0, ge=0, le=MAX_RETRIES)
    #: Per item: minutes its run may spend running.
    timeout_minutes: int | None = Field(default=None, ge=1, le=MAX_TIMEOUT_MINUTES)
    #: Per item: tokens it may spend, on average (the cap is the batch's).
    max_tokens_per_item: int = Field(
        default=DEFAULT_TOKENS_PER_ITEM, ge=MIN_TOKENS_PER_ITEM, le=MAX_TOKENS_PER_ITEM
    )


class StageApproval(BaseModel):
    model_config = ConfigDict(extra="forbid")

    department_id: uuid.UUID
    title: str
    detail: str = ""
    expires_after_hours: int = Field(default=72, ge=1, le=720)


class StageHandoff(BaseModel):
    model_config = ConfigDict(extra="forbid")

    type: str  # handoff type name
    to_department_id: uuid.UUID
    payload_map: dict[str, str] = {}
    gate: str = "auto"


class StageRepeat(BaseModel):
    """Send the flow back to an earlier stage when this stage ends with
    `when`, at most `max` times: `back_to` and every stage downstream of it
    (its round set) run again as a new round. Not a trigger edge, so the
    graph stays acyclic."""

    model_config = ConfigDict(extra="forbid")

    back_to: str
    when: str
    max: int = Field(default=DEFAULT_REPEAT_MAX, ge=1, le=MAX_REPEAT_MAX)


StageTitle = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=80)]


class Stage(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str
    #: A readable name for the stage ("Anfrage prüfen"); the UI shows the id
    #: without one. Display only: references keep using the id.
    title: StageTitle | None = None
    kind: Literal["handoff", "agent", "approval", "for_each"] = "handoff"
    handoff: StageHandoff | None = None
    agent: StageAgent | None = None
    approval: StageApproval | None = None
    for_each: StageForEach | None = None
    after: str | list[str] | None = None  # any of, e.g. "kickoff.completed"
    after_all: list[str] | None = None  # all of
    condition: str | None = None  # e.g. "$.budget_eur > 0"
    repeat: StageRepeat | None = None

    @model_validator(mode="after")
    def _check_shape(self) -> Stage:
        if not _STAGE_ID.fullmatch(self.id):
            raise ValueError(
                f"stage id '{self.id}' may only use letters, digits, '_' and '-' "
                "(it is referenced as 'stages.<id>')"
            )
        bodies = {
            "handoff": self.handoff,
            "agent": self.agent,
            "approval": self.approval,
            "for_each": self.for_each,
        }
        for name, body in bodies.items():
            if name == self.kind and body is None:
                raise ValueError(f"stage '{self.id}' is a {self.kind} stage and needs '{name}'")
            if name != self.kind and body is not None:
                raise ValueError(
                    f"stage '{self.id}' is a {self.kind} stage and must not carry '{name}'"
                )
        if self.after is not None and self.after_all is not None:
            raise ValueError(f"stage '{self.id}' sets both 'after' and 'after_all'")
        if self.after_all is not None and not self.after_all:
            raise ValueError(f"stage '{self.id}' has an empty 'after_all'")
        if isinstance(self.after, list) and not self.after:
            raise ValueError(f"stage '{self.id}' has an empty 'after'")
        for trigger in self.triggers():
            stage_id, _, outcome = trigger.rpartition(".")
            if not stage_id or not outcome:
                raise ValueError(
                    f"stage '{self.id}': '{trigger}' must look like '<stage>.<outcome>'"
                )
        if self.repeat is not None:
            when = self.repeat.when
            if when == "skipped":
                raise ValueError(
                    f"stage '{self.id}': repeat cannot fire on 'skipped' "
                    "(a skipped stage did not run)"
                )
            if when not in OUTCOMES[self.kind]:
                raise ValueError(
                    f"stage '{self.id}': repeat when '{when}' is not an outcome of a "
                    f"{self.kind} stage"
                )
            if self.repeat.back_to == self.id:
                raise ValueError(f"stage '{self.id}': repeat cannot go back to itself")
        return self

    def triggers(self) -> list[str]:
        """Every `<stage>.<outcome>` this stage waits for."""
        if self.after_all is not None:
            return list(self.after_all)
        if self.after is None:
            return []
        return [self.after] if isinstance(self.after, str) else list(self.after)

    def joins_all(self) -> bool:
        return self.after_all is not None


class FlowTrigger(BaseModel):
    model_config = ConfigDict(extra="forbid")

    event: str
    from_department_id: uuid.UUID


class FlowSpec(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str
    version: str
    trigger: FlowTrigger
    stages: list[Stage]

    @model_validator(mode="after")
    def _check_graph(self, info: ValidationInfo) -> FlowSpec:
        by_id: dict[str, Stage] = {}
        for stage in self.stages:
            if stage.id in by_id:
                raise ValueError(f"stage id '{stage.id}' is used twice")
            by_id[stage.id] = stage
        for stage in self.stages:
            for trigger in stage.triggers():
                ref, _, outcome = trigger.rpartition(".")
                if ref not in by_id:
                    raise ValueError(f"stage '{stage.id}' waits for unknown stage in '{trigger}'")
                if outcome not in OUTCOMES[by_id[ref].kind]:
                    raise ValueError(
                        f"stage '{stage.id}': '{trigger}' is not an outcome of a "
                        f"{by_id[ref].kind} stage"
                    )
        _reject_cycles(by_id)
        in_rounds = _check_repeats(by_id)
        publishing = bool((info.context or {}).get("publishing"))
        fields: dict[str, set[str]] = {}
        #: Agent stage -> its list result fields -> their item field names.
        lists: dict[str, dict[str, set[str]]] = {}
        for stage in self.stages:
            if stage.agent is not None:
                cols = _result_columns(stage.id, stage.agent.result_fields, allow_list=True)
                fields[stage.id] = {c.name for c in cols}
                lists[stage.id] = {
                    c.name: {f.name for f in c.item_fields} for c in cols if c.type == LIST_TYPE
                }
            elif stage.for_each is not None:
                # Its own result fields are the columns of its table; later
                # stages read the table and its counts.
                cols = _result_columns(stage.id, stage.for_each.result_fields, allow_list=False)
                if any(c.name.casefold() == TASK_COLUMN for c in cols):
                    raise ValueError(
                        f"stage '{stage.id}': result field '{TASK_COLUMN}' is reserved "
                        "(it holds each item's instruction); choose another name"
                    )
                fields[stage.id] = set(FOR_EACH_RESULT)
        for stage in self.stages:
            if publishing:
                _refuse_engine_paths(stage)
            item_fields: set[str] | None = None  # None: any field (start data)
            if stage.for_each is not None:
                item_fields = _check_items(stage, by_id, lists)
                _check_item_result_clash(stage, item_fields)
            for text in _stage_texts(stage):
                for path in template_paths(text):
                    if _is_item_path(path):
                        if stage.for_each is not None:
                            _check_item_path(stage, path, item_fields)
                        elif publishing:
                            # Checked at publish only: a stored version may
                            # use a start data key called `item`.
                            raise ValueError(
                                f"stage '{stage.id}': '{{{{{path}}}}}' -- only a for-each "
                                "stage's instruction can read the current item"
                            )
                        continue
                    if _is_repeat_path(path) and stage.id in in_rounds:
                        if publishing:
                            _check_repeat_path(stage.id, path)
                        continue
                    _check_template_path(stage.id, path, by_id, fields)
            # Conditions are checked when a flow is published, not when a
            # stored version loads: one stored before the check must still
            # run (the engine fails a stage whose condition it cannot read).
            if stage.condition is not None and publishing:
                _check_condition(stage.id, stage.condition, by_id, fields, lists)
        return self


def _result_columns(
    stage_id: str, raw: list[dict[str, Any]], *, allow_list: bool
) -> list[ResultColumn]:
    try:
        cols = parse_result_columns(raw, source_columns=[], allow_list=allow_list)
    except ResultColumnsInvalid as exc:
        raise ValueError(f"stage '{stage_id}': {exc}") from exc
    for col in cols:
        if any(ch in col.name for ch in ".{}"):
            raise ValueError(
                f"stage '{stage_id}': result field '{col.name}' must not contain '.', '{{' or '}}'"
            )
    return cols


def _runs_before(stage: Stage, by_id: dict[str, Stage]) -> set[str]:
    """Every stage that has ended before `stage` fires: the ones it waits
    for, theirs, and so on (the graph has no cycles by now)."""
    seen: set[str] = set()
    todo = [trigger.rpartition(".")[0] for trigger in stage.triggers()]
    while todo:
        ref = todo.pop()
        if ref in seen:
            continue
        seen.add(ref)
        todo.extend(trigger.rpartition(".")[0] for trigger in by_id[ref].triggers())
    return seen


def _successors(start: str, by_id: dict[str, Stage]) -> set[str]:
    """`start` and every stage that waits for it, directly or through others."""
    seen = {start}
    grew = True
    while grew:
        grew = False
        for stage in by_id.values():
            if stage.id not in seen and any(
                trigger.rpartition(".")[0] in seen for trigger in stage.triggers()
            ):
                seen.add(stage.id)
                grew = True
    return seen


def round_set(spec: FlowSpec, rule_stage: Stage) -> frozenset[str]:
    """The stages a repeat rule runs again: its `back_to` and every stage
    downstream of it (side listeners included). Empty without a rule."""
    if rule_stage.repeat is None:
        return frozenset()
    return frozenset(_successors(rule_stage.repeat.back_to, {s.id: s for s in spec.stages}))


def downstream_of(spec: FlowSpec, stage_id: str) -> frozenset[str]:
    """Every stage that waits for `stage_id`, directly or through others
    (`stage_id` itself not included)."""
    return frozenset(_successors(stage_id, {s.id: s for s in spec.stages}) - {stage_id})


def repeat_rule_of(spec: FlowSpec, stage_id: str) -> Stage | None:
    """The stage whose repeat rule has `stage_id` in its round set (round
    sets are disjoint, so there is at most one), or None."""
    for stage in spec.stages:
        if stage.repeat is not None and stage_id in round_set(spec, stage):
            return stage
    return None


def _check_repeats(by_id: dict[str, Stage]) -> set[str]:
    """Every repeat rule goes back to a stage that runs before its own, and
    no two rules' round sets overlap. Returns the stages inside a set."""
    owner: dict[str, str] = {}
    for stage in by_id.values():
        if stage.repeat is None:
            continue
        back_to = stage.repeat.back_to
        if back_to not in by_id:
            raise ValueError(f"stage '{stage.id}': repeat goes back to unknown stage '{back_to}'")
        if back_to not in _runs_before(stage, by_id):
            raise ValueError(
                f"stage '{stage.id}': repeat goes back to '{back_to}', but '{back_to}' "
                f"does not run before '{stage.id}' (it must be an earlier stage that "
                f"'{stage.id}' waits for, directly or through others)"
            )
        members = _successors(back_to, by_id)
        # Holds since back_to runs before the stage; kept as a guard.
        assert stage.id in members
        for member in sorted(members):
            if member in owner:
                raise ValueError(
                    f"stages '{owner[member]}' and '{stage.id}': their repeat rules overlap "
                    f"(both would run '{member}' again); repeat rules must not share stages"
                )
            owner[member] = stage.id
    return set(owner)


def instruction_limit(spec: FlowSpec, stage: Stage) -> int:
    """The longest rendered instruction `stage` may run with: more for an
    agent stage that runs after a for-each stage (one it waits for, directly
    or through the stages in between), so it can read the table; every other
    instruction, a for-each item's included, keeps the usual limit."""
    if stage.kind == "agent":
        by_id = {s.id: s for s in spec.stages}
        if any(by_id[ref].kind == "for_each" for ref in _runs_before(stage, by_id)):
            return MAX_INSTRUCTION_CHARS_AFTER_FOR_EACH
    return MAX_INSTRUCTION_CHARS


def _check_items(
    stage: Stage, by_id: dict[str, Stage], lists: dict[str, dict[str, set[str]]]
) -> set[str] | None:
    """A for-each stage's `items`: an earlier agent stage's list result, or a
    start data key. Returns the item fields its instruction may read (None:
    any, as start data has no declared shape)."""
    assert stage.for_each is not None
    items = stage.for_each.items
    where = f"stage '{stage.id}': items '{items}'"
    if _STAGE_ID.fullmatch(items) and items != "stages":
        return None
    parts = items.split(".")
    if len(parts) != 4 or parts[0] != "stages" or parts[2] != "result":
        raise ValueError(
            f"{where} must name an earlier agent stage's list result "
            "('stages.<stage>.result.<field>') or a start data key"
        )
    ref, field = parts[1], parts[3]
    if ref not in by_id:
        raise ValueError(f"{where} names unknown stage '{ref}'")
    if ref not in lists:
        raise ValueError(f"{where}: '{ref}' is not an agent stage")
    if ref not in _runs_before(stage, by_id):
        raise ValueError(
            f"{where}: stage '{ref}' does not run before '{stage.id}' "
            f"(let '{stage.id}' wait for it with 'after' or 'after_all')"
        )
    source = by_id[ref].agent
    assert source is not None  # `lists` holds agent stages only
    if field not in {str(c.get("name") or "").strip() for c in source.result_fields}:
        raise ValueError(f"{where} names stage '{ref}', which has no result field '{field}'")
    if field not in lists[ref]:
        raise ValueError(f"{where}: '{field}' is not a list result field")
    return lists[ref][field]


def _check_item_result_clash(stage: Stage, item_fields: set[str] | None) -> None:
    """Each item's fields become columns of the stage's table next to its
    result fields: they must not share a name. Start data declares no
    fields; its items are checked when the stage fires."""
    assert stage.for_each is not None
    if item_fields is None:
        return
    taken = {f.casefold() for f in item_fields}
    for field in stage.for_each.result_fields:
        name = str(field.get("name") or "").strip()
        if name.casefold() in taken:
            raise ValueError(
                f"stage '{stage.id}': result field '{name}' is also a field of the items of "
                f"'{stage.for_each.items}'; choose another name"
            )


def _refuse_engine_paths(stage: Stage) -> None:
    """No stage reads an engine-owned `__` key (a repeat's reason, the run's
    history, the starter's role): not in its texts, its condition, its
    for-each items or its handoff's payload map. Checked at publish; the
    engine reads them as nothing anyway (`flow_context.read_path`)."""
    found: list[str] = []
    for text in _stage_texts(stage):
        found += [f"'{{{{{path}}}}}'" for path in template_paths(text) if is_engine_path(path)]
    if stage.condition is not None:
        path = stage.condition.split(maxsplit=1)[0] if stage.condition.strip() else ""
        if is_engine_path(path):
            found.append(f"condition '{stage.condition}'")
    if stage.for_each is not None and is_engine_path(stage.for_each.items):
        found.append(f"items '{stage.for_each.items}'")
    if stage.handoff is not None:
        found += [
            f"payload_map '{key}: {path}'"
            for key, path in stage.handoff.payload_map.items()
            if is_engine_path(path)
        ]
    if found:
        raise ValueError(
            f"stage '{stage.id}': {found[0]} reads a key the flow engine keeps for itself "
            "(names starting with '__'); use start data or a stage result"
        )


def _is_item_path(path: str) -> bool:
    return path == ITEM or path.startswith(ITEM + ".")


def _is_repeat_path(path: str) -> bool:
    return path == REPEAT or path.startswith(REPEAT + ".")


def _check_repeat_path(stage_id: str, path: str) -> None:
    """Inside a round set `repeat.` is the stage's repeat, not start data."""
    field = path.partition(".")[2]
    if field not in REPEAT_FIELDS:
        raise ValueError(
            f"stage '{stage_id}': '{{{{{path}}}}}' -- a stage that can repeat reads "
            "'{{repeat.reason}}', '{{repeat.round}}' or '{{repeat.previous}}'"
        )


def _check_item_path(stage: Stage, path: str, item_fields: set[str] | None) -> None:
    """`{{item}}` (a list of texts) or `{{item.<field>}}`; a list result
    declares its item fields, start data does not."""
    assert stage.for_each is not None
    shown = f"'{{{{{path}}}}}'"
    parts = path.split(".")
    if len(parts) > 2 or (len(parts) == 2 and not parts[1]):
        raise ValueError(
            f"stage '{stage.id}': {shown} must look like '{{{{item}}}}' or '{{{{item.<field>}}}}'"
        )
    if item_fields is None:
        return
    source = stage.for_each.items
    if len(parts) == 1:
        raise ValueError(
            f"stage '{stage.id}': {shown}: the items of '{source}' have fields; "
            "use '{{item.<field>}}'"
        )
    if parts[1] not in item_fields:
        raise ValueError(
            f"stage '{stage.id}': {shown} names no item field of '{source}' "
            f"(it has {', '.join(sorted(item_fields))})"
        )


def _reject_cycles(by_id: dict[str, Stage]) -> None:
    done: set[str] = set()

    def visit(stage_id: str, path: list[str]) -> None:
        if stage_id in done:
            return
        if stage_id in path:
            cycle = [*path[path.index(stage_id) :], stage_id]
            raise ValueError("stages form a cycle: " + " -> ".join(cycle))
        for trigger in by_id[stage_id].triggers():
            visit(trigger.rpartition(".")[0], [*path, stage_id])
        done.add(stage_id)

    for stage_id in by_id:
        visit(stage_id, [])


def _stage_texts(stage: Stage) -> list[str]:
    if stage.agent is not None:
        return [stage.agent.instruction]
    if stage.for_each is not None:
        return [stage.for_each.instruction]
    if stage.approval is not None:
        return [stage.approval.title, stage.approval.detail]
    return []


def _check_template_path(
    stage_id: str,
    path: str,
    by_id: dict[str, Stage],
    fields: dict[str, set[str]],
    *,
    where: str | None = None,
    form: str = "'{{stages.<stage>.result.<field>}}'",
) -> None:
    """A `stages.` path must name an agent stage's result field. `where` is
    how the message shows the path (a placeholder by default)."""
    if not path.startswith("stages."):
        return  # start data is free-form
    shown = where if where is not None else f"'{{{{{path}}}}}'"
    parts = path.split(".")
    if len(parts) != 4 or parts[2] != "result":
        raise ValueError(f"stage '{stage_id}': {shown} must look like {form}")
    ref, field = parts[1], parts[3]
    if ref not in by_id:
        raise ValueError(f"stage '{stage_id}': {shown} names unknown stage '{ref}'")
    if ref not in fields:
        raise ValueError(
            f"stage '{stage_id}': {shown} names '{ref}', not an agent stage or a for-each stage"
        )
    if field not in fields[ref]:
        raise ValueError(
            f"stage '{stage_id}': {shown} names stage '{ref}', which has no result field '{field}'"
        )


def _is_literal(raw: str) -> bool:
    """A number, a quoted text, or a single bare word (compared as text)."""
    try:
        float(raw)
        return True
    except ValueError:
        pass
    if len(raw) >= 2 and raw[0] == raw[-1] and raw[0] in "'\"":
        return raw[0] not in raw[1:-1]
    return not raw.startswith("$") and not any(ch in raw for ch in " \t'\"")


def condition_form_refusal(condition: str) -> str | None:
    """Why `condition` is not of the form a stage condition takes
    (`<$.path> <operator> <literal>`), judged without a spec: for a condition
    on a finished run's context (`collab.flow_finished`). None when it is."""
    parts = condition.split(maxsplit=2)
    if len(parts) != 3:
        return f"a condition must look like {CONDITION_FORM}"
    path, op, raw = parts
    if op not in CONDITION_OPS:
        return f"unknown operator '{op}'; use one of {', '.join(CONDITION_OPS)}"
    if not path.startswith("$.") or len(path) == 2:
        return "the path must start with '$.'"
    if any(part.startswith("__") for part in path[2:].split(".")):
        return "the path may not read an engine key ('__...')"
    if not _is_literal(raw):
        return (
            "the value must be a literal (a number, a quoted text or a single word), "
            "not a path or several words"
        )
    return None


def _check_condition(
    stage_id: str,
    condition: str,
    by_id: dict[str, Stage],
    fields: dict[str, set[str]],
    lists: dict[str, dict[str, set[str]]],
) -> None:
    """A condition is `<path> <operator> <literal>`, its path starts with
    `$.`, and a stage result it reads exists: anything else would only fail
    once the run reaches the stage."""
    where = f"condition '{condition}'"
    parts = condition.split(maxsplit=2)
    if len(parts) != 3:
        raise ValueError(f"stage '{stage_id}': {where} must look like {CONDITION_FORM}")
    path, op, raw = parts
    if op not in CONDITION_OPS:
        raise ValueError(
            f"stage '{stage_id}': {where} uses an unknown operator '{op}'; "
            f"use one of {', '.join(CONDITION_OPS)}"
        )
    if not path.startswith("$.") or len(path) == 2:
        raise ValueError(f"stage '{stage_id}': {where}: the path must start with '$.'")
    if not _is_literal(raw):
        raise ValueError(
            f"stage '{stage_id}': {where}: the value must be a literal "
            "(a number, a quoted text or a single word), not a path or several words"
        )
    parts = path[2:].split(".")
    if (
        len(parts) == 4
        and parts[0] == "stages"
        and parts[1] in by_id
        and by_id[parts[1]].kind == "for_each"
        and parts[3] not in FOR_EACH_COUNTS
    ):
        raise ValueError(
            f"stage '{stage_id}': {where}: a condition can read only done, failed or total "
            f"of for-each stage '{parts[1]}'"
        )
    if len(parts) == 4 and parts[0] == "stages" and parts[3] in lists.get(parts[1], {}):
        raise ValueError(
            f"stage '{stage_id}': {where}: '{parts[3]}' is a list; a condition can compare "
            "only a text, a number, a yes/no or a date"
        )
    _check_template_path(
        stage_id,
        path[2:],
        by_id,
        fields,
        where=where,
        form="'$.stages.<stage>.result.<field>'",
    )


def template_paths(template: str) -> list[str]:
    """Every `{{path}}` placeholder in a template, whitespace trimmed."""
    return [match.group(1).strip() for match in PLACEHOLDER.finditer(template)]


def parse_flow_spec(data: dict[str, object], *, publishing: bool = False) -> FlowSpec:
    """Validate a flow spec. `publishing` adds the checks only a new version
    must pass (its conditions); a stored version is loaded without them."""
    try:
        return FlowSpec.model_validate(data, context={"publishing": publishing})
    except ValidationError as exc:
        raise FlowSpecError(str(exc)) from exc

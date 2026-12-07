"""Declarative flow spec (validated). A flow orchestrates cross-department
handoffs across stages; it executes no work itself (§14a.4). Since v2 a stage
may also run an agent or ask a department for approval, and later stages can
read the result of earlier ones."""

from __future__ import annotations

import re
import uuid
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from oc8.batches.template import PLACEHOLDER, ResultColumnsInvalid, parse_result_columns

_STAGE_ID = re.compile(r"[A-Za-z0-9_-]+")


class FlowSpecError(ValueError):
    """A flow spec failed validation."""


#: What a stage can end as, per kind. `skipped` is valid for every kind.
OUTCOMES: dict[str, frozenset[str]] = {
    "handoff": frozenset({"completed", "rejected", "skipped"}),
    "agent": frozenset({"completed", "failed", "skipped"}),
    "approval": frozenset({"approved", "rejected", "skipped"}),
}


class StageAgent(BaseModel):
    model_config = ConfigDict(extra="forbid")

    agent_id: uuid.UUID
    instruction: str
    result_fields: list[dict[str, Any]]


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


class Stage(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str
    kind: Literal["handoff", "agent", "approval"] = "handoff"
    handoff: StageHandoff | None = None
    agent: StageAgent | None = None
    approval: StageApproval | None = None
    after: str | list[str] | None = None  # any of, e.g. "kickoff.completed"
    after_all: list[str] | None = None  # all of
    condition: str | None = None  # e.g. "$.budget_eur > 0"

    @model_validator(mode="after")
    def _check_shape(self) -> Stage:
        if not _STAGE_ID.fullmatch(self.id):
            raise ValueError(
                f"stage id '{self.id}' may only use letters, digits, '_' and '-' "
                "(it is referenced as 'stages.<id>')"
            )
        bodies = {"handoff": self.handoff, "agent": self.agent, "approval": self.approval}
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
    def _check_graph(self) -> FlowSpec:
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
        fields: dict[str, set[str]] = {}
        for stage in self.stages:
            if stage.agent is not None:
                try:
                    cols = parse_result_columns(stage.agent.result_fields, source_columns=[])
                except ResultColumnsInvalid as exc:
                    raise ValueError(f"stage '{stage.id}': {exc}") from exc
                for col in cols:
                    if any(ch in col.name for ch in ".{}"):
                        raise ValueError(
                            f"stage '{stage.id}': result field '{col.name}' must not "
                            "contain '.', '{' or '}'"
                        )
                fields[stage.id] = {c.name for c in cols}
        for stage in self.stages:
            for text in _stage_texts(stage):
                for path in template_paths(text):
                    _check_template_path(stage.id, path, by_id, fields)
        return self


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
    if stage.approval is not None:
        return [stage.approval.title, stage.approval.detail]
    return []


def _check_template_path(
    stage_id: str, path: str, by_id: dict[str, Stage], fields: dict[str, set[str]]
) -> None:
    if not path.startswith("stages."):
        return  # start data is free-form
    parts = path.split(".")
    if len(parts) != 4 or parts[2] != "result":
        raise ValueError(
            f"stage '{stage_id}': '{{{{{path}}}}}' must look like "
            "'{{stages.<stage>.result.<field>}}'"
        )
    ref, field = parts[1], parts[3]
    if ref not in by_id:
        raise ValueError(f"stage '{stage_id}': '{{{{{path}}}}}' names unknown stage '{ref}'")
    if ref not in fields:
        raise ValueError(f"stage '{stage_id}': '{{{{{path}}}}}' names '{ref}', not an agent stage")
    if field not in fields[ref]:
        raise ValueError(f"stage '{stage_id}': stage '{ref}' has no result field '{field}'")


def template_paths(template: str) -> list[str]:
    """Every `{{path}}` placeholder in a template, whitespace trimmed."""
    return [match.group(1).strip() for match in PLACEHOLDER.finditer(template)]


def parse_flow_spec(data: dict[str, object]) -> FlowSpec:
    try:
        return FlowSpec.model_validate(data)
    except ValidationError as exc:
        raise FlowSpecError(str(exc)) from exc

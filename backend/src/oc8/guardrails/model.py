"""The per-agent rule model ("Was darf er?").

An agent's `guardrails` JSON is a `GuardrailSet`: a basic setting plus
rules. A rule scopes to a connection, a single tool or a kind of action and
says `auto`, `approval` or `never` -- unconditionally, under conditions on
the call's fields, or as a usage limit.

Two parsing modes. `strict=True` is for writes: anything invalid raises
`ValueError`, and a Stage 2 slot (`scope.own_action`, `field.check_path`)
raises `StageNotAvailable`. `strict=False` is for reading what is stored and
never raises: a set that does not validate comes back empty, `vorsichtig`
and `broken=True`, so it fails closed; Stage 2 slots are kept, and the
evaluator treats such a rule as doubt.

`rule_hash` covers only what a rule DOES, so editing its text or accepting
it does not invalidate a check status keyed by it.
"""

from __future__ import annotations

import hashlib
import json
import logging
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

logger = logging.getLogger(__name__)

State = Literal["auto", "approval", "never"]
BasicSetting = Literal["vorsichtig", "ausgewogen", "selbststaendig"]
ActionKind = Literal["read", "change", "write", "outward", "delete"]
FieldType = Literal["number", "text", "choice", "date", "boolean"]
Op = Literal[
    "gt",
    "gte",
    "lt",
    "lte",
    "between",
    "eq",
    "neq",
    "ends_with",
    "contains",
    "one_of",
    "not_one_of",
    "before",
    "after",
    "within_days",
]
RuleCheck = Literal["pending", "checkable", "uncheckable"]

#: Which comparisons a condition may use on a field of each type.
OPS_BY_TYPE: dict[FieldType, frozenset[Op]] = {
    "number": frozenset({"gt", "gte", "lt", "lte", "between", "eq", "neq"}),
    "text": frozenset({"eq", "neq", "ends_with", "contains", "one_of", "not_one_of"}),
    "choice": frozenset({"eq", "neq", "one_of", "not_one_of"}),
    "date": frozenset({"before", "after", "between", "within_days"}),
    "boolean": frozenset({"eq", "neq"}),
}

#: Strictness order: when rules disagree, the higher rank is stricter.
STATE_RANK: dict[State, int] = {"auto": 0, "approval": 1, "never": 2}

_LIST_OPS: frozenset[Op] = frozenset({"one_of", "not_one_of"})


class StageNotAvailable(ValueError):
    """A rule uses a slot reserved for Stage 2 (`scope.own_action`,
    `field.check_path`). Refused on write; kept when read back."""


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class FieldRef(_Strict):
    """Where a condition's value comes from: a tool argument (`path`), a
    value a capa extracts (`key`) or, in Stage 2, a looked-up record
    (`check_path`)."""

    source: Literal["arg", "capa", "record"]
    path: str | None = None
    key: str | None = None
    check_path: dict[str, Any] | None = None


class RuleCondition(_Strict):
    field: FieldRef
    type: FieldType
    op: Op
    value: Any
    #: The state when the condition matches; None inherits the rule's state.
    then: State | None = None

    @model_validator(mode="after")
    def _op_fits_type(self) -> RuleCondition:
        if self.op not in OPS_BY_TYPE[self.type]:
            raise ValueError(f"op {self.op!r} is not allowed for a {self.type} field")
        if self.op == "between" and not (isinstance(self.value, list) and len(self.value) == 2):
            raise ValueError("between needs a value of exactly two bounds")
        if self.op in _LIST_OPS and not isinstance(self.value, list):
            raise ValueError(f"{self.op} needs a list value")
        return self


class RuleLimit(_Strict):
    max: int = Field(ge=0)
    per: Literal["day", "hour"]
    #: The tools that share the count; None means every tool in scope.
    tools: list[str] | None = None


class RuleScope(_Strict):
    connection: str | None = None
    tool: str | None = None
    kind: ActionKind | None = None
    #: Tools of the connection the rule leaves out; only for a whole-connection scope.
    except_tools: list[str] = Field(default_factory=list)
    #: Stage 2: an action the agent defines itself.
    own_action: str | None = None

    @model_validator(mode="after")
    def _shape(self) -> RuleScope:
        if self.tool is not None and self.connection is None:
            raise ValueError("a tool scope needs its connection")
        if self.except_tools and self.tool is not None:
            raise ValueError("except_tools only applies to a scope wider than one tool")
        return self


class GuardrailRule(_Strict):
    id: str
    scope: RuleScope
    #: The base state; None inherits from the wider scope (conditions or a
    #: limit must then say something).
    state: State | None
    conditions: list[RuleCondition] = Field(default_factory=list)
    limit: RuleLimit | None = None
    text: str | None = None
    understood_as: str | None = None
    accepted: bool = False
    origin: Literal["user", "copilot", "migrated", "approval_card"] = "user"
    risk_acknowledged: bool = False
    yields_to_conditions: bool = False

    @model_validator(mode="after")
    def _says_something(self) -> GuardrailRule:
        if self.state is None and not self.conditions and self.limit is None:
            raise ValueError("a rule without a state needs conditions or a limit")
        return self


class GuardrailSet(_Strict):
    schema_version: Literal[1] = 1
    basic: BasicSetting = "ausgewogen"
    rules: list[GuardrailRule] = Field(default_factory=list)
    #: Set only by lenient parsing of a stored set that did not validate.
    broken: bool = False


@dataclass(frozen=True)
class RuleStatus:
    """The check status of one rule version (`agent_guardrail_rule_status`)."""

    rule_hash: str
    check: RuleCheck
    detail: Mapping[str, Any]


_BROKEN_LOGGED: set[str] = set()


def _log_broken_once(raw: Any, error: Exception) -> None:
    sig = repr(raw)
    if sig in _BROKEN_LOGGED:
        return
    if len(_BROKEN_LOGGED) < 1000:
        _BROKEN_LOGGED.add(sig)
    logger.warning(
        "a stored guardrail set is malformed (%s): %r; it fails closed until it is fixed",
        error,
        raw,
    )


def _stage2_slots(parsed: GuardrailSet) -> list[str]:
    found: list[str] = []
    for rule in parsed.rules:
        if rule.scope.own_action is not None:
            found.append(f"rule {rule.id}: scope.own_action")
        for cond in rule.conditions:
            if cond.field.check_path is not None:
                found.append(f"rule {rule.id}: field.check_path")
    return found


def parse_guardrails(raw: Mapping[str, Any] | None, *, strict: bool) -> GuardrailSet:
    """Validate a stored or submitted guardrail set; see the module docstring
    for what `strict` changes. `None` and `{}` are the default set."""
    if raw is None:
        return GuardrailSet()
    try:
        if not isinstance(raw, Mapping):
            raise ValueError("a guardrail set is an object")
        parsed = GuardrailSet.model_validate(dict(raw))
        if parsed.broken:
            raise ValueError("broken is not a stored property")
    except (ValidationError, ValueError) as exc:
        if strict:
            raise
        _log_broken_once(raw, exc)
        return GuardrailSet(basic="vorsichtig", broken=True)
    if strict:
        reserved = _stage2_slots(parsed)
        if reserved:
            raise StageNotAvailable("not available yet: " + ", ".join(reserved))
    return parsed


def rule_hash(rule: GuardrailRule) -> str:
    """sha256 hex over what the rule does: scope, state, conditions, limit and
    the two behaviour flags. Text, interpretation, acceptance, origin and id
    are left out."""
    body = rule.model_dump(
        mode="json",
        include={
            "scope",
            "state",
            "conditions",
            "limit",
            "risk_acknowledged",
            "yields_to_conditions",
        },
    )
    canonical = json.dumps(body, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode()).hexdigest()

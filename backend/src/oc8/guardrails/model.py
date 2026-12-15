"""The per-agent rule model ("Was darf er?").

An agent's `guardrails` JSON is a `GuardrailSet`: a basic setting plus
rules. A rule scopes to a connection, a single tool or a kind of action and
says `auto`, `approval` or `never` -- unconditionally, under conditions on
the call's fields, or as a usage limit.

A condition's field is a tool argument (`arg`), a value a capa extracts
(`capa`) or a field of a record the call acts on (`record`), looked up
before the call along the rule's stored `CheckPath`: which read tool, which
arguments taken from the call, and which field of the response to compare.
The check path is fixed when the rule is set up and is part of the rule
hash, so editing it is a new rule version that must be tested again.

A condition's field may also be every recipient of the call (`recipients`,
read by `recipients.recipient_read`), with no path, key or check path. That
source and the op `all_in_domains` only ever appear together: its value is
a list of 1 to `MAX_DOMAINS` distinct canonical domains
(`recipients.canonical_domain`: lowercase, no `@`, no trailing dot). It is
not a rule-form op (`UI_OPS_BY_TYPE`). A release that predates it does not
know the source or the op, so lenient parsing there drops such a rule and
marks the set `broken`: every call then needs approval, never less.

An own action (`OwnAction`, in `GuardrailSet.own_actions`) is one exact call
signature on a generic tool: a connection, a tool and the argument values a
call must carry. Its id is derived from that signature (`own_action_id`), so
an id names exactly one signature and editing the signature makes a new id:
a rule on the old id no longer names an own action of the set
(`own_action_problems`), and nothing that was granted for one signature
carries over to another. A rule scoped to an own action (`scope.own_action`)
names the own action's connection and tool too.

Two parsing modes. `strict=True` is for writes: anything invalid raises
`ValueError` -- including a field locator or a value that does not fit its
source, op and type. That a rule's own action exists in the set is checked
on save (`guardrails.validate`), not here.

`strict=False` is for reading what is stored and never raises. Rules are
validated one at a time, so an invalid rule never loosens the others: every
rule that validates is kept, an invalid rule that says `never` anywhere is
kept as an unconditional `never` on its scope (when the scope itself is
valid), any other invalid rule is dropped, and the set is marked
`broken=True`. Only an invalid envelope (`rules` not a list, an unknown
`basic` or `schema_version`, an unknown key) fails the whole set: it comes
back empty, `vorsichtig` and `broken`, so every `never` rule is lost and
degrades to approval. Own actions are validated one at a time like rules:
an invalid one, or a later duplicate id, is dropped and the set marked
`broken`; the rules, `never` included, are kept, and a rule naming a
dropped own action dangles. Locator/value mismatches and a rule naming an
own action the set lacks are kept; the evaluator treats such a rule as
doubt.

Rollback caveat: 0.62 does not know `own_actions`, so to it the key is an
unknown envelope key and a set that has own actions fails as a whole there
(`never` degrades to approval). A dump leaves the key out when there are
none, so a set without own actions reads on 0.62 as before.

`rule_hash` covers only what a rule DOES, so editing its text or accepting
it does not invalidate a check status keyed by it.

A text-only rule (`is_text_only`: only `text`, no state, conditions or
limit) is what a person typed before it was understood. It is valid, never
in effect, and its hash covers its text: what the interpreter proposed
(`agent_guardrail_rule_status.interpretation`) is for that text.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import logging
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Annotated, Any, Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    SerializerFunctionWrapHandler,
    ValidationError,
    model_serializer,
    model_validator,
)

from oc8.guardrails.recipients import MAX_DOMAINS, canonical_domain

logger = logging.getLogger(__name__)

#: An entity a person names (the rule editor's picker, a retest's): a
#: technical name such as `account.move` (`record_source.usable_entity`).
ENTITY_PATTERN = re.compile(r"^[A-Za-z_][A-Za-z0-9_.]{0,63}$")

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
    "all_in_domains",
]
RuleCheck = Literal["pending", "checkable", "uncheckable"]

#: Which comparisons a condition may use on a field of each type.
OPS_BY_TYPE: dict[FieldType, frozenset[Op]] = {
    "number": frozenset({"gt", "gte", "lt", "lte", "between", "eq", "neq"}),
    "text": frozenset(
        {"eq", "neq", "ends_with", "contains", "one_of", "not_one_of", "all_in_domains"}
    ),
    "choice": frozenset({"eq", "neq", "one_of", "not_one_of"}),
    "date": frozenset({"before", "after", "between", "within_days"}),
    "boolean": frozenset({"eq", "neq"}),
}

#: The comparisons the spec offers in the rule form ("über, unter, zwischen",
#: "ist, endet auf, enthält", "ist einer von", "vor, nach, innerhalb von …
#: Tagen"). The spec has no boolean row; "ist" is the one comparison a yes/no
#: field needs. `OPS_BY_TYPE` is the superset the parser and the legacy
#: migration accept.
UI_OPS_BY_TYPE: dict[FieldType, frozenset[Op]] = {
    "number": frozenset({"gt", "lt", "between"}),
    "text": frozenset({"eq", "ends_with", "contains"}),
    "choice": frozenset({"one_of"}),
    "date": frozenset({"before", "after", "within_days"}),
    "boolean": frozenset({"eq"}),
}

#: Strictness order: when rules disagree, the higher rank is stricter.
STATE_RANK: dict[State, int] = {"auto": 0, "approval": 1, "never": 2}

_LIST_OPS: frozenset[Op] = frozenset({"one_of", "not_one_of", "all_in_domains"})


#: A JSON scalar: what an own action's match and a check path's call guard
#: compare against, exactly and type-strict.
type JsonScalar = str | int | float | bool

#: A name, path or key that must not be empty.
NonEmpty = Annotated[str, Field(min_length=1)]


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class CheckPath(_Strict):
    """How to look up a record field for a call, fixed at setup: call
    `read_tool` with arguments taken from the call (`from_call`, read
    argument -> dotted path in the call's arguments) plus `fixed` ones, but
    only when the call carries the `call_guard` values; check that the
    response's `response_id` is the id the call named (`id_arg`); compare
    `field`."""

    read_tool: NonEmpty
    from_call: dict[NonEmpty, NonEmpty] = Field(min_length=1)
    #: The `from_call` key whose value is the record id.
    id_arg: NonEmpty
    fixed: dict[NonEmpty, Any] = Field(default_factory=dict)
    call_guard: dict[NonEmpty, JsonScalar] = Field(default_factory=dict)
    response_id: NonEmpty
    field: NonEmpty

    @model_validator(mode="after")
    def _arguments(self) -> CheckPath:
        if self.id_arg not in self.from_call:
            raise ValueError(f"id_arg {self.id_arg!r} is not an argument taken from the call")
        both = sorted(set(self.from_call) & set(self.fixed))
        if both:
            raise ValueError(f"read arguments both taken from the call and fixed: {both}")
        return self


class FieldRef(_Strict):
    """Where a condition's value comes from: a tool argument (`path`), a
    value a capa extracts (`key`), a looked-up record (`check_path`) or
    every recipient of the call (`recipients`, nothing else)."""

    source: Literal["arg", "capa", "record", "recipients"]
    path: str | None = None
    key: str | None = None
    check_path: CheckPath | None = None

    @model_validator(mode="after")
    def _record_has_check_path(self) -> FieldRef:
        if (self.source == "record") != (self.check_path is not None):
            raise ValueError("a record field, and only a record field, has a check path")
        if self.source == "record" and (self.path is not None or self.key is not None):
            raise ValueError("a record field has no path or key")
        if self.source == "recipients" and (self.path is not None or self.key is not None):
            raise ValueError("a recipients field has no path or key")
        return self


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
        if (self.field.source == "recipients") != (self.op == "all_in_domains"):
            raise ValueError("a recipients field, and only it, compares with all_in_domains")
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
    #: An own action of the set (its id); the scope names its connection and tool.
    own_action: str | None = None

    @model_validator(mode="after")
    def _shape(self) -> RuleScope:
        if self.tool is not None and self.connection is None:
            raise ValueError("a tool scope needs its connection")
        if self.except_tools and self.tool is not None:
            raise ValueError("except_tools only applies to a scope wider than one tool")
        if self.except_tools and self.connection is None:
            raise ValueError("except_tools needs the connection its tools belong to")
        if self.own_action is not None:
            if self.connection is None or self.tool is None:
                raise ValueError("an own-action scope names its connection and tool")
            if self.kind is not None or self.except_tools:
                raise ValueError("an own-action scope has no kind or except_tools")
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
    origin: Literal["user", "copilot", "migrated", "approval_card", "learned"] = "user"
    risk_acknowledged: bool = False
    yields_to_conditions: bool = False

    @model_validator(mode="after")
    def _says_something(self) -> GuardrailRule:
        if is_text_only(self) and not (self.text or "").strip():
            raise ValueError("a rule without a state needs conditions, a limit or its text")
        return self


def is_text_only(rule: GuardrailRule) -> bool:
    """Only the person's words so far: no state, conditions or limit."""
    return rule.state is None and not rule.conditions and rule.limit is None


def own_action_id(connection: str, tool: str, match: Mapping[str, JsonScalar]) -> str:
    """The id an own action's signature pins: `oa_` and 24 hex digits of a
    sha256 over the canonical JSON of connection, tool and match. Key order
    does not matter; value types do (`7` and `"7"` differ)."""
    canonical = json.dumps(
        {"connection": connection, "tool": tool, "match": dict(match)},
        sort_keys=True,
        separators=(",", ":"),
    )
    return "oa_" + hashlib.sha256(canonical.encode()).hexdigest()[:24]


def overlapping_paths(match: Mapping[str, Any]) -> tuple[str, str] | None:
    """Two match paths of which one lies under the other (`a` and `a.b`),
    or None."""
    for path in sorted(match):
        for other in match:
            if other.startswith(path + "."):
                return path, other
    return None


class OwnAction(_Strict):
    """An action the person defines on a generic tool: exactly the calls of
    `tool` on `connection` whose arguments carry every `match` value (dotted
    path -> JSON scalar). `id` is `own_action_id` of that signature."""

    id: NonEmpty
    label: str = Field(min_length=1, max_length=120)
    connection: NonEmpty
    tool: NonEmpty
    match: dict[NonEmpty, JsonScalar] = Field(min_length=1)

    @model_validator(mode="after")
    def _paths_do_not_overlap(self) -> OwnAction:
        """No call carries a scalar at `a` and also anything under `a.`, so
        such a signature could never match."""
        if overlapping_paths(self.match):
            raise ValueError("own action match paths overlap")
        return self

    @model_validator(mode="after")
    def _id_pins_signature(self) -> OwnAction:
        if self.id != own_action_id(self.connection, self.tool, self.match):
            raise ValueError(f"own action id {self.id!r} does not match its signature")
        return self


class GuardrailSet(_Strict):
    schema_version: Literal[1] = 1
    basic: BasicSetting = "ausgewogen"
    rules: list[GuardrailRule] = Field(default_factory=list)
    own_actions: list[OwnAction] = Field(default_factory=list)
    #: Set only by lenient parsing of a stored set that did not validate.
    broken: bool = False

    @model_validator(mode="after")
    def _own_action_ids_unique(self) -> GuardrailSet:
        ids = [a.id for a in self.own_actions]
        if len(ids) != len(set(ids)):
            raise ValueError("own action ids are unique")
        return self

    @model_serializer(mode="wrap")
    def _omit_no_own_actions(self, handler: SerializerFunctionWrapHandler) -> dict[str, Any]:
        """`own_actions` only when there are some, in every dump: a set
        without own actions is stored byte for byte as before Stage 2 (and
        stays readable by 0.62, whose envelope forbids unknown keys)."""
        out: dict[str, Any] = handler(self)
        if not self.own_actions:
            out.pop("own_actions", None)
        return out


def own_action_problems(gs: GuardrailSet) -> list[str]:
    """Rules whose `scope.own_action` names no own action of `gs`, or whose
    connection or tool differ from that own action's; refused on save."""
    by_id = {a.id: a for a in gs.own_actions}
    found: list[str] = []
    for rule in gs.rules:
        ref = rule.scope.own_action
        if ref is None:
            continue
        action = by_id.get(ref)
        if action is None:
            found.append(f"rule {rule.id}: no own action {ref!r}")
        elif (rule.scope.connection, rule.scope.tool) != (action.connection, action.tool):
            found.append(f"rule {rule.id}: scope differs from own action {ref!r}")
    return found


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


def _is_number(value: Any) -> bool:
    return isinstance(value, int | float) and not isinstance(value, bool)


def _is_date(value: Any) -> bool:
    if not isinstance(value, str):
        return False
    try:
        dt.datetime.fromisoformat(value)
    except ValueError:
        return False
    return True


def _is_scalar_choice(value: Any) -> bool:
    return isinstance(value, str) or _is_number(value)


def _is_text(value: Any) -> bool:
    return isinstance(value, str)


def _is_bool(value: Any) -> bool:
    return isinstance(value, bool)


#: What one comparison value must look like, per field type.
_SCALAR_FITS: dict[FieldType, Callable[[Any], bool]] = {
    "number": _is_number,
    "text": _is_text,
    "choice": _is_scalar_choice,
    "date": _is_date,
    "boolean": _is_bool,
}


def is_domain_set(value: Any) -> bool:
    """Whether `value` is an `all_in_domains` value: a list of 1 to
    `MAX_DOMAINS` distinct strings, each already its `canonical_domain`."""
    if not isinstance(value, list) or not 0 < len(value) <= MAX_DOMAINS:
        return False
    if not all(isinstance(v, str) and canonical_domain(v) == v for v in value):
        return False
    return len(set(value)) == len(value)


def _value_fits(cond: RuleCondition) -> bool:
    if cond.op == "all_in_domains":
        return is_domain_set(cond.value)
    if cond.op == "within_days":
        return isinstance(cond.value, int) and not isinstance(cond.value, bool) and cond.value >= 0
    fits = _SCALAR_FITS[cond.type]
    if cond.op in _LIST_OPS or cond.op == "between":
        return isinstance(cond.value, list) and all(fits(v) for v in cond.value)
    return fits(cond.value)


def rule_misfits(rule: GuardrailRule) -> list[str]:
    """One rule's locators and values that do not fit; refused on write
    only. A rule migration 0164 wrote as always doubt has one."""
    found: list[str] = []
    for i, cond in enumerate(rule.conditions):
        ref = cond.field
        if ref.source == "arg" and not ref.path:
            found.append(f"rule {rule.id} condition {i}: an arg field needs a path")
        if ref.source == "capa" and not ref.key:
            found.append(f"rule {rule.id} condition {i}: a capa field needs a key")
        if not _value_fits(cond):
            found.append(
                f"rule {rule.id} condition {i}: {cond.value!r} does not fit "
                f"{cond.op} on a {cond.type} field"
            )
    return found


def _misfits(parsed: GuardrailSet) -> list[str]:
    """Locators and values that do not fit; refused on write only."""
    return [problem for rule in parsed.rules for problem in rule_misfits(rule)]


def _says_never(item: Mapping[str, Any]) -> bool:
    if item.get("state") == "never":
        return True
    conditions = item.get("conditions")
    return isinstance(conditions, list) and any(
        isinstance(c, Mapping) and c.get("then") == "never" for c in conditions
    )


def _salvage(item: Any, index: int) -> GuardrailRule | None:
    """An invalid stored rule that says `never` anywhere, as an
    unconditional `never` on its scope; None when it cannot be kept."""
    if not isinstance(item, Mapping) or not _says_never(item):
        return None
    try:
        scope = RuleScope.model_validate(item.get("scope"))
    except ValidationError:
        return None
    rule_id = item.get("id")
    return GuardrailRule(
        id=rule_id if isinstance(rule_id, str) else f"invalid-{index}",
        scope=scope,
        state="never",
    )


def _own_actions_lenient(raw: Any) -> tuple[list[OwnAction], bool]:
    """The stored own actions that validate, first of each id, and whether
    any was dropped. A rule on a dropped one dangles (doubt)."""
    if not isinstance(raw, list):
        _log_broken_once(raw, ValueError("own_actions is a list"))
        return [], True
    kept: list[OwnAction] = []
    seen: set[str] = set()
    broken = False
    for item in raw:
        try:
            action = OwnAction.model_validate(item)
        except ValidationError as exc:
            broken = True
            _log_broken_once(item, exc)
            continue
        if action.id in seen:
            broken = True
            _log_broken_once(item, ValueError(f"duplicate own action id {action.id!r}"))
            continue
        seen.add(action.id)
        kept.append(action)
    return kept, broken


def _parse_lenient(raw: Any) -> GuardrailSet:
    if not isinstance(raw, Mapping):
        _log_broken_once(raw, ValueError("a guardrail set is an object"))
        return GuardrailSet(basic="vorsichtig", broken=True)
    envelope = {k: v for k, v in raw.items() if k not in ("rules", "own_actions")}
    items = raw.get("rules", [])
    try:
        if not isinstance(items, list):
            raise ValueError("rules is a list")
        parsed = GuardrailSet.model_validate(envelope)
        if parsed.broken:
            raise ValueError("broken is not a stored property")
    except (ValidationError, ValueError) as exc:
        _log_broken_once(raw, exc)
        return GuardrailSet(basic="vorsichtig", broken=True)

    own_actions, broken = _own_actions_lenient(raw.get("own_actions", []))
    rules: list[GuardrailRule] = []
    for index, item in enumerate(items):
        try:
            rules.append(GuardrailRule.model_validate(item))
            continue
        except ValidationError as exc:
            broken = True
            _log_broken_once(item, exc)
        salvaged = _salvage(item, index)
        if salvaged is not None:
            rules.append(salvaged)
    return parsed.model_copy(update={"rules": rules, "own_actions": own_actions, "broken": broken})


def parse_guardrails(raw: Mapping[str, Any] | None, *, strict: bool) -> GuardrailSet:
    """Validate a stored or submitted guardrail set; see the module docstring
    for what `strict` changes. `None` and `{}` are the default set."""
    if raw is None:
        return GuardrailSet()
    if not strict:
        return _parse_lenient(raw)
    if not isinstance(raw, Mapping):
        raise ValueError("a guardrail set is an object")
    parsed = GuardrailSet.model_validate(dict(raw))
    if parsed.broken:
        raise ValueError("broken is not a stored property")
    misfits = _misfits(parsed)
    if misfits:
        raise ValueError("; ".join(misfits))
    return parsed


#: The hash inputs. Pinned: `agent_guardrail_rule_status` rows are keyed by
#: the hash, so changing these fields, or how they are dumped, orphans every
#: stored status. Defaults are left out (`exclude_defaults`), so a field added
#: later with a default does not change the hash of any existing rule.
_HASHED_FIELDS = frozenset(
    {"scope", "state", "conditions", "limit", "risk_acknowledged", "yields_to_conditions"}
)


def _hash_input(rule: GuardrailRule) -> dict[str, Any]:
    out = rule.model_dump(mode="json", include=set(_HASHED_FIELDS), exclude_defaults=True)
    if is_text_only(rule):
        # Nothing else says what it is; no structured rule has this key.
        out["text"] = rule.text
    return out


def rule_hash(rule: GuardrailRule) -> str:
    """sha256 hex over what the rule does: scope, state, conditions, limit and
    the two behaviour flags. Text, interpretation, acceptance, origin and id
    are left out -- except the text of a text-only rule, which is all it
    has."""
    canonical = json.dumps(_hash_input(rule), sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode()).hexdigest()

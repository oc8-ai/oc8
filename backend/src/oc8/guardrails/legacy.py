"""FROZEN: migration 0164 imports this. Change only with a new migration.

The old guardrail settings as rules. Before rules, an agent's guardrails were
its department frame intersected with its own narrowing (`tools.<key>`:
`enabled`, `read`, `modify`, `only`, `approval_eur`, `approval_actions`,
`conditions`, `limits`), its own `approval_value_eur` and its autonomy
(`definition.autonomy`, `b5_grants`). `rules_from_legacy` turns them into a
`GuardrailSet` that is never looser than that decision. Migration 0164
only adds the rules: the old fields stay until the runtimes read rules.
`assignment_only` is what the narrowing will be reduced to then (a later
revision), which connections the agent has.

- A shared department's frame is folded into the rules (frame ∩ narrowing).
  A connection the frame switched off stays off as a `never` rule even
  where the agent's narrowing switched it back on.
- A personal department's closed frame stays the admin floor
  (`evaluate.floor_verdict`), so only the narrowing becomes rules, plus the
  frame's usage limits, which the floor does not count. Those limit rules
  are the admin's, but the model has no origin for that (they are
  `migrated`): the person could delete them -- a carry item for Tasks 4/6
  to lock them or hold the frame's limits as a floor. An open personal
  frame has no floor and is folded in like a shared one.
- The migrator never emits `auto`. Every rule is `origin="migrated"`,
  accepted, with a deterministic id; its check status is `checkable`.
- An old condition the new comparison would read differently is migrated
  as always doubt (`_condition`), which a tightening condition takes as a
  match: never looser, sometimes stricter.

One intended, owner-approved exception to "never looser": text and choice
values now compare trimmed and case-insensitively, and addresses in the
form the mailer delivers (display name and trailing dot dropped). The old
comparison was exact, so an old negative condition (`!=`, `not_in`) that
held for `"ACME.com" != "acme.com"` no longer does. Values that differ only
in letter case, surrounding spaces or address form denote the same domain,
mailbox or choice, and treating them as equal is what such a condition
always meant (`test_text_conditions_never_looser_except_normalised_equals`
pins exactly this exception and nothing wider).

The old policy semantics (`ToolPolicy.from_json`, the intersection,
`merge_limits`) are copied here rather than imported from `oc8.authz.pdp`:
a migration must keep doing what it did when it ran, whatever the PDP
becomes.

Alembic app-import risk: migration 0164 imports this module, and through it
`oc8.guardrails.model` (and `oc8.agents.versioning.payload_hash`). Those are
application code, not frozen with the migration. If they change, 0164 writes
something else on a database it has not run on yet, or fails to import --
which breaks `alembic upgrade head` for every revision. Keep this module and
what it imports backward-compatible, or replace the import with a copy.
"""

from __future__ import annotations

import copy
import hashlib
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from oc8.guardrails.model import (
    OPS_BY_TYPE,
    ActionKind,
    BasicSetting,
    FieldRef,
    FieldType,
    GuardrailRule,
    GuardrailSet,
    Op,
    RuleCondition,
    RuleLimit,
    RuleScope,
    State,
    parse_guardrails,
)

_RIGHTS = ("read", "modify")
_RIGHT_KIND: dict[str, ActionKind] = {"read": "read", "modify": "change"}

_OPS: dict[str, Op] = {
    ">": "gt",
    ">=": "gte",
    "<": "lt",
    "<=": "lte",
    "==": "eq",
    "!=": "neq",
    "in": "one_of",
    "not_in": "not_one_of",
}
_TYPES: dict[str, FieldType] = {
    "number": "number",
    "string": "text",
    "enum": "choice",
    "boolean": "boolean",
}
_ORDER_OPS: frozenset[Op] = frozenset({"gt", "gte", "lt", "lte"})
_LIST_OPS: frozenset[Op] = frozenset({"one_of", "not_one_of"})
#: The old condition outcomes. ALLOW only skipped checks that the rules now
#: hold anyway, so it inherits; an unknown one asks.
_THEN: dict[str, State | None] = {"deny": "never", "require_approval": "approval", "allow": None}

#: The fields a reduced narrowing keeps besides the switches.
_ASSIGNMENT_KEYS = ("connection_id", "default_connection_id")
_OPEN_ENTRY: dict[str, Any] = {"enabled": True, "read": True, "modify": True}


# -- the old policy (a frozen copy of `pdp.ToolPolicy` and the intersection) ----


@dataclass(frozen=True)
class _Limit:
    tools: tuple[str, ...]
    max: int
    per: str

    @property
    def key(self) -> str:
        return "/".join(sorted(self.tools))


@dataclass(frozen=True)
class _Policy:
    enabled: bool = False
    read: bool = False
    modify: bool = False
    approval_eur: float | None = None
    approval_actions: frozenset[str] = frozenset()
    conditions: tuple[Mapping[str, Any], ...] = ()
    only: frozenset[str] | None = None
    limits: tuple[_Limit, ...] = ()


_OPEN = _Policy(enabled=True, read=True, modify=True)


def _limits(raw: Any) -> tuple[_Limit, ...]:
    """`pdp._parse_limits`: raises on anything malformed."""
    if raw is None:
        return ()
    if not isinstance(raw, list):
        raise ValueError("limits is a list")
    out: list[_Limit] = []
    for lim in raw:
        if not isinstance(lim, Mapping) or set(lim) - {"tools", "max", "per"}:
            raise ValueError("a usage limit is {tools, max, per}")
        tools = lim.get("tools")
        if not isinstance(tools, list | tuple) or not tools:
            raise ValueError("a usage limit names a tool")
        names = tuple(dict.fromkeys(str(t) for t in tools))
        if any(not t for t in names):
            raise ValueError("a usage limit's tool names are not empty")
        mx = lim.get("max")
        if isinstance(mx, bool) or not isinstance(mx, int) or mx < 0:
            raise ValueError("a usage limit's max is a whole number")
        per = str(lim.get("per", "day"))
        if per not in ("day", "hour"):
            raise ValueError("a usage limit counts per day or hour")
        out.append(_Limit(names, mx, per))
    return tuple(out)


def _eur(raw: Any) -> float | None:
    """A stored threshold; one that is no number counts as zero (every call
    asks) -- the old code would have failed on it."""
    if raw is None:
        return None
    if isinstance(raw, int | float) and not isinstance(raw, bool):
        return raw
    try:
        return float(raw)
    except (TypeError, ValueError):
        return 0


def _policy(data: Any) -> _Policy:
    """`ToolPolicy.from_json(strict=False)`: a malformed usage limit, or an
    entry that is no object, closes the policy."""
    if not data:
        return _Policy()
    if not isinstance(data, Mapping):
        return _Policy()
    try:
        limits = _limits(data.get("limits"))
    except ValueError:
        return _Policy()
    actions = data.get("approval_actions")
    only = data.get("only")
    conditions = data.get("conditions")
    return _Policy(
        enabled=bool(data.get("enabled", False)),
        read=bool(data.get("read", False)),
        modify=bool(data.get("modify", False)),
        approval_eur=_eur(data.get("approval_eur")),
        approval_actions=frozenset(str(a) for a in actions) if actions else frozenset(),
        only=frozenset(str(t) for t in only) if only else None,
        conditions=tuple(c if isinstance(c, Mapping) else {} for c in conditions)
        if isinstance(conditions, list)
        else (),
        limits=limits,
    )


def _tools(frame: Mapping[str, Any] | None) -> Mapping[str, Any]:
    tools = (frame or {}).get("tools")
    return tools if isinstance(tools, Mapping) else {}


def _closed(frame: Mapping[str, Any] | None) -> bool:
    return bool(frame) and (frame or {}).get("closed") is True


def _min(a: float | None, b: float | None) -> float | None:
    if a is None:
        return b
    if b is None:
        return a
    return min(a, b)


def _merge_limits(*groups: tuple[_Limit, ...]) -> tuple[_Limit, ...]:
    """`pdp.merge_limits`: one window per tools and period, the tightest max."""
    merged: dict[tuple[str, str], _Limit] = {}
    for group in groups:
        for lim in group:
            seen = merged.get((lim.key, lim.per))
            if seen is None:
                merged[(lim.key, lim.per)] = lim
            elif lim.max < seen.max:
                merged[(lim.key, lim.per)] = _Limit(seen.tools, lim.max, seen.per)
    return tuple(merged.values())


def _surface(a: frozenset[str] | None, b: frozenset[str] | None) -> frozenset[str] | None:
    if a is None:
        return b
    if b is None:
        return a
    return a & b


def _effective(frame: Mapping[str, Any], narrowing: Mapping[str, Any]) -> dict[str, _Policy]:
    """`pdp.effective_tool_policies`: frame ∩ narrowing, agent-exclusive
    grants unless the frame is closed."""
    frame_tools = _tools(frame)
    narrow_tools = _tools(narrowing)
    out: dict[str, _Policy] = {}
    for key, raw in frame_tools.items():
        f = _policy(raw)
        n = _policy(narrow_tools[key]) if key in narrow_tools else None
        if n is None:
            out[key] = f
            continue
        out[key] = _Policy(
            enabled=f.enabled and n.enabled,
            read=f.read and n.read,
            modify=f.modify and n.modify,
            approval_eur=_min(f.approval_eur, n.approval_eur),
            approval_actions=f.approval_actions | n.approval_actions,
            conditions=f.conditions + n.conditions,
            only=_surface(f.only, n.only),
            limits=_merge_limits(f.limits, n.limits),
        )
    for key, raw in narrow_tools.items():
        if key in frame_tools or _closed(frame):
            continue
        out[key] = _policy(raw)
    return out


def _narrowing_alone(frame: Mapping[str, Any], narrowing: Mapping[str, Any]) -> dict[str, _Policy]:
    """A personal department: the narrowing of every key its closed frame
    lists (the frame itself stays the floor), with the frame's usage limits."""
    narrow_tools = _tools(narrowing)
    out: dict[str, _Policy] = {}
    for key, raw in _tools(frame).items():
        n = _policy(narrow_tools[key]) if key in narrow_tools else _OPEN
        frame_limits = _policy(raw).limits
        out[key] = _Policy(
            enabled=n.enabled,
            read=n.read,
            modify=n.modify,
            approval_eur=n.approval_eur,
            approval_actions=n.approval_actions,
            conditions=n.conditions,
            only=n.only,
            limits=_merge_limits(frame_limits, n.limits),
        )
    return out


def _switched_back_on(frame: Mapping[str, Any], narrowing: Mapping[str, Any]) -> set[str]:
    """Keys a shared frame switched off and the agent's narrowing on."""
    narrow_tools = _tools(narrowing)
    return {
        key
        for key, raw in _tools(frame).items()
        if not _policy(raw).enabled and key in narrow_tools and _policy(narrow_tools[key]).enabled
    }


def _autonomy(definition: Mapping[str, Any]) -> tuple[str, list[str]]:
    raw = definition.get("autonomy", "default")
    grants = definition.get("b5_grants")
    return (
        raw if isinstance(raw, str) else "default",
        [str(t) for t in grants] if isinstance(grants, list) else [],
    )


# -- the rules -----------------------------------------------------------------


def basic_from_autonomy(autonomy: str, grants: Sequence[str]) -> BasicSetting:
    """conservative → vorsichtig; default → ausgewogen; autonomous →
    selbststaendig with the `outward` grant, else ausgewogen. An unknown
    autonomy read as default before, so it is ausgewogen."""
    if autonomy == "conservative":
        return "vorsichtig"
    if autonomy == "autonomous" and "outward" in grants:
        return "selbststaendig"
    return "ausgewogen"


def _rule_id(connection: str, tool: str | None, kind: str | None, purpose: str) -> str:
    seed = f"{connection}|{tool or ''}|{kind or ''}|{purpose}"
    return "m-" + hashlib.sha1(seed.encode()).hexdigest()[:12]


def _rule(
    connection: str,
    purpose: str,
    state: State | None,
    *,
    tool: str | None = None,
    kind: ActionKind | None = None,
    except_tools: Sequence[str] = (),
    conditions: Sequence[RuleCondition] = (),
    limit: RuleLimit | None = None,
) -> GuardrailRule:
    return GuardrailRule(
        id=_rule_id(connection, tool, kind, purpose),
        scope=RuleScope(
            connection=connection, tool=tool, kind=kind, except_tools=list(except_tools)
        ),
        state=state,
        conditions=list(conditions),
        limit=limit,
        accepted=True,
        origin="migrated",
    )


def _real_number(value: Any) -> bool:
    return isinstance(value, int | float) and not isinstance(value, bool)


def _always_doubt(
    field: FieldRef, field_type: FieldType, value: Any, then: State | None
) -> RuleCondition:
    """A condition that is doubt whenever its field applies: `eq` against a
    one-element list, a value no field type accepts for `eq`. A tightening
    condition takes doubt as a match, so it holds wherever the old one
    could have."""
    return RuleCondition(field=field, type=field_type, op="eq", value=[value], then=then)


def _condition(raw: Mapping[str, Any]) -> RuleCondition | None:
    """One old condition, or None for an operator the old code never
    matched. Where the new comparison would read the old one differently --
    an order on text (`"9" > "10"` compared strings), a number against a
    value that is no number with a negative op (`1000.0 != "1000"` held), a
    list op on one value, a type the old code did not know -- the condition
    is always doubt (`_always_doubt`), never a narrower match."""
    op = _OPS.get(str(raw.get("operator", ">=")))
    if op is None:
        return None
    then = _THEN.get(str(raw.get("then", "require_approval")), "approval")
    field = FieldRef(source="capa", key=str(raw.get("attribute", "")))
    value = copy.deepcopy(raw.get("value"))
    field_type = _TYPES.get(str(raw.get("datatype", "number")))
    if field_type is None:
        return _always_doubt(field, "number", value, then)
    if op in _ORDER_OPS and field_type != "number":
        return _always_doubt(field, field_type, value, then)
    if op in _LIST_OPS and not isinstance(value, list):
        return _always_doubt(field, field_type, value, then)
    if field_type == "number" and (
        (op == "neq" and not _real_number(value))
        or (op == "not_one_of" and not all(_real_number(v) for v in value or []))
    ):
        return _always_doubt(field, field_type, value, then)
    if op not in OPS_BY_TYPE[field_type]:
        # `in` / `not_in` on a number or a yes/no: a choice compares both.
        field_type = "choice"
    return RuleCondition(field=field, type=field_type, op=op, value=value, then=then)


def _threshold(eur: float) -> RuleCondition:
    return RuleCondition(
        field=FieldRef(source="capa", key="value_eur"),
        type="number",
        op="gte",
        value=eur,
        then="approval",
    )


def _connection_rules(
    key: str, policy: _Policy, agent_threshold_eur: float | None
) -> list[GuardrailRule]:
    rules: list[GuardrailRule] = []
    if not policy.read:
        rules.append(_rule(key, "denied", "never", kind="read"))
    if not policy.modify:
        rules.append(_rule(key, "denied", "never", kind="change"))
    if policy.only is not None:
        rules.append(_rule(key, "only", "never", except_tools=sorted(policy.only)))
    for right in _RIGHTS:
        if right in policy.approval_actions:
            rules.append(_rule(key, "approval", "approval", kind=_RIGHT_KIND[right]))

    # The old gate held every call -- reads included -- once its value
    # reached the lowest threshold, an unreadable value counting as zero.
    threshold = _min(policy.approval_eur, agent_threshold_eur)
    base_state: State | None = "approval" if threshold is not None and threshold <= 0 else None
    conditions: list[RuleCondition] = []
    if threshold is not None and threshold > 0:
        conditions.append(_threshold(threshold))
    for raw in policy.conditions:
        cond = _condition(raw)
        if cond is not None:
            conditions.append(cond)
    if base_state is not None or conditions:
        rules.append(_rule(key, "base", base_state, conditions=conditions))
    for tool in sorted(policy.approval_actions - set(_RIGHTS)):
        rules.append(_rule(key, "approval", "approval", tool=tool, conditions=conditions))

    for lim in policy.limits:
        rules.append(
            _rule(
                key,
                f"limit:{lim.key}:{lim.per}",
                None,
                limit=RuleLimit(
                    max=lim.max, per="hour" if lim.per == "hour" else "day", tools=list(lim.tools)
                ),
            )
        )
    return rules


def _folds_frame(frame: Mapping[str, Any], admin_frame: bool) -> bool:
    """Whether the frame becomes rules: always, unless it is a personal
    department's closed frame, which `floor_verdict` holds instead."""
    return not (admin_frame and _closed(frame))


def rules_from_legacy(
    *,
    frame: Mapping[str, Any],
    narrowing: Mapping[str, Any],
    definition: Mapping[str, Any],
    agent_threshold_eur: float | None,
    admin_frame: bool,
) -> GuardrailSet:
    """The old settings as rules; see the module docstring. `admin_frame`
    says the department is personal."""
    frame = frame or {}
    narrowing = narrowing or {}
    autonomy, grants = _autonomy(definition or {})
    agent_eur = _eur(agent_threshold_eur)
    if _folds_frame(frame, admin_frame):
        policies = _effective(frame, narrowing)
        switched_back_on = _switched_back_on(frame, narrowing)
    else:
        policies = _narrowing_alone(frame, narrowing)
        switched_back_on = set()
    rules: list[GuardrailRule] = []
    for key in sorted(set(policies) | switched_back_on):
        if key in switched_back_on:
            # The department's "off" holds for every agent of it.
            rules.append(_rule(key, "off", "never"))
            continue
        policy = policies[key]
        if policy.enabled:
            rules.extend(_connection_rules(key, policy, agent_eur))
    return GuardrailSet(basic=basic_from_autonomy(autonomy, grants), rules=rules)


def assignment_only(
    frame: Mapping[str, Any], narrowing: Mapping[str, Any], *, admin_frame: bool
) -> dict[str, Any]:
    """The narrowing reduced to the connections the agent has: every key the
    old intersection enabled, as `{enabled, read, modify}` all on plus its
    login (`connection_id`, `default_connection_id`) when set. What the
    agent may do there is in its rules now. A personal department's closed
    frame is the same intersection: a key it lacks granted nothing. Every
    other narrowing field (`memory`, `kbs`, ...) is kept."""
    del admin_frame  # the intersection already treats a closed frame
    narrowing = narrowing or {}
    narrow_tools = _tools(narrowing)
    tools: dict[str, Any] = {}
    for key, policy in sorted(_effective(frame or {}, narrowing).items()):
        if not policy.enabled:
            continue
        entry = dict(_OPEN_ENTRY)
        raw = narrow_tools.get(key)
        if isinstance(raw, Mapping):
            for field in _ASSIGNMENT_KEYS:
                if raw.get(field) is not None:
                    entry[field] = copy.deepcopy(raw[field])
        tools[key] = entry
    out = copy.deepcopy({k: v for k, v in narrowing.items() if k != "tools"})
    out["tools"] = tools
    return out


def guardrails_of(
    payload: Mapping[str, Any],
    frame: Mapping[str, Any],
    *,
    admin_frame: bool,
    agent_threshold_eur: float | None,
) -> GuardrailSet:
    """A version payload's rules: its stored set, or -- for a payload from
    before migration 0164, which has none -- the rules its own narrowing and
    definition convert to under `frame`."""
    stored = payload.get("guardrails")
    if stored:
        return parse_guardrails(stored, strict=False)
    narrowing = payload.get("narrowing")
    definition = payload.get("definition")
    return rules_from_legacy(
        frame=frame,
        narrowing=narrowing if isinstance(narrowing, Mapping) else {},
        definition=definition if isinstance(definition, Mapping) else {},
        agent_threshold_eur=agent_threshold_eur,
        admin_frame=admin_frame,
    )


def guardrails_json(gs: GuardrailSet) -> dict[str, Any]:
    """The set as `agent.guardrails` and a version payload store it."""
    return gs.model_dump(mode="json", exclude={"broken"})

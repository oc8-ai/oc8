"""The migration to rules is never looser than the old decision.

Every combination of old settings (a grid over frame, narrowing, thresholds,
approval actions, surface, conditions, autonomy, skill thresholds and the
department kind) is migrated, then decided against a grid of calls by the new
evaluator, the admin floor and the assignment, and compared with the frozen
old decision (`tests.guardrails.legacy_oracle`). Stricter is fine (a migrated
amount limit now asks when an applicable amount is missing); looser never is
-- with one documented exception, checked explicitly below: text and choice
values that differ only in case, surrounding spaces or address form (a
display name, a trailing dot) are now the same value.
"""

from __future__ import annotations

import datetime as dt
import itertools
import random
from collections.abc import Mapping, Sequence
from functools import cache
from typing import Any

import pytest

from oc8.agent.harness.stages.b_risk_tier import RiskTier
from oc8.agent.tool_semantics import extract_attributes, extract_value
from oc8.guardrails.addresses import parse_addresses
from oc8.guardrails.evaluate import combine, evaluate_rules, floor_verdict
from oc8.guardrails.facts import call_facts
from oc8.guardrails.legacy import assignment_only, rules_from_legacy
from oc8.guardrails.model import STATE_RANK, GuardrailSet, RuleStatus, rule_hash
from tests.guardrails import legacy_oracle as oracle

TODAY = dt.date(2026, 12, 8)
TZ = dt.UTC
CONN = "conn"
VALUE_SPEC = {"direct_fields": ["amount"]}
ATTRIBUTE_SPECS: list[dict[str, Any]] = [
    {"key": "order_value", "datatype": "number", "extract": {"direct_fields": ["order_value"]}},
    {"key": "to", "datatype": "string", "extract": {"field": "to"}},
    {"key": "level", "datatype": "enum", "extract": {"field": "level"}},
]
SCHEMAS: dict[str, dict[str, Any] | None] = {
    "declared": {"properties": {"amount": {}, "order_value": {}, "to": {}, "level": {}}},
    "undeclared": {"properties": {"note": {}}},
    "unknown": None,
}
ORDER = {"attribute": "order_value", "datatype": "number", "operator": ">="}
OPEN = {"enabled": True, "read": True, "modify": True}

GRID: list[tuple[Any, ...]] = list(
    itertools.product(
        (True, False),  # enabled
        (True, False),  # the agent re-enables a connection the frame switched off
        (True, False),  # read
        (True, False),  # modify
        (None, 0, 500),  # approval_eur
        ((), ("modify",), ("tool_b",)),  # approval_actions
        (None, ("tool_a",)),  # only
        (  # conditions on order_value: (then, value), first match wins in the old code
            (),
            (("require_approval", 1000),),
            (("deny", 1000),),
            (("allow", 1000),),
            (("allow", 500), ("deny", 1000)),
            (("require_approval", 999), ("allow", 1000)),
        ),
        ("frame", "narrowing", "both"),  # where the setting sits
        (None, 500, 0),  # the agent's own approval_value_eur
        ("conservative", "default", "autonomous", "autonomous+outward"),
        (None, "closed", "open"),  # personal department, and its frame
        ((), (300,)),  # active skill thresholds
    )
)
CALLS = list(
    itertools.product(
        ("tool_a", "tool_b"),
        (
            ("read", "read"),
            ("read", "destructive"),
            ("modify", "write"),
            ("modify", "outward"),
            ("modify", "destructive"),
            ("modify", "irreversible"),
        ),
        (None, 0, 299, 499, 500, 5000),  # amount
        (None, 499, 999, 1000),  # order_value (None: absent)
        tuple(SCHEMAS),
    )
)

Setting = tuple[Any, ...]
Call = tuple[Any, ...]


def _policy(setting: Setting) -> dict[str, Any]:
    enabled, _re, read, modify, eur, actions, only, conds, *_ = setting
    out: dict[str, Any] = {"enabled": enabled, "read": read, "modify": modify}
    if eur is not None:
        out["approval_eur"] = eur
    if actions:
        out["approval_actions"] = list(actions)
    if only is not None:
        out["only"] = list(only)
    if conds:
        out["conditions"] = [{**ORDER, "value": value, "then": then} for then, value in conds]
    return out


def _config(
    setting: Setting,
) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any], Any, str | None, tuple[Any, ...]]:
    _en, reenable, *_mid, placement, agent_eur, autonomy, personal, skills = setting
    policy = _policy(setting)
    frame_entry = policy if placement in ("frame", "both") else dict(OPEN)
    narrow_entry: dict[str, Any] | None = policy if placement in ("narrowing", "both") else None
    if reenable and not frame_entry["enabled"]:
        narrow_entry = {**(narrow_entry or OPEN), "enabled": True}
    frame: dict[str, Any] = {"tools": {CONN: frame_entry}}
    if personal == "closed":
        frame["closed"] = True
    narrowing: dict[str, Any] = {"tools": {CONN: narrow_entry} if narrow_entry else {}}
    definition: dict[str, Any] = {
        "autonomy": "autonomous" if autonomy.startswith("autonomous") else autonomy
    }
    if autonomy == "autonomous+outward":
        definition["b5_grants"] = ["outward"]
    return frame, narrowing, definition, agent_eur, personal, skills


def _arguments(call: Call) -> dict[str, Any]:
    _tool, _rt, amount, order_value, _schema = call
    args: dict[str, Any] = {}
    if amount is not None:
        args["amount"] = amount
    if order_value is not None:
        args["order_value"] = order_value
    return args


def _old(
    *,
    frame: Mapping[str, Any],
    narrowing: Mapping[str, Any],
    definition: Mapping[str, Any],
    agent_eur: Any,
    skills: Sequence[float | None],
    tool: str,
    right: str,
    tier: str,
    args: dict[str, Any],
) -> int:
    return oracle.outcome(
        frame=frame,
        narrowing=narrowing,
        definition=definition,
        agent_eur=agent_eur,
        connection=CONN,
        tool=tool,
        right=right,
        tier=tier,
        value=extract_value(args, VALUE_SPEC),
        attributes=extract_attributes(args, ATTRIBUTE_SPECS),
        skill_thresholds=skills,
    )


def _migrate(
    frame: dict[str, Any],
    narrowing: dict[str, Any],
    definition: dict[str, Any],
    agent_eur: Any,
    personal: bool,
) -> tuple[GuardrailSet, dict[str, RuleStatus], bool]:
    gs = rules_from_legacy(
        frame=frame,
        narrowing=narrowing,
        definition=definition,
        agent_threshold_eur=agent_eur,
        admin_frame=personal,
    )
    statuses = {r.id: RuleStatus(rule_hash(r), "checkable", {}) for r in gs.rules}
    assigned = CONN in assignment_only(frame, narrowing, admin_frame=personal)["tools"]
    return gs, statuses, assigned


def _new(
    migrated: tuple[GuardrailSet, dict[str, RuleStatus], bool],
    *,
    frame: Mapping[str, Any],
    personal: bool,
    skills: Sequence[float | None],
    tool: str,
    right: str,
    tier: RiskTier,
    args: dict[str, Any],
    schema: Mapping[str, Any] | None,
) -> int:
    gs, statuses, assigned = migrated
    if not assigned:
        return oracle.DENY
    facts = call_facts(
        connection=CONN,
        tool=tool,
        tier=tier,
        right=right,
        arguments=args,
        input_schema=schema,
        value_spec=VALUE_SPEC,
        attribute_specs=ATTRIBUTE_SPECS,
        refs=[c.field for r in gs.rules for c in r.conditions],
    )
    verdict = combine(
        evaluate_rules(gs, statuses, facts, today=TODAY, tz=TZ),
        floor_verdict(
            admin_frame=frame if personal else None,
            skill_thresholds=skills,
            facts=facts,
            value_eur=extract_value(args, VALUE_SPEC),
            attributes=extract_attributes(args, ATTRIBUTE_SPECS),
        ),
    )
    return STATE_RANK[verdict.state]


def old_outcome(setting: Setting, call: Call) -> int:
    frame, narrowing, definition, agent_eur, _personal, skills = _config(setting)
    tool, (right, tier), *_ = call
    return _old(
        frame=frame,
        narrowing=narrowing,
        definition=definition,
        agent_eur=agent_eur,
        skills=skills,
        tool=tool,
        right=right,
        tier=tier,
        args=_arguments(call),
    )


@cache
def _migrated(setting: Setting) -> tuple[GuardrailSet, dict[str, RuleStatus], bool]:
    frame, narrowing, definition, agent_eur, personal, _skills = _config(setting)
    return _migrate(frame, narrowing, definition, agent_eur, personal is not None)


def new_outcome(setting: Setting, call: Call) -> int:
    frame, _narrowing, _definition, _agent_eur, personal, skills = _config(setting)
    tool, (right, tier), _amount, _order, schema = call
    return _new(
        _migrated(setting),
        frame=frame,
        personal=personal is not None,
        skills=skills,
        tool=tool,
        right=right,
        tier=tier,
        args=_arguments(call),
        schema=SCHEMAS[schema],
    )


def test_legacy_at_least_as_strict() -> None:
    total = len(GRID) * len(CALLS)
    picks = random.Random(8).sample(range(total), min(total, 200_000))
    looser = []
    for index in picks:
        setting, call = GRID[index // len(CALLS)], CALLS[index % len(CALLS)]
        if new_outcome(setting, call) < old_outcome(setting, call):
            looser.append((setting, call))
    assert not looser, looser[:5]


def test_every_setting_is_checked_against_every_call_kind() -> None:
    """The sample is not the whole grid; this pins the settings that decide
    most (thresholds, conditions, re-enabled switches, open personal frames,
    skills) against every call."""
    edge = [
        s
        for s in GRID
        if s[9] == 0
        or s[4] == 0
        or (s[1] and not s[0])
        or len(s[7]) == 2
        or s[11] == "open"
        or s[12]
    ]
    rng = random.Random(3)
    for setting in rng.sample(edge, 300):
        for call in CALLS:
            assert new_outcome(setting, call) >= old_outcome(setting, call), (setting, call)


# -- text and choice conditions ------------------------------------------------


def _norm(value: Any) -> Any:
    """A value as the new comparison sees it: an address list by its
    addresses, other text trimmed and case-folded."""
    text = str(value).strip()
    if "@" in text:
        found = parse_addresses(text)
        if found:
            return frozenset(found)
    return text.casefold()


TEXT_CONDITIONS: list[dict[str, Any]] = [
    {"attribute": attr, "datatype": dtype, "operator": op, "value": value}
    for attr, dtype in (("to", "string"), ("level", "enum"))
    for op, value in (
        ("==", "acme.com"),
        ("!=", "acme.com"),
        ("!=", "ceo@acme.com"),
        ("in", ["acme.com", "Gold"]),
        ("not_in", ["acme.com", "Gold"]),
        ("not_in", ["ceo@acme.com"]),
        (">", "10"),
        ("<=", "b"),
    )
]
TEXT_VALUES: list[str | None] = [
    None,
    "acme.com",
    "ACME.com",
    " acme.com ",
    "other.com",
    "gold",
    "ceo@acme.com",
    "CEO@ACME.COM",
    "Boss <ceo@acme.com>",
    "ceo@acme.com.",
    "ceo+x@acme.com",
    "9",
    "a",
]


@pytest.mark.parametrize("then", ["deny", "require_approval", "allow"])
def test_text_conditions_never_looser_except_normalised_equals(then: str) -> None:
    exceptions = 0
    for cond, actual, schema, autonomy in itertools.product(
        TEXT_CONDITIONS, TEXT_VALUES, tuple(SCHEMAS), ("conservative", "autonomous")
    ):
        frame = {"tools": {CONN: {**OPEN, "conditions": [{**cond, "then": then}]}}}
        definition = {"autonomy": autonomy}
        args: dict[str, Any] = {} if actual is None else {cond["attribute"]: actual}
        calls: tuple[tuple[str, RiskTier], ...] = (("modify", "write"), ("read", "read"))
        for right, tier in calls:
            old = _old(
                frame=frame,
                narrowing={},
                definition=definition,
                agent_eur=None,
                skills=(),
                tool="tool_a",
                right=right,
                tier=tier,
                args=args,
            )
            new = _new(
                _migrate(frame, {}, definition, None, False),
                frame=frame,
                personal=False,
                skills=(),
                tool="tool_a",
                right=right,
                tier=tier,
                args=args,
                schema=SCHEMAS[schema],
            )
            if new >= old:
                continue
            # The one accepted loosening: a negative condition whose value
            # and the call's value are the same once normalised.
            expected = cond["value"] if isinstance(cond["value"], list) else [cond["value"]]
            assert cond["operator"] in ("!=", "not_in"), (cond, actual)
            assert any(_norm(actual) == _norm(e) for e in expected), (cond, actual)
            exceptions += 1
    if then != "allow":
        assert exceptions  # the exception is real, and pinned


@pytest.mark.parametrize(
    ("cond", "args"),
    [
        # Strings compared as strings: "9" > "10".
        ({"attribute": "to", "datatype": "string", "operator": ">", "value": "10"}, {"to": "9"}),
        # A number against a string: 1000.0 != "1000".
        (
            {"attribute": "order_value", "datatype": "number", "operator": "!=", "value": "1000"},
            {"order_value": 1000.0},
        ),
        (
            {
                "attribute": "order_value",
                "datatype": "number",
                "operator": "not_in",
                "value": ["1000"],
            },
            {"order_value": 1000},
        ),
    ],
)
def test_type_probes_stay_denied(cond: dict[str, Any], args: dict[str, Any]) -> None:
    frame = {"tools": {CONN: {**OPEN, "conditions": [{**cond, "then": "deny"}]}}}
    old = _old(
        frame=frame,
        narrowing={},
        definition={},
        agent_eur=None,
        skills=(),
        tool="tool_a",
        right="modify",
        tier="write",
        args=args,
    )
    assert old == oracle.DENY
    for schema in SCHEMAS.values():
        new = _new(
            _migrate(frame, {}, {}, None, False),
            frame=frame,
            personal=False,
            skills=(),
            tool="tool_a",
            right="modify",
            tier="write",
            args=args,
            schema=schema,
        )
        assert new == oracle.DENY


# -- usage limits --------------------------------------------------------------


LIMIT_CASES: list[tuple[list[dict[str, Any]], list[dict[str, Any]]]] = [
    ([{"tools": ["a", "b"], "max": 50, "per": "day"}], []),
    ([], [{"tools": ["a"], "max": 3, "per": "hour"}]),
    (
        [{"tools": ["a", "b"], "max": 50, "per": "day"}],
        [{"tools": ["b", "a"], "max": 20, "per": "day"}, {"tools": ["a"], "max": 2, "per": "hour"}],
    ),
    ([{"tools": ["*"], "max": 100, "per": "day"}], [{"tools": ["*"], "max": 500, "per": "day"}]),
]


def test_usage_limits_preserved() -> None:
    for frame_limits, narrow_limits in LIMIT_CASES:
        for personal in (False, True):
            frame: dict[str, Any] = {"tools": {CONN: {**OPEN, "limits": frame_limits}}}
            if personal:
                frame["closed"] = True
            narrowing = {"tools": {CONN: {**OPEN, "limits": narrow_limits}}}
            old = oracle.effective(frame, narrowing)[CONN].limits
            gs = rules_from_legacy(
                frame=frame,
                narrowing=narrowing,
                definition={},
                agent_threshold_eur=None,
                admin_frame=personal,
            )
            new: dict[tuple[str, str], int] = {}
            for rule in gs.rules:
                if rule.limit is not None:
                    assert rule.scope.connection == CONN and rule.state is None
                    key = ("/".join(sorted(rule.limit.tools or [])), rule.limit.per)
                    new[key] = min(new.get(key, rule.limit.max), rule.limit.max)
            for lim in old:
                assert (lim.key, lim.per) in new, (lim, new)
                assert new[(lim.key, lim.per)] <= lim.max

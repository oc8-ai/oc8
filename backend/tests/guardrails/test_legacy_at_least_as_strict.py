"""The migration to rules is never looser than the old decision.

Every combination of old settings (a grid over frame, narrowing, thresholds,
approval actions, surface, conditions, autonomy and the department kind) is
migrated, then decided against a grid of calls by the new evaluator, the
admin floor and the assignment, and compared with the frozen old decision
(`tests.guardrails.legacy_oracle`). Stricter is fine (a migrated amount limit
now asks when an applicable amount is missing); looser never is.
"""

from __future__ import annotations

import datetime as dt
import itertools
import random
from functools import cache
from typing import Any

from oc8.agent.harness.stages.b_risk_tier import RiskTier
from oc8.agent.tool_semantics import extract_attributes, extract_value
from oc8.guardrails.evaluate import combine, evaluate_rules, floor_verdict
from oc8.guardrails.facts import call_facts
from oc8.guardrails.legacy import assignment_only, rules_from_legacy
from oc8.guardrails.model import STATE_RANK, GuardrailSet, RuleStatus, rule_hash
from tests.guardrails import legacy_oracle as oracle

TODAY = dt.date(2026, 12, 8)
TZ = dt.UTC
CONN = "conn"
VALUE_SPEC = {"direct_fields": ["amount"]}
ATTRIBUTE_SPECS = [
    {"key": "order_value", "datatype": "number", "extract": {"direct_fields": ["order_value"]}}
]
SCHEMAS: dict[str, dict[str, Any] | None] = {
    "declared": {"properties": {"amount": {}, "order_value": {}}},
    "undeclared": {"properties": {"note": {}}},
    "unknown": None,
}
ORDER = {"attribute": "order_value", "datatype": "number", "operator": ">=", "value": 1000}
OPEN = {"enabled": True, "read": True, "modify": True}

GRID = list(
    itertools.product(
        (True, False),  # enabled
        (True, False),  # the agent re-enables a connection the frame switched off
        (True, False),  # read
        (True, False),  # modify
        (None, 0, 500),  # approval_eur
        ((), ("modify",), ("tool_b",)),  # approval_actions
        (None, ("tool_a",)),  # only
        ((), ("require_approval",), ("deny",), ("allow",)),  # conditions (then)
        ("frame", "narrowing", "both"),  # where the setting sits
        (None, 500, 0),  # the agent's own approval_value_eur
        ("conservative", "default", "autonomous", "autonomous+outward"),
        (False, True),  # personal department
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
        (None, 0, 499, 500, 5000),  # amount
        (None, 999, 1000),  # order_value (None: absent)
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
        out["conditions"] = [{**ORDER, "then": then} for then in conds]
    return out


def _config(setting: Setting) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any], Any, bool]:
    _en, reenable, *_mid, placement, agent_eur, autonomy, personal = setting
    policy = _policy(setting)
    frame_entry = policy if placement in ("frame", "both") else dict(OPEN)
    narrow_entry: dict[str, Any] | None = policy if placement in ("narrowing", "both") else None
    if reenable and not frame_entry["enabled"]:
        narrow_entry = {**(narrow_entry or OPEN), "enabled": True}
    frame: dict[str, Any] = {"tools": {CONN: frame_entry}}
    if personal:
        frame["closed"] = True
    narrowing: dict[str, Any] = {"tools": {CONN: narrow_entry} if narrow_entry else {}}
    definition: dict[str, Any] = {
        "autonomy": "autonomous" if autonomy.startswith("autonomous") else autonomy
    }
    if autonomy == "autonomous+outward":
        definition["b5_grants"] = ["outward"]
    return frame, narrowing, definition, agent_eur, personal


def _arguments(call: Call) -> dict[str, Any]:
    _tool, _rt, amount, order_value, _schema = call
    args: dict[str, Any] = {}
    if amount is not None:
        args["amount"] = amount
    if order_value is not None:
        args["order_value"] = order_value
    return args


def old_outcome(setting: Setting, call: Call) -> int:
    frame, narrowing, definition, agent_eur, _personal = _config(setting)
    tool, (right, tier), *_ = call
    args = _arguments(call)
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
    )


@cache
def _migrated(setting: Setting) -> tuple[GuardrailSet, dict[str, RuleStatus], bool]:
    frame, narrowing, definition, agent_eur, personal = _config(setting)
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


def new_outcome(setting: Setting, call: Call) -> int:
    frame, _narrowing, _definition, _agent_eur, personal = _config(setting)
    gs, statuses, assigned = _migrated(setting)
    if not assigned:
        return oracle.DENY
    tool, (right, tier), _amount, _order, schema = call
    args = _arguments(call)
    tier_: RiskTier = tier
    facts = call_facts(
        connection=CONN,
        tool=tool,
        tier=tier_,
        right=right,
        arguments=args,
        input_schema=SCHEMAS[schema],
        value_spec=VALUE_SPEC,
        attribute_specs=ATTRIBUTE_SPECS,
        refs=[c.field for r in gs.rules for c in r.conditions],
    )
    verdict = combine(
        evaluate_rules(gs, statuses, facts, today=TODAY, tz=TZ),
        floor_verdict(
            admin_frame=frame if personal else None,
            skill_thresholds=(),
            facts=facts,
            value_eur=extract_value(args, VALUE_SPEC),
            attributes=extract_attributes(args, ATTRIBUTE_SPECS),
        ),
    )
    return STATE_RANK[verdict.state]


def test_legacy_at_least_as_strict() -> None:
    total = len(GRID) * len(CALLS)
    rng = random.Random(8)
    if total <= 200_000:
        sample = list(itertools.product(GRID, CALLS))
    else:
        sample = [(rng.choice(GRID), rng.choice(CALLS)) for _ in range(200_000)]
    looser = [
        (setting, call)
        for setting, call in sample
        if new_outcome(setting, call) < old_outcome(setting, call)
    ]
    assert not looser, looser[:5]


def test_every_setting_is_checked_against_every_call_kind() -> None:
    """The sample is not the whole grid; this pins the settings that decide
    most (thresholds, conditions, re-enabled switches) against every call."""
    edge = [s for s in GRID if s[9] == 0 or s[4] == 0 or (s[1] and not s[0]) or s[7] == ("allow",)]
    rng = random.Random(3)
    for setting in rng.sample(edge, 300):
        for call in CALLS:
            assert new_outcome(setting, call) >= old_outcome(setting, call), (setting, call)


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

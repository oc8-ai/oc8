"""`oc8.guardrails.evaluate`: the per-call verdict from an agent's rules,
under the owner-approved precedence, and the floor no rule can loosen."""

from __future__ import annotations

import itertools
from typing import Any

import pytest

from oc8.agent.harness.stages.b_risk_tier import RiskTier
from oc8.authz.pdp import UsageLimit
from oc8.guardrails.compare import FieldValue
from oc8.guardrails.evaluate import (
    Verdict,
    basic_state,
    combine,
    evaluate_rules,
    floor_verdict,
    in_effect,
    kinds_of,
    limits_for,
    rule_applies,
    specificity,
    static_state,
    stricter,
)
from oc8.guardrails.facts import CallFacts
from oc8.guardrails.model import (
    STATE_RANK,
    BasicSetting,
    GuardrailRule,
    GuardrailSet,
    RuleScope,
    RuleStatus,
    State,
    rule_hash,
)

STATES: list[State] = ["auto", "approval", "never"]
TIERS: list[RiskTier] = ["read", "write", "outward", "destructive", "irreversible"]
VALUE = ("capa", "value_eur")
TO = ("arg", "to")

ACTION = {"connection": "mail", "tool": "mail_send"}
CONNECTION = {"connection": "mail"}
OUTWARD = {"kind": "outward"}


def rule(
    rid: str,
    scope: dict[str, Any],
    state: State | None,
    *,
    conditions: list[dict[str, Any]] | None = None,
    **extra: Any,
) -> GuardrailRule:
    return GuardrailRule.model_validate(
        {
            "id": rid,
            "scope": scope,
            "state": state,
            "conditions": conditions or [],
            "accepted": True,
            **extra,
        }
    )


def value_cond(op: str, value: Any, then: State | None) -> dict[str, Any]:
    return {
        "field": {"source": "capa", "key": "value_eur"},
        "type": "number",
        "op": op,
        "value": value,
        "then": then,
    }


def to_cond(op: str, value: Any, then: State | None) -> dict[str, Any]:
    return {
        "field": {"source": "arg", "path": "to"},
        "type": "text",
        "op": op,
        "value": value,
        "then": then,
    }


def ok(r: GuardrailRule) -> RuleStatus:
    return RuleStatus(rule_hash=rule_hash(r), check="checkable", detail={})


def gset(
    *rules: GuardrailRule, basic: BasicSetting = "ausgewogen", broken: bool = False
) -> GuardrailSet:
    return GuardrailSet(basic=basic, rules=list(rules), broken=broken)


def all_ok(gs: GuardrailSet) -> dict[str, RuleStatus]:
    return {r.id: ok(r) for r in gs.rules}


def call(
    tier: RiskTier = "outward",
    *,
    tool: str = "mail_send",
    connection: str = "mail",
    right: str = "modify",
    values: dict[tuple[str, str], FieldValue] | None = None,
) -> CallFacts:
    return CallFacts(
        connection=connection,
        tool=tool,
        tier=tier,
        right="read" if right == "read" else "modify",
        values=values or {},
    )


def money(v: float | None) -> dict[tuple[str, str], FieldValue]:
    return {VALUE: FieldValue(True, v is not None, v)}


def run(gs: GuardrailSet, facts: CallFacts | None = None, statuses: Any = None) -> Verdict:
    return evaluate_rules(gs, all_ok(gs) if statuses is None else statuses, facts or call())


# --- the basic setting ------------------------------------------------------


@pytest.mark.parametrize(
    "basic,tier,expected",
    [
        ("vorsichtig", "read", "auto"),
        ("vorsichtig", "write", "approval"),
        ("vorsichtig", "outward", "approval"),
        ("vorsichtig", "destructive", "approval"),
        ("vorsichtig", "irreversible", "approval"),
        ("ausgewogen", "read", "auto"),
        ("ausgewogen", "write", "auto"),
        ("ausgewogen", "outward", "approval"),
        ("ausgewogen", "destructive", "approval"),
        ("ausgewogen", "irreversible", "approval"),
        ("selbststaendig", "read", "auto"),
        ("selbststaendig", "write", "auto"),
        ("selbststaendig", "outward", "auto"),
        ("selbststaendig", "destructive", "approval"),
        ("selbststaendig", "irreversible", "approval"),
    ],
)
def test_tiles_table(basic: BasicSetting, tier: RiskTier, expected: State) -> None:
    assert basic_state(basic, tier) == expected


def test_no_rule_falls_back_to_basic() -> None:
    v = run(gset(basic="selbststaendig"), call("write"))
    assert (v.state, v.source) == ("auto", "basic")


# --- the building blocks ----------------------------------------------------


def test_kinds_of() -> None:
    assert kinds_of("read", "read") == {"read"}
    assert kinds_of("write", "modify") == {"change", "write"}
    assert kinds_of("outward", "modify") == {"change", "outward"}
    assert kinds_of("destructive", "modify") == {"change", "delete"}
    assert kinds_of("irreversible", "modify") == {"change", "delete"}


def test_specificity() -> None:
    assert specificity(RuleScope(connection="m", tool="t")) == 4
    assert specificity(RuleScope(connection="m", kind="outward")) == 3
    assert specificity(RuleScope(connection="m")) == 2
    assert specificity(RuleScope(connection="m", except_tools=["t"])) == 2
    assert specificity(RuleScope(kind="outward")) == 2
    assert specificity(RuleScope()) == 1


def test_rule_applies() -> None:
    kinds = kinds_of("outward", "modify")
    assert rule_applies(rule("a", ACTION, "auto"), connection="mail", tool="mail_send", kinds=kinds)
    assert not rule_applies(rule("a", ACTION, "auto"), connection="mail", tool="x", kinds=kinds)
    assert not rule_applies(rule("a", CONNECTION, "auto"), connection="erp", tool="x", kinds=kinds)
    assert rule_applies(rule("a", OUTWARD, "auto"), connection="erp", tool="x", kinds=kinds)
    assert not rule_applies(
        rule("a", {"kind": "delete"}, "auto"), connection="m", tool="x", kinds=kinds
    )
    excepted = rule("a", {"connection": "mail", "except_tools": ["mail_send"]}, "auto")
    assert not rule_applies(excepted, connection="mail", tool="mail_send", kinds=kinds)
    assert rule_applies(excepted, connection="mail", tool="mail_draft", kinds=kinds)


def test_in_effect() -> None:
    r = rule("a", ACTION, "auto")
    assert in_effect(r, ok(r))
    assert not in_effect(r, None)
    assert not in_effect(r, RuleStatus(rule_hash=rule_hash(r), check="pending", detail={}))
    assert not in_effect(r, RuleStatus(rule_hash="stale", check="checkable", detail={}))
    assert not in_effect(r.model_copy(update={"accepted": False}), ok(r))


def test_stricter() -> None:
    assert stricter("auto", "approval") == "approval"
    assert stricter("never", "approval") == "never"
    assert stricter("auto", "auto") == "auto"


# --- precedence -------------------------------------------------------------


def test_row_state_beats_basic() -> None:
    v = run(gset(rule("a", ACTION, "approval"), basic="selbststaendig"), call("write"))
    assert (v.state, v.source, v.rule_id) == ("approval", "row", "a")
    v = run(gset(rule("a", ACTION, "auto"), basic="vorsichtig"), call("write"))
    assert (v.state, v.source) == ("auto", "row")


def test_never_beats_more_specific_auto() -> None:
    gs = gset(rule("c", CONNECTION, "never"), rule("a", ACTION, "auto"))
    v = run(gs)
    assert (v.state, v.rule_id) == ("never", "c")


def test_never_condition_beats_action_auto() -> None:
    gs = gset(
        rule("k", OUTWARD, None, conditions=[to_cond("ends_with", "@gmail.com", "never")]),
        rule("a", ACTION, "auto"),
    )
    v = run(gs, call(values={TO: FieldValue(True, True, ["x@gmail.com"])}))
    assert (v.state, v.source, v.rule_id) == ("never", "condition", "k")
    v = run(gs, call(values={TO: FieldValue(True, True, ["x@firma.de"])}))
    assert (v.state, v.rule_id) == ("auto", "a")


def test_action_rule_beats_connection_rule() -> None:
    v = run(gset(rule("c", CONNECTION, "approval"), rule("a", ACTION, "auto")))
    assert (v.state, v.rule_id) == ("auto", "a")


def test_connection_and_kind_tie_goes_stricter() -> None:
    v = run(gset(rule("c", CONNECTION, "auto"), rule("k", OUTWARD, "approval")))
    assert (v.state, v.source, v.rule_id) == ("approval", "rule", "k")


def test_connection_with_kind_beats_connection() -> None:
    gs = gset(
        rule("c", CONNECTION, "approval"),
        rule("ck", {"connection": "mail", "kind": "outward"}, "auto"),
    )
    assert run(gs).state == "auto"


def test_matched_condition_beats_base_state() -> None:
    gs = gset(rule("a", ACTION, "approval", conditions=[value_cond("lte", 5000, "auto")]))
    v = run(gs, call(values=money(4000)))
    assert (v.state, v.source) == ("auto", "condition")
    v = run(gs, call(values=money(6000)))
    assert (v.state, v.source) == ("approval", "row")


def test_condition_beats_same_or_narrower_base_state() -> None:
    gs = gset(
        rule("c", CONNECTION, "approval", conditions=[value_cond("lte", 5000, "auto")]),
        rule("k", OUTWARD, "approval"),
        basic="vorsichtig",
    )
    v = run(gs, call(values=money(100)))
    assert (v.state, v.source, v.rule_id) == ("auto", "condition", "c")


def test_broader_condition_vs_narrower_row_stricter_wins() -> None:
    loosening = rule("c", CONNECTION, None, conditions=[value_cond("lte", 5000, "auto")])
    v = run(gset(loosening, rule("a", ACTION, "approval")), call(values=money(100)))
    assert (v.state, v.rule_id) == ("approval", "a")
    tightening = rule("c", CONNECTION, None, conditions=[value_cond("gt", 5000, "approval")])
    v = run(gset(tightening, rule("a", ACTION, "auto")), call(values=money(9000)))
    assert (v.state, v.source, v.rule_id) == ("approval", "condition", "c")


def test_narrower_condition_beats_broader_condition() -> None:
    gs = gset(
        rule("k", OUTWARD, None, conditions=[value_cond("gt", 1000, "approval")]),
        rule("a", ACTION, None, conditions=[value_cond("lte", 5000, "auto")]),
    )
    v = run(gs, call(values=money(2000)))
    assert (v.state, v.rule_id) == ("auto", "a")


@pytest.mark.parametrize("a,b", list(itertools.product(STATES, STATES)))
def test_equal_specificity_stricter_wins(a: State, b: State) -> None:
    gs = gset(rule("c", CONNECTION, a), rule("k", OUTWARD, b))
    expected = a if STATE_RANK[a] >= STATE_RANK[b] else b
    assert run(gs).state == expected


def test_multiple_matching_conditions_strictest_wins() -> None:
    gs = gset(
        rule(
            "a",
            ACTION,
            "approval",
            conditions=[value_cond("lte", 5000, "auto"), value_cond("gt", 10, "approval")],
        )
    )
    v = run(gs, call(values=money(100)))
    assert (v.state, v.source) == ("approval", "condition")


def test_inherit_rule_without_match_falls_through() -> None:
    gs = gset(
        rule("a", ACTION, None, conditions=[value_cond("gt", 5000, "approval")]),
        basic="selbststaendig",
    )
    v = run(gs, call(values=money(100)))
    assert (v.state, v.source) == ("auto", "basic")


def test_inherit_condition_falls_back_to_the_rule_state() -> None:
    gs = gset(rule("a", ACTION, "approval", conditions=[value_cond("gt", 5000, None)]))
    v = run(gs, call(values=money(9000)))
    assert (v.state, v.source) == ("approval", "row")


# --- strict, doubt, broken --------------------------------------------------


def _pending(r: GuardrailRule) -> RuleStatus:
    return RuleStatus(rule_hash=rule_hash(r), check="pending", detail={})


def _uncheckable(r: GuardrailRule) -> RuleStatus:
    return RuleStatus(rule_hash=rule_hash(r), check="uncheckable", detail={})


def _stale(r: GuardrailRule) -> RuleStatus:
    return RuleStatus(rule_hash="stale", check="checkable", detail={})


@pytest.mark.parametrize("status", [None, _pending, _uncheckable, _stale])
def test_not_in_effect_counts_strict(status: Any) -> None:
    auto = rule("a", ACTION, "auto")
    statuses = {} if status is None else {"a": status(auto)}
    v = run(gset(auto, basic="selbststaendig"), statuses=statuses)
    assert (v.state, v.source, v.rule_id) == ("approval", "strict", "a")
    never = rule("n", ACTION, "never")
    statuses = {} if status is None else {"n": status(never)}
    v = run(gset(never), statuses=statuses)
    assert (v.state, v.source) == ("never", "strict")


def test_unaccepted_rule_counts_strict() -> None:
    r = rule("a", ACTION, "auto", accepted=False)
    v = run(gset(r, basic="selbststaendig"))
    assert (v.state, v.source) == ("approval", "strict")


def test_a_strict_broad_rule_still_floors_a_narrower_row() -> None:
    pending = rule("c", CONNECTION, "auto")
    row = rule("a", ACTION, "auto")
    v = run(gset(pending, row), statuses={"a": ok(row)})
    assert (v.state, v.source, v.rule_id) == ("approval", "strict", "c")


def test_doubt_is_approval_unless_never() -> None:
    gs = gset(rule("a", ACTION, "auto", conditions=[value_cond("gt", 5000, "approval")]))
    v = run(gs, call(values=money(None)))
    assert (v.state, v.source) == ("approval", "doubt")
    gs = gset(
        rule("a", ACTION, "auto", conditions=[value_cond("gt", 5000, "approval")]),
        rule("n", OUTWARD, "never"),
    )
    assert run(gs, call(values=money(None))).state == "never"


def test_doubt_on_a_negated_op_is_not_a_match() -> None:
    gs = gset(rule("a", ACTION, "approval", conditions=[to_cond("not_one_of", ["x@y.de"], "auto")]))
    v = run(gs, call(values={TO: FieldValue(True, False, None)}))
    assert (v.state, v.source) == ("approval", "doubt")


def test_a_missing_field_entry_is_doubt() -> None:
    gs = gset(rule("a", ACTION, "auto", conditions=[value_cond("gt", 5000, "approval")]))
    assert run(gs, call(values={})).source == "doubt"


def test_broken_set_fails_closed() -> None:
    for tier in TIERS:
        v = run(gset(basic="selbststaendig", broken=True), call(tier))
        assert (v.state, v.source) == ("approval", "broken")
    gs = gset(rule("a", ACTION, "auto"), basic="selbststaendig", broken=True)
    assert run(gs, call("read", right="read")).state == "approval"
    assert run(gs, call("write")).state == "approval"


def test_broken_set_keeps_a_kept_never() -> None:
    gs = gset(rule("n", CONNECTION, "never"), basic="selbststaendig", broken=True)
    v = run(gs, statuses={})
    assert (v.state, v.rule_id) == ("never", "n")
    other = call(connection="erp", tool="x")
    assert run(gs, other, statuses={}).state == "approval"


# --- the risk floor and yields_to_conditions --------------------------------


@pytest.mark.parametrize("tier", ["destructive", "irreversible"])
def test_risk_floor_caps_broad_auto(tier: RiskTier) -> None:
    for scope in (CONNECTION, {"kind": "delete"}, {}):
        v = run(gset(rule("r", scope, "auto")), call(tier))
        assert (v.state, v.source) == ("approval", "risk_floor")
    v = run(gset(rule("a", ACTION, "auto")), call(tier))
    assert (v.state, v.source) == ("approval", "risk_floor")
    v = run(gset(rule("a", ACTION, "auto", risk_acknowledged=True)), call(tier))
    assert (v.state, v.source) == ("auto", "row")


def test_risk_floor_caps_a_broad_auto_condition() -> None:
    gs = gset(rule("c", CONNECTION, "approval", conditions=[value_cond("lte", 10, "auto")]))
    assert run(gs, call("destructive", values=money(1))).state == "approval"


def test_yields_to_conditions() -> None:
    gs = gset(
        rule("c", CONNECTION, None, conditions=[value_cond("gt", 1000, "approval")]),
        rule("a", ACTION, "auto", origin="approval_card", yields_to_conditions=True),
    )
    v = run(gs, call(values=money(2000)))
    assert (v.state, v.rule_id) == ("approval", "c")
    v = run(gs, call(values=money(10)))
    assert (v.state, v.rule_id) == ("auto", "a")


def test_yields_to_a_condition_that_lost_on_specificity() -> None:
    gs = gset(
        rule("k", OUTWARD, None, conditions=[value_cond("gt", 1000, "approval")]),
        rule(
            "a",
            ACTION,
            None,
            conditions=[value_cond("lte", 5000, "auto")],
            yields_to_conditions=True,
        ),
    )
    assert run(gs, call(values=money(2000))).state == "approval"
    plain = gset(
        rule("k", OUTWARD, None, conditions=[value_cond("gt", 1000, "approval")]),
        rule("a", ACTION, None, conditions=[value_cond("lte", 5000, "auto")]),
    )
    assert run(plain, call(values=money(2000))).state == "auto"


def test_stage2_slots_are_doubt() -> None:
    record = {
        "field": {"source": "record", "check_path": {"m": "x"}},
        "type": "text",
        "op": "eq",
        "value": "a",
    }
    gs = gset(rule("a", ACTION, "auto", conditions=[{**record, "then": "auto"}]))
    v = run(gs)
    assert (v.state, v.source) == ("approval", "doubt")
    gs = gset(
        rule("o", {"connection": "mail", "own_action": "big_order"}, "auto"), basic="selbststaendig"
    )
    v = run(gs, call("write"))
    assert (v.state, v.source) == ("approval", "doubt")


# --- static_state -----------------------------------------------------------


def test_static_state_hides_only_unconditional_never() -> None:
    gs = gset(rule("k", OUTWARD, None, conditions=[to_cond("ends_with", "@gmail.com", "never")]))
    v = static_state(
        gs, all_ok(gs), connection="mail", tool="mail_send", tier="outward", right="modify"
    )
    assert v.state != "never"
    gs = gset(rule("n", CONNECTION, "never"))
    v = static_state(
        gs, all_ok(gs), connection="mail", tool="mail_send", tier="outward", right="modify"
    )
    assert v.state == "never"


def test_static_state_uses_unconditional_parts() -> None:
    gs = gset(
        rule("a", ACTION, "approval", conditions=[value_cond("lte", 10, "auto")]),
        basic="selbststaendig",
    )
    v = static_state(
        gs, all_ok(gs), connection="mail", tool="mail_send", tier="outward", right="modify"
    )
    assert (v.state, v.source) == ("approval", "row")
    v = static_state(
        gset(basic="selbststaendig", broken=True),
        {},
        connection="m",
        tool="t",
        tier="read",
        right="read",
    )
    assert (v.state, v.source) == ("approval", "broken")


# --- limits -----------------------------------------------------------------


def test_limits_for_collects_limits_regardless_of_status() -> None:
    gs = gset(
        rule("a", ACTION, None, limit={"max": 5, "per": "day"}, accepted=False),
        rule("c", CONNECTION, None, limit={"max": 50, "per": "hour"}),
        rule(
            "t",
            CONNECTION,
            None,
            limit={"max": 9, "per": "day", "tools": ["mail_send", "mail_reply"]},
        ),
        rule("other", {"connection": "erp"}, None, limit={"max": 1, "per": "day"}),
    )
    got = limits_for(gs, connection="mail", tool="mail_send", kinds=kinds_of("outward", "modify"))
    assert got == (
        UsageLimit(tools=("mail_send",), max=5, per="day"),
        UsageLimit(tools=("*",), max=50, per="hour"),
        UsageLimit(tools=("mail_send", "mail_reply"), max=9, per="day"),
    )


def test_limits_for_ignores_kind_and_all_scope_limits() -> None:
    gs = gset(
        rule("k", OUTWARD, None, limit={"max": 5, "per": "day"}),
        rule("all", {}, None, limit={"max": 5, "per": "day"}),
        rule("ck", {"connection": "mail", "kind": "outward"}, None, limit={"max": 5, "per": "day"}),
    )
    assert (
        limits_for(gs, connection="mail", tool="mail_send", kinds=kinds_of("outward", "modify"))
        == ()
    )


# --- the floor --------------------------------------------------------------

CLOSED_FRAME: dict[str, Any] = {
    "closed": True,
    "tools": {"mail": {"enabled": True, "read": True, "modify": True, "only": ["mail_draft"]}},
}


def test_admin_floor_cannot_be_loosened() -> None:
    facts = call("write")
    rules = run(gset(rule("a", ACTION, "auto")), facts)
    floor = floor_verdict(
        admin_frame=CLOSED_FRAME, skill_thresholds=(), facts=facts, value_eur=None, attributes={}
    )
    assert floor is not None and (floor.state, floor.source) == ("never", "admin")
    assert floor.reason_code
    assert combine(rules, floor).state == "never"

    frame = {
        "closed": True,
        "tools": {"mail": {"enabled": True, "read": True, "modify": True, "approval_eur": 0}},
    }
    floor = floor_verdict(
        admin_frame=frame, skill_thresholds=(), facts=facts, value_eur=None, attributes={}
    )
    assert floor is not None and (floor.state, floor.source) == ("approval", "admin")
    assert combine(rules, floor).state == "approval"


def test_an_open_admin_frame_adds_no_floor() -> None:
    open_frame: dict[str, Any] = {"tools": {}}
    assert (
        floor_verdict(
            admin_frame=open_frame, skill_thresholds=(), facts=call(), value_eur=None, attributes={}
        )
        is None
    )
    assert (
        floor_verdict(
            admin_frame=None, skill_thresholds=(), facts=call(), value_eur=None, attributes={}
        )
        is None
    )


def test_skill_threshold_floor() -> None:
    facts = call("write")
    rules = run(gset(rule("a", ACTION, "auto")), facts)
    floor = floor_verdict(
        admin_frame=None, skill_thresholds=[None, 1000], facts=facts, value_eur=2000, attributes={}
    )
    assert floor is not None and (floor.state, floor.source) == ("approval", "skill")
    assert combine(rules, floor).state == "approval"
    assert (
        floor_verdict(
            admin_frame=None, skill_thresholds=[1000], facts=facts, value_eur=10, attributes={}
        )
        is None
    )
    zero = floor_verdict(
        admin_frame=None, skill_thresholds=[0], facts=facts, value_eur=None, attributes={}
    )
    assert zero is not None and zero.state == "approval"
    assert (
        floor_verdict(
            admin_frame=None, skill_thresholds=[None], facts=facts, value_eur=9e9, attributes={}
        )
        is None
    )


def test_combine_keeps_the_rule_verdict_on_a_tie() -> None:
    rules = Verdict("approval", "row", rule_id="a")
    assert combine(rules, Verdict("approval", "skill")).rule_id == "a"
    assert combine(rules, None) is rules
    assert combine(rules, Verdict("never", "admin")).source == "admin"


# --- the exhaustive property ------------------------------------------------

_SCOPES: list[dict[str, Any]] = [
    ACTION,
    CONNECTION,
    OUTWARD,
    {"kind": "change"},
    {},
    {"connection": "mail", "except_tools": ["mail_reply"]},
]
_COND_THEN: list[State] = ["auto", "approval", "never"]


def _variants() -> list[tuple[GuardrailRule, bool]]:
    out: list[tuple[GuardrailRule, bool]] = []
    n = 0
    for scope in _SCOPES:
        for state in STATES:
            for effective in (True, False):
                n += 1
                out.append((rule(f"r{n}", scope, state), effective))
        for then in _COND_THEN:
            for effective in (True, False):
                n += 1
                out.append(
                    (
                        rule(f"r{n}", scope, None, conditions=[value_cond("gt", 100, then)]),
                        effective,
                    )
                )
    for effective in (True, False):
        n += 1
        out.append((rule(f"r{n}", ACTION, "auto", risk_acknowledged=True), effective))
    return out


def _own_never(r: GuardrailRule, value: float) -> bool:
    # A matched `never` condition holds even while its rule is not in effect.
    if r.state == "never":
        return True
    return any(c.then == "never" and value > 100 for c in r.conditions)


@pytest.mark.parametrize("tier", TIERS)
def test_exhaustive_never_dominates(tier: RiskTier) -> None:
    variants = _variants()
    facts = call(tier, right="read" if tier == "read" else "modify", values=money(500))
    kinds = kinds_of(tier, facts.right)
    for (r1, e1), (r2, e2) in itertools.combinations(variants, 2):
        gs = gset(r1, r2, basic="selbststaendig")
        statuses = {r.id: ok(r) for r, e in ((r1, e1), (r2, e2)) if e}
        v = evaluate_rules(gs, statuses, facts)
        applicable = [
            (r, e)
            for r, e in ((r1, e1), (r2, e2))
            if rule_applies(r, connection="mail", tool="mail_send", kinds=kinds)
        ]
        if any(_own_never(r, 500) for r, _ in applicable):
            assert v.state == "never", (r1, e1, r2, e2)
        for r, e in applicable:
            if not e:
                assert (
                    STATE_RANK[v.state] >= STATE_RANK[stricter("approval", r.state or "approval")]
                ), (r, v)
        if tier in ("destructive", "irreversible") and not any(
            r.risk_acknowledged and r.scope.tool and e for r, e in applicable
        ):
            assert v.state != "auto", (r1, e1, r2, e2, v)

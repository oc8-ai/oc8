"""`oc8.guardrails.evaluate`: the per-call verdict from an agent's rules,
under the owner-approved precedence, and the floor no rule can loosen."""

from __future__ import annotations

import datetime as dt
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
from oc8.guardrails.facts import CallFacts, call_facts, field_key
from oc8.guardrails.model import (
    STATE_RANK,
    ActionKind,
    BasicSetting,
    CheckPath,
    FieldRef,
    GuardrailRule,
    GuardrailSet,
    JsonScalar,
    OwnAction,
    RuleScope,
    RuleStatus,
    State,
    own_action_id,
    rule_hash,
)

TODAY = dt.date(2026, 12, 8)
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
    return evaluate_rules(
        gs, all_ok(gs) if statuses is None else statuses, facts or call(), today=TODAY
    )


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


def test_a_pending_tightening_rule_floors_a_narrower_row() -> None:
    row = rule("a", ACTION, "auto")
    for pending in (
        rule("c", CONNECTION, "approval"),
        rule("c", CONNECTION, None, conditions=[value_cond("gt", 10, "approval")]),
        rule("c", CONNECTION, None, limit={"max": 5, "per": "day"}),
    ):
        v = run(gset(pending, row), call(values=money(1)), statuses={"a": ok(row)})
        assert (v.state, v.source, v.rule_id) == ("approval", "strict", "c")


def test_a_pending_loosening_rule_counts_approval_at_its_own_scope() -> None:
    row = rule("a", ACTION, "auto")
    for pending in (
        rule("c", CONNECTION, "auto"),
        rule("c", CONNECTION, None, conditions=[value_cond("gt", 10, "auto")]),
    ):
        v = run(gset(pending, row), call(values=money(50)), statuses={"a": ok(row)})
        assert (v.state, v.rule_id) == ("auto", "a")
        v = run(gset(pending, basic="selbststaendig"), call(values=money(50)), statuses={})
        assert (v.state, v.source, v.rule_id) == ("approval", "strict", "c")


def test_a_pending_never_condition_holds_on_doubt() -> None:
    pending = rule("c", CONNECTION, None, conditions=[value_cond("gt", 10, "never")])
    assert run(gset(pending), call(values=money(None)), statuses={}).state == "never"
    assert run(gset(pending), call(values=money(5)), statuses={}).state == "approval"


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
    assert (v.state, v.source) == ("approval", "row")


@pytest.mark.parametrize("to", ["a@firma.de, x@evil.com", ["a@firma.de", "x@evil.com"]])
def test_a_loosening_approval_needs_every_recipient(to: Any) -> None:
    gs = gset(
        rule("a", ACTION, "never", conditions=[to_cond("ends_with", "@firma.de", "approval")])
    )
    assert run(gs, call(values={TO: FieldValue(True, True, to)})).state == "never"
    assert run(gs, call(values={TO: FieldValue(True, True, ["a@firma.de"])})).state == "approval"


def test_a_lookalike_at_sign_does_not_evade_a_never() -> None:
    gs = gset(rule("a", ACTION, "auto", conditions=[to_cond("ends_with", "@evil.com", "never")]))
    v = run(gs, call(values={TO: FieldValue(True, True, "x\uff20evil.com")}))
    assert v.state == "never"


def test_a_quoted_local_part_does_not_evade_a_never() -> None:
    gs = gset(rule("a", ACTION, "auto", conditions=[to_cond("eq", "ceo@firma.de", "never")]))
    v = run(gs, call(values={TO: FieldValue(True, True, '"ceo"@firma.de')}))
    assert v.state == "never"


def test_doubt_never_loosens_a_condition() -> None:
    # Loosening in doubt: no match.
    gs = gset(rule("a", ACTION, "approval", conditions=[value_cond("lte", 5000, "auto")]))
    assert run(gs, call(values=money(None))).state == "approval"
    # "approval" under a "never" base loosens, too.
    gs = gset(rule("a", ACTION, "never", conditions=[value_cond("lte", 5000, "approval")]))
    assert run(gs, call(values=money(None))).state == "never"
    # Tightening in doubt: matched with its `then`.
    gs = gset(rule("a", ACTION, "auto", conditions=[value_cond("gt", 5000, "never")]))
    v = run(gs, call(values=money(None)))
    assert (v.state, v.source) == ("never", "doubt")


def test_doubt_in_a_redundant_loosening_condition_needs_no_approval() -> None:
    gs = gset(rule("a", ACTION, "auto", conditions=[value_cond("lte", 5000, "auto")]))
    v = run(gs, call(values=money(None)))
    assert (v.state, v.source) == ("auto", "row")


def test_doubt_tightening_competes_like_a_matched_condition() -> None:
    gs = gset(
        rule("k", OUTWARD, None, conditions=[value_cond("gt", 1000, "approval")]),
        rule("a", ACTION, None, conditions=[value_cond("lte", 5000, "auto")]),
    )
    # Unknown value: the narrower loosening condition does not match; the
    # broader tightening one counts as matched.
    v = run(gs, call(values=money(None)))
    assert (v.state, v.source, v.rule_id) == ("approval", "doubt", "k")


@pytest.mark.parametrize("order", [1, -1])
def test_ties_are_independent_of_rule_order(order: int) -> None:
    rules = [rule("z", CONNECTION, "approval"), rule("b", OUTWARD, "approval")]
    v = run(gset(*rules[::order]))
    assert (v.source, v.rule_id) == ("rule", "b")
    rules = [
        rule("z", CONNECTION, None, conditions=[value_cond("gt", 10, "approval")]),
        rule("a", ACTION, "approval"),
    ]
    v = run(gset(*rules[::order]), call(values=money(50)))
    assert (v.source, v.rule_id) == ("condition", "z")
    rules = [rule("n2", CONNECTION, "never"), rule("n1", OUTWARD, "never")]
    assert run(gset(*rules[::order])).rule_id == "n1"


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


def test_an_uncleared_auto_condition_does_not_outrank_an_acknowledged_row() -> None:
    gs = gset(
        rule("c", ACTION, None, conditions=[value_cond("gt", 100, "auto")]),
        rule("a", ACTION, "auto", risk_acknowledged=True),
    )
    v = run(gs, call("destructive", values=money(500)))
    assert (v.state, v.rule_id) == ("auto", "a")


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
    check_path = CheckPath(
        read_tool="get_record",
        from_call={"record_id": "id"},
        id_arg="record_id",
        response_id="id",
        field="state",
    )
    record_ref = FieldRef(source="record", check_path=check_path)
    record = {"field": record_ref.model_dump(), "type": "text", "op": "eq", "value": "a"}
    facts = call_facts(
        connection="mail",
        tool="mail_send",
        tier="outward",
        right="modify",
        arguments={"to": "a@b.de"},
        input_schema=None,
        value_spec=None,
        attribute_specs=[],
        refs=[record_ref],
    )
    gs = gset(rule("a", ACTION, "auto", conditions=[{**record, "then": "approval"}]))
    v = run(gs, facts)
    assert (v.state, v.source) == ("approval", "doubt")
    gs = gset(rule("a", ACTION, "approval", conditions=[{**record, "then": "auto"}]))
    assert run(gs, facts).state == "approval"
    own = {"connection": "mail", "tool": "mail_send", "own_action": "big_order"}
    gs = gset(rule("o", own, "auto"), basic="selbststaendig")
    v = run(gs, call("write"))
    assert (v.state, v.source) == ("approval", "doubt")
    v = run(gset(rule("o", own, "never")), call("write"))
    assert (v.state, v.rule_id) == ("never", "o")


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
_DANGLING: dict[str, Any] = {"connection": "mail", "tool": "mail_send", "own_action": "oa_gone"}
_BASICS: list[BasicSetting] = ["vorsichtig", "ausgewogen", "selbststaendig"]
_FIRMA = ["a@firma.de", "b@firma.de"]
_EVIL = ["x@evil.com"]
_MIXED = ["a@firma.de", "x@evil.com"]
#: name -> (value_eur, recipients)
_SCENARIOS: dict[str, tuple[float | None, list[str]]] = {
    "hi": (500, _FIRMA),
    "lo": (50, _FIRMA),
    "none": (None, _FIRMA),
    "evil": (500, _EVIL),
    "mixed": (500, _MIXED),
}


def _variants() -> list[tuple[GuardrailRule, bool]]:
    out: list[tuple[GuardrailRule, bool]] = []
    n = 0

    def add(r: dict[str, Any], state: State | None, *, both: bool = True, **kw: Any) -> None:
        nonlocal n
        for effective in (True, False) if both else (True,):
            n += 1
            out.append((rule(f"r{n}", r, state, **kw), effective))

    for scope in _SCOPES:
        for state in STATES:
            add(scope, state)
        for then in _COND_THEN:
            add(scope, None, conditions=[value_cond("gt", 100, then)])
        # Inherit: a condition without `then`.
        add(scope, "approval", conditions=[value_cond("gt", 100, None)])
        add(scope, None, conditions=[value_cond("gt", 100, None)])
    # A dangling own-action rule (its own action is not in the set): a
    # doubt floor whatever the call's values, `never` on any `never`.
    for state in STATES:
        add(_DANGLING, state)
    for then in _COND_THEN:
        add(_DANGLING, None, conditions=[value_cond("gt", 100, then)])
        add(_DANGLING, "auto", both=False, conditions=[to_cond("ends_with", "@firma.de", then)])
    # A base state with a different `then`, on a number and on recipients.
    for state, then in itertools.permutations(STATES, 2):
        for scope in (ACTION, CONNECTION, OUTWARD):
            add(scope, state, both=False, conditions=[value_cond("gt", 100, then)])
        for scope in (ACTION, CONNECTION):
            add(scope, state, both=False, conditions=[to_cond("ends_with", "@firma.de", then)])
    add(ACTION, "auto", risk_acknowledged=True)
    return out


def _can_tighten(r: GuardrailRule) -> bool:
    return (
        r.state in ("approval", "never")
        or any(c.then in ("approval", "never") for c in r.conditions)
        or r.limit is not None
    )


def _loosens(then: State, r: GuardrailRule) -> bool:
    return then == "auto" or (r.state is not None and STATE_RANK[then] < STATE_RANK[r.state])


def _outcome(c: Any, r: GuardrailRule, scenario: str) -> str:
    value, to = _SCENARIOS[scenario]
    if c.field.source == "capa":
        return "doubt" if value is None else ("match" if value > 100 else "no_match")
    hits = [a.endswith("@firma.de") for a in to]
    loosening = c.then is not None and _loosens(c.then, r)
    return "match" if (all(hits) if loosening else any(hits)) else "no_match"


def _own_never(r: GuardrailRule, e: bool, scenario: str) -> bool:
    """Whether the rule on its own says never, per the spec."""
    if r.scope.own_action is not None:  # dangling: any `never` holds
        return r.state == "never" or any(c.then == "never" for c in r.conditions)
    outcomes = [(c, _outcome(c, r, scenario)) for c in r.conditions]
    if not e:
        return r.state == "never" or any(
            c.then == "never" and o in ("match", "doubt") for c, o in outcomes
        )
    hits = [
        c.then
        for c, o in outcomes
        if c.then is not None and (o == "match" or (o == "doubt" and not _loosens(c.then, r)))
    ]
    return "never" in hits if hits else r.state == "never"


@pytest.mark.parametrize("basic", _BASICS)
@pytest.mark.parametrize("tier", TIERS)
def test_exhaustive_never_dominates(tier: RiskTier, basic: BasicSetting) -> None:
    variants = _variants()
    right = "read" if tier == "read" else "modify"
    kinds = kinds_of(tier, right)
    calls = {
        name: call(tier, right=right, values={**money(value), TO: FieldValue(True, True, list(to))})
        for name, (value, to) in _SCENARIOS.items()
    }
    for (r1, e1), (r2, e2) in itertools.combinations(variants, 2):
        gs = gset(r1, r2, basic=basic)
        statuses = {r.id: ok(r) for r, e in ((r1, e1), (r2, e2)) if e}
        applicable = [
            (r, e)
            for r, e in ((r1, e1), (r2, e2))
            if rule_applies(r, connection="mail", tool="mail_send", kinds=kinds)
        ]
        ranks: dict[str, int] = {}
        for name, facts in calls.items():
            v = evaluate_rules(gs, statuses, facts, today=TODAY)
            ranks[name] = STATE_RANK[v.state]
            ctx = (r1, e1, r2, e2, name, v)
            if any(_own_never(r, e, name) for r, e in applicable):
                assert v.state == "never", ctx
            for r, e in applicable:
                if r.scope.own_action is not None:
                    assert v.state != "auto", ctx
                if not e and _can_tighten(r):
                    floor = stricter("approval", r.state or "approval")
                    assert STATE_RANK[v.state] >= STATE_RANK[floor], ctx
            if applicable and all(not e and not _can_tighten(r) for r, e in applicable):
                assert v.state == "approval", ctx
            if not applicable:
                assert (v.state, v.source) == (basic_state(basic, tier), "basic"), ctx
            if tier in ("destructive", "irreversible") and not any(
                r.risk_acknowledged and r.scope.tool and e for r, e in applicable
            ):
                assert v.state != "auto", ctx
        # Doubt is never looser than any value it could stand for, and a
        # mixed recipient list never looser than either pure one.
        assert ranks["none"] >= max(ranks["hi"], ranks["lo"]), (r1, e1, r2, e2, ranks)
        assert ranks["mixed"] >= max(ranks["hi"], ranks["evil"]), (r1, e1, r2, e2, ranks)


# --- subaddresses, comparison values, subdomains -----------------------------


def _to(to: Any) -> CallFacts:
    return call(values={TO: FieldValue(True, True, to)})


def _choice_cond(op: str, value: Any, then: State | None) -> dict[str, Any]:
    return {**to_cond(op, value, then), "type": "choice"}


@pytest.mark.parametrize(
    "cond,to",
    [
        (to_cond("eq", "ceo@firma.de", "never"), "ceo+x@firma.de"),
        (to_cond("one_of", ["ceo@firma.de"], "never"), "ceo+x@firma.de"),
        (to_cond("ends_with", "bob@firma.de", "never"), "bob+x@firma.de"),
        (_choice_cond("one_of", ["x@evil.com"], "never"), "x+y@evil.com"),
    ],
)
def test_a_subaddress_does_not_evade_a_tightening_rule(cond: dict[str, Any], to: str) -> None:
    gs = gset(rule("a", ACTION, "auto", conditions=[cond]))
    assert run(gs, _to(to)).state != "auto"


@pytest.mark.parametrize(
    "cond",
    [
        to_cond("neq", "ceo@firma.de", "auto"),
        to_cond("not_one_of", ["ceo@firma.de"], "auto"),
    ],
)
def test_a_subaddress_does_not_loosen_a_negated_rule(cond: dict[str, Any]) -> None:
    gs = gset(rule("a", ACTION, "approval", conditions=[cond]))
    assert run(gs, _to("ceo+x@firma.de")).state == "approval"


def test_a_subaddress_still_matches_its_domain() -> None:
    gs = gset(rule("a", ACTION, "approval", conditions=[to_cond("ends_with", "@firma.de", "auto")]))
    assert run(gs, _to("a+x@firma.de")).state == "auto"


@pytest.mark.parametrize(
    "op,value",
    [
        ("neq", "CEO <ceo@firma.de>"),
        ("not_one_of", ["ceo@firma.de; cfo@firma.de"]),
        ("neq", "ce\u043e@firma.de"),
        ("eq", "a@.firma.de"),
    ],
)
def test_a_non_address_comparison_value_never_loosens(op: str, value: Any) -> None:
    gs = gset(rule("a", ACTION, "approval", conditions=[to_cond(op, value, "auto")]))
    assert run(gs, _to("ceo@firma.de")).state == "approval"


def test_a_tightening_domain_rule_covers_its_subdomains() -> None:
    gs = gset(rule("a", ACTION, "auto", conditions=[to_cond("ends_with", "@evil.com", "never")]))
    assert run(gs, _to("x@mail.evil.com")).state == "never"
    assert run(gs, _to("x@notevil.com")).state == "auto"


def test_a_loosening_domain_rule_pins_the_exact_domain() -> None:
    exact = gset(
        rule("a", ACTION, "approval", conditions=[to_cond("ends_with", "@firma.de", "auto")])
    )
    assert run(exact, _to("x@mail.firma.de")).state == "approval"
    dotted = gset(
        rule("a", ACTION, "approval", conditions=[to_cond("ends_with", ".firma.de", "auto")])
    )
    assert run(dotted, _to("x@mail.firma.de")).state == "auto"


# --- Stage 2: own actions and record values ---------------------------------

M: dict[str, JsonScalar] = {"model": "sale.order", "method": "action_confirm"}
CONFIRM = OwnAction(
    id=own_action_id("odoo", "call_method", M),
    label="Angebote bestätigen",
    connection="odoo",
    tool="call_method",
    match=M,
)
GENERIC = {"connection": "odoo", "tool": "call_method"}
OWN = {**GENERIC, "own_action": CONFIRM.id}


def own_set(*rules: GuardrailRule, basic: BasicSetting = "ausgewogen") -> GuardrailSet:
    return GuardrailSet(basic=basic, rules=list(rules), own_actions=[CONFIRM])


def odoo(
    tier: RiskTier = "write",
    *,
    own: frozenset[str] = frozenset({CONFIRM.id}),
    values: dict[tuple[str, str], FieldValue] | None = None,
) -> CallFacts:
    return CallFacts(
        connection="odoo",
        tool="call_method",
        tier=tier,
        right="modify",
        values=values or {},
        own_actions=own,
    )


def test_specificity_of_an_own_action_is_above_a_tool_row() -> None:
    assert specificity(RuleScope.model_validate(OWN)) == 5


def test_rule_applies_to_an_own_action() -> None:
    r = rule("o", OWN, "auto")
    kinds: frozenset[ActionKind] = frozenset({"change", "write"})
    known = frozenset({CONFIRM.id})
    base: dict[str, Any] = {"connection": "odoo", "tool": "call_method", "kinds": kinds}
    assert rule_applies(r, **base, own_actions=known, known_own=known)
    assert not rule_applies(r, **base, own_actions=frozenset(), known_own=known)
    # An own action the set does not know applies by connection and tool.
    assert rule_applies(r, **base, own_actions=frozenset(), known_own=frozenset())
    assert not rule_applies(
        r, connection="odoo", tool="other", kinds=kinds, own_actions=known, known_own=known
    )


def test_own_action_beats_generic_tool_row() -> None:
    gs = own_set(rule("g", GENERIC, "approval"), rule("o", OWN, "auto"))
    v = run(gs, odoo())
    assert (v.state, v.source, v.rule_id) == ("auto", "own_action", "o")
    gs = own_set(rule("g", GENERIC, "auto"), rule("o", OWN, "approval"))
    assert (run(gs, odoo()).state, run(gs, odoo()).source) == ("approval", "own_action")


def test_generic_never_beats_own_action_auto() -> None:
    gs = own_set(rule("g", GENERIC, "never"), rule("o", OWN, "auto"))
    assert run(gs, odoo()).state == "never"
    gs = own_set(rule("c", {"connection": "odoo"}, "never"), rule("o", OWN, "auto"))
    assert run(gs, odoo()).state == "never"
    gs = own_set(
        rule("k", {"kind": "write"}, None, conditions=[value_cond("gt", 100, "never")]),
        rule("o", OWN, "auto"),
    )
    assert run(gs, odoo(values=money(500))).state == "never"


def test_a_matched_generic_condition_against_an_own_action_auto_goes_stricter() -> None:
    gs = own_set(
        rule("g", GENERIC, None, conditions=[value_cond("gt", 100, "approval")]),
        rule("o", OWN, "auto"),
    )
    assert run(gs, odoo(values=money(500))).state == "approval"
    assert run(gs, odoo(values=money(50))).state == "auto"


def test_own_action_rule_does_not_apply_to_other_calls() -> None:
    gs = own_set(rule("g", GENERIC, "approval"), rule("o", OWN, "auto"))
    v = run(gs, odoo(own=frozenset()))
    assert (v.state, v.rule_id) == ("approval", "g")
    gs = own_set(rule("o", OWN, "never"))
    assert run(gs, odoo(own=frozenset())).state == "auto"  # ausgewogen, write


def test_unknown_own_action_floors_at_approval() -> None:
    missing = {**GENERIC, "own_action": "oa_missing"}
    gs = own_set(rule("o", missing, "auto"), basic="selbststaendig")
    for own in (frozenset(), frozenset({"oa_missing"}), frozenset({CONFIRM.id})):
        v = run(gs, odoo(own=own))
        assert (v.state, v.source) == ("approval", "doubt")
    # Dropped from the set (lenient parsing): the same.
    gs = GuardrailSet(rules=[rule("o", OWN, "auto")])
    v = run(gs, odoo())
    assert (v.state, v.source) == ("approval", "doubt")
    v = run(GuardrailSet(rules=[rule("o", missing, "never")]), odoo(own=frozenset()))
    assert (v.state, v.rule_id) == ("never", "o")


def test_an_own_action_rule_on_another_tool_than_its_own_action_dangles() -> None:
    """A stored rule whose scope differs from its own action's signature
    (refused on save, kept by lenient parsing) is doubt, not silently
    ignored."""
    shifted = {"connection": "odoo", "tool": "write_record", "own_action": CONFIRM.id}
    gs = own_set(rule("o", shifted, "auto"), basic="selbststaendig")
    v = evaluate_rules(
        gs,
        all_ok(gs),
        CallFacts("odoo", "write_record", "write", "modify", {}, frozenset()),
        today=TODAY,
    )
    assert (v.state, v.source) == ("approval", "doubt")


def test_a_pending_own_action_rule_counts_strict() -> None:
    gs = own_set(rule("g", GENERIC, "auto"), rule("o", OWN, "auto"))
    v = run(gs, odoo(), statuses={"g": ok(gs.rules[0])})
    assert (v.state, v.source) == ("approval", "strict")
    v = run(gs, odoo(own=frozenset()), statuses={"g": ok(gs.rules[0])})
    assert (v.state, v.rule_id) == ("auto", "g")


@pytest.mark.parametrize("tier", ["destructive", "irreversible"])
def test_destructive_own_action_auto_needs_risk_ack(tier: RiskTier) -> None:
    gs = own_set(rule("o", OWN, "auto"))
    v = run(gs, odoo(tier))
    assert (v.state, v.source) == ("approval", "risk_floor")
    gs = own_set(rule("o", OWN, "auto", risk_acknowledged=True))
    v = run(gs, odoo(tier))
    assert (v.state, v.source) == ("auto", "own_action")
    # A generic row's acknowledgement does not clear an own action.
    gs = own_set(rule("g", GENERIC, "auto", risk_acknowledged=True), rule("o", OWN, "auto"))
    assert run(gs, odoo(tier)).state == "approval"


def test_the_admin_floor_holds_against_an_own_action_auto() -> None:
    facts = odoo()
    rules = run(own_set(rule("o", OWN, "auto")), facts)
    assert rules.state == "auto"
    frame = {"closed": True, "tools": {"odoo": {"enabled": True, "read": True, "modify": False}}}
    floor = floor_verdict(
        admin_frame=frame, skill_thresholds=(), facts=facts, value_eur=None, attributes={}
    )
    assert floor is not None and combine(rules, floor).state == floor.state != "auto"


def test_static_state_ignores_known_own_action_rules() -> None:
    gs = own_set(rule("o", OWN, "never"))
    v = static_state(
        gs, all_ok(gs), connection="odoo", tool="call_method", tier="write", right="modify"
    )
    assert (v.state, v.source) == ("auto", "basic")


def test_static_state_for_an_own_action_row() -> None:
    gs = own_set(rule("g", GENERIC, "approval"), rule("o", OWN, "auto"))
    kw: dict[str, Any] = {
        "connection": "odoo",
        "tool": "call_method",
        "tier": "write",
        "right": "modify",
    }
    v = static_state(gs, all_ok(gs), own_action=CONFIRM.id, **kw)
    assert (v.state, v.source) == ("auto", "own_action")
    assert static_state(gs, all_ok(gs), **kw).state == "approval"
    gs = own_set(rule("g", GENERIC, "never"), rule("o", OWN, "auto"))
    assert static_state(gs, all_ok(gs), own_action=CONFIRM.id, **kw).state == "never"


REC_PATH = CheckPath(
    read_tool="read_record",
    from_call={"record_id": "id"},
    id_arg="record_id",
    response_id="id",
    field="amount_total",
)
REC = FieldRef(source="record", check_path=REC_PATH)


def rec_cond(op: str, value: Any, then: State | None) -> dict[str, Any]:
    return {
        "field": REC.model_dump(mode="json", exclude_defaults=True),
        "type": "number",
        "op": op,
        "value": value,
        "then": then,
    }


def rec_facts(fv: FieldValue | None) -> CallFacts:
    return call_facts(
        connection="odoo",
        tool="call_method",
        tier="write",
        right="modify",
        arguments={"id": 7},
        input_schema=None,
        value_spec=None,
        attribute_specs=[],
        refs=[REC],
        record_values={} if fv is None else {field_key(REC): fv},
    )


def test_record_condition_uses_record_values() -> None:
    gs = gset(rule("r", GENERIC, "auto", conditions=[rec_cond("gt", 2000, "approval")]))
    v = run(gs, rec_facts(FieldValue(True, True, 3240.0)))
    assert (v.state, v.source) == ("approval", "condition")
    assert run(gs, rec_facts(FieldValue(True, True, 120.0))).state == "auto"
    # Not applicable to this call (another entity): neither holds nor loosens.
    assert run(gs, rec_facts(FieldValue(False, False, None))).state == "auto"


def test_record_condition_without_value_is_doubt() -> None:
    tightening = gset(rule("r", GENERIC, "auto", conditions=[rec_cond("gt", 2000, "approval")]))
    v = run(tightening, rec_facts(None))
    assert (v.state, v.source) == ("approval", "doubt")
    loosening = gset(rule("r", GENERIC, "approval", conditions=[rec_cond("lt", 2000, "auto")]))
    v = run(loosening, rec_facts(None))
    assert (v.state, v.source) == ("approval", "row")
    # A list (an Odoo many2one) is doubt too, never a match.
    v = run(loosening, rec_facts(FieldValue(True, True, [1000])))
    assert v.state == "approval"
    assert run(loosening, rec_facts(FieldValue(True, True, 1000.0))).state == "auto"


def test_unknown_own_action_facts_floor_a_known_own_action_rule() -> None:
    """Facts that never asked which own actions the call is (a caller that
    does not pass the set's own actions) must not skip an own-action rule:
    `never` stays `never`, anything else needs approval."""
    unknown = CallFacts("odoo", "call_method", "write", "modify", {})
    assert unknown.own_actions is None
    v = run(own_set(rule("o", OWN, "never")), unknown)
    assert (v.state, v.rule_id) == ("never", "o")
    for state in ("auto", "approval"):
        gs = own_set(rule("g", GENERIC, "auto"), rule("o", OWN, state), basic="selbststaendig")
        v = run(gs, unknown)
        assert (v.state, v.source, v.rule_id) == ("approval", "doubt", "o")
    # Computed and empty: the call is no own action, the generic row decides.
    gs = own_set(rule("g", GENERIC, "auto"), rule("o", OWN, "never"))
    assert run(gs, odoo(own=frozenset())).state == "auto"


def test_a_dangling_own_action_rule_honours_a_never_condition() -> None:
    """Whether the call is the own action cannot be told, so a `never`
    condition holds whatever the call's values."""
    missing = {**GENERIC, "own_action": "oa_missing"}
    gs = own_set(
        rule("o", missing, "auto", conditions=[value_cond("gt", 1000, "never")]),
        basic="selbststaendig",
    )
    for values in (money(5000), money(5), money(None), {}):
        v = run(gs, odoo(own=frozenset(), values=values))
        assert (v.state, v.rule_id) == ("never", "o")
    unknown = CallFacts("odoo", "call_method", "write", "modify", money(5))
    gs = own_set(rule("o", OWN, None, conditions=[value_cond("gt", 1000, "never")]))
    assert run(gs, unknown).state == "never"


# --- a learned domain rule (every recipient in a set of domains) -------------

LEARNED_SCOPE = {"connection": "mail", "tool": "mail_send", "kind": "outward"}


def domains_cond(domains: list[str], then: State | None) -> dict[str, Any]:
    return {
        "field": {"source": "recipients"},
        "type": "text",
        "op": "all_in_domains",
        "value": domains,
        "then": then,
    }


LEARNED_DOMAINS = rule(
    "learned",
    LEARNED_SCOPE,
    None,
    conditions=[domains_cond(["partner.de"], "auto")],
    origin="learned",
    yields_to_conditions=True,
)


SEND = ("to", "cc", "bcc")


def mail_call(
    gs: GuardrailSet,
    arguments: dict[str, Any],
    tier: RiskTier = "outward",
    fields: tuple[str, ...] | None = SEND,
) -> CallFacts:
    """The real facts for a mail call, every field the set's rules name;
    `fields`: the capa's declared recipient paths (None: undeclared)."""
    return call_facts(
        connection="mail",
        tool="mail_send",
        tier=tier,
        right="modify",
        arguments=arguments,
        input_schema=None,
        value_spec=None,
        attribute_specs=(),
        refs=[c.field for r in gs.rules for c in r.conditions],
        recipient_fields=fields,
    )


def run_mail(
    gs: GuardrailSet,
    arguments: dict[str, Any],
    tier: RiskTier = "outward",
    fields: tuple[str, ...] | None = SEND,
) -> Verdict:
    return run(gs, mail_call(gs, arguments, tier, fields))


def test_a_domain_rule_runs_calls_to_its_domains_only() -> None:
    gs = gset(LEARNED_DOMAINS, basic="vorsichtig")
    v = run_mail(gs, {"to": "a@partner.de", "cc": ["b@partner.de"]})
    assert (v.state, v.source, v.rule_id) == ("auto", "condition", "learned")
    v = run_mail(gs, {"to": "a@evil.de"})
    assert (v.state, v.source) == ("approval", "basic")
    v = run_mail(gs, {"to": "a@partner.de, b@evil.de"})
    assert (v.state, v.source) == ("approval", "basic")
    # A subdomain is another domain: it never loosens.
    assert run_mail(gs, {"to": "a@mail.partner.de"}).state == "approval"


def test_a_domain_rule_leaves_other_calls_to_the_other_rules() -> None:
    internal = rule(
        "internal", CONNECTION, None, conditions=[to_cond("ends_with", "@firma.de", "auto")]
    )
    gs = gset(LEARNED_DOMAINS, internal, basic="vorsichtig")
    v = run_mail(gs, {"to": "kollege@firma.de"})
    assert (v.state, v.rule_id) == ("auto", "internal")
    assert run_mail(gs, {"to": "x@evil.de"}).state == "approval"


def test_a_nested_recipient_holds_a_loosening_domain_rule() -> None:
    gs = gset(LEARNED_DOMAINS, basic="vorsichtig")
    args = {"to": "a@partner.de", "message": {"ccRecipients": ["a@partner.de"]}}
    assert run_mail(gs, args).state == "approval"
    for unclear in ("a+tag@partner.de", "a%b@partner.de", "", "Partner"):
        assert run_mail(gs, {"to": unclear}).state == "approval", unclear
    assert run_mail(gs, {"subject": "no recipient"}).state == "approval"


def test_a_domain_rule_never_lifts_a_never() -> None:
    gs = gset(LEARNED_DOMAINS, rule("n", CONNECTION, "never"), basic="selbststaendig")
    v = run_mail(gs, {"to": "a@partner.de"})
    assert (v.state, v.rule_id) == ("never", "n")


def test_a_domain_rule_yields_to_another_rules_condition() -> None:
    held = rule(
        "held", CONNECTION, None, conditions=[to_cond("ends_with", "@partner.de", "approval")]
    )
    gs = gset(LEARNED_DOMAINS, held, basic="vorsichtig")
    v = run_mail(gs, {"to": "a@partner.de"})
    assert (v.state, v.rule_id) == ("approval", "held")


def test_a_domain_rule_never_runs_an_irreversible_call() -> None:
    gs = gset(LEARNED_DOMAINS, basic="selbststaendig")
    v = run_mail(gs, {"to": "a@partner.de"}, tier="irreversible")
    assert (v.state, v.source) == ("approval", "basic")


def test_a_tool_wide_domain_rule_without_the_acknowledgement_never_runs_a_risky_call() -> None:
    learned = rule(
        "learned",
        ACTION,
        None,
        conditions=[domains_cond(["partner.de"], "auto")],
        yields_to_conditions=True,
    )
    v = run_mail(gset(learned), {"to": "a@partner.de"}, tier="irreversible")
    assert v.state == "approval"
    acked = learned.model_copy(update={"risk_acknowledged": True})
    v = run_mail(gset(acked), {"to": "a@partner.de"}, tier="irreversible")
    assert (v.state, v.rule_id) == ("auto", "learned")
    assert run_mail(gset(acked), {"to": "a@evil.de"}, tier="irreversible").state == "approval"


def test_a_tightening_domain_rule_holds_on_doubt() -> None:
    gs = gset(
        rule("t", ACTION, "auto", conditions=[domains_cond(["evil.de"], "never")]),
        basic="selbststaendig",
    )
    assert run_mail(gs, {"to": "a+tag@partner.de"}).state == "never"
    assert run_mail(gs, {"to": "a@mail.evil.de"}).state == "never"
    assert run_mail(gs, {"to": "a@partner.de"}).state == "auto"


def test_a_domain_rule_never_loosens_an_undeclared_tool() -> None:
    gs = gset(LEARNED_DOMAINS, basic="vorsichtig")
    assert run_mail(gs, {"to": "a@partner.de"}, fields=None).state == "approval"
    assert run_mail(gs, {"to": "a@partner.de"}, fields=()).state == "approval"


def test_a_recipient_outside_the_declared_paths_holds_a_domain_rule() -> None:
    gs = gset(LEARNED_DOMAINS, basic="vorsichtig")
    for extra in ({"replyTo": "x@evil.de"}, {"attendees": ["x@evil.de"]}):
        assert run_mail(gs, {"to": "a@partner.de", **extra}).state == "approval", extra
    # A signature in the body is no recipient.
    v = run_mail(gs, {"to": "a@partner.de", "body": "-- x@evil.de"})
    assert (v.state, v.rule_id) == ("auto", "learned")


def test_more_than_fifty_recipient_domains_are_doubt() -> None:
    domains = [f"d{i}.de" for i in range(51)]
    loose = rule(
        "learned",
        LEARNED_SCOPE,
        None,
        conditions=[domains_cond(domains[:50], "auto")],
        yields_to_conditions=True,
    )
    args = {"to": [f"a@{d}" for d in domains[:50]]}
    assert run_mail(gset(loose, basic="vorsichtig"), args).state == "auto"
    args = {"to": [f"a@{d}" for d in domains]}
    assert run_mail(gset(loose, basic="vorsichtig"), args).state == "approval"
    tight = rule("t", ACTION, "auto", conditions=[domains_cond(["evil.de"], "never")])
    assert run_mail(gset(tight), args).state == "never"


def test_a_tightening_domain_rule_skips_a_tool_without_recipients() -> None:
    gs = gset(
        rule("t", CONNECTION, "auto", conditions=[domains_cond(["evil.de"], "never")]),
        basic="selbststaendig",
    )
    assert run_mail(gs, {"query": "from:x@evil.de"}, fields=()).state == "auto"
    assert run_mail(gs, {"to": "a@partner.de"}, fields=None).state == "never"

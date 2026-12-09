"""`oc8.guardrails.model`: the per-agent rule JSON, its strict and lenient
parsing, and the rule hash that rule check statuses are keyed by."""

from __future__ import annotations

import copy
import logging
from typing import Any

import pytest

from oc8.guardrails import model as gm
from oc8.guardrails.model import (
    OPS_BY_TYPE,
    STATE_RANK,
    GuardrailRule,
    GuardrailSet,
    RuleStatus,
    StageNotAvailable,
    parse_guardrails,
    rule_hash,
)

RULE_WITH_CONDITION_AND_LIMIT: dict[str, Any] = {
    "id": "r1",
    "scope": {"connection": "erp", "tool": "create_order"},
    "state": "auto",
    "conditions": [
        {
            "field": {"source": "arg", "path": "amount_total", "key": None, "check_path": None},
            "type": "number",
            "op": "gt",
            "value": 500,
            "then": "approval",
        }
    ],
    "limit": {"max": 20, "per": "day", "tools": ["create_order"]},
    "text": "Aufträge über 500 € nur mit Freigabe",
    "understood_as": "über 500 € → Freigabe",
    "accepted": True,
    "origin": "copilot",
}


def raw_with_defaults(raw: dict[str, Any]) -> dict[str, Any]:
    """`raw` as `model_dump(mode="json")` renders it: every default filled."""
    out = copy.deepcopy(raw)
    out.setdefault("broken", False)
    for rule in out["rules"]:
        rule["scope"] = {
            "connection": None,
            "tool": None,
            "kind": None,
            "except_tools": [],
            "own_action": None,
            **rule["scope"],
        }
        for key, default in (
            ("conditions", []),
            ("limit", None),
            ("text", None),
            ("understood_as", None),
            ("accepted", False),
            ("origin", "user"),
            ("risk_acknowledged", False),
            ("yields_to_conditions", False),
        ):
            rule.setdefault(key, default)
    return out


def rule(**overrides: Any) -> GuardrailRule:
    data: dict[str, Any] = {
        "id": "r1",
        "scope": {"connection": "erp", "tool": "create_order"},
        "state": "approval",
        "conditions": [
            {
                "field": {"source": "arg", "path": "amount_total"},
                "type": "number",
                "op": "lte",
                "value": 500,
                "then": "auto",
            }
        ],
    }
    data.update(overrides)
    return GuardrailRule.model_validate(data)


def wrap(rule_overrides: dict[str, Any]) -> dict[str, Any]:
    """A set holding one otherwise valid rule, with `rule_overrides` applied."""
    base: dict[str, Any] = {
        "id": "r1",
        "scope": {"connection": "erp"},
        "state": "approval",
    }
    base.update(rule_overrides)
    return {"schema_version": 1, "basic": "ausgewogen", "rules": [base]}


def test_round_trip_keeps_every_field() -> None:
    raw = {"schema_version": 1, "basic": "vorsichtig", "rules": [RULE_WITH_CONDITION_AND_LIMIT]}
    assert parse_guardrails(raw, strict=True).model_dump(mode="json") == raw_with_defaults(raw)


def test_empty_dict_is_default_ausgewogen() -> None:
    parsed = parse_guardrails({}, strict=True)
    assert parsed == GuardrailSet()
    assert parsed.basic == "ausgewogen"
    assert parsed.rules == []
    assert parsed.broken is False


def test_none_is_default_ausgewogen() -> None:
    assert parse_guardrails(None, strict=False) == GuardrailSet()


_NUMBER_CONDITION: dict[str, Any] = {"field": {"source": "arg", "path": "amount"}}


@pytest.mark.parametrize(
    "bad",
    [
        pytest.param({"scope": {"tool": "x"}}, id="tool-without-connection"),
        pytest.param(
            {"scope": {"connection": "c", "tool": "x", "except_tools": ["y"]}},
            id="except-tools-on-a-single-tool",
        ),
        pytest.param(
            {"state": None, "conditions": [], "limit": None}, id="inherit-with-nothing-to-say"
        ),
        pytest.param(
            {
                "conditions": [
                    {**_NUMBER_CONDITION, "type": "text", "op": "gt", "value": 5, "then": "never"}
                ]
            },
            id="op-not-allowed-for-type",
        ),
        pytest.param(
            {
                "conditions": [
                    {
                        **_NUMBER_CONDITION,
                        "type": "number",
                        "op": "between",
                        "value": [5],
                        "then": "never",
                    }
                ]
            },
            id="between-needs-two-bounds",
        ),
        pytest.param({"state": "sometimes"}, id="unknown-state"),
        pytest.param({"surprise": True}, id="unknown-key"),
        pytest.param({"limit": {"max": -1, "per": "day"}}, id="negative-limit"),
        pytest.param(
            {"scope": {"kind": "write", "except_tools": ["y"]}},
            id="except-tools-without-connection",
        ),
    ],
)
def test_invalid_rules_rejected(bad: dict[str, Any]) -> None:
    with pytest.raises(ValueError):
        parse_guardrails(wrap(bad), strict=True)
    lenient = parse_guardrails(wrap(bad), strict=False)
    # Flagged, and nothing looser than an unconditional never survives.
    assert lenient.broken is True
    for kept in lenient.rules:
        assert (kept.state, kept.conditions, kept.limit) == ("never", [], None)


_READ_NEVER: dict[str, Any] = {
    "id": "no-reads",
    "scope": {"connection": "erp", "tool": "read_customers"},
    "state": "never",
}


def test_an_invalid_rule_does_not_drop_a_valid_never() -> None:
    raw = {
        "basic": "selbststaendig",
        "rules": [_READ_NEVER, {"id": "bad", "scope": {"connection": "erp"}, "state": "maybe"}],
    }
    parsed = parse_guardrails(raw, strict=False)
    assert parsed.broken is True
    assert parsed.basic == "selbststaendig"
    assert parsed.rules == [GuardrailRule.model_validate(_READ_NEVER)]


def test_valid_rules_survive_beside_an_invalid_one() -> None:
    approval = {"id": "ok", "scope": {"connection": "mail"}, "state": "approval"}
    raw = {"rules": [approval, {"id": "bad", "scope": {"tool": "orphan"}, "state": "auto"}]}
    parsed = parse_guardrails(raw, strict=False)
    assert parsed.broken is True
    assert [r.id for r in parsed.rules] == ["ok"]


def test_an_invalid_never_rule_is_kept_as_an_unconditional_never() -> None:
    bad_never = {
        "id": "never-delete",
        "scope": {"connection": "erp", "kind": "delete"},
        "state": "never",
        "limit": {"max": -5, "per": "day"},
        "text": "Nie löschen",
    }
    parsed = parse_guardrails({"rules": [bad_never]}, strict=False)
    assert parsed.broken is True
    [kept] = parsed.rules
    assert kept.id == "never-delete"
    assert kept.scope.model_dump() == {
        "connection": "erp",
        "tool": None,
        "kind": "delete",
        "except_tools": [],
        "own_action": None,
    }
    assert (kept.state, kept.conditions, kept.limit) == ("never", [], None)


def test_an_invalid_rule_with_a_never_condition_is_kept_as_never() -> None:
    bad = {
        "id": "gmail",
        "scope": {"connection": "mail", "tool": "send"},
        "state": "auto",
        "conditions": [
            {
                "field": {"source": "arg", "path": "to"},
                "type": "text",
                "op": "gt",
                "value": "@gmail.com",
                "then": "never",
            }
        ],
    }
    [kept] = parse_guardrails({"rules": [bad]}, strict=False).rules
    assert (kept.id, kept.state, kept.conditions) == ("gmail", "never", [])
    assert kept.scope.tool == "send"


def test_an_invalid_never_rule_with_an_invalid_scope_is_dropped() -> None:
    bad = {"id": "x", "scope": {"tool": "orphan"}, "state": "never"}
    parsed = parse_guardrails({"rules": [bad]}, strict=False)
    assert parsed.broken is True
    assert parsed.rules == []


@pytest.mark.parametrize(
    "envelope",
    [
        pytest.param({"rules": "nope"}, id="rules-not-a-list"),
        pytest.param({"basic": "wild"}, id="unknown-basic"),
        pytest.param({"schema_version": 2}, id="unknown-schema-version"),
        pytest.param({"rules": [_READ_NEVER], "extra": 1}, id="unknown-key"),
        pytest.param({"broken": True}, id="stored-broken-flag"),
    ],
)
def test_an_invalid_envelope_fails_the_whole_set(envelope: dict[str, Any]) -> None:
    with pytest.raises(ValueError):
        parse_guardrails(envelope, strict=True)
    parsed = parse_guardrails(envelope, strict=False)
    assert parsed == GuardrailSet(basic="vorsichtig", broken=True)


def _condition(type_: str, op: str, value: Any, **field: Any) -> dict[str, Any]:
    return {
        "field": field or {"source": "arg", "path": "x"},
        "type": type_,
        "op": op,
        "value": value,
        "then": "approval",
    }


@pytest.mark.parametrize(
    "condition",
    [
        pytest.param(_condition("number", "gt", 5, source="arg"), id="arg-without-path"),
        pytest.param(_condition("number", "gt", 5, source="capa", path="x"), id="capa-without-key"),
        pytest.param(_condition("number", "gt", "500"), id="number-gt-string"),
        pytest.param(_condition("number", "gt", True), id="number-gt-bool"),
        pytest.param(_condition("number", "between", [1, "9"]), id="number-between-string"),
        pytest.param(_condition("text", "ends_with", 5), id="text-ends-with-number"),
        pytest.param(_condition("text", "one_of", ["a", 1]), id="text-one-of-mixed"),
        pytest.param(_condition("date", "within_days", "7"), id="within-days-string"),
        pytest.param(_condition("date", "within_days", 1.5), id="within-days-float"),
        pytest.param(_condition("date", "within_days", -1), id="within-days-negative"),
        pytest.param(_condition("date", "before", "next week"), id="date-not-iso"),
        pytest.param(_condition("boolean", "eq", "yes"), id="boolean-eq-string"),
    ],
)
def test_strict_refuses_a_value_or_locator_that_does_not_fit(condition: dict[str, Any]) -> None:
    raw = wrap({"conditions": [condition]})
    with pytest.raises(ValueError):
        parse_guardrails(raw, strict=True)
    # Stored as is: the evaluator treats it as doubt.
    lenient = parse_guardrails(raw, strict=False)
    assert lenient.broken is False
    assert len(lenient.rules) == 1


def test_strict_accepts_values_that_fit() -> None:
    conditions = [
        _condition("number", "gte", 500.5),
        _condition("number", "between", [1, 9]),
        _condition("text", "ends_with", "@firma.de"),
        _condition("text", "not_one_of", ["a@x.de"]),
        _condition("choice", "eq", "draft", source="capa", key="state"),
        _condition("date", "before", "2026-12-31"),
        _condition("date", "between", ["2026-01-01", "2026-12-31"]),
        _condition("date", "within_days", 7),
        _condition("boolean", "neq", False),
    ]
    assert len(parse_guardrails(wrap({"conditions": conditions}), strict=True).rules) == 1


@pytest.mark.parametrize(
    "reserved",
    [
        pytest.param(
            {"scope": {"connection": "c", "own_action": "Angebote bestätigen"}}, id="own-action"
        ),
        pytest.param(
            {
                "conditions": [
                    {
                        "field": {"source": "record", "check_path": {}},
                        "type": "number",
                        "op": "gt",
                        "value": 5,
                        "then": "approval",
                    }
                ]
            },
            id="check-path",
        ),
    ],
)
def test_stage2_slots_refused_when_strict(reserved: dict[str, Any]) -> None:
    with pytest.raises(StageNotAvailable):
        parse_guardrails(wrap(reserved), strict=True)
    lenient = parse_guardrails(wrap(reserved), strict=False)
    # Kept, not broken: the evaluator treats the rule as doubt.
    assert lenient.broken is False
    assert len(lenient.rules) == 1


def test_stage_not_available_is_a_value_error() -> None:
    assert issubclass(StageNotAvailable, ValueError)


def test_malformed_stored_set_is_broken_not_raised() -> None:
    parsed = parse_guardrails({"rules": "nope"}, strict=False)
    assert parsed.broken is True
    assert parsed.basic == "vorsichtig"


def test_non_mapping_stored_set_is_broken_not_raised() -> None:
    assert parse_guardrails(["not", "a", "set"], strict=False).broken is True  # type: ignore[arg-type]


def test_malformed_set_is_logged_once(caplog: pytest.LogCaptureFixture) -> None:
    gm._BROKEN_LOGGED.clear()
    raw = {"rules": "logged-once"}
    with caplog.at_level(logging.WARNING, logger=gm.logger.name):
        parse_guardrails(raw, strict=False)
        parse_guardrails(raw, strict=False)
    assert len([r for r in caplog.records if "logged-once" in r.getMessage()]) == 1


def test_rule_hash_ignores_text_and_acceptance_but_not_conditions() -> None:
    a = rule()
    assert rule_hash(a) == rule_hash(
        a.model_copy(
            update={
                "text": "x",
                "accepted": True,
                "understood_as": "y",
                "origin": "copilot",
                "id": "other",
            }
        )
    )
    assert rule_hash(a) != rule_hash(a.model_copy(update={"state": "never"}))
    changed_condition = a.conditions[0].model_copy(update={"value": 600})
    assert rule_hash(a) != rule_hash(a.model_copy(update={"conditions": [changed_condition]}))
    assert rule_hash(a) != rule_hash(a.model_copy(update={"risk_acknowledged": True}))
    assert rule_hash(a) != rule_hash(a.model_copy(update={"yields_to_conditions": True}))


_PINNED_HASH = "8296d498f27d4e4c8fae761cc789098db9cea88e99ddfa15db2229c63db2963b"


def test_rule_hash_input_leaves_defaulted_fields_out() -> None:
    # Only what a rule sets reaches the hash, so a field added later with a
    # default does not change the hash of any stored rule.
    assert gm._hash_input(rule()) == {
        "scope": {"connection": "erp", "tool": "create_order"},
        "state": "approval",
        "conditions": [
            {
                "field": {"source": "arg", "path": "amount_total"},
                "type": "number",
                "op": "lte",
                "value": 500,
                "then": "auto",
            }
        ],
    }


def test_rule_hash_is_pinned() -> None:
    # Stored in agent_guardrail_rule_status: a change here orphans every status row.
    assert rule_hash(rule()) == _PINNED_HASH


def test_rule_hash_is_a_sha256_hex_stable_across_key_order() -> None:
    a = rule()
    reordered = GuardrailRule.model_validate(dict(reversed(list(a.model_dump().items()))))
    assert rule_hash(a) == rule_hash(reordered)
    assert len(rule_hash(a)) == 64
    int(rule_hash(a), 16)


def test_every_op_is_offered_for_some_type() -> None:
    offered = set().union(*OPS_BY_TYPE.values())
    assert offered == set(gm.Op.__args__)  # type: ignore[attr-defined]
    assert set(OPS_BY_TYPE) == set(gm.FieldType.__args__)  # type: ignore[attr-defined]


def test_ui_ops_are_the_spec_comparisons_and_a_subset() -> None:
    assert gm.UI_OPS_BY_TYPE == {
        "number": frozenset({"gt", "lt", "between"}),
        "text": frozenset({"eq", "ends_with", "contains"}),
        "choice": frozenset({"one_of"}),
        "date": frozenset({"before", "after", "within_days"}),
        "boolean": frozenset({"eq"}),
    }
    for type_, ops in gm.UI_OPS_BY_TYPE.items():
        assert ops <= OPS_BY_TYPE[type_]


def test_state_rank_orders_by_strictness() -> None:
    assert STATE_RANK["auto"] < STATE_RANK["approval"] < STATE_RANK["never"]


def test_rule_status_is_frozen() -> None:
    status = RuleStatus(rule_hash="h", check="pending", detail={})
    with pytest.raises(AttributeError):
        status.check = "checkable"  # type: ignore[misc]

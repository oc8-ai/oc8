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
    ],
)
def test_invalid_rules_rejected(bad: dict[str, Any]) -> None:
    with pytest.raises(ValueError):
        parse_guardrails(wrap(bad), strict=True)
    lenient = parse_guardrails(wrap(bad), strict=False)
    # Fails closed: no rule survives, the basic setting is the strictest one.
    assert lenient.broken is True
    assert lenient.basic == "vorsichtig"
    assert lenient.rules == []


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


def test_state_rank_orders_by_strictness() -> None:
    assert STATE_RANK["auto"] < STATE_RANK["approval"] < STATE_RANK["never"]


def test_rule_status_is_frozen() -> None:
    status = RuleStatus(rule_hash="h", check="pending", detail={})
    with pytest.raises(AttributeError):
        status.check = "checkable"  # type: ignore[misc]

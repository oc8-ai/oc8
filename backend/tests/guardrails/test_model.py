"""`oc8.guardrails.model`: the per-agent rule JSON, its strict and lenient
parsing, and the rule hash that rule check statuses are keyed by."""

from __future__ import annotations

import copy
import datetime as dt
import logging
from typing import Any

import pytest
from pydantic import ValidationError

from oc8.guardrails import model as gm
from oc8.guardrails.model import (
    OPS_BY_TYPE,
    STATE_RANK,
    CheckPath,
    FieldRef,
    GuardrailRule,
    GuardrailSet,
    JsonScalar,
    OwnAction,
    RuleCondition,
    RuleScope,
    RuleStatus,
    own_action_id,
    own_action_problems,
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


CHECK_PATH_JSON: dict[str, Any] = {
    "read_tool": "get_record",
    "from_call": {"model": "model", "record_id": "record_id"},
    "id_arg": "record_id",
    "call_guard": {"model": "account.move"},
    "response_id": "record.id",
    "field": "record.amount_total",
}
CHECK_PATH = CheckPath.model_validate(CHECK_PATH_JSON)

OWN_MATCH: dict[str, Any] = {"model": "sale.order", "method": "action_confirm"}
OWN_ID = own_action_id("odoo", "call_method", OWN_MATCH)
OWN_ACTION_JSON: dict[str, Any] = {
    "id": OWN_ID,
    "label": "Angebote bestätigen",
    "connection": "odoo",
    "tool": "call_method",
    "match": OWN_MATCH,
}

RECORD_RULE_JSON: dict[str, Any] = {
    "id": "rec",
    "scope": {"connection": "odoo", "tool": "update_record"},
    "state": "auto",
    "conditions": [
        {
            "field": {"source": "record", "check_path": CHECK_PATH_JSON},
            "type": "number",
            "op": "gt",
            "value": 1000,
            "then": "approval",
        }
    ],
}
OWN_RULE_JSON: dict[str, Any] = {
    "id": "own",
    "scope": {"connection": "odoo", "tool": "call_method", "own_action": OWN_ID},
    "state": "auto",
}
SET_WITH_RECORD_AND_OWN_ACTION: dict[str, Any] = {
    "schema_version": 1,
    "basic": "ausgewogen",
    "own_actions": [OWN_ACTION_JSON],
    "rules": [OWN_RULE_JSON, RECORD_RULE_JSON],
}
SET_WITH_DANGLING_OWN_ACTION: dict[str, Any] = {
    "schema_version": 1,
    "basic": "ausgewogen",
    "rules": [
        {
            "id": "own",
            "scope": {"connection": "odoo", "tool": "call_method", "own_action": "oa_missing"},
            "state": "auto",
        }
    ],
}

#: Five Stage 1 rules and their hashes, printed on the Stage 1 code (33ef0860)
#: before the Stage 2 fields existed. Adding fields must never change them.
STAGE1_GOLDEN: list[tuple[dict[str, Any], str]] = [
    (
        {"id": "g1", "scope": {"connection": "odoo", "tool": "delete_record"}, "state": "never"},
        "9588b00ff6f5c565e923f94c298e3994300bbafa99c53abab2a2e3a5f6016aa9",
    ),
    (
        {
            "id": "g2",
            "scope": {"connection": "odoo", "kind": "write"},
            "state": None,
            "conditions": [
                {
                    "field": {"source": "capa", "key": "value_eur"},
                    "type": "number",
                    "op": "gt",
                    "value": 1000,
                    "then": "approval",
                }
            ],
        },
        "a6d7f6a75aaa72ccc695b3c3c5029b7fa9d56f869f1b561c46d496170ad969c9",
    ),
    (
        {
            "id": "g3",
            "scope": {"connection": "email", "tool": "mail_send"},
            "state": "approval",
            "conditions": [
                {
                    "field": {"source": "arg", "path": "to"},
                    "type": "text",
                    "op": "ends_with",
                    "value": "@firma.de",
                    "then": "auto",
                }
            ],
        },
        "dcbfa234dd1803a8a245d767274754114c8439ec3c427004ed6632b60e726f37",
    ),
    (
        {
            "id": "g4",
            "scope": {"connection": "email"},
            "state": None,
            "limit": {"max": 20, "per": "day"},
        },
        "318851a9435aea5ae376cfbf4ddd55ca360eeb2b5dba369a3c4f5e4e3071ed1a",
    ),
    (
        {"id": "g5", "scope": {}, "state": None, "text": "Nie an Kunden mailen"},
        "fe57a68762e5803e734267c225225171f0033abfd5dd60743c78315d7a43cf4d",
    ),
]


def _record_rule(**check_path: Any) -> GuardrailRule:
    data = copy.deepcopy(RECORD_RULE_JSON)
    data["conditions"][0]["field"]["check_path"] = {**CHECK_PATH_JSON, **check_path}
    return GuardrailRule.model_validate(data)


def test_stage1_hashes_unchanged() -> None:
    for raw, digest in STAGE1_GOLDEN:
        assert rule_hash(GuardrailRule.model_validate(raw)) == digest


def test_check_path_changes_the_hash() -> None:
    a = _record_rule(field="record.amount_total")
    b = _record_rule(field="record.amount_untaxed")
    assert rule_hash(a) != rule_hash(b)
    other_tool = FieldRef(
        source="record", check_path=CHECK_PATH.model_copy(update={"read_tool": "other"})
    )
    edited = a.model_copy(
        update={"conditions": [a.conditions[0].model_copy(update={"field": other_tool})]}
    )
    assert rule_hash(a) != rule_hash(edited)


def test_check_path_defaults_do_not_change_the_hash() -> None:
    explicit = _record_rule(fixed={}, call_guard={})
    implicit = GuardrailRule.model_validate(
        {
            **RECORD_RULE_JSON,
            "conditions": [
                {
                    **RECORD_RULE_JSON["conditions"][0],
                    "field": {
                        "source": "record",
                        "check_path": {
                            k: v for k, v in CHECK_PATH_JSON.items() if k != "call_guard"
                        },
                    },
                }
            ],
        }
    )
    assert rule_hash(explicit) == rule_hash(implicit)
    hashed = gm._hash_input(explicit)["conditions"][0]["field"]["check_path"]
    assert "fixed" not in hashed and "call_guard" not in hashed


def test_own_action_scope_changes_the_hash() -> None:
    plain = GuardrailRule.model_validate(
        {**OWN_RULE_JSON, "scope": {"connection": "odoo", "tool": "call_method"}}
    )
    assert rule_hash(plain) != rule_hash(GuardrailRule.model_validate(OWN_RULE_JSON))


def test_own_action_id_pins_the_signature() -> None:
    a = own_action_id("odoo", "call_method", {"model": "sale.order", "method": "action_confirm"})
    assert a == own_action_id(
        "odoo", "call_method", {"method": "action_confirm", "model": "sale.order"}
    )
    assert a != own_action_id(
        "odoo", "call_method", {"model": "sale.order", "method": "action_cancel"}
    )
    assert a != own_action_id("odoo", "call_method", {"model": "sale.order", "method": 1})
    assert a != own_action_id("odoo2", "call_method", OWN_MATCH)
    assert a.startswith("oa_") and len(a) == 27


def test_own_action_id_is_type_strict() -> None:
    assert own_action_id("c", "t", {"ids": 7}) != own_action_id("c", "t", {"ids": "7"})
    assert own_action_id("c", "t", {"x": True}) != own_action_id("c", "t", {"x": 1})


def test_strict_parse_accepts_stage2_slots() -> None:
    gs = parse_guardrails(SET_WITH_RECORD_AND_OWN_ACTION, strict=True)
    assert gs.own_actions[0].label == "Angebote bestätigen"
    check_path = gs.rules[1].conditions[0].field.check_path
    assert check_path is not None and check_path.read_tool == "get_record"
    assert gs.rules[0].scope.own_action == OWN_ID


def test_round_trip_keeps_own_actions_and_check_paths() -> None:
    gs = parse_guardrails(SET_WITH_RECORD_AND_OWN_ACTION, strict=True)
    again = parse_guardrails(gs.model_dump(mode="json", exclude={"broken"}), strict=True)
    assert again == gs


@pytest.mark.parametrize(
    "bad",
    [
        pytest.param({"source": "record"}, id="no-check-path"),
        pytest.param({"source": "arg", "path": "to", "check_path": CHECK_PATH_JSON}, id="arg"),
        pytest.param({"source": "capa", "key": "k", "check_path": CHECK_PATH_JSON}, id="capa"),
        pytest.param(
            {"source": "record", "path": "to", "check_path": CHECK_PATH_JSON}, id="record-path"
        ),
        pytest.param(
            {"source": "record", "key": "k", "check_path": CHECK_PATH_JSON}, id="record-key"
        ),
        pytest.param(
            {"source": "record", "check_path": {**CHECK_PATH_JSON, "id_arg": "nope"}},
            id="id-arg-not-in-from-call",
        ),
        pytest.param(
            {"source": "record", "check_path": {**CHECK_PATH_JSON, "from_call": {}}},
            id="empty-from-call",
        ),
        pytest.param(
            {"source": "record", "check_path": {**CHECK_PATH_JSON, "read_tool": ""}},
            id="empty-read-tool",
        ),
        pytest.param(
            {"source": "record", "check_path": {**CHECK_PATH_JSON, "fixed": {"model": "x"}}},
            id="fixed-overlaps-from-call",
        ),
        pytest.param(
            {"source": "record", "check_path": {**CHECK_PATH_JSON, "call_guard": {"a": [1]}}},
            id="call-guard-not-scalar",
        ),
        pytest.param(
            {"source": "record", "check_path": {**CHECK_PATH_JSON, "extra": 1}},
            id="unknown-key",
        ),
        pytest.param(
            {
                "source": "record",
                "check_path": {k: v for k, v in CHECK_PATH_JSON.items() if k != "field"},
            },
            id="no-field",
        ),
    ],
)
def test_bad_record_refs_are_refused(bad: dict[str, Any]) -> None:
    raw = copy.deepcopy(RECORD_RULE_JSON)
    raw["conditions"][0]["field"] = bad
    with pytest.raises(ValueError):
        parse_guardrails(wrap(raw), strict=True)


def _with_own_action(**overrides: Any) -> dict[str, Any]:
    return {**SET_WITH_RECORD_AND_OWN_ACTION, "own_actions": [{**OWN_ACTION_JSON, **overrides}]}


@pytest.mark.parametrize(
    "overrides",
    [
        pytest.param({"id": "oa_wrong"}, id="wrong-id"),
        pytest.param({"match": {"model": "sale.order"}}, id="id-of-another-match"),
        pytest.param({"label": ""}, id="empty-label"),
        pytest.param({"label": "x" * 121}, id="long-label"),
        pytest.param({"match": {}, "id": own_action_id("odoo", "call_method", {})}, id="no-match"),
        pytest.param({"match": {"ids": [7]}}, id="list-value"),
    ],
)
def test_own_action_with_wrong_shape_is_refused(overrides: dict[str, Any]) -> None:
    with pytest.raises(ValueError):
        parse_guardrails(_with_own_action(**overrides), strict=True)


@pytest.mark.parametrize(
    "overrides",
    [
        pytest.param({"read_tool": ""}, id="read-tool"),
        pytest.param({"id_arg": "", "from_call": {"": "id"}}, id="id-arg"),
        pytest.param({"from_call": {"record_id": "", "model": "model"}}, id="from-call-path"),
        pytest.param({"fixed": {"": 1}}, id="fixed-key"),
        pytest.param({"call_guard": {"": "x"}}, id="call-guard-key"),
        pytest.param({"response_id": ""}, id="response-id"),
        pytest.param({"field": ""}, id="field"),
    ],
)
def test_check_path_strings_are_not_empty(overrides: dict[str, Any]) -> None:
    with pytest.raises(ValueError):
        CheckPath.model_validate({**CHECK_PATH_JSON, **overrides})


@pytest.mark.parametrize(
    "signature",
    [
        pytest.param({"connection": ""}, id="connection"),
        pytest.param({"tool": ""}, id="tool"),
        pytest.param({"match": {"": "x"}}, id="match-key"),
    ],
)
def test_own_action_strings_are_not_empty(signature: dict[str, Any]) -> None:
    raw = {**OWN_ACTION_JSON, **signature}
    raw["id"] = own_action_id(raw["connection"], raw["tool"], raw["match"])
    with pytest.raises(ValueError):
        OwnAction.model_validate(raw)


@pytest.mark.parametrize(
    "match",
    [{"a": "x", "a.b": "y"}, {"a.b": 1, "a.b.c": 2}, {"a": "x", "a.b.c": True}],
)
def test_own_action_with_overlapping_paths_is_refused(match: dict[str, Any]) -> None:
    """No call carries a scalar at `a` and also something under `a.`."""
    raw = {**OWN_ACTION_JSON, "match": match}
    raw["id"] = own_action_id(raw["connection"], raw["tool"], match)
    with pytest.raises(ValueError):
        OwnAction.model_validate(raw)


def test_own_action_paths_sharing_only_a_prefix_string_are_fine() -> None:
    match: dict[str, JsonScalar] = {"a": "x", "ab": "y", "a_b": 1}
    raw = {**OWN_ACTION_JSON, "match": match}
    raw["id"] = own_action_id(raw["connection"], raw["tool"], match)
    assert OwnAction.model_validate(raw).match == match


def test_own_action_with_wrong_id_is_refused() -> None:
    with pytest.raises(ValueError):
        OwnAction.model_validate({**OWN_ACTION_JSON, "id": "oa_x"})


def test_own_action_ids_are_unique() -> None:
    raw = {**SET_WITH_RECORD_AND_OWN_ACTION, "own_actions": [OWN_ACTION_JSON, OWN_ACTION_JSON]}
    with pytest.raises(ValueError):
        parse_guardrails(raw, strict=True)


@pytest.mark.parametrize(
    "scope",
    [
        pytest.param({"own_action": "oa_x"}, id="bare"),
        pytest.param({"connection": "odoo", "own_action": "oa_x"}, id="no-tool"),
        pytest.param(
            {"connection": "odoo", "tool": "t", "kind": "write", "own_action": "oa_x"}, id="kind"
        ),
        pytest.param(
            {"connection": "odoo", "tool": "t", "except_tools": ["u"], "own_action": "oa_x"},
            id="except-tools",
        ),
    ],
)
def test_own_action_scope_needs_connection_and_tool(scope: dict[str, Any]) -> None:
    with pytest.raises(ValueError):
        RuleScope.model_validate(scope)


def test_own_action_problems_names_dangling_and_mismatched_scopes() -> None:
    gs = parse_guardrails(SET_WITH_RECORD_AND_OWN_ACTION, strict=True)
    assert own_action_problems(gs) == []
    dangling = parse_guardrails(SET_WITH_DANGLING_OWN_ACTION, strict=True)
    assert len(own_action_problems(dangling)) == 1
    other_tool = {**OWN_RULE_JSON, "scope": {**OWN_RULE_JSON["scope"], "tool": "write"}}
    moved = parse_guardrails({**SET_WITH_RECORD_AND_OWN_ACTION, "rules": [other_tool]}, strict=True)
    assert len(own_action_problems(moved)) == 1
    other_conn = {**OWN_RULE_JSON, "scope": {**OWN_RULE_JSON["scope"], "connection": "erp"}}
    moved = parse_guardrails({**SET_WITH_RECORD_AND_OWN_ACTION, "rules": [other_conn]}, strict=True)
    assert len(own_action_problems(moved)) == 1


def test_lenient_parse_keeps_rule_with_unknown_own_action() -> None:
    gs = parse_guardrails(SET_WITH_DANGLING_OWN_ACTION, strict=False)
    assert gs.rules[0].scope.own_action == "oa_missing" and not gs.broken


READ_NEVER_RULE_JSON: dict[str, Any] = {
    "id": "no-read",
    "scope": {"connection": "odoo", "tool": "get_record"},
    "state": "never",
}


def test_lenient_parse_drops_an_invalid_own_action_and_keeps_never() -> None:
    raw = {
        **SET_WITH_RECORD_AND_OWN_ACTION,
        "own_actions": [{**OWN_ACTION_JSON, "id": "oa_bad"}],
        "rules": [READ_NEVER_RULE_JSON, OWN_RULE_JSON],
    }
    gs = parse_guardrails(raw, strict=False)
    assert gs.broken and gs.basic == "ausgewogen"
    assert gs.own_actions == []
    assert [(r.id, r.state) for r in gs.rules] == [("no-read", "never"), ("own", "auto")]
    # The rule on the dropped own action dangles: the evaluator floors it.
    assert len(own_action_problems(gs)) == 1


def test_lenient_parse_keeps_valid_own_actions_beside_an_invalid_one() -> None:
    raw = {
        **SET_WITH_RECORD_AND_OWN_ACTION,
        "own_actions": [{"label": "kaputt"}, OWN_ACTION_JSON, OWN_ACTION_JSON],
    }
    gs = parse_guardrails(raw, strict=False)
    assert gs.broken
    assert [a.id for a in gs.own_actions] == [OWN_ID]
    assert len(gs.rules) == 2


def test_lenient_parse_drops_own_actions_that_are_not_a_list() -> None:
    raw = {**SET_WITH_RECORD_AND_OWN_ACTION, "own_actions": {"x": 1}}
    gs = parse_guardrails(raw, strict=False)
    assert gs.broken and gs.own_actions == [] and len(gs.rules) == 2


def test_an_unknown_set_key_breaks_the_whole_set() -> None:
    """An unknown envelope key fails the whole set: empty, `vorsichtig`,
    every `never` rule lost (it degrades to approval). This is what 0.62,
    which does not know `own_actions`, does with a set that has some: the
    rollback caveat."""
    gs = parse_guardrails({**SET_WITH_RECORD_AND_OWN_ACTION, "future_key": []}, strict=False)
    assert gs.broken and gs.basic == "vorsichtig" and gs.rules == []


def test_lenient_parse_salvages_never_of_an_invalid_record_rule() -> None:
    raw = copy.deepcopy(RECORD_RULE_JSON)
    raw["conditions"][0]["field"] = {"source": "record"}
    raw["conditions"][0]["then"] = "never"
    gs = parse_guardrails(wrap(raw), strict=False)
    assert gs.broken
    assert [(r.state, r.conditions) for r in gs.rules] == [("never", [])]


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


# --- the recipients domain condition ----------------------------------------

DOMAINS_RULE: dict[str, Any] = {
    "id": "dom",
    "scope": {"connection": "mail", "tool": "send_mail"},
    "state": None,
    "conditions": [
        {
            "field": {"source": "recipients"},
            "type": "text",
            "op": "all_in_domains",
            "value": ["kunde.de", "partner.de"],
            "then": "auto",
        }
    ],
    "accepted": True,
    "origin": "learned",
}


def _domains_set(**condition: Any) -> dict[str, Any]:
    raw = copy.deepcopy(DOMAINS_RULE)
    raw["conditions"][0].update(condition)
    return {"schema_version": 1, "basic": "ausgewogen", "rules": [raw]}


def test_a_domains_rule_parses_strictly() -> None:
    gs = parse_guardrails(_domains_set(), strict=True)
    assert gs.rules[0].conditions[0].field == FieldRef(source="recipients")


def test_recipients_field_needs_all_in_domains_and_back() -> None:
    with pytest.raises(ValueError, match="all_in_domains"):
        parse_guardrails(_domains_set(op="ends_with", value="@partner.de"), strict=True)
    with pytest.raises(ValueError, match="all_in_domains"):
        parse_guardrails(_domains_set(field={"source": "arg", "path": "to"}), strict=True)


@pytest.mark.parametrize(
    "field",
    [
        {"source": "recipients", "path": "to"},
        {"source": "recipients", "key": "to"},
        {
            "source": "recipients",
            "check_path": {
                "read_tool": "r",
                "from_call": {"id": "id"},
                "id_arg": "id",
                "response_id": "id",
                "field": "to",
            },
        },
    ],
)
def test_recipients_ref_has_no_path_or_key(field: dict[str, Any]) -> None:
    with pytest.raises(ValueError):
        FieldRef.model_validate(field)


@pytest.mark.parametrize(
    "value",
    [
        [],
        ["@partner.de"],
        ["Partner.de"],
        ["a@b.de"],
        ["x.de", "x.de"],
        "x.de",
        ["partner"],
        ["partner.de."],
        [7],
        [f"d{i}.de" for i in range(51)],
    ],
)
def test_all_in_domains_value_must_be_canonical_domains(value: Any) -> None:
    # a non-list is refused by the model ("needs a list value"), the rest by its misfit check
    with pytest.raises(ValueError, match="all_in_domains"):
        parse_guardrails(_domains_set(value=value), strict=True)


def test_a_misfit_domain_value_is_worded_for_its_op() -> None:
    with pytest.raises(ValueError, match=r"'Partner\.de'.*does not fit all_in_domains on a text"):
        parse_guardrails(_domains_set(value=["Partner.de"]), strict=True)
    gs = parse_guardrails(_domains_set(value=["Partner.de"]), strict=False)
    assert not gs.broken and gm.rule_misfits(gs.rules[0])


def test_all_in_domains_takes_up_to_fifty_domains() -> None:
    gs = parse_guardrails(_domains_set(value=[f"d{i}.de" for i in range(50)]), strict=True)
    assert len(gs.rules[0].conditions[0].value) == 50


def test_all_in_domains_is_not_a_form_op() -> None:
    assert "all_in_domains" in OPS_BY_TYPE["text"]
    assert "all_in_domains" not in gm.UI_OPS_BY_TYPE["text"]
    assert all("all_in_domains" not in ops for t, ops in OPS_BY_TYPE.items() if t != "text")


def test_recipients_condition_hash_is_stable() -> None:
    a = GuardrailRule.model_validate(copy.deepcopy(DOMAINS_RULE))
    b = GuardrailRule.model_validate(copy.deepcopy(DOMAINS_RULE))
    assert rule_hash(a) == rule_hash(b)
    dumped = gm._hash_input(a)["conditions"][0]
    assert dumped["field"] == {"source": "recipients"}
    other = GuardrailRule.model_validate(_domains_set(value=["kunde.de"])["rules"][0])
    assert rule_hash(other) != rule_hash(a)


def test_an_older_release_reads_a_recipients_rule_as_broken_not_looser(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A release before the domain condition knows neither the `recipients`
    source nor the `all_in_domains` op: it drops the rule and marks the set
    broken, so every call needs approval -- never auto."""
    from typing import Literal

    from oc8.guardrails.evaluate import evaluate_rules
    from oc8.guardrails.facts import CallFacts

    old_op = Literal[tuple(o for o in gm.Op.__args__ if o != "all_in_domains")]  # type: ignore[attr-defined,valid-type]
    old_source = Literal["arg", "capa", "record"]
    monkeypatch.setattr(FieldRef.model_fields["source"], "annotation", old_source)
    monkeypatch.setattr(RuleCondition.model_fields["op"], "annotation", old_op)

    def rebuild() -> None:
        for m in (FieldRef, RuleCondition, GuardrailRule, GuardrailSet):
            m.model_rebuild(force=True)

    try:
        rebuild()
        with pytest.raises(ValidationError):
            FieldRef.model_validate({"source": "recipients"})
        gs = parse_guardrails(_domains_set(), strict=False)
        assert gs.broken and gs.rules == []
        facts = CallFacts(
            connection="mail", tool="send_mail", tier="outward", right="modify", values={}
        )
        verdict = evaluate_rules(gs, {}, facts, today=dt.date(2026, 12, 15))
        assert (verdict.state, verdict.source) == ("approval", "broken")
    finally:
        monkeypatch.undo()
        rebuild()
    assert not parse_guardrails(_domains_set(), strict=False).broken

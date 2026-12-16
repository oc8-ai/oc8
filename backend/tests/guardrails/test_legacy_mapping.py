"""`oc8.guardrails.legacy`: every old guardrail setting becomes rules, one
test per row of the mapping table (plan Task 3)."""

from __future__ import annotations

import hashlib
from typing import Any

import pytest

from oc8.capas.manifest import GuardrailPreset
from oc8.guardrails.legacy import (
    assignment_only,
    basic_from_autonomy,
    guardrails_json,
    guardrails_of,
    rules_from_legacy,
)
from oc8.guardrails.model import GuardrailRule, GuardrailSet, parse_guardrails

OPEN = {"enabled": True, "read": True, "modify": True}


def frame_of(**tools: dict[str, Any]) -> dict[str, Any]:
    return {"tools": tools}


def migrate(
    frame: dict[str, Any] | None = None,
    narrowing: dict[str, Any] | None = None,
    *,
    definition: dict[str, Any] | None = None,
    agent_eur: float | None = None,
    personal: bool = False,
) -> GuardrailSet:
    return rules_from_legacy(
        frame=frame or {},
        narrowing=narrowing or {},
        definition=definition or {},
        agent_threshold_eur=agent_eur,
        admin_frame=personal,
    )


def shape(rule: GuardrailRule) -> dict[str, Any]:
    """What a rule does, without its id."""
    return rule.model_dump(
        mode="json", include={"scope", "state", "conditions", "limit"}, exclude_defaults=True
    )


def shapes(gs: GuardrailSet) -> list[str]:
    """The rules' shapes, order-free."""
    return sorted(repr(shape(r)) for r in gs.rules)


def expect(*rules: dict[str, Any]) -> list[str]:
    return sorted(repr(r) for r in rules)


def threshold(eur: float) -> dict[str, Any]:
    return {
        "field": {"source": "capa", "key": "value_eur"},
        "type": "number",
        "op": "gte",
        "value": eur,
        "then": "approval",
    }


def order_condition(then: str | None) -> dict[str, Any]:
    cond: dict[str, Any] = {
        "field": {"source": "capa", "key": "order_value"},
        "type": "number",
        "op": "gte",
        "value": 1000,
    }
    if then is not None:
        cond["then"] = then
    return cond


LEGACY_ORDER = {"attribute": "order_value", "datatype": "number", "operator": ">=", "value": 1000}


# -- basic setting -------------------------------------------------------------


@pytest.mark.parametrize(
    ("autonomy", "grants", "basic"),
    [
        ("conservative", [], "vorsichtig"),
        ("conservative", ["outward"], "vorsichtig"),
        ("default", ["outward"], "ausgewogen"),
        ("autonomous", [], "ausgewogen"),
        ("autonomous", ["destructive"], "ausgewogen"),
        ("autonomous", ["outward"], "selbststaendig"),
        ("unheard-of", [], "ausgewogen"),
    ],
)
def test_maps_autonomy_to_basic(autonomy: str, grants: list[str], basic: str) -> None:
    assert basic_from_autonomy(autonomy, grants) == basic


def test_maps_autonomous_with_outward_grant_to_selbststaendig() -> None:
    gs = migrate(definition={"autonomy": "autonomous", "b5_grants": ["outward"]})
    assert gs.basic == "selbststaendig"


def test_maps_missing_autonomy_to_ausgewogen() -> None:
    assert migrate().basic == "ausgewogen"


# -- connections ---------------------------------------------------------------


def test_maps_open_connection_to_no_rule() -> None:
    gs = migrate(frame_of(mail=OPEN))
    assert gs.rules == []


def test_maps_disabled_connection_to_no_rule_and_unassigned() -> None:
    frame = frame_of(mail={**OPEN, "enabled": False}, odoo=OPEN)
    assert migrate(frame).rules == []
    assert set(assignment_only(frame, {}, admin_frame=False)["tools"]) == {"odoo"}


def test_maps_frame_disabled_connection_to_never_even_when_agent_reenabled() -> None:
    frame = frame_of(mail={**OPEN, "enabled": False})
    gs = migrate(frame, frame_of(mail=OPEN))
    assert shapes(gs) == expect({"scope": {"connection": "mail"}, "state": "never"})
    assert assignment_only(frame, frame_of(mail=OPEN), admin_frame=False)["tools"] == {}


def test_maps_read_false_to_read_never() -> None:
    gs = migrate(frame_of(mail={**OPEN, "read": False}))
    assert shapes(gs) == expect({"scope": {"connection": "mail", "kind": "read"}, "state": "never"})


def test_maps_modify_false_to_change_never() -> None:
    gs = migrate(frame_of(mail=OPEN), frame_of(mail={**OPEN, "modify": False}))
    assert shapes(gs) == expect(
        {"scope": {"connection": "mail", "kind": "change"}, "state": "never"}
    )


def test_maps_only_to_except_tools_never() -> None:
    gs = migrate(
        frame_of(mail={**OPEN, "only": ["mail_read", "mail_send"]}),
        frame_of(mail={**OPEN, "only": ["mail_read", "teams_post"]}),
    )
    assert shapes(gs) == expect(
        {"scope": {"connection": "mail", "except_tools": ["mail_read"]}, "state": "never"}
    )


def test_maps_right_approval_action_to_kind_approval() -> None:
    gs = migrate(frame_of(mail={**OPEN, "approval_actions": ["modify", "read"]}))
    assert shapes(gs) == expect(
        {"scope": {"connection": "mail", "kind": "change"}, "state": "approval"},
        {"scope": {"connection": "mail", "kind": "read"}, "state": "approval"},
    )


def test_maps_tool_approval_action_to_tool_approval_with_conditions() -> None:
    policy = {
        **OPEN,
        "approval_actions": ["mail_send"],
        "approval_eur": 500,
        "conditions": [{**LEGACY_ORDER, "then": "deny"}],
    }
    gs = migrate(frame_of(mail=policy))
    assert shapes(gs) == expect(
        {
            "scope": {"connection": "mail"},
            "state": None,
            "conditions": [threshold(500), order_condition("never")],
        },
        {
            "scope": {"connection": "mail", "tool": "mail_send"},
            "state": "approval",
            "conditions": [threshold(500), order_condition("never")],
        },
    )


def test_a_preset_with_tool_approval_maps_to_that_tool_only() -> None:
    """A capa preset applied as a policy: its tool-key approval becomes one
    tool-scoped rule; the sibling draft tool it also grants gets none."""
    preset = GuardrailPreset(
        key="drafts",
        label="Drafts",
        summary="s",
        read=True,
        modify=True,
        approval_actions=["wp_publish_post"],
        only=["wp_list_posts", "wp_create_post", "wp_publish_post"],
    )
    policy = {
        "enabled": True,
        "read": preset.read,
        "modify": preset.modify,
        "approval_actions": preset.approval_actions,
        "only": preset.only,
    }
    gs = migrate(frame_of(wp=policy))
    assert shapes(gs) == expect(
        {
            "scope": {
                "connection": "wp",
                "except_tools": ["wp_create_post", "wp_list_posts", "wp_publish_post"],
            },
            "state": "never",
        },
        {"scope": {"connection": "wp", "tool": "wp_publish_post"}, "state": "approval"},
    )
    assert not [r for r in gs.rules if r.state == "approval" and r.scope.tool != "wp_publish_post"]


def test_maps_zero_threshold_to_connection_approval_including_reads() -> None:
    gs = migrate(frame_of(mail={**OPEN, "approval_eur": 0}))
    assert shapes(gs) == expect({"scope": {"connection": "mail"}, "state": "approval"})


def test_maps_agent_zero_threshold_to_approval_on_every_connection() -> None:
    gs = migrate(frame_of(mail={**OPEN, "approval_eur": 500}, odoo=OPEN), agent_eur=0)
    assert shapes(gs) == expect(
        {"scope": {"connection": "mail"}, "state": "approval"},
        {"scope": {"connection": "odoo"}, "state": "approval"},
    )


def test_maps_positive_threshold_to_value_condition() -> None:
    gs = migrate(
        frame_of(mail={**OPEN, "approval_eur": 900}), frame_of(mail={**OPEN}), agent_eur=500
    )
    assert shapes(gs) == expect(
        {"scope": {"connection": "mail"}, "state": None, "conditions": [threshold(500)]}
    )


def test_maps_lowest_of_frame_narrowing_and_agent_threshold() -> None:
    gs = migrate(
        frame_of(mail={**OPEN, "approval_eur": 900}),
        frame_of(mail={**OPEN, "approval_eur": 300}),
        agent_eur=500,
    )
    assert shapes(gs) == expect(
        {"scope": {"connection": "mail"}, "state": None, "conditions": [threshold(300)]}
    )


@pytest.mark.parametrize(("then", "state"), [("deny", "never"), ("require_approval", "approval")])
def test_maps_tightening_condition_to_condition(then: str, state: str) -> None:
    gs = migrate(frame_of(mail={**OPEN, "conditions": [{**LEGACY_ORDER, "then": then}]}))
    assert shapes(gs) == expect(
        {"scope": {"connection": "mail"}, "state": None, "conditions": [order_condition(state)]}
    )


def test_maps_allow_condition_to_inherit() -> None:
    gs = migrate(frame_of(mail={**OPEN, "conditions": [{**LEGACY_ORDER, "then": "allow"}]}))
    assert shapes(gs) == expect(
        {"scope": {"connection": "mail"}, "state": None, "conditions": [order_condition(None)]}
    )


@pytest.mark.parametrize(
    ("legacy", "mapped"),
    [
        ({"datatype": "number", "operator": ">", "value": 1}, ("number", "gt", 1)),
        ({"datatype": "number", "operator": "<", "value": 1}, ("number", "lt", 1)),
        ({"datatype": "number", "operator": "<=", "value": 1}, ("number", "lte", 1)),
        ({"datatype": "number", "operator": "==", "value": 1}, ("number", "eq", 1)),
        ({"datatype": "string", "operator": "!=", "value": "x"}, ("text", "neq", "x")),
        ({"datatype": "enum", "operator": "in", "value": ["a"]}, ("choice", "one_of", ["a"])),
        (
            {"datatype": "enum", "operator": "not_in", "value": ["a"]},
            ("choice", "not_one_of", ["a"]),
        ),
        ({"datatype": "boolean", "operator": "==", "value": True}, ("boolean", "eq", True)),
        # No such op on the old type: the type that has it.
        ({"datatype": "number", "operator": "in", "value": [1, 2]}, ("choice", "one_of", [1, 2])),
    ],
)
def test_maps_condition_ops_and_types(legacy: dict[str, Any], mapped: tuple[str, str, Any]) -> None:
    raw = {"attribute": "a", "then": "deny", **legacy}
    gs = migrate(frame_of(mail={**OPEN, "conditions": [raw]}))
    cond = gs.rules[0].conditions[0]
    assert (cond.type, cond.op, cond.value) == mapped
    assert cond.field.key == "a" and cond.then == "never"


@pytest.mark.parametrize(
    ("legacy", "kept_type"),
    [
        # An order on text compared strings ("9" > "10"); no text op says that.
        ({"datatype": "string", "operator": ">", "value": "10"}, "text"),
        ({"datatype": "enum", "operator": "<=", "value": "b"}, "choice"),
        # A number against a value that is no number: 1000.0 != "1000" held.
        ({"datatype": "number", "operator": "!=", "value": "1000"}, "number"),
        ({"datatype": "number", "operator": "!=", "value": True}, "number"),
        ({"datatype": "number", "operator": "not_in", "value": [1, "2"]}, "number"),
        # A list op on one value tested membership in a string.
        ({"datatype": "string", "operator": "in", "value": "abc"}, "text"),
        # An unknown type compared whatever Python compared.
        ({"datatype": "date", "operator": ">", "value": 1}, "number"),
    ],
)
def test_maps_inexpressible_condition_to_always_doubt(
    legacy: dict[str, Any], kept_type: str
) -> None:
    """The old comparison has no faithful new form: the condition keeps its
    rule and is always doubt, which a tightening condition takes as a match."""
    raw = {"attribute": "a", "then": "deny", **legacy}
    gs = migrate(frame_of(mail={**OPEN, "conditions": [raw]}))
    cond = gs.rules[0].conditions[0]
    assert (cond.type, cond.op, cond.value, cond.then) == (
        kept_type,
        "eq",
        [legacy["value"]],
        "never",
    )
    assert parse_guardrails(guardrails_json(gs), strict=False) == gs


def test_maps_number_neq_on_a_number_as_is() -> None:
    raw = {"attribute": "a", "datatype": "number", "operator": "!=", "value": 5, "then": "deny"}
    cond = migrate(frame_of(mail={**OPEN, "conditions": [raw]})).rules[0].conditions[0]
    assert (cond.type, cond.op, cond.value) == ("number", "neq", 5)


def test_maps_limits_to_one_rule_per_merged_window() -> None:
    frame = frame_of(
        mail={**OPEN, "limits": [{"tools": ["mail_send", "mail_reply"], "max": 50, "per": "day"}]}
    )
    narrowing = frame_of(
        mail={
            **OPEN,
            "limits": [
                {"tools": ["mail_reply", "mail_send"], "max": 20, "per": "day"},
                {"tools": ["mail_send"], "max": 5, "per": "hour"},
            ],
        }
    )
    gs = migrate(frame, narrowing)
    assert shapes(gs) == expect(
        {
            "scope": {"connection": "mail"},
            "state": None,
            "limit": {"max": 20, "per": "day", "tools": ["mail_send", "mail_reply"]},
        },
        {
            "scope": {"connection": "mail"},
            "state": None,
            "limit": {"max": 5, "per": "hour", "tools": ["mail_send"]},
        },
    )


def test_maps_exclusive_grant_from_the_narrowing_alone() -> None:
    gs = migrate(frame_of(), frame_of(crm={**OPEN, "modify": False}))
    assert shapes(gs) == expect(
        {"scope": {"connection": "crm", "kind": "change"}, "state": "never"}
    )
    assert set(assignment_only({}, frame_of(crm=OPEN), admin_frame=False)["tools"]) == {"crm"}


def test_maps_malformed_limit_to_a_closed_connection() -> None:
    frame = frame_of(mail={**OPEN, "limits": [{"tools": [], "max": 1}]})
    assert migrate(frame).rules == []
    assert assignment_only(frame, {}, admin_frame=False)["tools"] == {}


# -- personal departments --------------------------------------------------------


def test_personal_department_leaves_frame_to_admin_floor() -> None:
    frame = {"closed": True, **frame_of(mail={**OPEN, "approval_eur": 0, "read": False})}
    gs = migrate(frame, frame_of(mail={**OPEN, "approval_actions": ["mail_send"]}), personal=True)
    assert shapes(gs) == expect(
        {"scope": {"connection": "mail", "tool": "mail_send"}, "state": "approval"}
    )


def test_personal_department_keeps_the_frame_limits() -> None:
    frame = {
        "closed": True,
        **frame_of(mail={**OPEN, "limits": [{"tools": ["mail_send"], "max": 9, "per": "day"}]}),
    }
    gs = migrate(frame, {}, personal=True)
    assert [r.limit.max for r in gs.rules if r.limit] == [9]


def test_personal_department_ignores_keys_its_closed_frame_lacks() -> None:
    frame = {"closed": True, **frame_of(mail=OPEN)}
    narrowing = frame_of(crm={**OPEN, "modify": False})
    assert migrate(frame, narrowing, personal=True).rules == []
    assert set(assignment_only(frame, narrowing, admin_frame=True)["tools"]) == {"mail"}


def test_open_personal_frame_is_folded_into_the_rules() -> None:
    """No closed flag, no admin floor (`floor_verdict` only holds a closed
    frame): the frame becomes rules like a shared one."""
    gs = migrate(frame_of(mail={**OPEN, "read": False}), {}, personal=True)
    assert shapes(gs) == expect({"scope": {"connection": "mail", "kind": "read"}, "state": "never"})


# -- rule identity ---------------------------------------------------------------


def test_rules_are_migrated_accepted_and_deterministic() -> None:
    frame = frame_of(mail={**OPEN, "read": False, "approval_eur": 0})
    gs = migrate(frame)
    assert all(r.origin == "migrated" and r.accepted for r in gs.rules)
    assert gs == migrate(frame)
    read = next(r for r in gs.rules if r.scope.kind == "read")
    expected = "m-" + hashlib.sha1(b"mail||read|denied").hexdigest()[:12]
    assert read.id == expected
    assert len({r.id for r in gs.rules}) == len(gs.rules)


def test_migrator_never_emits_auto() -> None:
    policy = {
        **OPEN,
        "approval_eur": 5,
        "approval_actions": ["modify", "x"],
        "only": ["x"],
        "conditions": [{**LEGACY_ORDER, "then": t} for t in ("allow", "deny", "require_approval")],
        "limits": [{"tools": ["x"], "max": 1, "per": "day"}],
    }
    gs = migrate(frame_of(mail=policy), definition={"autonomy": "autonomous"})
    assert all(r.state != "auto" for r in gs.rules)
    assert all(c.then != "auto" for r in gs.rules for c in r.conditions)


# -- assignment ------------------------------------------------------------------


def test_assignment_keeps_only_the_assignment_fields() -> None:
    frame = frame_of(mail={**OPEN, "approval_eur": 5}, odoo={**OPEN, "only": ["a"]})
    narrowing = {
        "tools": {
            "mail": {
                **OPEN,
                "approval_eur": 1,
                "connection_id": "c-1",
                "default_connection_id": "c-0",
                "conditions": [],
            },
        },
        "memory": {"department": ["read"]},
    }
    assert assignment_only(frame, narrowing, admin_frame=False) == {
        "tools": {
            "mail": {**OPEN, "connection_id": "c-1", "default_connection_id": "c-0"},
            "odoo": OPEN,
        },
        "memory": {"department": ["read"]},
    }


# -- payload fallback ------------------------------------------------------------


def test_guardrails_of_reads_a_stored_set() -> None:
    stored = {"basic": "vorsichtig", "rules": []}
    gs = guardrails_of(
        {"guardrails": stored, "narrowing": frame_of(mail={**OPEN, "read": False})},
        {},
        admin_frame=False,
        agent_threshold_eur=None,
    )
    assert gs.basic == "vorsichtig" and gs.rules == []


@pytest.mark.parametrize("payload_guardrails", [None, {}])
def test_guardrails_of_converts_a_payload_without_rules(payload_guardrails: Any) -> None:
    payload: dict[str, Any] = {
        "narrowing": frame_of(mail={**OPEN, "read": False}),
        "definition": {"autonomy": "conservative"},
    }
    if payload_guardrails is not None:
        payload["guardrails"] = payload_guardrails
    frame = frame_of(mail=OPEN)
    gs = guardrails_of(payload, frame, admin_frame=False, agent_threshold_eur=None)
    assert gs == migrate(frame, payload["narrowing"], definition=payload["definition"])
    assert gs.basic == "vorsichtig"


def test_guardrails_json_round_trips() -> None:
    gs = migrate(
        frame_of(mail={**OPEN, "approval_eur": 5, "conditions": [{**LEGACY_ORDER, "then": "deny"}]})
    )
    assert parse_guardrails(guardrails_json(gs), strict=True) == gs

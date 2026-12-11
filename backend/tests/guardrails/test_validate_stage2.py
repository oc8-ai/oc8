"""`oc8.guardrails.validate` for Stage 2: record conditions and own actions
are saved, a rule must name an own action of its set, and each own action is
checked against the agent like a tool row."""

from __future__ import annotations

import copy
from typing import Any

import pytest

from oc8.guardrails.catalog import ActionEntry, ConnectionActions
from oc8.guardrails.model import GuardrailSet, own_action_id, parse_guardrails, rule_hash
from oc8.guardrails.validate import RuleRefused, check_against, parse_for_save

CHECK_PATH_JSON: dict[str, Any] = {
    "read_tool": "get_record",
    "from_call": {"model": "model", "record_id": "record_id"},
    "id_arg": "record_id",
    "call_guard": {"model": "account.move"},
    "response_id": "record.id",
    "field": "record.amount_total",
}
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
        RECORD_RULE_JSON,
        {
            "id": "own",
            "scope": {"connection": "odoo", "tool": "call_method", "own_action": "oa_missing"},
            "state": "auto",
        },
    ],
}


def _entry(tool: str, tier: Any = "write") -> ActionEntry:
    return ActionEntry(tool=tool, label=tool, kind="change", tier=tier, right="modify", fields=())


def _odoo(call_method_tier: Any = "write") -> ConnectionActions:
    return ConnectionActions(
        connection="odoo",
        label="Odoo",
        actions=(
            _entry("get_record", "read"),
            _entry("update_record"),
            _entry("call_method", call_method_tier),
        ),
        connection_fields=(),
        schema_known=True,
    )


def _check(
    raw: dict[str, Any],
    *,
    assigned: frozenset[str] = frozenset({"odoo"}),
    catalog: list[ConnectionActions] | None = None,
    stored: GuardrailSet | None = None,
) -> None:
    gs = parse_guardrails(raw, strict=True)
    stored = stored or GuardrailSet()
    check_against(
        gs,
        assigned=set(assigned),
        catalog=[_odoo()] if catalog is None else catalog,
        locked={},
        unchanged=frozenset((r.id, rule_hash(r)) for r in stored.rules),
        stored_own_actions=frozenset(a.id for a in stored.own_actions),
    )


def test_parse_for_save_accepts_record_and_own_action_rules() -> None:
    gs = parse_for_save(SET_WITH_RECORD_AND_OWN_ACTION, stored=GuardrailSet())
    assert [a.id for a in gs.own_actions] == [OWN_ID]
    assert [r.id for r in gs.rules] == ["own", "rec"]
    _check(SET_WITH_RECORD_AND_OWN_ACTION)


def test_parse_for_save_refuses_dangling_own_action() -> None:
    with pytest.raises(RuleRefused) as e:
        parse_for_save(SET_WITH_DANGLING_OWN_ACTION, stored=GuardrailSet())
    assert (e.value.code, e.value.index) == ("unknown_own_action", 1)


def test_parse_for_save_refuses_rule_scoped_off_its_own_action() -> None:
    moved = {**OWN_RULE_JSON, "scope": {**OWN_RULE_JSON["scope"], "tool": "update_record"}}
    raw = {**SET_WITH_RECORD_AND_OWN_ACTION, "rules": [RECORD_RULE_JSON, moved]}
    with pytest.raises(RuleRefused) as e:
        parse_for_save(raw, stored=GuardrailSet())
    assert (e.value.code, e.value.index) == ("unknown_own_action", 1)


def test_parse_for_save_refuses_an_edited_signature_under_the_old_id() -> None:
    edited = {**OWN_ACTION_JSON, "match": {**OWN_MATCH, "method": "action_cancel"}}
    raw = {**SET_WITH_RECORD_AND_OWN_ACTION, "own_actions": [edited]}
    with pytest.raises(RuleRefused) as e:
        parse_for_save(raw, stored=GuardrailSet())
    assert (e.value.code, e.value.index) == ("invalid_rule", None)


@pytest.mark.parametrize(
    "scope",
    [
        pytest.param({"own_action": OWN_ID}, id="bare"),
        pytest.param({"connection": "odoo", "own_action": OWN_ID}, id="no-tool"),
    ],
)
def test_parse_for_save_refuses_own_action_scope_without_connection_and_tool(
    scope: dict[str, Any],
) -> None:
    rule = {**OWN_RULE_JSON, "scope": scope}
    raw = {**SET_WITH_RECORD_AND_OWN_ACTION, "rules": [rule]}
    with pytest.raises(RuleRefused) as e:
        parse_for_save(raw, stored=GuardrailSet())
    assert (e.value.code, e.value.index) == ("invalid_rule", 0)


def test_parse_for_save_refuses_a_bad_check_path() -> None:
    bad = copy.deepcopy(RECORD_RULE_JSON)
    bad["conditions"][0]["field"]["check_path"]["id_arg"] = "nope"
    with pytest.raises(RuleRefused) as e:
        parse_for_save({"rules": [bad]}, stored=GuardrailSet())
    assert (e.value.code, e.value.index) == ("invalid_rule", 0)


def test_check_against_refuses_own_action_on_unassigned_connection() -> None:
    raw = {**SET_WITH_RECORD_AND_OWN_ACTION, "rules": []}
    with pytest.raises(RuleRefused) as e:
        _check(raw, assigned=frozenset({"email"}), catalog=[])
    assert (e.value.code, e.value.index, e.value.detail) == ("unknown_connection", None, "odoo")


def test_check_against_keeps_a_stored_own_action_on_a_connection_since_removed() -> None:
    raw = {**SET_WITH_RECORD_AND_OWN_ACTION, "rules": []}
    stored = parse_guardrails(raw, strict=True)
    _check(raw, assigned=frozenset({"email"}), catalog=[], stored=stored)


def test_check_against_refuses_own_action_on_unknown_tool() -> None:
    match = {"model": "sale.order"}
    action = {
        "id": own_action_id("odoo", "run_wizard", match),
        "label": "Assistent",
        "connection": "odoo",
        "tool": "run_wizard",
        "match": match,
    }
    raw = {**SET_WITH_RECORD_AND_OWN_ACTION, "own_actions": [action], "rules": []}
    with pytest.raises(RuleRefused) as e:
        _check(raw)
    assert (e.value.code, e.value.index, e.value.detail) == ("unknown_tool", None, "run_wizard")
    # Unknown when the catalog does not know the connection's tools.
    _check(raw, catalog=[])


@pytest.mark.parametrize("tier", ["destructive", "irreversible"])
def test_check_against_needs_risk_ack_for_destructive_own_action_auto(tier: str) -> None:
    catalog = [_odoo(call_method_tier=tier)]
    with pytest.raises(RuleRefused) as e:
        _check(SET_WITH_RECORD_AND_OWN_ACTION, catalog=catalog)
    assert (e.value.code, e.value.index) == ("risk_not_acknowledged", 0)
    acked = {**OWN_RULE_JSON, "risk_acknowledged": True}
    _check({**SET_WITH_RECORD_AND_OWN_ACTION, "rules": [acked]}, catalog=catalog)
    held = {**OWN_RULE_JSON, "state": "approval"}
    _check({**SET_WITH_RECORD_AND_OWN_ACTION, "rules": [held]}, catalog=catalog)


def test_stored_json_has_own_actions_only_when_there_are_some() -> None:
    """A 0.62 rollback reads an unknown set key as a broken set. A set
    without own actions must stay byte-identical to Stage 1 in every dump
    (stored set, grant snapshot, migration 0165), so the key is left out;
    a set with own actions keeps it, and 0.62 reads that as broken."""
    from oc8.guardrails.legacy import guardrails_json
    from oc8.guardrails.tightening import snapshot

    plain = parse_guardrails({"rules": [RECORD_RULE_JSON]}, strict=True)
    assert "own_actions" not in guardrails_json(plain)
    assert "own_actions" not in plain.model_dump(mode="json", exclude={"broken"})
    assert "own_actions" not in snapshot(plain)["set"]
    full = parse_guardrails(SET_WITH_RECORD_AND_OWN_ACTION, strict=True)
    stored = guardrails_json(full)
    assert stored["own_actions"] == [OWN_ACTION_JSON]
    assert parse_guardrails(stored, strict=True) == full

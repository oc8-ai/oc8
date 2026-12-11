"""`oc8.guardrails.own_actions`: a call is an own action exactly when it
carries the own action's signature -- connection, tool and every `match`
value, type-strict, never through a list."""

from __future__ import annotations

from typing import Any

import pytest

from oc8.guardrails.catalog import ActionEntry, ConnectionActions
from oc8.guardrails.model import GuardrailRule, JsonScalar, OwnAction, own_action_id
from oc8.guardrails.own_actions import check, matches, matching
from oc8.guardrails.status import check_rule

M: dict[str, JsonScalar] = {"model": "sale.order", "method": "action_confirm"}


def own(
    match: dict[str, JsonScalar], *, connection: str = "odoo", tool: str = "call_method"
) -> OwnAction:
    return OwnAction(
        id=own_action_id(connection, tool, match),
        label="Angebote bestätigen",
        connection=connection,
        tool=tool,
        match=match,
    )


CONFIRM = own(M)


def hit(action: OwnAction, arguments: dict[str, Any], **kw: str) -> bool:
    return matches(
        action,
        connection=kw.get("connection", "odoo"),
        tool=kw.get("tool", "call_method"),
        arguments=arguments,
    )


def test_exact_match() -> None:
    assert hit(CONFIRM, {**M, "ids": [7]})
    assert hit(CONFIRM, dict(M))


@pytest.mark.parametrize(
    "args",
    [
        {"model": "sale.order", "method": "action_confirm "},
        {"model": "sale.order"},
        {"model": ["sale.order"], "method": "action_confirm"},
        {"model": "sale.order", "method": True},
        {"model": "sale.order", "method": None},
        {"model": "sale.order", "method": {"name": "action_confirm"}},
        {"Model": "sale.order", "method": "action_confirm"},
        {},
    ],
)
def test_near_misses_do_not_match(args: dict[str, Any]) -> None:
    assert not hit(CONFIRM, args)


def test_type_strict() -> None:
    nested = own({"opts.id": 7})
    assert not hit(nested, {"opts": {"id": "7"}})
    assert not hit(nested, {"opts": {"id": 7.0}})
    assert not hit(nested, {"opts": {"id": True}})
    assert hit(nested, {"opts": {"id": 7}})
    flag = own({"flag": True})
    assert not hit(flag, {"flag": 1})
    assert hit(flag, {"flag": True})
    one = own({"n": 1})
    assert not hit(one, {"n": True})
    assert not hit(own({"x": 1.5}), {"x": "1.5"})
    assert hit(own({"x": 1.5}), {"x": 1.5})


@pytest.mark.parametrize("ids", [[7], [7, 8], (7,), [[7]]])
def test_list_index_never_matches(ids: Any) -> None:
    """A path through a list never matches, a numeric part included."""
    assert not hit(own({"ids.0": 7}), {"ids": ids})


def test_a_list_result_never_matches() -> None:
    assert not hit(own({"ids": 7}), {"ids": [7]})
    assert not hit(own({"ids": 7}), {"ids": [7, 8]})


def test_dotted_path_through_list_never_matches() -> None:
    assert not hit(own({"lines.price": 5}), {"lines": [{"price": 5}]})
    assert not hit(own({"lines.price": 5}), {"lines": [{"price": 5}, {"price": 5}]})
    assert hit(own({"lines.price": 5}), {"lines": {"price": 5}})


def test_a_path_into_a_scalar_never_matches() -> None:
    assert not hit(own({"opts.id": 7}), {"opts": 7})
    assert not hit(own({"opts.id": 7}), {"opts": "id"})


def test_other_tool_or_connection_never_matches() -> None:
    assert not hit(CONFIRM, dict(M), connection="odoo2")
    assert not hit(CONFIRM, dict(M), tool="call_method_kw")


def test_matching_returns_the_ids_of_every_match() -> None:
    other = own({"model": "sale.order"})
    unrelated = own({"model": "res.partner"})
    got = matching(
        [CONFIRM, other, unrelated], connection="odoo", tool="call_method", arguments=dict(M)
    )
    assert got == frozenset({CONFIRM.id, other.id})
    assert matching([], connection="odoo", tool="call_method", arguments=dict(M)) == frozenset()


# -- check ----------------------------------------------------------------------------

_CALL_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "model": {"type": "string"},
        "method": {"type": "string"},
        "ids": {"type": "array", "items": {"type": "integer"}},
        "state": {"enum": ["draft", "sent"]},
        "limit": {"type": "integer"},
        "kwargs": {"type": "object"},
        "context": {"type": "object", "properties": {"lang": {"type": "string"}}},
    },
}


def _catalog(
    schema: Any = _CALL_SCHEMA, *, listed: bool = True, tier: Any = "write"
) -> list[ConnectionActions]:
    kind: Any = "read" if tier == "read" else "write"
    return [
        ConnectionActions(
            connection="odoo",
            label="Odoo",
            actions=(
                ActionEntry(
                    tool="call_method",
                    label="Methode aufrufen",
                    kind=kind,
                    tier=tier,
                    right="modify",
                    fields=(),
                    input_schema=schema if listed else None,
                ),
            ),
            connection_fields=(),
            schema_known=listed,
        )
    ]


CAT = _catalog()


def test_check_accepts_a_declared_match() -> None:
    verdict, detail = check(CONFIRM, CAT)
    assert verdict == "checkable"
    assert detail["how"] == (
        'Erkannt am Aufruf \'call_method\' mit method = "action_confirm", model = "sale.order"'
    )
    assert detail["how_en"].startswith("Recognised by the call 'call_method' with ")


@pytest.mark.parametrize(
    "match",
    [
        {"kwargs.force": True},  # an object without declared properties: any key
        {"context.lang": "de_DE"},
        {"state": "draft"},
        {"limit": 5},
    ],
)
def test_check_accepts_declared_shapes(match: dict[str, JsonScalar]) -> None:
    assert check(own(match), CAT)[0] == "checkable"


@pytest.mark.parametrize(
    ("match", "problem"),
    [
        ({"modell": "sale.order"}, "not_declared"),
        ({"context.region": "EU"}, "not_declared"),
        ({"ids.0": 7}, "through_list"),
        ({"ids": 7}, "through_list"),
        ({"model.name": "x"}, "not_an_object"),
        ({"state": "done"}, "not_in_enum"),
        ({"limit": "5"}, "wrong_type"),
        ({"limit": 5.5}, "wrong_type"),
        ({"limit": True}, "wrong_type"),
        ({"model": 7}, "wrong_type"),
        ({"kwargs": "x"}, "wrong_type"),
    ],
)
def test_check_refuses_undeclared_path(match: dict[str, JsonScalar], problem: str) -> None:
    verdict, detail = check(own(match), CAT)
    assert (verdict, detail["reason"], detail["problem"]) == (
        "uncheckable",
        "match_not_in_schema",
        problem,
    )
    assert detail["path"] == next(iter(match))


def test_check_refuses_value_outside_enum() -> None:
    """The enum compares type-strict, like the match itself."""
    schema = {"properties": {"level": {"enum": [1, 2]}}}
    assert check(own({"level": 1}), _catalog(schema))[0] == "checkable"
    for value in ("1", True, 3):
        verdict, detail = check(own({"level": value}), _catalog(schema))
        assert (verdict, detail["reason"]) == ("uncheckable", "match_not_in_schema")


def test_check_refuses_everything_on_a_schema_without_properties() -> None:
    verdict, detail = check(CONFIRM, _catalog({"type": "object"}))
    assert (verdict, detail["reason"]) == ("uncheckable", "match_not_in_schema")


def test_check_waits_without_listing() -> None:
    assert check(CONFIRM, _catalog(listed=False)) == ("pending", {"reason": "schema_unknown"})


def test_check_unknown_tool_or_connection() -> None:
    assert check(own(M, tool="call_kw"), CAT) == (
        "uncheckable",
        {"reason": "unknown_tool", "tool": "call_kw"},
    )
    assert check(own(M, connection="sap"), CAT) == (
        "uncheckable",
        {"reason": "unknown_tool", "connection": "sap"},
    )


def test_check_waits_for_an_unknown_catalog() -> None:
    assert check(CONFIRM, []) == ("pending", {"reason": "catalog_unknown"})


def _own_rule(action_id: str, **raw: Any) -> GuardrailRule:
    return GuardrailRule.model_validate(
        {
            "id": "r1",
            "scope": {"connection": "odoo", "tool": "call_method", "own_action": action_id},
            "state": "never",
            **raw,
        }
    )


def test_check_rule_on_an_own_action() -> None:
    found = check_rule(_own_rule(CONFIRM.id), CAT, [CONFIRM])
    assert found.check == "checkable"
    assert found.detail["how"].startswith("Erkannt am Aufruf 'call_method'")


def test_check_rule_on_an_own_action_also_checks_its_conditions() -> None:
    cond = {
        "field": {"source": "arg", "path": "nope"},
        "type": "text",
        "op": "eq",
        "value": "x",
        "then": "auto",
    }
    found = check_rule(_own_rule(CONFIRM.id, conditions=[cond]), CAT, [CONFIRM])
    assert (found.check, found.detail["reason"]) == ("uncheckable", "field_not_offered")


def test_check_rule_passes_on_the_own_action_verdict() -> None:
    bad = own({"modell": "sale.order"})
    found = check_rule(_own_rule(bad.id), CAT, [bad])
    assert (found.check, found.detail["reason"]) == ("uncheckable", "match_not_in_schema")
    found = check_rule(_own_rule(CONFIRM.id), _catalog(listed=False), [CONFIRM])
    assert (found.check, found.detail) == ("pending", {"reason": "schema_unknown"})


def test_check_rule_on_dangling_own_action() -> None:
    found = check_rule(_own_rule(CONFIRM.id), CAT, [])
    assert (found.check, found.detail["reason"]) == ("uncheckable", "unknown_own_action")


def test_check_rule_own_action_limit_unsupported() -> None:
    rule = _own_rule(CONFIRM.id, state=None, limit={"max": 3, "per": "day"})
    found = check_rule(rule, CAT, [CONFIRM])
    assert (found.check, found.detail["reason"]) == ("uncheckable", "limit_scope_unsupported")


def _unchecked_own(match: dict[str, JsonScalar]) -> OwnAction:
    """An own action built past the model's validators (as an old stored
    one could be), to test the check's own refusal."""
    return OwnAction.model_construct(
        id=own_action_id("odoo", "call_method", match),
        label="x",
        connection="odoo",
        tool="call_method",
        match=match,
    )


@pytest.mark.parametrize(
    "spec",
    [{}, {"type": ["string", "object"]}, {"anyOf": [{"type": "string"}, {"type": "object"}]}],
)
def test_check_refuses_overlapping_paths_on_an_open_type(spec: dict[str, Any]) -> None:
    schema = {"properties": {"a": spec}}
    action = _unchecked_own({"a": "x", "a.b": "y"})
    verdict, detail = check(action, _catalog(schema))
    assert (verdict, detail["reason"], detail["problem"]) == (
        "uncheckable",
        "match_not_in_schema",
        "overlapping_paths",
    )


_DEFS_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "opts": {"$ref": "#/$defs/Opts"},
        "items": {"$ref": "#/$defs/Items"},
        "loop": {"$ref": "#/$defs/Loop"},
        "remote": {"$ref": "https://example.com/schema.json"},
        "both": {"allOf": [{"type": "string"}]},
    },
    "$defs": {
        "Opts": {"type": "object", "properties": {"lang": {"type": "string"}}},
        "Items": {"type": "array", "items": {"type": "integer"}},
        "Loop": {"$ref": "#/$defs/Loop"},
    },
}


@pytest.mark.parametrize(
    ("match", "problem"),
    [
        ({"opts.lang": "de"}, None),
        ({"opts.region": "EU"}, "not_declared"),
        ({"opts.lang": 7}, "wrong_type"),
        ({"items": 7}, "through_list"),
        ({"items.0": 7}, "through_list"),
        ({"loop.x": 1}, None),  # a cycle: lenient
        ({"remote.x": 1}, None),  # not a local ref: lenient
        ({"both": 7}, None),  # allOf: lenient
    ],
)
def test_check_resolves_local_defs_refs(match: dict[str, JsonScalar], problem: str | None) -> None:
    verdict, detail = check(own(match), _catalog(_DEFS_SCHEMA))
    if problem is None:
        assert verdict == "checkable", detail
    else:
        assert (verdict, detail["problem"]) == ("uncheckable", problem)

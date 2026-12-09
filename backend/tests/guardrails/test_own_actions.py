"""`oc8.guardrails.own_actions`: a call is an own action exactly when it
carries the own action's signature -- connection, tool and every `match`
value, type-strict, never through a list."""

from __future__ import annotations

from typing import Any

import pytest

from oc8.guardrails.model import JsonScalar, OwnAction, own_action_id
from oc8.guardrails.own_actions import matches, matching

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

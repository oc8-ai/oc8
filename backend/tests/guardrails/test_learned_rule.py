"""The learned rule (`guardrails.learned_rule`): the rule an accepted suggestion
writes, the marker that says whether the rules on an action changed, and the
person's own bound a suggestion may raise (decision 5). The evaluator tests
pin the anti-goals: a learned rule never lifts a `never`, an admin limit, a
doubt hold or a condition on another value, never makes a delete run on its
own, and a `write` rule never lets the same tool run outward."""

from __future__ import annotations

import datetime as dt
import uuid
from decimal import Decimal
from typing import Any

import pytest

from oc8.agent.harness.stages.b_risk_tier import RiskTier
from oc8.guardrails.compare import FieldValue
from oc8.guardrails.evaluate import Verdict, combine, evaluate_rules, floor_verdict
from oc8.guardrails.facts import CallFacts, call_facts
from oc8.guardrails.learned_rule import (
    LEARNED_TIERS,
    ORIGIN,
    UNDERSTOOD_AS,
    ActionKey,
    LearnedTier,
    accepted_domains,
    action_marker,
    json_number,
    learned_pattern,
    learned_rule,
    learned_rule_id,
    names_action,
    raise_targets,
    suggestion_fits,
    with_raised_bound,
)
from oc8.guardrails.model import (
    GuardrailRule,
    GuardrailSet,
    OwnAction,
    RuleStatus,
    own_action_id,
    rule_hash,
)
from oc8.learning.rule_patterns import VALUE_EUR_FIELD, Evidence, Proposal, RaiseTarget

AGENT = uuid.uuid4()
TODAY = dt.date(2026, 12, 12)
MATCH: dict[str, str | int | float | bool] = {"model": "account.move"}
OA = own_action_id("erp", "execute_kw", MATCH)
AMOUNT = {"source": "arg", "path": "amount"}
#: The tiers a tool can be called at (the catalog's, Tasks 6/7).
WRITE_ONLY = frozenset({"write"})
WRITE_OUTWARD = frozenset({"write", "outward"})
WRITE_DELETE = frozenset({"write", "destructive"})


def _key(tier: LearnedTier = "write", *, own_action: str | None = None) -> ActionKey:
    tool = "execute_kw" if own_action else "mail_draft"
    conn = "erp" if own_action else "email"
    return ActionKey(AGENT, conn, tool, own_action, tier)


def _evidence() -> Evidence:
    return Evidence(3, 0, Decimal(1940), None, {})


def _always() -> Proposal:
    return Proposal("always", None, None, None, _evidence())


def _up_to(bound: str = "1900", target: RaiseTarget | None = None) -> Proposal:
    field = target.field if target is not None else VALUE_EUR_FIELD
    return Proposal("up_to", Decimal(bound), field, target, _evidence())


def _rule(id_: str, scope: dict[str, Any], state: str | None, **more: Any) -> GuardrailRule:
    return GuardrailRule.model_validate(
        {"id": id_, "scope": scope, "state": state, "accepted": True, **more}
    )


def _cond(op: str, value: Any, then: str = "approval", **field: Any) -> dict[str, Any]:
    return {
        "field": field or AMOUNT,
        "type": "number",
        "op": op,
        "value": value,
        "then": then,
    }


def _set(*rules: GuardrailRule, basic: str = "vorsichtig", **more: Any) -> GuardrailSet:
    return GuardrailSet.model_validate(
        {"basic": basic, "rules": [r.model_dump(mode="json") for r in rules], **more}
    )


def _facts(
    tier: RiskTier = "write",
    *,
    value: float | None = None,
    to: str | None = None,
    amount: float | None = None,
    tool: str = "mail_draft",
) -> CallFacts:
    return CallFacts(
        connection="email",
        tool=tool,
        tier=tier,
        right="modify",
        values={
            ("capa", "value_eur"): FieldValue(True, value is not None, value),
            ("arg", "to"): FieldValue(True, to is not None, to),
            ("arg", "amount"): FieldValue(True, amount is not None, amount),
        },
        own_actions=frozenset(),
    )


def _run(
    gs: GuardrailSet, facts: CallFacts, statuses: dict[str, RuleStatus] | None = None
) -> Verdict:
    checked = {r.id: RuleStatus(rule_hash(r), "checkable", {}) for r in gs.rules}
    return evaluate_rules(gs, {**checked, **(statuses or {})}, facts, today=TODAY)


def _learned() -> list[GuardrailRule]:
    return [learned_rule(_key(), _always()), learned_rule(_key(), _up_to())]


# -- the rule's shape ------------------------------------------------------------


def test_learned_rule_id_is_stable_per_action_and_tier() -> None:
    assert learned_rule_id(_key()) == learned_rule_id(_key())
    assert learned_rule_id(_key()).startswith("learned-")
    assert len(learned_rule_id(_key())) == len("learned-") + 12
    assert learned_rule_id(_key("outward")) != learned_rule_id(_key())
    assert learned_rule_id(_key(own_action=OA)) != learned_rule_id(_key())
    assert LEARNED_TIERS == frozenset({"write", "outward"})
    # The agent is not part of it; names with the old separator never collide.
    assert learned_rule_id(_key()) == learned_rule_id(
        ActionKey(uuid.uuid4(), "email", "mail_draft", None, "write")
    )
    assert learned_rule_id(ActionKey(AGENT, "a|b", "c", None, "write")) != learned_rule_id(
        ActionKey(AGENT, "a", "b|c", None, "write")
    )


@pytest.mark.parametrize("tier", ["write", "outward"])
def test_tool_rule_carries_the_tier_as_kind(tier: LearnedTier) -> None:
    rule = learned_rule(_key(tier), _always())
    assert rule.scope.model_dump(exclude_defaults=True) == {
        "connection": "email",
        "tool": "mail_draft",
        "kind": tier,
    }
    assert (rule.id, rule.state, rule.conditions) == (learned_rule_id(_key(tier)), "auto", [])
    assert rule.accepted and rule.yields_to_conditions and not rule.risk_acknowledged
    assert (
        (rule.origin, rule.understood_as) == (ORIGIN, UNDERSTOOD_AS) == ("learned", UNDERSTOOD_AS)
    )


def test_own_action_rule_is_scoped_to_the_own_action() -> None:
    rule = learned_rule(_key(own_action=OA), _always())
    assert rule.scope.own_action == OA
    assert (rule.scope.connection, rule.scope.tool) == ("erp", "execute_kw")
    assert rule.scope.kind is None


def test_integral_bounds_are_stored_as_integers() -> None:
    rule = learned_rule(_key(), _up_to("1.9E+3"))
    value = rule.conditions[0].value
    assert value == 1900 and type(value) is int
    assert rule.conditions[0].model_dump(mode="json", exclude_defaults=True) == {
        "field": VALUE_EUR_FIELD,
        "type": "number",
        "op": "gt",
        "value": 1900,
        "then": "approval",
    }
    assert type(json_number(Decimal("12.5"))) is float
    assert json_number(Decimal("12.50")) == 12.5
    # The hash never depends on how the bound was written.
    assert rule_hash(rule) == rule_hash(learned_rule(_key(), _up_to("1900")))


def test_a_changed_bound_replaces_the_proposed_one() -> None:
    rule = learned_rule(_key(), _up_to("1900"), bound=Decimal("5000"))
    assert rule.conditions[0].value == 5000


def test_up_to_without_a_bound_is_refused() -> None:
    with pytest.raises(ValueError):
        learned_rule(_key(), Proposal("up_to", None, VALUE_EUR_FIELD, None, _evidence()))


@pytest.mark.parametrize("bound", ["0", "-5", "NaN", "Infinity"])
def test_a_non_positive_or_non_finite_bound_is_refused(bound: str) -> None:
    with pytest.raises(ValueError):
        learned_rule(_key(), _up_to(), bound=Decimal(bound))
    with pytest.raises(ValueError):
        learned_rule(_key(), _up_to(bound))
    own = _rule(
        "own",
        {"connection": "email", "tool": "mail_draft", "kind": "write"},
        "auto",
        conditions=[_cond("gt", 1000)],
    )
    target = raise_targets(_set(own), _key(), tool_tiers=WRITE_ONLY)["own"]
    with pytest.raises(ValueError):
        with_raised_bound(own, target, Decimal(bound))


# -- what the rule does, with the rules around it ----------------------------------


def test_up_to_rule_lets_the_bound_run_and_holds_above() -> None:
    gs = _set(learned_rule(_key(), _up_to("1900")))
    assert _run(gs, _facts(value=1900)).state == "auto"
    held = _run(gs, _facts(value=1900.01))
    assert (held.state, held.source) == ("approval", "condition")


def test_always_rule_lets_the_action_run() -> None:
    gs = _set(learned_rule(_key(), _always()))
    assert _run(gs, _facts()).state == "auto"


def test_up_to_rule_holds_on_doubt() -> None:
    gs = _set(learned_rule(_key(), _up_to("1900")))
    held = _run(gs, _facts(value=None))
    assert (held.state, held.source) == ("approval", "doubt")
    # Nor does it lift another rule's condition in doubt.
    other = _rule("c", {"connection": "email"}, None, conditions=[_cond("gt", 10)])
    held = _run(_set(other, learned_rule(_key(), _always())), _facts())
    assert held.state == "approval"


def test_a_write_rule_never_lets_the_tool_run_outward() -> None:
    gs = _set(learned_rule(_key("write"), _always()), basic="vorsichtig")
    assert _run(gs, _facts("write")).state == "auto"
    assert _run(gs, _facts("outward")).state == "approval"


def test_learned_rule_never_lifts_a_never() -> None:
    for never in (
        _rule("n", {"connection": "email"}, "never"),
        _rule("n", {}, "never"),
    ):
        for learned in (learned_rule(_key(), _always()), learned_rule(_key(), _up_to())):
            verdict = _run(_set(never, learned), _facts(value=10))
            assert (verdict.state, verdict.rule_id) == ("never", "n")


def test_a_kind_scoped_or_own_action_never_wins() -> None:
    for never in (
        _rule("n", {"kind": "write"}, "never"),
        _rule("n", {"connection": "email", "kind": "write"}, "never"),
        _rule(
            "n",
            {"connection": "email", "tool": "mail_draft"},
            None,
            conditions=[_cond("gt", 5, then="never", **VALUE_EUR_FIELD)],
        ),
    ):
        for learned in _learned():
            assert _run(_set(never, learned), _facts(value=10)).state == "never", never.id
    action = OwnAction(id=OA, label="Buchung", connection="erp", tool="execute_kw", match=MATCH)
    the_own_action = CallFacts("erp", "execute_kw", "write", "modify", {}, frozenset({OA}))
    # An own action's never beats a learned rule on its generic tool ...
    never = _rule("n", {"connection": "erp", "tool": "execute_kw", "own_action": OA}, "never")
    tool_key = ActionKey(AGENT, "erp", "execute_kw", None, "write")
    gs = _set(never, learned_rule(tool_key, _always()), own_actions=[action])
    assert _run(gs, the_own_action).state == "never"
    # ... and the generic tool's never beats a learned rule on the own action.
    row = _rule("n", {"connection": "erp", "tool": "execute_kw"}, "never")
    gs = _set(row, learned_rule(_key(own_action=OA), _always()), own_actions=[action])
    assert _run(gs, the_own_action).state == "never"


def test_a_rule_not_in_effect_still_holds() -> None:
    pending = _rule("p", {"connection": "email"}, "approval", accepted=False)
    accepted = _rule("p", {"connection": "email"}, "approval")
    cond = _rule(
        "p", {"connection": "email"}, None, conditions=[_cond("gt", 5000, **VALUE_EUR_FIELD)]
    )
    for learned in _learned():
        assert _run(_set(pending, learned), _facts(value=10)).state == "approval"
        stale = {"p": RuleStatus("stale", "checkable", {})}
        assert _run(_set(accepted, learned), _facts(value=10), stale).state == "approval"
        unchecked = {"p": RuleStatus(rule_hash(cond), "uncheckable", {})}
        assert _run(_set(cond, learned), _facts(value=10), unchecked).state == "approval"
    # The learned rule itself, before its check, lets nothing run.
    verdict = evaluate_rules(_set(_learned()[0]), {}, _facts(value=10), today=TODAY)
    assert verdict.state == "approval"


def test_learned_rule_never_lifts_a_number_condition_on_another_value() -> None:
    other = _rule("o", {"connection": "email"}, None, conditions=[_cond("gt", 100)])
    for learned in _learned():
        assert _run(_set(other, learned), _facts(value=10, amount=500)).state == "approval"
        assert _run(_set(other, learned), _facts(value=10, amount=50)).state == "auto"


def test_learned_rule_never_lifts_a_condition_on_another_value() -> None:
    external = _rule(
        "c-extern",
        {"connection": "email"},
        None,
        conditions=[
            {
                "field": {"source": "arg", "path": "to"},
                "type": "text",
                "op": "ends_with",
                "value": "@extern.de",
                "then": "approval",
            }
        ],
    )
    for learned in (learned_rule(_key(), _always()), learned_rule(_key(), _up_to())):
        gs = _set(external, learned)
        held = _run(gs, _facts(value=10, to="a@extern.de"))
        assert (held.state, held.source, held.rule_id) == ("approval", "condition", "c-extern")
        assert _run(gs, _facts(value=10, to="a@firma.de")).state == "auto"


@pytest.mark.parametrize(
    ("tools", "state"),
    [
        ({"enabled": True, "read": True, "modify": True, "only": ["mail_read"]}, "never"),
        ({"enabled": True, "read": True, "modify": True, "approval_eur": 0}, "approval"),
    ],
)
def test_learned_rule_never_beats_the_admin_floor(tools: dict[str, Any], state: str) -> None:
    facts = _facts(value=10)
    rules = _run(_set(learned_rule(_key(), _up_to())), facts)
    assert rules.state == "auto"
    floor = floor_verdict(
        admin_frame={"closed": True, "tools": {"email": tools}},
        skill_thresholds=(),
        facts=facts,
        value_eur=10,
        attributes={},
    )
    assert floor is not None and floor.source == "admin"
    assert combine(rules, floor).state == state


@pytest.mark.parametrize("tier", ["destructive", "irreversible"])
def test_learned_rule_never_runs_a_delete(tier: RiskTier) -> None:
    for key in (_key("write"), _key("outward")):
        gs = _set(learned_rule(key, _always()), basic="selbststaendig")
        assert _run(gs, _facts(tier)).state != "auto"
    # An own-action rule carries no kind: the risk floor holds it.
    action = OwnAction(id=OA, label="Buchung", connection="erp", tool="execute_kw", match=MATCH)
    gs = _set(learned_rule(_key(own_action=OA), _always()), own_actions=[action])
    facts = CallFacts("erp", "execute_kw", tier, "modify", {}, own_actions=frozenset({OA}))
    verdict = _run(gs, facts)
    assert (verdict.state, verdict.source) == ("approval", "risk_floor")


# -- the marker ------------------------------------------------------------------


def test_marker_changes_when_a_rule_on_the_action_changes() -> None:
    before = _set(_rule("r", {"connection": "email"}, "approval"))
    after = _set(_rule("r", {"connection": "email"}, "auto"))
    assert action_marker(before, _key()) == action_marker(before, _key())
    assert action_marker(before, _key()) != action_marker(after, _key())
    # A rule on another kind of the action still bears on it.
    kinded = _set(_rule("k", {"connection": "email", "kind": "outward"}, "approval"))
    assert action_marker(kinded, _key()) != action_marker(_set(), _key())


def test_marker_ignores_rules_on_other_tools() -> None:
    base = _set(_rule("r", {"connection": "email"}, "approval"))
    plus = _set(
        _rule("r", {"connection": "email"}, "approval"),
        _rule("o", {"connection": "email", "tool": "mail_send"}, "never"),
        _rule("x", {"connection": "chat"}, "never"),
        _rule("e", {"connection": "email", "except_tools": ["mail_draft"]}, "never"),
        _rule("w", {"connection": "erp", "tool": "execute_kw", "own_action": OA}, "never"),
    )
    assert action_marker(base, _key()) == action_marker(plus, _key())
    # Text, interpretation and id never move it; order neither.
    reordered = _set(
        _rule("z", {}, "approval", understood_as="anders"),
        _rule("r", {"connection": "email"}, "approval"),
    )
    swapped = _set(
        _rule("r", {"connection": "email"}, "approval"),
        _rule("a", {}, "approval"),
    )
    assert action_marker(reordered, _key()) == action_marker(swapped, _key())


def test_marker_changes_when_a_rule_is_accepted() -> None:
    pending = _set(_rule("r", {"connection": "email"}, "approval", accepted=False))
    accepted = _set(_rule("r", {"connection": "email"}, "approval"))
    assert action_marker(pending, _key()) != action_marker(accepted, _key())


def test_marker_changes_with_the_basic_setting() -> None:
    assert action_marker(_set(basic="vorsichtig"), _key()) != action_marker(
        _set(basic="ausgewogen"), _key()
    )
    assert action_marker(_set(), _key()) != action_marker(_set(broken=True), _key())


def test_marker_of_an_own_action_follows_its_signature_and_rules() -> None:
    action = OwnAction(id=OA, label="Buchung", connection="erp", tool="execute_kw", match=MATCH)
    renamed = action.model_copy(update={"label": "Rechnung"})
    key = _key(own_action=OA)
    assert action_marker(_set(own_actions=[action]), key) != action_marker(_set(), key)
    # A rename is no change to the action; another signature is.
    assert action_marker(_set(own_actions=[action]), key) == action_marker(
        _set(own_actions=[renamed]), key
    )
    on_it = _rule("w", {"connection": "erp", "tool": "execute_kw", "own_action": OA}, "approval")
    with_rule = _set(on_it, own_actions=[action])
    assert action_marker(with_rule, key) != action_marker(_set(own_actions=[action]), key)
    # The generic tool's row bears on the own action too.
    row = _rule("t", {"connection": "erp", "tool": "execute_kw"}, "approval")
    assert action_marker(_set(row, own_actions=[action]), key) != action_marker(
        _set(own_actions=[action]), key
    )


# -- the person's own bound (decision 5) -------------------------------------------


def test_raise_targets_only_the_persons_own_bound_on_that_action() -> None:
    own = _rule(
        "own",
        {"connection": "email", "tool": "mail_draft", "kind": "write"},
        "auto",
        conditions=[
            {"field": {"source": "arg", "path": "to"}, "type": "text", "op": "eq", "value": "x"},
            _cond("gt", 1000),
            _cond("gte", 5000),
        ],
    )
    skipped = [
        _rule("wide", {"connection": "email"}, "auto", conditions=[_cond("gt", 1000)]),
        _rule("kindless", {"connection": "email", "tool": "mail_draft"}, "auto",
              conditions=[_cond("gt", 1000)]),
        _rule("locked", {"connection": "email", "tool": "mail_draft", "kind": "write"}, "auto",
              conditions=[_cond("gt", 1000)]),
        _rule("never", {"connection": "email", "tool": "mail_draft", "kind": "write"}, "auto",
              conditions=[_cond("gt", 1000, then="never")]),
        _rule("out", {"connection": "email", "tool": "mail_draft", "kind": "outward"}, "auto",
              conditions=[_cond("gt", 1000)]),
        _rule("text", {"connection": "email", "tool": "mail_draft", "kind": "write"}, "auto",
              conditions=[{"field": {"source": "arg", "path": "to"}, "type": "text",
                           "op": "contains", "value": "1000", "then": "approval"}]),
        _rule("lt", {"connection": "email", "tool": "mail_draft", "kind": "write"}, "auto",
              conditions=[_cond("lt", 1000)]),
        _rule("draft", {"connection": "email", "tool": "mail_draft", "kind": "write"}, "auto",
              conditions=[_cond("gt", 1000)], accepted=False),
        _rule("other", {"connection": "email", "tool": "mail_send"}, "auto",
              conditions=[_cond("gt", 1000)]),
    ]  # fmt: skip
    gs = _set(own, *skipped)
    targets = raise_targets(gs, _key(), locked=frozenset({"locked"}), tool_tiers=WRITE_OUTWARD)
    assert targets == {
        "own": RaiseTarget("own", rule_hash(own), 1, Decimal(1000), AMOUNT),
    }
    # Unlocked, the exactly scoped rule is a target too.
    assert set(raise_targets(gs, _key(), tool_tiers=WRITE_OUTWARD)) == {"own", "locked"}


def test_raise_on_kindless_rule_loosens_outward() -> None:
    """On a tool that can also be called outward, write-tier approvals never
    raise a kindless rule's bound -- that would let its outward calls run
    too -- and nothing is suggested: the outward call stays held."""
    own = _rule(
        "own", {"connection": "email", "tool": "mail_draft"}, "auto", conditions=[_cond("gt", 1000)]
    )
    assert raise_targets(_set(own), _key(), tool_tiers=WRITE_OUTWARD) == {}
    for proposal in (_always(), _up_to("3000")):
        assert not suggestion_fits(_set(own), _key(), proposal, tool_tiers=WRITE_OUTWARD)
    assert _run(_set(own), _facts("outward", value=10, amount=2500)).state == "approval"


def test_raise_on_kindless_risk_ack_rule_loosens_delete() -> None:
    own = _rule(
        "own",
        {"connection": "email", "tool": "mail_draft"},
        "auto",
        conditions=[_cond("gt", 1000)],
        risk_acknowledged=True,
    )
    assert raise_targets(_set(own), _key(), tool_tiers=WRITE_DELETE) == {}
    for proposal in (_always(), _up_to("3000")):
        assert not suggestion_fits(_set(own), _key(), proposal, tool_tiers=WRITE_DELETE)
    for tier in ("destructive", "irreversible"):
        assert _run(_set(own), _facts(tier, value=10, amount=2500)).state == "approval"


def test_a_kindless_rule_on_a_single_tier_tool_is_raised_in_place() -> None:
    """A tool only ever called at the key's tier: the kindless rule governs
    that tier alone, so its bound is raised as a kind-scoped one would be."""
    own = _rule(
        "own", {"connection": "email", "tool": "mail_draft"}, "auto", conditions=[_cond("gt", 1000)]
    )
    targets = raise_targets(_set(own), _key(), tool_tiers=WRITE_ONLY)
    assert targets == {"own": RaiseTarget("own", rule_hash(own), 0, Decimal(1000), AMOUNT)}
    proposal = _up_to("3000", targets["own"])
    assert suggestion_fits(_set(own), _key(), proposal, tool_tiers=WRITE_ONLY)
    raised = with_raised_bound(own, targets["own"], Decimal(3000))
    assert (raised.id, raised.origin, raised.scope) == ("own", "user", own.scope)
    assert _run(_set(own), _facts(amount=2500)).state == "approval"
    assert _run(_set(raised), _facts(amount=2500)).state == "auto"
    assert _run(_set(raised), _facts(amount=3500)).state == "approval"
    # Not for another tier, nor when the tool's tiers are another one.
    assert raise_targets(_set(own), _key("outward"), tool_tiers=WRITE_ONLY) == {}
    assert raise_targets(_set(own), _key(), tool_tiers=frozenset({"outward"})) == {}
    # Anything other than raising its bound is no suggestion on it.
    assert not suggestion_fits(_set(own), _key(), _always(), tool_tiers=WRITE_ONLY)
    assert not suggestion_fits(_set(own), _key(), _up_to(), tool_tiers=WRITE_ONLY)


def test_a_kindless_rule_on_a_multi_tier_tool_gets_no_suggestion() -> None:
    own = _rule(
        "own", {"connection": "email", "tool": "mail_draft"}, "auto", conditions=[_cond("gt", 1000)]
    )
    assert raise_targets(_set(own), _key(), tool_tiers=WRITE_OUTWARD) == {}
    # A target taken while the tool had one tier no longer fits once it has two.
    target = raise_targets(_set(own), _key(), tool_tiers=WRITE_ONLY)["own"]
    for proposal in (_always(), _up_to(), _up_to("3000", target)):
        assert not suggestion_fits(_set(own), _key(), proposal, tool_tiers=WRITE_OUTWARD)


def test_kind_scoped_learned_rule_leaves_outward_and_delete_unchanged() -> None:
    person = _rule(
        "p",
        {"connection": "email", "tool": "mail_draft"},
        "auto",
        conditions=[_cond("gt", 1000)],
        risk_acknowledged=True,
    )
    for learned in _learned():
        for basic in ("vorsichtig", "ausgewogen", "selbststaendig"):
            for extra in ((), (person,)):
                before, after = _set(*extra, basic=basic), _set(*extra, learned, basic=basic)
                for tier in ("outward", "destructive", "irreversible"):
                    for amount in (None, 500, 2500):
                        facts = _facts(tier, value=10, amount=amount)
                        assert _run(after, facts).state == _run(before, facts).state


def test_raise_targets_on_an_own_action() -> None:
    action = OwnAction(id=OA, label="Buchung", connection="erp", tool="execute_kw", match=MATCH)
    scope = {"connection": "erp", "tool": "execute_kw", "own_action": OA}
    row = _rule("row", {"connection": "erp", "tool": "execute_kw"}, "auto",
                conditions=[_cond("gt", 10)])  # fmt: skip
    mine = _rule("oa", scope, "auto", conditions=[_cond("gt", 12.5)])
    gs = _set(row, mine, own_actions=[action])
    targets = raise_targets(gs, _key(own_action=OA), tool_tiers=WRITE_OUTWARD)
    assert set(targets) == {"oa"}
    assert targets["oa"].old_bound == Decimal("12.5")


def test_with_raised_bound_changes_only_the_bound() -> None:
    own = _rule(
        "own",
        {"connection": "email", "tool": "mail_draft", "kind": "write"},
        "auto",
        conditions=[
            {"field": {"source": "arg", "path": "to"}, "type": "text", "op": "eq", "value": "x"},
            _cond("gt", 1000),
        ],
        accepted=False,
        understood_as="bis 1000",
    )
    target = RaiseTarget("own", rule_hash(own), 1, Decimal(1000), AMOUNT)
    raised = with_raised_bound(own, target, Decimal("3000.0"))
    assert rule_hash(raised) != rule_hash(own)
    assert raised.conditions[1].value == 3000 and type(raised.conditions[1].value) is int
    assert raised.accepted
    assert raised.model_dump(exclude={"conditions", "accepted"}) == own.model_dump(
        exclude={"conditions", "accepted"}
    )
    assert raised.conditions[0] == own.conditions[0]
    assert raised.conditions[1].model_dump(exclude={"value"}) == own.conditions[1].model_dump(
        exclude={"value"}
    )
    assert (raised.id, raised.origin) == ("own", "user")

    facts = CallFacts(
        "email",
        "mail_draft",
        "write",
        "modify",
        {
            ("arg", "amount"): FieldValue(True, True, 2500),
            ("arg", "to"): FieldValue(True, True, "y"),
        },
        own_actions=frozenset(),
    )
    assert _run(_set(own.model_copy(update={"accepted": True})), facts).state == "approval"
    assert _run(_set(raised), facts).state == "auto"


def test_with_raised_bound_refuses_another_rule() -> None:
    own = _rule("own", {"connection": "email", "tool": "mail_draft", "kind": "write"}, "auto",
                conditions=[_cond("gt", 1000)])  # fmt: skip
    with pytest.raises(ValueError):
        with_raised_bound(own, RaiseTarget("x", rule_hash(own), 0, Decimal(1), AMOUNT), Decimal(2))
    with pytest.raises(ValueError):
        with_raised_bound(
            own, RaiseTarget("own", rule_hash(own), 3, Decimal(1), AMOUNT), Decimal(2)
        )


# -- whether a suggestion still fits -----------------------------------------------


def test_names_action() -> None:
    assert names_action(_rule("a", {"connection": "email", "tool": "mail_draft"}, "auto"), _key())
    assert names_action(
        _rule("a", {"connection": "email", "tool": "mail_draft", "kind": "write"}, "auto"), _key()
    )
    assert not names_action(
        _rule("a", {"connection": "email", "tool": "mail_draft", "kind": "outward"}, "auto"),
        _key(),
    )
    assert not names_action(_rule("a", {"connection": "email"}, "auto"), _key())
    oa_rule = _rule("w", {"connection": "erp", "tool": "execute_kw", "own_action": OA}, "auto")
    assert names_action(oa_rule, _key(own_action=OA))
    assert not names_action(
        _rule("t", {"connection": "erp", "tool": "execute_kw"}, "auto"), _key(own_action=OA)
    )


def test_suggestion_does_not_fit_when_another_rule_names_the_action() -> None:
    assert suggestion_fits(_set(), _key(), _always(), tool_tiers=WRITE_OUTWARD)
    # Its own earlier learned rule, wider rules and other tiers leave room.
    earlier = learned_rule(_key(), _always())
    wide = _rule("wide", {"connection": "email"}, "approval")
    outward = _rule("o", {"connection": "email", "tool": "mail_draft", "kind": "outward"}, "auto")
    assert suggestion_fits(_set(earlier, wide, outward), _key(), _up_to(), tool_tiers=WRITE_OUTWARD)
    person = _rule("p", {"connection": "email", "tool": "mail_draft", "kind": "write"}, "approval")
    for tiers in (WRITE_ONLY, WRITE_OUTWARD):
        assert not suggestion_fits(_set(person), _key(), _always(), tool_tiers=tiers)
        assert not suggestion_fits(_set(person), _key(), _up_to(), tool_tiers=tiers)
    on_it = _rule("w", {"connection": "erp", "tool": "execute_kw", "own_action": OA}, "auto")
    assert not suggestion_fits(_set(on_it), _key(own_action=OA), _always(), tool_tiers=WRITE_ONLY)


def test_a_raise_fits_only_while_its_target_is_unchanged() -> None:
    own = _rule("own", {"connection": "email", "tool": "mail_draft", "kind": "write"}, "auto",
                conditions=[_cond("gt", 1000)])  # fmt: skip
    target = raise_targets(_set(own), _key(), tool_tiers=WRITE_OUTWARD)["own"]
    proposal = _up_to("3000", target)
    assert suggestion_fits(_set(own), _key(), proposal, tool_tiers=WRITE_OUTWARD)
    changed = own.model_copy(
        update={"conditions": [own.conditions[0].model_copy(update={"value": 2000})]}
    )
    assert not suggestion_fits(_set(changed), _key(), proposal, tool_tiers=WRITE_OUTWARD)
    assert not suggestion_fits(_set(), _key(), proposal, tool_tiers=WRITE_OUTWARD)


# -- the domains rule (pattern 3) ------------------------------------------------

SEND_KEY = ActionKey(AGENT, "email", "mail_send", None, "outward")
SEND_FIELDS = ("to", "cc", "bcc")


def _domains(*domains: str, accepted: tuple[str, ...] = ()) -> Proposal:
    return Proposal(
        "domains",
        None,
        None,
        None,
        Evidence(5, 0, None, None, {}, domains=dict.fromkeys(domains, 5)),
        domains=tuple(sorted(domains)),
        accepted=accepted,
    )


def _send(gs: GuardrailSet, arguments: dict[str, Any]) -> Verdict:
    facts = call_facts(
        connection="email",
        tool="mail_send",
        tier="outward",
        right="modify",
        arguments=arguments,
        input_schema=None,
        value_spec=None,
        attribute_specs=(),
        refs=[c.field for r in gs.rules for c in r.conditions],
        recipient_fields=SEND_FIELDS,
    )
    return _run(gs, facts)


def test_a_domains_rule_inherits_its_state() -> None:
    rule = learned_rule(SEND_KEY, _domains("partner.de", "kunde.de"))
    assert rule.state is None
    assert rule.scope.model_dump(exclude_defaults=True) == {
        "connection": "email",
        "tool": "mail_send",
        "kind": "outward",
    }
    [cond] = rule.conditions
    assert cond.model_dump(mode="json", exclude_defaults=True) == {
        "field": {"source": "recipients"},
        "type": "text",
        "op": "all_in_domains",
        "value": ["kunde.de", "partner.de"],
        "then": "auto",
    }
    assert rule.accepted and rule.yields_to_conditions and not rule.risk_acknowledged
    assert (rule.id, rule.origin) == (learned_rule_id(SEND_KEY), ORIGIN)
    acknowledged = learned_rule(SEND_KEY, _domains("partner.de"), risk_acknowledged=True)
    assert acknowledged.risk_acknowledged


def test_a_domains_rule_runs_only_inside_and_leaves_the_rest() -> None:
    learned = learned_rule(SEND_KEY, _domains("partner.de"))
    gs = _set(learned, basic="vorsichtig")
    inside = _send(gs, {"to": "a@partner.de", "cc": "b@partner.de"})
    assert (inside.state, inside.rule_id) == ("auto", learned.id)
    outside = _send(gs, {"to": "a@extern.de"})
    assert (outside.state, outside.source) == ("approval", "basic")
    assert _send(gs, {"to": "a@partner.de, b@extern.de"}).state == "approval"
    # A person's own "internal -> auto" still decides the calls outside.
    internal = _rule(
        "internal",
        {"connection": "email"},
        None,
        conditions=[
            {
                "field": {"source": "arg", "path": "to"},
                "type": "text",
                "op": "ends_with",
                "value": "@firma.de",
                "then": "auto",
            }
        ],
    )
    gs = _set(learned, internal, basic="vorsichtig")
    assert _send(gs, {"to": "kollege@firma.de"}).state == "auto"


def test_domains_change_writes_the_kept_domains() -> None:
    rule = learned_rule(SEND_KEY, _domains("partner.de", "kunde.de"), domains=["partner.de"])
    assert rule.conditions[0].value == ["partner.de"]
    with pytest.raises(ValueError):
        learned_rule(SEND_KEY, _domains())
    with pytest.raises(ValueError):
        learned_rule(SEND_KEY, _domains("partner.de"), domains=[])


def test_a_risk_acknowledged_rule_is_only_for_domains() -> None:
    with pytest.raises(ValueError):
        learned_rule(SEND_KEY, _always(), risk_acknowledged=True)
    with pytest.raises(ValueError):
        learned_rule(_key(), _up_to(), risk_acknowledged=True)


def test_learned_pattern_tells_the_shapes_apart() -> None:
    assert learned_pattern(learned_rule(SEND_KEY, _domains("partner.de"))) == "domains"
    assert learned_pattern(learned_rule(_key(), _up_to())) == "up_to"
    assert learned_pattern(learned_rule(_key(), _always())) == "always"
    domains = learned_rule(SEND_KEY, _domains("partner.de"))
    # Any other shape is none of them.
    assert learned_pattern(domains.model_copy(update={"state": "auto"})) is None
    assert (
        learned_pattern(learned_rule(_key(), _always()).model_copy(update={"state": None})) is None
    )
    two = domains.model_copy(update={"conditions": [*domains.conditions, *domains.conditions]})
    assert learned_pattern(two) is None
    up_to = learned_rule(_key(), _up_to())
    never = up_to.model_copy(
        update={"conditions": [up_to.conditions[0].model_copy(update={"then": "never"})]}
    )
    assert learned_pattern(never) is None


def test_accepted_domains_reads_the_learned_rule() -> None:
    rule = learned_rule(SEND_KEY, _domains("partner.de", "kunde.de"))
    assert accepted_domains(_set(rule), SEND_KEY) == frozenset({"partner.de", "kunde.de"})
    assert accepted_domains(_set(), SEND_KEY) == frozenset()
    assert accepted_domains(_set(rule.model_copy(update={"accepted": False})), SEND_KEY) == (
        frozenset()
    )
    up_to = learned_rule(SEND_KEY, _up_to())
    assert accepted_domains(_set(up_to), SEND_KEY) == frozenset()
    # Another action's learned rule is not this one's.
    other = ActionKey(AGENT, "email", "mail_send", None, "write")
    assert accepted_domains(_set(rule), other) == frozenset()


def test_no_domains_suggestion_over_a_learned_up_to_rule() -> None:
    up_to = learned_rule(SEND_KEY, _up_to())
    assert not suggestion_fits(
        _set(up_to), SEND_KEY, _domains("partner.de"), tool_tiers=WRITE_OUTWARD
    )
    domains = learned_rule(SEND_KEY, _domains("partner.de"))
    assert not suggestion_fits(_set(domains), SEND_KEY, _up_to(), tool_tiers=WRITE_OUTWARD)
    assert not suggestion_fits(_set(domains), SEND_KEY, _always(), tool_tiers=WRITE_OUTWARD)
    # The same family still fits: the later suggestion replaces the rule.
    assert suggestion_fits(
        _set(domains), SEND_KEY, _domains("kunde.de", "partner.de"), tool_tiers=WRITE_OUTWARD
    )
    assert suggestion_fits(_set(up_to), SEND_KEY, _always(), tool_tiers=WRITE_OUTWARD)

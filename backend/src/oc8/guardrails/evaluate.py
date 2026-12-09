"""The per-call verdict from an agent's rules: `auto`, `approval` or `never`.

Pure: no database, no I/O. `call_facts` (`oc8.guardrails.facts`) resolves
the call values first; check statuses come in as a mapping.

Precedence, as the owner approved it:

1. `never` always wins -- from any applicable rule, in effect or not.
2. The most specific rule wins (tool 4, connection with kind 3, connection
   or kind 2, all 1, the basic setting 0).
3. A matched condition beats a base state of the same or a narrower scope.
4. A broader matched condition against a narrower row's explicit state: the
   stricter one wins.
5. Equal specificity goes to the stricter one; a tie in state goes by
   source (condition, doubt, strict, risk floor, row, rule), then rule id,
   so the verdict never depends on the order of the rules.
6. Doubt never loosens. A condition in doubt (its field has no readable
   value) that would loosen the rule counts as not matched; one that would
   tighten it counts as matched with its `then`. A rule that is not in
   effect (unaccepted, unchecked, uncheckable or stale) and could tighten
   (a text-only rule could say anything, so it could), and a Stage 2
   `own_action` rule, floor the result at approval (or `never`) whatever
   their specificity; one that could only loosen counts as approval at its
   own specificity.

On a destructive or irreversible call no rule says `auto` unless it is a
tool row the owner acknowledged the risk on; the basic setting never does.
A broken set (lenient parsing dropped a rule) needs approval for every call,
reads included, unless a kept `never` rule applies.

`floor_verdict` is the outer floor no rule can loosen: a closed admin frame
and the active skills' value thresholds. `combine` takes the stricter.
"""

from __future__ import annotations

import datetime as dt
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Literal

from oc8.agent.harness.stages.b_risk_tier import RiskTier
from oc8.authz import pdp
from oc8.guardrails.compare import FieldValue, Outcome, condition_outcome
from oc8.guardrails.facts import CallFacts, field_key
from oc8.guardrails.model import (
    STATE_RANK,
    ActionKind,
    BasicSetting,
    GuardrailRule,
    GuardrailSet,
    RuleCondition,
    RuleScope,
    RuleStatus,
    State,
    is_text_only,
    rule_hash,
)

Source = Literal[
    "basic", "row", "rule", "condition", "strict", "doubt", "admin", "skill", "risk_floor", "broken"
]

_RISKY: frozenset[str] = frozenset({"destructive", "irreversible"})
_DOUBT = FieldValue(applicable=True, present=False, value=None)

#: Which tiers each basic setting lets run on its own. Destructive and
#: irreversible calls are never among them.
_AUTO_TIERS: dict[BasicSetting, frozenset[str]] = {
    "vorsichtig": frozenset({"read"}),
    "ausgewogen": frozenset({"read", "write"}),
    "selbststaendig": frozenset({"read", "write", "outward"}),
}

_TIER_KIND: dict[str, ActionKind] = {
    "write": "write",
    "outward": "outward",
    "destructive": "delete",
    "irreversible": "delete",
}


@dataclass(frozen=True)
class Verdict:
    state: State
    source: Source
    rule_id: str | None = None
    reason_code: str = ""
    context: Mapping[str, Any] = field(default_factory=dict)


def stricter(a: State, b: State) -> State:
    """The stricter of two states; `a` on a tie."""
    return b if STATE_RANK[b] > STATE_RANK[a] else a


def basic_state(basic: BasicSetting, tier: RiskTier) -> State:
    return "auto" if tier in _AUTO_TIERS[basic] else "approval"


def kinds_of(tier: RiskTier, right: str) -> frozenset[ActionKind]:
    kinds: set[ActionKind] = {"read" if right == "read" else "change"}
    tier_kind = _TIER_KIND.get(tier)
    if tier_kind is not None:
        kinds.add(tier_kind)
    return frozenset(kinds)


def specificity(scope: RuleScope) -> int:
    if scope.tool is not None:
        return 4
    if scope.connection is not None and scope.kind is not None:
        return 3
    if scope.connection is not None or scope.kind is not None:
        return 2
    return 1


def in_effect(rule: GuardrailRule, status: RuleStatus | None) -> bool:
    """Accepted, and checked as `checkable` for this exact version."""
    return (
        rule.accepted
        and status is not None
        and status.check == "checkable"
        and status.rule_hash == rule_hash(rule)
    )


def rule_applies(
    rule: GuardrailRule, *, connection: str, tool: str, kinds: frozenset[ActionKind]
) -> bool:
    scope = rule.scope
    if scope.connection is not None and scope.connection != connection:
        return False
    if scope.tool is not None and scope.tool != tool:
        return False
    if scope.kind is not None and scope.kind not in kinds:
        return False
    return tool not in scope.except_tools


@dataclass(frozen=True)
class _Candidate:
    spec: int
    matched: bool
    state: State
    rule: GuardrailRule
    source: Source
    #: Holds at every scope (a pending tightening rule, a Stage 2 slot).
    floor: bool = False

    def verdict(self) -> Verdict:
        return Verdict(self.state, self.source, rule_id=self.rule.id)


#: How a condition reads the call, given whether a match would loosen its
#: rule; None ignores the condition (static view).
_Judge = Callable[[RuleCondition, bool], Outcome | None]


def _base_source(rule: GuardrailRule) -> Source:
    return "row" if specificity(rule.scope) == 4 else "rule"


def _loosens(then: State, rule: GuardrailRule) -> bool:
    """Whether a condition's `then` would loosen its rule: `auto`, or less
    strict than the rule's own base state."""
    return then == "auto" or (rule.state is not None and STATE_RANK[then] < STATE_RANK[rule.state])


def _can_tighten(rule: GuardrailRule) -> bool:
    """Whether the rule could hold a call. A text-only rule could say
    anything, so it counts as one that could."""
    return (
        rule.state in ("approval", "never")
        or any(c.then in ("approval", "never") for c in rule.conditions)
        or rule.limit is not None
        or is_text_only(rule)
    )


def _risk_cleared(rule: GuardrailRule) -> bool:
    """Whether the rule may say `auto` on a destructive or irreversible call."""
    return specificity(rule.scope) == 4 and rule.risk_acknowledged


def _own(rule: GuardrailRule, effective: bool, judge: _Judge, *, risky: bool) -> _Candidate | None:
    """One applicable rule's own verdict, before precedence. On a risky call
    an `auto` condition of a rule not cleared for it does not match: it
    would be capped anyway, and as a match it would outrank other rows."""
    spec = specificity(rule.scope)
    if rule.scope.own_action is not None:
        state = stricter("approval", rule.state or "approval")
        return _Candidate(spec, False, state, rule, "doubt", floor=True)
    outcomes = [
        (c, judge(c, c.then is not None and _loosens(c.then, rule))) for c in rule.conditions
    ]
    if not effective:
        if not _can_tighten(rule):
            return _Candidate(spec, False, "approval", rule, "strict")
        # It may only tighten; a `never` condition holds on a match or doubt.
        state = stricter("approval", rule.state or "approval")
        if any(c.then == "never" and o in ("match", "doubt") for c, o in outcomes):
            state = "never"
        return _Candidate(spec, False, state, rule, "strict", floor=True)
    hits: list[tuple[State, bool]] = []
    for c, o in outcomes:
        if c.then is None:
            continue  # inherits the base state: nothing of its own
        if c.then == "auto" and risky and not _risk_cleared(rule):
            continue
        if o == "match":
            hits.append((c.then, False))
        elif o == "doubt" and not _loosens(c.then, rule):
            hits.append((c.then, True))
    if not hits:
        if rule.state is None:
            return None
        return _Candidate(spec, False, rule.state, rule, _base_source(rule))
    own = hits[0][0]
    for then, _ in hits[1:]:
        own = stricter(own, then)
    from_match = any(then == own and not doubted for then, doubted in hits)
    return _Candidate(spec, True, own, rule, "condition" if from_match else "doubt")


#: Which source a tie in state goes to; lower wins, then the lower rule id.
_SOURCE_ORDER: dict[str, int] = {
    "condition": 0,
    "doubt": 1,
    "strict": 2,
    "risk_floor": 3,
    "row": 4,
    "rule": 5,
}


def _pick(best: _Candidate, other: _Candidate) -> _Candidate:
    if STATE_RANK[other.state] != STATE_RANK[best.state]:
        return other if STATE_RANK[other.state] > STATE_RANK[best.state] else best
    key_best = (_SOURCE_ORDER[best.source], best.rule.id)
    key_other = (_SOURCE_ORDER[other.source], other.rule.id)
    return other if key_other < key_best else best


def _strictest(cands: Sequence[_Candidate]) -> _Candidate:
    best = cands[0]
    for c in cands[1:]:
        best = _pick(best, c)
    return best


def _most_specific(cands: Sequence[_Candidate]) -> _Candidate:
    top = max(c.spec for c in cands)
    return _strictest([c for c in cands if c.spec == top])


def _cap_risk(c: _Candidate) -> _Candidate:
    if c.state != "auto" or _risk_cleared(c.rule):
        return c
    return _Candidate(c.spec, c.matched, "approval", c.rule, "risk_floor", c.floor)


def _resolve(
    gs: GuardrailSet,
    statuses: Mapping[str, RuleStatus],
    *,
    connection: str,
    tool: str,
    tier: RiskTier,
    right: str,
    judge: _Judge,
) -> Verdict:
    kinds = kinds_of(tier, right)
    cands: list[_Candidate] = []
    for rule in gs.rules:
        if not rule_applies(rule, connection=connection, tool=tool, kinds=kinds):
            continue
        cand = _own(rule, in_effect(rule, statuses.get(rule.id)), judge, risky=tier in _RISKY)
        if cand is not None:
            cands.append(cand)

    never = [c for c in cands if c.state == "never"]
    if never:
        return _most_specific(never).verdict()
    if gs.broken:
        return Verdict("approval", "broken")
    if not cands:
        return Verdict(basic_state(gs.basic, tier), "basic")
    if tier in _RISKY:
        cands = [_cap_risk(c) for c in cands]

    matched = [c for c in cands if c.matched]
    if matched:
        top = max(c.spec for c in matched)
        best = _strictest([c for c in matched if c.spec == top])
        narrower = [c for c in cands if not c.matched and c.spec > top]
        if narrower:
            best = _pick(best, _most_specific(narrower))
    else:
        best = _most_specific(cands)

    if best.rule.yields_to_conditions:
        for c in matched:
            best = _pick(best, c)
    # Pending tightening rules and Stage 2 slots hold whatever their scope.
    for c in cands:
        if c.floor:
            best = _pick(best, c)
    return best.verdict()


def evaluate_rules(
    gs: GuardrailSet,
    statuses: Mapping[str, RuleStatus],
    facts: CallFacts,
    *,
    today: dt.date,
    tz: dt.tzinfo | None = None,
) -> Verdict:
    """The rules' verdict on one call; see the module docstring. `today` and
    `tz` are the tenant's date and timezone, for date conditions."""

    def judge(cond: RuleCondition, loosens: bool) -> Outcome:
        fv = facts.values.get(field_key(cond.field), _DOUBT)
        return condition_outcome(cond, fv, today=today, loosens=loosens, tz=tz)

    return _resolve(
        gs,
        statuses,
        connection=facts.connection,
        tool=facts.tool,
        tier=facts.tier,
        right=facts.right,
        judge=judge,
    )


def static_state(
    gs: GuardrailSet,
    statuses: Mapping[str, RuleStatus],
    *,
    connection: str,
    tool: str,
    tier: RiskTier,
    right: str,
) -> Verdict:
    """The verdict from the unconditional parts only, for offering a tool
    and showing its row: conditions are ignored, so a `never` that depends
    on the call's arguments does not hide the tool."""
    return _resolve(
        gs,
        statuses,
        connection=connection,
        tool=tool,
        tier=tier,
        right=right,
        judge=lambda _cond, _loosens: None,
    )


def limits_for(
    gs: GuardrailSet, *, connection: str, tool: str, kinds: frozenset[ActionKind]
) -> tuple[pdp.UsageLimit, ...]:
    """Every applicable rule's usage limit, in effect or not (a limit only
    ever tightens). A tool row's limit counts that tool, a connection's limit
    every tool of it (`*`; one that leaves tools out keeps them in its
    counter's key). Limits on a kind or all scope are not counted
    here: such a rule is `uncheckable`, so it already counts strict."""
    out: list[pdp.UsageLimit] = []
    for rule in gs.rules:
        if rule.limit is None or not rule_applies(
            rule, connection=connection, tool=tool, kinds=kinds
        ):
            continue
        scope = rule.scope
        if scope.kind is not None or scope.connection is None or scope.own_action is not None:
            continue
        if rule.limit.tools:
            tools = tuple(dict.fromkeys(rule.limit.tools))
        elif scope.tool is not None:
            tools = (scope.tool,)
        else:
            # A connection limit that leaves tools out counts on a counter of
            # its own: sharing `*`'s with another level's limit would count
            # the left-out tools' calls against it.
            tools = ("*", *(f"except {t}" for t in sorted(set(scope.except_tools))))
        out.append(pdp.UsageLimit(tools=tools, max=rule.limit.max, per=rule.limit.per))
    return tuple(out)


def floor_verdict(
    *,
    admin_frame: Mapping[str, Any] | None,
    skill_thresholds: Sequence[float | None],
    facts: CallFacts,
    value_eur: float | None,
    attributes: Mapping[str, Any],
) -> Verdict | None:
    """The floor no rule loosens, or None when nothing sets one.

    A closed admin frame is decided by the PDP exactly as today (an unreadable
    value counts as zero). The lowest active skill threshold needs approval
    once the value reaches it; a missing value counts as zero."""
    floor: Verdict | None = None
    if admin_frame is not None and pdp.frame_is_closed(dict(admin_frame)):
        decision = pdp.authorize_tool_call(
            policies=pdp.effective_tool_policies(dict(admin_frame), {}),
            connection_key=facts.connection,
            right=facts.right,
            tool=facts.tool,
            value=value_eur,
            attributes=attributes,
        )
        if decision.effect is not pdp.Effect.ALLOW:
            floor = Verdict(
                "never" if decision.effect is pdp.Effect.DENY else "approval",
                "admin",
                reason_code=decision.reason_code or "",
                context=dict(decision.context),
            )
    thresholds = [float(t) for t in skill_thresholds if t is not None]
    if thresholds:
        lowest = min(thresholds)
        actual = value_eur if value_eur is not None else 0.0
        if actual >= lowest:
            skill = Verdict(
                "approval",
                "skill",
                reason_code="value_threshold_exceeded",
                context={"threshold": lowest, "actual": actual},
            )
            floor = skill if floor is None else combine(floor, skill)
    return floor


def combine(rules: Verdict, floor: Verdict | None) -> Verdict:
    """The stricter of the rules' verdict and the floor; the rules' verdict
    on a tie."""
    if floor is None or STATE_RANK[floor.state] <= STATE_RANK[rules.state]:
        return rules
    return floor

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
5. Equal specificity goes to the stricter one.
6. Any doubt means approval: a field without a value, a rule that is not in
   effect (unaccepted, unchecked, uncheckable or stale) and a Stage 2 slot
   floor the result at approval whatever their specificity.

On a destructive or irreversible call no rule says `auto` unless it is a
tool row the owner acknowledged the risk on; the basic setting never does.
A broken set (lenient parsing dropped a rule) needs approval for every call,
reads included, unless a kept `never` rule applies.

`floor_verdict` is the outer floor no rule can loosen: a closed admin frame
and the active skills' value thresholds. `combine` takes the stricter.
"""

from __future__ import annotations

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

    def verdict(self) -> Verdict:
        return Verdict(self.state, self.source, rule_id=self.rule.id)


#: How a condition reads the call; None ignores the condition (static view).
_Judge = Callable[[RuleCondition], Outcome | None]


def _base_source(rule: GuardrailRule) -> Source:
    return "row" if specificity(rule.scope) == 4 else "rule"


def _own(rule: GuardrailRule, effective: bool, judge: _Judge) -> _Candidate | None:
    """One applicable rule's own verdict, before precedence."""
    spec = specificity(rule.scope)
    if rule.scope.own_action is not None:
        return _Candidate(spec, False, "approval", rule, "doubt")
    outcomes = [(c, judge(c)) for c in rule.conditions]
    if not effective:
        # Not in effect: it may only tighten. A matched `never` still holds.
        state = stricter("approval", rule.state or "approval")
        if any(c.then == "never" and o == "match" for c, o in outcomes):
            state = "never"
        return _Candidate(spec, False, state, rule, "strict")
    hits = [c.then for c, o in outcomes if o == "match" and c.then is not None]
    doubt = any(o == "doubt" for _, o in outcomes)
    own: State | None
    source: Source
    if hits:
        own, matched, source = hits[0], True, "condition"
        for h in hits[1:]:
            own = stricter(own, h)
    else:
        own, matched, source = rule.state, False, _base_source(rule)
    if doubt:
        return _Candidate(spec, matched, stricter(own or "approval", "approval"), rule, "doubt")
    if own is None:
        return None
    return _Candidate(spec, matched, own, rule, source)


def _pick(best: _Candidate, other: _Candidate) -> _Candidate:
    return other if STATE_RANK[other.state] > STATE_RANK[best.state] else best


def _strictest(cands: Sequence[_Candidate]) -> _Candidate:
    best = cands[0]
    for c in cands[1:]:
        best = _pick(best, c)
    return best


def _most_specific(cands: Sequence[_Candidate]) -> _Candidate:
    top = max(c.spec for c in cands)
    return _strictest([c for c in cands if c.spec == top])


def _cap_risk(c: _Candidate) -> _Candidate:
    if c.state != "auto" or (c.spec == 4 and c.rule.risk_acknowledged):
        return c
    return _Candidate(c.spec, c.matched, "approval", c.rule, "risk_floor")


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
        cand = _own(rule, in_effect(rule, statuses.get(rule.id)), judge)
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

    # Doubt and rules not in effect floor the result whatever their scope.
    for c in cands:
        if c.source in ("doubt", "strict"):
            best = _pick(best, c)
    if best.rule.yields_to_conditions:
        for c in matched:
            best = _pick(best, c)
    return best.verdict()


def evaluate_rules(
    gs: GuardrailSet, statuses: Mapping[str, RuleStatus], facts: CallFacts
) -> Verdict:
    """The rules' verdict on one call; see the module docstring."""

    def judge(cond: RuleCondition) -> Outcome:
        return condition_outcome(cond, facts.values.get(field_key(cond.field), _DOUBT))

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
        judge=lambda _cond: None,
    )


def limits_for(
    gs: GuardrailSet, *, connection: str, tool: str, kinds: frozenset[ActionKind]
) -> tuple[pdp.UsageLimit, ...]:
    """Every applicable rule's usage limit, in effect or not (a limit only
    ever tightens). A tool row's limit counts that tool, a connection's limit
    every tool of it (`*`). Limits on a kind or all scope are not counted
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
        else:
            tools = (scope.tool,) if scope.tool is not None else ("*",)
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

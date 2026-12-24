"""The per-call verdict from an agent's rules: `auto`, `approval` or `never`.

Pure: no database, no I/O. `call_facts` (`oc8.guardrails.facts`) resolves
the call values first; check statuses come in as a mapping.

Precedence, as the owner approved it:

1. `never` always wins -- from any applicable rule, in effect or not, the
   generic tool's row included when the call is an own action.
2. The most specific rule wins (own action 5, tool 4, connection with kind
   3, connection or kind 2, all 1, the basic setting 0).
3. A matched condition beats a base state of the same or a narrower scope.
4. A broader matched condition against a narrower row's explicit state: the
   stricter one wins.
5. Equal specificity goes to the stricter one; a tie in state goes by
   source (condition, doubt, strict, risk floor, row, rule), then rule id,
   so the verdict never depends on the order of the rules.
6. Doubt never loosens. A condition in doubt (its field has no readable
   value) that would loosen the rule counts as not matched; one that would
   tighten it counts as matched with its `then`. Every recipient of the
   call (`recipients`, `all_in_domains`) is doubt on a non-read tool the
   capa does not declare recipient paths for, when any recipient is
   unclear, when an address sits outside the declared paths, and when the
   call names no recipient at all; a read, or a tool declared without
   recipients, is not applicable (`facts`). So a domain rule that says
   `auto` runs a call only when every recipient's domain is one of its
   set. A rule that
   is not in effect (unaccepted, unchecked, uncheckable or stale) and could
   tighten (a text-only rule could say anything, so it could) floors the
   result at approval (or `never`) whatever its specificity; one that
   could only loosen counts as approval at its own specificity.

Own actions. A rule on an own action of the set applies only to a call that
is that own action (`CallFacts.own_actions`, an exact signature match), and
there it ranks above the generic tool's row. A rule whose own action the set
lacks (dropped by lenient parsing, never saved) or whose scope names another
connection or tool than its own action dangles: it is never a match, and it
floors every call of its connection and tool at approval, or at `never`
when it says `never` anywhere (its state or any condition's `then`: whether
the call is the own action cannot be told), whatever its specificity. A
known own-action rule floors the same way when the call's own actions are
unknown (`CallFacts.own_actions` is None: the caller did not ask). The
static view (`static_state`, offering a tool and showing its row) ignores
the rules of known own actions, unless it is asked for one own action's
row.

On a destructive or irreversible call no rule says `auto` unless it is a
tool or own-action row the owner acknowledged the risk on; the basic setting
never does.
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
    "basic",
    "row",
    "own_action",
    "rule",
    "condition",
    "strict",
    "doubt",
    "admin",
    "skill",
    "risk_floor",
    "broken",
    "shared_name",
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
    if scope.own_action is not None:
        return 5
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
    rule: GuardrailRule,
    *,
    connection: str,
    tool: str,
    kinds: frozenset[ActionKind],
    own_actions: frozenset[str] | None = frozenset(),
    known_own: frozenset[str] = frozenset(),
) -> bool:
    """Whether the rule speaks for a call of `tool` on `connection`. A rule
    on an own action in `known_own` applies only when the call is that own
    action (`own_actions`); one on an unknown own action, or any own-action
    rule when the call's own actions are unknown (None), applies by its
    connection and tool (doubt)."""
    scope = rule.scope
    if scope.connection is not None and scope.connection != connection:
        return False
    if scope.tool is not None and scope.tool != tool:
        return False
    if scope.kind is not None and scope.kind not in kinds:
        return False
    if scope.own_action is not None and scope.own_action in known_own and own_actions is not None:
        return scope.own_action in own_actions
    return tool not in scope.except_tools


@dataclass(frozen=True)
class _Candidate:
    spec: int
    matched: bool
    state: State
    rule: GuardrailRule
    source: Source
    #: Holds at every scope (a pending tightening rule, a dangling own-action rule).
    floor: bool = False

    def verdict(self) -> Verdict:
        return Verdict(self.state, self.source, rule_id=self.rule.id)


#: How a condition reads the call, given whether a match would loosen its
#: rule; None ignores the condition (static view).
_Judge = Callable[[RuleCondition, bool], Outcome | None]


def _base_source(rule: GuardrailRule) -> Source:
    spec = specificity(rule.scope)
    if spec == 5:
        return "own_action"
    return "row" if spec == 4 else "rule"


def _loosens(then: State, rule: GuardrailRule) -> bool:
    """Whether a condition's `then` would loosen its rule: `auto`, or less
    strict than the rule's own base state."""
    return then == "auto" or (rule.state is not None and STATE_RANK[then] < STATE_RANK[rule.state])


def condition_loosens(cond: RuleCondition, rule: GuardrailRule) -> bool:
    """Whether a match of `cond` would loosen `rule` (`_loosens`); a
    condition without its own `then` never does."""
    return cond.then is not None and _loosens(cond.then, rule)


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
    """Whether the rule may say `auto` on a destructive or irreversible call:
    a tool or own-action row the owner acknowledged the risk on."""
    return specificity(rule.scope) >= 4 and rule.risk_acknowledged


def _own(
    rule: GuardrailRule, effective: bool, judge: _Judge, *, risky: bool, dangling: bool
) -> _Candidate | None:
    """One applicable rule's own verdict, before precedence. On a risky call
    an `auto` condition of a rule not cleared for it does not match: it
    would be capped anyway, and as a match it would outrank other rows. A
    dangling own-action rule (or one on a call whose own actions are
    unknown) is a doubt floor, never a match, and `never` on any `never`."""
    spec = specificity(rule.scope)
    if dangling:
        state = stricter("approval", rule.state or "approval")
        if any(c.then == "never" for c in rule.conditions):
            state = "never"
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
    "shared_name": 3,
    "row": 4,
    "own_action": 4,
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


def _hold_shared(c: _Candidate) -> _Candidate:
    """The verdict of a rule naming a connection whose name another system
    has too: which of them the person meant nobody can tell, so it never
    allows, whatever else says so."""
    if c.state != "auto":
        return c
    return _Candidate(c.spec, c.matched, "approval", c.rule, "shared_name", floor=True)


def known_own(gs: GuardrailSet, rule: GuardrailRule) -> frozenset[str]:
    """The rule's own action, when the set has it on the rule's own
    connection and tool; empty otherwise (the rule dangles)."""
    ref = rule.scope.own_action
    for action in gs.own_actions:
        if action.id == ref:
            if (action.connection, action.tool) == (rule.scope.connection, rule.scope.tool):
                return frozenset({ref})
            break
    return frozenset()


def _resolve(
    gs: GuardrailSet,
    statuses: Mapping[str, RuleStatus],
    *,
    connection: str,
    tool: str,
    tier: RiskTier,
    right: str,
    judge: _Judge,
    own_actions: frozenset[str] | None,
    name_shared: bool,
) -> Verdict:
    kinds = kinds_of(tier, right)
    cands: list[_Candidate] = []
    for rule in gs.rules:
        known = known_own(gs, rule) if rule.scope.own_action is not None else frozenset()
        if not rule_applies(
            rule,
            connection=connection,
            tool=tool,
            kinds=kinds,
            own_actions=own_actions,
            known_own=known,
        ):
            continue
        cand = _own(
            rule,
            in_effect(rule, statuses.get(rule.id)),
            judge,
            risky=tier in _RISKY,
            dangling=rule.scope.own_action is not None and (not known or own_actions is None),
        )
        if cand is not None:
            if name_shared and rule.scope.connection is not None:
                cand = _hold_shared(cand)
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
    # Pending tightening rules, dangling own-action rules and rules on a
    # shared name hold whatever their scope.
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
    name_shared: bool = False,
) -> Verdict:
    """The rules' verdict on one call; see the module docstring. `today` and
    `tz` are the tenant's date and timezone, for date conditions;
    `name_shared`: another system has the connection's name too."""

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
        own_actions=facts.own_actions,
        name_shared=name_shared,
    )


def static_state(
    gs: GuardrailSet,
    statuses: Mapping[str, RuleStatus],
    *,
    connection: str,
    tool: str,
    tier: RiskTier,
    right: str,
    own_action: str | None = None,
    name_shared: bool = False,
) -> Verdict:
    """The verdict from the unconditional parts only, for offering a tool
    and showing its row: conditions are ignored, so a `never` that depends
    on the call's arguments does not hide the tool. The rules of known own
    actions are ignored too (an own action is a subset of the tool's
    calls), except `own_action`'s: with it, the row of that own action (a
    call of `tool` that is that own action)."""
    return _resolve(
        gs,
        statuses,
        connection=connection,
        tool=tool,
        tier=tier,
        right=right,
        judge=lambda _cond, _loosens: None,
        own_actions=frozenset() if own_action is None else frozenset({own_action}),
        name_shared=name_shared,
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

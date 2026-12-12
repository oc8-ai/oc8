"""The rule a suggestion from approvals writes, and what it is judged by.

Pure: no database, no I/O. Finding the pattern is `learning.rule_patterns`;
this module turns a proposal into a rule on one action, says whether the
rules on that action changed since the signals were counted, and which of
the person's own bounds a suggestion may raise.

Who gets what: a suggestion is per action, (agent, connection, tool, own
action, tier) as an `ActionKey`, and only for the `write` and `outward`
tiers (`LEARNED_TIERS`). It is never applied by itself: only a person who
may edit the agent accepts it, and the accept writes the rule built here.

The rule's shape (`learned_rule`):

- id `learned_rule_id`: stable per action and tier, so a later suggestion
  on the same action replaces the earlier learned rule instead of adding one;
- scope `{connection, tool, kind: tier}` -- that one tool, only on a call
  tiered as the approved calls were -- or, for an own action, the own
  action itself (an own-action scope carries no kind, so the caller only
  suggests one when the signals' tier is the tool's own tier, ruling G4);
- `state="auto"`; for "up to X" one condition `value > X -> approval` on the
  compared field, the bound stored as a plain JSON number (`json_number`);
- `accepted`, origin `learned`, `yields_to_conditions`, no
  `risk_acknowledged`.

Why it never lifts anything stricter (`evaluate`):

- `yields_to_conditions`: a matched condition of any other rule, on the
  connection or a kind, still holds the call it matches, a condition in
  doubt too, and the rule's own bound holds on doubt (a missing value);
- `kind`: a `write` rule never lets the same tool's outward (or deleting)
  calls run;
- the risk floor: no rule without `risk_acknowledged` says `auto` on a
  destructive or irreversible call, an own-action rule included;
- a `never` from any applicable rule wins, and the admin floor
  (`floor_verdict`) is combined after the rules, so neither is lifted.

Decision 5: when the held calls were held by the person's own bound on the
compared value, the suggestion raises that bound instead of adding a rule
(`raise_targets`, `with_raised_bound`). Only a number condition (`gt`/`gte`
-> approval) of an accepted rule scoped exactly to the action qualifies,
never one on a connection-wide rule or an admin-locked one; the raised rule
keeps the person's id and origin.

The marker (`action_marker`) fingerprints everything that bears on the
action -- the basic setting, whether the set is broken, every rule that
could apply to it (its hash and acceptance) and the own action's signature.
Signals count only while the marker of the published rules is the one they
were recorded under, so a publish that changes the action starts the count
afresh.
"""

from __future__ import annotations

import hashlib
import json
import uuid
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Final, Literal

from oc8.guardrails.model import (
    FieldRef,
    GuardrailRule,
    GuardrailSet,
    RuleCondition,
    RuleScope,
    rule_hash,
)
from oc8.learning.rule_patterns import Proposal, RaiseTarget

ORIGIN: Final = "learned"
UNDERSTOOD_AS: Final = "Aus Freigaben gelernt"
PUBLISH_NOTE: Final = "Vorschlag aus Freigaben"
#: The tiers a suggestion is ever made for; never delete or irreversible.
LEARNED_TIERS: Final = frozenset({"write", "outward"})

LearnedTier = Literal["write", "outward"]


@dataclass(frozen=True)
class ActionKey:
    """One action whose decisions are counted: a connection's tool, or an
    own action on it, at one tier."""

    agent_id: uuid.UUID
    connection: str
    tool: str
    own_action: str | None
    tier: LearnedTier


def learned_rule_id(key: ActionKey) -> str:
    """The id of the learned rule on one action and tier: stable, so a later
    suggestion replaces the earlier learned rule."""
    raw = f"{key.connection}|{key.tool}|{key.own_action or ''}|{key.tier}"
    return "learned-" + hashlib.sha1(raw.encode(), usedforsecurity=False).hexdigest()[:12]


def names_action(rule: GuardrailRule, key: ActionKey) -> bool:
    """Whether the rule is scoped to exactly this action: the tool (on no
    kind or the key's tier), or the own action."""
    scope = rule.scope
    if key.own_action is not None:
        return scope.own_action == key.own_action
    return (
        scope.connection == key.connection
        and scope.tool == key.tool
        and scope.own_action is None
        and scope.kind in (None, key.tier)
    )


def _bears_on(rule: GuardrailRule, key: ActionKey) -> bool:
    """Whether the rule could apply to a call of the action, whatever its kind."""
    scope = rule.scope
    return (
        scope.connection in (None, key.connection)
        and scope.tool in (None, key.tool)
        and key.tool not in scope.except_tools
        and scope.own_action in (None, key.own_action)
    )


def action_marker(gs: GuardrailSet, key: ActionKey) -> str:
    """sha256 over the canonical JSON of what bears on the action: the basic
    setting, `broken`, the hash and acceptance of every rule that could apply
    (in sorted order) and the own action's signature."""
    own_action = next((a for a in gs.own_actions if a.id == key.own_action), None)
    canonical = json.dumps(
        {
            "basic": gs.basic,
            "broken": gs.broken,
            "rules": sorted([rule_hash(r), r.accepted] for r in gs.rules if _bears_on(r, key)),
            "own_action": own_action.model_dump(mode="json") if own_action else None,
        },
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(canonical.encode()).hexdigest()


def _bound_of(value: Any) -> Decimal | None:
    """A condition's value as a finite Decimal, or None when it is no number."""
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    out = Decimal(value) if isinstance(value, int) else Decimal(repr(value))
    return out if out.is_finite() else None


def raise_targets(
    gs: GuardrailSet, key: ActionKey, *, locked: frozenset[str] = frozenset()
) -> dict[str, RaiseTarget]:
    """The person's own bounds on the action a suggestion may raise (decision
    5), by rule id: per accepted rule scoped exactly to the action
    (`names_action`) and not admin-locked, its first number condition
    `gt`/`gte` -> approval."""
    out: dict[str, RaiseTarget] = {}
    for rule in gs.rules:
        if not rule.accepted or rule.id in locked or not names_action(rule, key):
            continue
        for i, cond in enumerate(rule.conditions):
            bound = _bound_of(cond.value)
            if (
                cond.type == "number"
                and cond.op in ("gt", "gte")
                and cond.then == "approval"
                and bound is not None
            ):
                out[rule.id] = RaiseTarget(
                    rule_id=rule.id,
                    rule_hash=rule_hash(rule),
                    condition=i,
                    old_bound=bound,
                    field=cond.field.model_dump(mode="json", exclude_defaults=True),
                )
                break
    return out


def json_number(value: Decimal) -> int | float:
    """The bound as stored in a rule: an int when integral (1.9E+3 -> 1900),
    so the rule's hash never depends on how the bound was written."""
    if value == value.to_integral_value():
        return int(value)
    return float(value)


def learned_rule(
    key: ActionKey, proposal: Proposal, *, bound: Decimal | None = None
) -> GuardrailRule:
    """The rule accepting `proposal` writes; `bound` replaces the proposed
    bound of an "up to" ("Grenze ändern"). Raises ValueError for an "up to"
    without a bound or field."""
    if key.own_action is not None:
        scope = RuleScope(connection=key.connection, tool=key.tool, own_action=key.own_action)
    else:
        scope = RuleScope(connection=key.connection, tool=key.tool, kind=key.tier)
    conditions: list[RuleCondition] = []
    if proposal.pattern == "up_to":
        limit = bound if bound is not None else proposal.bound
        if limit is None or proposal.field is None:
            raise ValueError("an up-to rule needs a bound and its field")
        conditions.append(
            RuleCondition(
                field=FieldRef.model_validate(dict(proposal.field)),
                type="number",
                op="gt",
                value=json_number(limit),
                then="approval",
            )
        )
    return GuardrailRule(
        id=learned_rule_id(key),
        scope=scope,
        state="auto",
        conditions=conditions,
        accepted=True,
        origin=ORIGIN,
        yields_to_conditions=True,
        understood_as=UNDERSTOOD_AS,
    )


def with_raised_bound(rule: GuardrailRule, target: RaiseTarget, bound: Decimal) -> GuardrailRule:
    """The person's rule with the target condition's bound raised to `bound`
    (decision 5), and accepted. Nothing else changes: id, origin, the other
    conditions. Raises ValueError when `target` is not on this rule."""
    if target.rule_id != rule.id or not 0 <= target.condition < len(rule.conditions):
        raise ValueError("the raise target is not a condition of this rule")
    conditions = list(rule.conditions)
    conditions[target.condition] = conditions[target.condition].model_copy(
        update={"value": json_number(bound)}
    )
    return rule.model_copy(update={"conditions": conditions, "accepted": True})


def suggestion_fits(gs: GuardrailSet, key: ActionKey, proposal: Proposal) -> bool:
    """Whether the suggestion may still be offered on these rules: no rule of
    the person's names the action other than the earlier learned rule and the
    bound it raises, and that bound's rule is unchanged."""
    own = learned_rule_id(key)
    target = proposal.target
    allowed = {own} if target is None else {own, target.rule_id}
    if any(names_action(r, key) and r.id not in allowed for r in gs.rules):
        return False
    if target is None:
        return True
    return any(r.id == target.rule_id and rule_hash(r) == target.rule_hash for r in gs.rules)

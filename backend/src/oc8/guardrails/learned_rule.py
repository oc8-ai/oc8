"""The rule a suggestion from approvals writes, what it is judged by, and
the person's accept or decline of it.

The first part is pure (no database, no I/O). Finding the pattern is
`learning.rule_patterns`; this module turns a proposal into a rule on one
action, says whether the rules on that action changed since the signals were
counted, and which of the person's own bounds a suggestion may raise. The
last part (`accept_suggestion`, `decline_suggestion`) writes.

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
- "always" and "up to": `state="auto"`; for "up to X" one condition
  `value > X -> approval` on the compared field, the bound stored as a plain
  JSON number (`json_number`);
- "domains" (pattern 3): `state=None` and one condition
  `{field: {source: recipients}, type: text, op: all_in_domains, value:
  <sorted domains>, then: auto}`. With no state of its own it only ever
  says `auto`, and only when every recipient's domain equals one of the
  set; a call outside them is decided by the other rules and the basic
  setting exactly as before;
- `accepted`, origin `learned`, `yields_to_conditions`; `risk_acknowledged`
  only on a "domains" rule for an irreversible-send tool (decision 4), so
  it may say `auto` there (`evaluate._risk_cleared`: a tool row); never
  otherwise.

`learned_pattern` reads which of the three shapes a rule has;
`accepted_domains` the domains of the action's accepted learned "domains"
rule, which a later suggestion's union keeps. A suggestion never replaces a
learned rule of the other family (`suggestion_fits`): "domains" vs. "always"
or "up to".

Why it never lifts anything stricter (`evaluate`):

- `yields_to_conditions`: a matched condition of any other rule, on the
  connection or a kind, still holds the call it matches, a condition in
  doubt too, and the rule's own bound holds on doubt (a missing value);
  a "domains" condition in doubt (an unclear recipient, none at all, an
  undeclared tool) never loosens;
- `kind`: a `write` rule never lets the same tool's outward (or deleting)
  calls run;
- the risk floor: no rule without `risk_acknowledged` says `auto` on a
  destructive or irreversible call, an own-action rule included; a
  "domains" rule acknowledges it only on a tool that sends irreversibly,
  never on one that deletes (no suggestion is ever made there);
- a `never` from any applicable rule wins (*nie* stays *nie*), and the admin
  floor (`floor_verdict`) is combined after the rules, so neither is lifted.

Decision 5: when the held calls were held by the person's own bound on the
compared value, the suggestion raises that bound instead of adding a rule
(`raise_targets`, `with_raised_bound`). Only a number condition (`gt`/`gte`
-> approval) of an accepted rule scoped exactly to the action qualifies,
never one on a connection-wide rule or an admin-locked one. A tool rule
qualifies when its `kind` is the key's tier, or when it has no kind and the
tool is only ever called at that tier (`tool_tiers`, the tiers the catalog
gives the tool, is exactly `{tier}`; the reasoning of ruling G4). A kindless
rule on a tool called at several tiers is never raised -- raising it from
write-tier approvals would loosen its outward calls too, and its deletes
when it acknowledged the risk -- and, since it names the action, no
suggestion is made there at all (fail closed). The raised rule keeps the
person's id and origin.

The marker (`action_marker`) fingerprints everything that bears on the
action -- the basic setting, whether the set is broken, every rule that
could apply to it (its hash and acceptance) and the own action's signature.
Signals count only while the marker of the published rules is the one they
were recorded under, so a publish that changes the action starts the count
afresh.

Who gets what (`accept_suggestion`, `decline_suggestion`): only a person who
may edit the agent (`card_rule.may_edit_agent`) accepts or declines;
everybody else gets `NotEligible`. Nothing is ever applied without that
person's own call. Accepting needs:

- the suggestion still `open`, learning switched on for the agent and tenant
  (`learning_off`; an open row is kept, not superseded), and still fitting:
  the marker of the published rules is the row's, the row's pattern's gate
  (`catalog.refuses_suggestion` with `tool_tiers` and `tool_harm`) still
  lets it through -- for "always" and "up to" the tool neither deletes nor
  can be tiered destructive or irreversible, an outward row's tool has a
  warm listing (`catalog.tiers_refuse_suggestion`: an empty `tool_tiers`
  may hide a delete); a "domains" row may also be on an irreversible send,
  never on a tool that deletes -- a "domains" row's tool still sends
  irreversibly exactly when the row says so (`proposal["irreversible_send"]`,
  the class the person was shown) and its capa still declares its
  recipients, an own action's tool still has the row's tier, and a
  raised kindless bound's tool is still called at that one tier only --
  otherwise the row is superseded and the accept refused as `stale` (the
  caller commits that supersede);
- for an `outward` suggestion the person's extra tick ("Der Agent schickt
  das dann ohne Rückfrage nach außen.", `outward_acknowledged`). It gates the
  accept only and is never stored as `risk_acknowledged`;
- for a "domains" suggestion on an irreversible-send tool, instead of that
  tick, the stronger acknowledgement (`IRREVERSIBLE_ACKNOWLEDGEMENT`: "Der
  Agent schickt E-Mails an diese Domains dann ohne Rückfrage — das kann
  nicht zurückgeholt werden." / "The agent will then send mail to these
  domains without asking — this can't be undone.",
  `irreversible_acknowledged`; `irreversible_not_acknowledged` without it).
  The rule records it as `risk_acknowledged` (decision 4);
- a bound ("Grenze ändern") only on an "up to", any positive finite number
  of at most `MAX_BOUND_DIGITS` integer digits, above the suggested one too
  (or below the person's old bound: audited as `change_bound`), stored as an
  int when integral; an accept that would change nothing is refused
  (`bound_invalid`);
- domains ("Domains ändern") only on a "domains" one (`domains_not_allowed`),
  and only removing: each canonicalised (`recipients.canonical_domain`) and
  one of the proposed set (which already holds the learned rule's accepted
  domains), at least one kept (`domains_invalid`). The removed ones are
  stored on the row (`proposal["removed"]`) and count as declined: never
  proposed again. An accept that would change nothing is refused
  (`domains_invalid`).

The write is its own path, not a save (`validate.parse_for_save` refuses the
reserved origin `learned` on a new or changed rule), with the save's checks:
a converted, readable working copy (`not_converted`, `unreadable`: neither
is ever rewritten); no other rule of the person's naming the action, nor a
learned rule of the other family under the learned id (`rule_exists`); for
a raise, the person's rule unchanged in the working copy (its hash) and
still accepted (`stale` otherwise) and not admin-locked
(`RuleRefused("admin_rule_locked")`) -- a raised `migrated` or
`approval_card` rule becomes `user`, as a hand edit makes it; the rule's
strict parse,
`rule_misfits`, `own_action_problems` and `validate_for_agent`
(`RuleRefused`); then the status upsert (`status.upsert_statuses`, which
checks the rule as `check_rule` does). The row is marked `accepted` with the
rule's id and hash and `published=False`, and flushed, before any publish:
the publish's `rule_suggestions.after_publish` stays the only writer of
`published=True` and never supersedes the row it is accepting. When the
working copy had no other unpublished change and the person may publish,
the version is published with the note `PUBLISH_NOTE` as the person's own
change (`card_rule.publish_owners_change`, which also breaks another
person's confirmation the rules loosen); otherwise the rule waits in the
working copy, accepted and "noch nicht veröffentlicht". Every accept is
audited (`AUDIT_ACCEPTED`), a "domains" one with its domains suggested and
kept (domains only, never an address).

A decline (`AUDIT_DECLINED`) needs the same: an open row of the agent's,
then learning switched on (`learning_off`). Its audit names neither the bound
nor the domains. It keeps the row with its pattern and bound: that
is the stored decline `rule_patterns.blocked` reads, so the suggestion is not
offered again, an "up to" only at a bound at least a factor of 2 away.
Refusals raise `NotEligible`, `SuggestionRefused` or `RuleRefused` and write
nothing, except the supersede of a `stale` row.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Any, Final, Literal, cast

from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m
from oc8.guardrails.catalog import (
    ToolHarm,
    action_catalog,
    admin_frame_of,
    admin_rule_ids,
    refuses_suggestion,
    tool_harm,
    tool_tiers,
)
from oc8.guardrails.model import (
    FieldRef,
    GuardrailRule,
    GuardrailSet,
    RuleCondition,
    RuleScope,
    State,
    own_action_problems,
    parse_guardrails,
    rule_hash,
    rule_misfits,
)
from oc8.guardrails.recipients import canonical_domain
from oc8.learning.rule_patterns import Evidence, Pattern, Proposal, RaiseTarget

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
    raw = json.dumps([key.connection, key.tool, key.own_action, key.tier])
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
            # Its signature, not its label: a rename changes nothing it does.
            "own_action": (
                own_action.model_dump(mode="json", exclude={"label"}) if own_action else None
            ),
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


def _governs_only_the_tier(rule: GuardrailRule, key: ActionKey, tool_tiers: frozenset[str]) -> bool:
    """Whether raising the rule loosens nothing beyond the key's tier: an own
    action's rule (G4), a tool rule whose kind is the tier, or a kindless
    tool rule on a tool only ever called at that tier."""
    if key.own_action is not None or rule.scope.kind == key.tier:
        return True
    return rule.scope.kind is None and tool_tiers == frozenset({key.tier})


def raise_targets(
    gs: GuardrailSet,
    key: ActionKey,
    *,
    tool_tiers: frozenset[str],
    locked: frozenset[str] = frozenset(),
) -> dict[str, RaiseTarget]:
    """The person's own bounds on the action a suggestion may raise (decision
    5), by rule id: per accepted rule scoped exactly to the action
    (`names_action`) that governs only the key's tier (`tool_tiers`: the
    tiers the tool can be called at) and is not admin-locked, its first
    number condition `gt`/`gte` -> approval."""
    out: dict[str, RaiseTarget] = {}
    for rule in gs.rules:
        if not rule.accepted or rule.id in locked or not names_action(rule, key):
            continue
        if not _governs_only_the_tier(rule, key, tool_tiers):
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


def _check_bound(value: Decimal) -> None:
    if not value.is_finite() or value <= 0:
        raise ValueError("a bound is a positive finite number")


def json_number(value: Decimal) -> int | float:
    """The bound as stored in a rule: an int when integral (1.9E+3 -> 1900),
    so the rule's hash never depends on how the bound was written."""
    if value == value.to_integral_value():
        return int(value)
    return float(value)


def learned_rule(
    key: ActionKey,
    proposal: Proposal,
    *,
    bound: Decimal | None = None,
    domains: Sequence[str] | None = None,
    risk_acknowledged: bool = False,
) -> GuardrailRule:
    """The rule accepting `proposal` writes; `bound` replaces the proposed
    bound of an "up to" ("Grenze ändern"), `domains` the proposed domains of a
    "domains" ("Domains ändern"). `risk_acknowledged` only on a "domains"
    rule, and only for an irreversible-send tool (decision 4). Raises
    ValueError for an "up to" without a bound or field, or with a bound that
    is not positive and finite; for a "domains" rule without a domain; and
    for `risk_acknowledged` on any other pattern."""
    if risk_acknowledged and proposal.pattern != "domains":
        raise ValueError("only a domains rule acknowledges the risk")
    if key.own_action is not None:
        scope = RuleScope(connection=key.connection, tool=key.tool, own_action=key.own_action)
    else:
        scope = RuleScope(connection=key.connection, tool=key.tool, kind=key.tier)
    conditions: list[RuleCondition] = []
    state: State | None = "auto"
    if proposal.pattern == "domains":
        kept = sorted(set(proposal.domains if domains is None else domains))
        if not kept:
            raise ValueError("a domains rule needs at least one domain")
        # No state of its own: a call outside the domains is decided by the
        # other rules and the basic setting exactly as before.
        state = None
        conditions.append(
            RuleCondition(
                field=FieldRef(source="recipients"),
                type="text",
                op="all_in_domains",
                value=kept,
                then="auto",
            )
        )
    elif proposal.pattern == "up_to":
        limit = bound if bound is not None else proposal.bound
        if limit is None or proposal.field is None:
            raise ValueError("an up-to rule needs a bound and its field")
        _check_bound(limit)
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
        state=state,
        conditions=conditions,
        accepted=True,
        origin=ORIGIN,
        yields_to_conditions=True,
        risk_acknowledged=risk_acknowledged,
        understood_as=UNDERSTOOD_AS,
    )


def learned_pattern(rule: GuardrailRule) -> Pattern | None:
    """Which suggestion's shape the rule has: `"domains"` (state None, one
    `all_in_domains` condition -> auto), `"up_to"` (state auto, one number
    `gt` -> approval), `"always"` (state auto, no condition), else None."""
    conds = rule.conditions
    if rule.state is None and len(conds) == 1:
        c = conds[0]
        if c.op == "all_in_domains" and c.field.source == "recipients" and c.then == "auto":
            return "domains"
        return None
    if rule.state != "auto":
        return None
    if not conds:
        return "always"
    if (
        len(conds) == 1
        and conds[0].type == "number"
        and conds[0].op == "gt"
        and conds[0].then == "approval"
    ):
        return "up_to"
    return None


def _learned_of(gs: GuardrailSet, key: ActionKey) -> GuardrailRule | None:
    own = learned_rule_id(key)
    return next((r for r in gs.rules if r.id == own), None)


def accepted_domains(gs: GuardrailSet, key: ActionKey) -> frozenset[str]:
    """The domains of the action's accepted learned domains rule
    (`learned_rule_id`), else none: what a later suggestion's union keeps."""
    rule = _learned_of(gs, key)
    if rule is None or not rule.accepted or learned_pattern(rule) != "domains":
        return frozenset()
    value = rule.conditions[0].value
    if not isinstance(value, list):
        return frozenset()
    return frozenset(d for d in value if isinstance(d, str))


def with_raised_bound(rule: GuardrailRule, target: RaiseTarget, bound: Decimal) -> GuardrailRule:
    """The person's rule with the target condition's bound raised to `bound`
    (decision 5), and accepted. Nothing else changes: id, origin, the other
    conditions. Raises ValueError when `target` is not on this rule, or the
    bound is not positive and finite."""
    if target.rule_id != rule.id or not 0 <= target.condition < len(rule.conditions):
        raise ValueError("the raise target is not a condition of this rule")
    _check_bound(bound)
    conditions = list(rule.conditions)
    conditions[target.condition] = conditions[target.condition].model_copy(
        update={"value": json_number(bound)}
    )
    return rule.model_copy(update={"conditions": conditions, "accepted": True})


def suggestion_fits(
    gs: GuardrailSet, key: ActionKey, proposal: Proposal, *, tool_tiers: frozenset[str]
) -> bool:
    """Whether the suggestion may still be offered on these rules: no rule of
    the person's names the action other than the earlier learned rule and the
    bound it raises, and that bound's rule is unchanged and still governs only
    the key's tier (`tool_tiers`, as `raise_targets`). A kindless rule on a
    tool called at several tiers names the action, so it leaves no
    suggestion. Nor does an earlier learned rule of the other family:
    "domains" never replaces an "always" or "up to" rule, nor the reverse
    (accepting would silently drop what the person accepted before)."""
    own = learned_rule_id(key)
    earlier = _learned_of(gs, key)
    if earlier is not None and (learned_pattern(earlier) == "domains") != (
        proposal.pattern == "domains"
    ):
        return False
    target = proposal.target
    allowed = {own} if target is None else {own, target.rule_id}
    if any(names_action(r, key) and r.id not in allowed for r in gs.rules):
        return False
    if target is None:
        return True
    return any(
        r.id == target.rule_id
        and rule_hash(r) == target.rule_hash
        and _governs_only_the_tier(r, key, tool_tiers)
        for r in gs.rules
    )


# -- accept and decline (writes) ------------------------------------------------------

AUDIT_ACCEPTED: Final = "agent.guardrails.suggestion_accepted"
#: Reserved origins a raise turns into `user`, as a hand edit does.
_HAND_EDITED_ORIGINS: Final = frozenset({"migrated", "approval_card"})
AUDIT_DECLINED: Final = "agent.guardrails.suggestion_declined"

#: The most integer digits a bound may have ("Grenze ändern"): the default
#: decimal context's precision, so every bound computes and prints exactly.
MAX_BOUND_DIGITS: Final = 28

#: The stronger acknowledgement an accept on an irreversible-send tool needs
#: (`irreversible_acknowledged`, decision 4), in place of the outward tick.
IRREVERSIBLE_ACKNOWLEDGEMENT: Final = {
    "de": "Der Agent schickt E-Mails an diese Domains dann ohne Rückfrage — das kann nicht "
    "zurückgeholt werden.",
    "en": "The agent will then send mail to these domains without asking — this can't be undone.",
}

#: Why an accept or decline was refused (`SuggestionRefused.code`).
REFUSAL_CODES: Final = frozenset(
    {
        "not_open",
        "stale",
        "learning_off",
        "outward_not_acknowledged",
        "bound_not_allowed",
        "bound_invalid",
        "domains_not_allowed",
        "domains_invalid",
        "irreversible_not_acknowledged",
        "rule_exists",
        "not_converted",
        "unreadable",
    }
)


class SuggestionRefused(ValueError):
    """An accept or decline refused: `code` (one of `REFUSAL_CODES`) names why."""

    def __init__(self, code: str, detail: str = "") -> None:
        assert code in REFUSAL_CODES, code
        super().__init__(detail or code)
        self.code = code
        self.detail = detail


@dataclass(frozen=True)
class Accepted:
    """What an accept wrote: the rule (the learned one, or the person's rule
    with its bound raised), whether it was published, and on a raise the
    bound old -> new."""

    rule: GuardrailRule
    published: bool
    bound_change: tuple[Decimal, Decimal] | None


def _plain(value: Decimal | None) -> str | None:
    """A bound as a plain decimal for an audit: `1900`, never `1.9E+3` or
    `1900.00`."""
    if value is None:
        return None
    integral = value.to_integral_value()
    if value == integral:
        # Not `quantize`: it fails past the context's precision.
        return format(integral, "f")
    return format(value.normalize(), "f")


def _target_of(row: m.RuleSuggestion) -> RaiseTarget | None:
    """The bound a raise suggestion raises, as its row stores it. Raises
    ValueError when the stored proposal is not readable."""
    proposal = row.proposal if isinstance(row.proposal, Mapping) else {}
    raw = proposal.get("target")
    if raw is None:
        return None
    try:
        return RaiseTarget(
            rule_id=str(raw["rule_id"]),
            rule_hash=str(raw["rule_hash"]),
            condition=int(raw["condition"]),
            old_bound=Decimal(str(raw["old_bound"])),
            field=dict(proposal.get("field") or {}),
        )
    except (KeyError, TypeError, ValueError, InvalidOperation) as exc:
        raise ValueError("the suggestion's raise target is not readable") from exc


def _proposal_of(row: m.RuleSuggestion) -> Proposal:
    """The row's proposal, enough for `learned_rule` (the evidence counts
    only; no values, no approvers)."""
    proposal = row.proposal if isinstance(row.proposal, Mapping) else {}
    field = proposal.get("field")
    return Proposal(
        pattern=cast(Any, row.pattern),
        bound=row.bound,
        field=dict(field) if isinstance(field, Mapping) else None,
        target=None,
        domains=_suggested_domains(row),
        evidence=Evidence(
            approved=int((row.evidence or {}).get("approved") or 0),
            rejected=int((row.evidence or {}).get("rejected") or 0),
            highest_approved=None,
            lowest_rejected=None,
            approvers={},
        ),
    )


def _suggested_domains(row: m.RuleSuggestion) -> tuple[str, ...]:
    """The domains a "domains" row proposes, as stored (`proposal["domains"]`);
    none on any other row or when unreadable."""
    proposal = row.proposal if isinstance(row.proposal, Mapping) else {}
    raw = proposal.get("domains") or ()
    if not isinstance(raw, list | tuple):
        return ()
    return tuple(d for d in raw if isinstance(d, str))


def _kept_domains(row: m.RuleSuggestion, given: Sequence[Any] | None) -> list[str]:
    """The domains an accept keeps ("Domains ändern"): all proposed ones
    when none are given, else the given ones canonicalised -- a non-empty
    subset of the proposal (never one it did not propose). Raises
    `SuggestionRefused("domains_invalid")` otherwise."""
    suggested = set(_suggested_domains(row))
    if given is None:
        return sorted(suggested)
    kept: set[str] = set()
    for raw in given:
        domain = canonical_domain(raw) if isinstance(raw, str) else None
        if domain is None or domain not in suggested:
            raise SuggestionRefused("domains_invalid", "only proposed domains may be kept")
        kept.add(domain)
    if not kept:
        raise SuggestionRefused("domains_invalid", "keep at least one domain")
    return sorted(kept)


def _shown(row: m.RuleSuggestion) -> dict[str, int]:
    """The counts the person was shown: never names or values."""
    evidence = row.evidence or {}
    return {
        "approved": int(evidence.get("approved") or 0),
        "rejected": int(evidence.get("rejected") or 0),
    }


async def _decidable(
    db: AsyncSession,
    *,
    suggestion_id: uuid.UUID,
    agent: m.Agent,
    member_id: uuid.UUID,
    token_role: str | None,
) -> tuple[m.RuleSuggestion, m.Agent]:
    """The agent row and then the suggestion row, both locked until the
    transaction ends; raises `NotEligible` unless the member may edit the
    agent, `SuggestionRefused("not_open")` unless the row is the agent's,
    open and one the member may be told of (`visible_to`).

    The agent first, as every writer of the agent's rules locks it (the card
    rule, a publish): a publish holding the agent supersedes suggestion rows
    in `after_publish`, so taking a suggestion row before the agent would
    deadlock against it, and against the accept of a sibling tier whose
    publish supersedes this row. Then the action's advisory lock
    (`rule_suggestions.lock_action`), which a refresh takes before it touches
    the action's rows: the decision never interleaves with a refresh that
    would supersede the row or open another beside it. Only then the row.
    Its action is read without a lock first: those columns never change."""
    from oc8.approvals.allow_rules import NotEligible
    from oc8.guardrails.card_rule import may_edit_agent
    from oc8.learning.rule_suggestions import lock_action, suggestion_key, visible_to

    mine = (
        m.RuleSuggestion.id == suggestion_id,
        # The agent's own row only: never lock another agent's.
        m.RuleSuggestion.agent_id == agent.id,
    )
    locked = (
        await db.execute(
            select(m.Agent)
            .where(m.Agent.id == agent.id, m.Agent.tenant_id == agent.tenant_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    row = (await db.execute(select(m.RuleSuggestion).where(*mine))).scalar_one_or_none()
    if locked is not None and row is not None:
        await lock_action(db, suggestion_key(row))
        row = (
            await db.execute(
                select(m.RuleSuggestion)
                .where(*mine)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
        ).scalar_one_or_none()
    if locked is None or not await may_edit_agent(
        db, member_id=member_id, agent=locked, token_role=token_role
    ):
        raise NotEligible("only someone who may edit the agent decides its suggestions")
    if (
        row is None
        or row.agent_id != locked.id
        or row.tenant_id != locked.tenant_id
        or row.state != "open"
        or not await visible_to(db, [row], member_id=member_id)
    ):
        raise SuggestionRefused("not_open")
    return row, locked


async def _still_fits(
    db: AsyncSession, row: m.RuleSuggestion, agent: m.Agent, key: ActionKey
) -> tuple[RaiseTarget | None, ToolHarm]:
    """The row's raise target (None for a new rule) and the tool's harm
    class when the suggestion still fits the published rules and the tool
    (module docstring); otherwise the row is superseded and
    `SuggestionRefused("stale")` raised."""
    from oc8.learning.rule_signals import version_rules
    from oc8.learning.rule_suggestions import (
        catalog_offers_recipients,
        catalog_tier,
        of_another_system,
        supersede,
    )

    published = await version_rules(db, agent, agent.current_version_id)
    reason: str | None = None
    target: RaiseTarget | None = None
    harm: ToolHarm = "none"
    domains = row.pattern == "domains"
    if published is None or action_marker(published, key) != row.marker:
        reason = "rules_changed"
    elif await of_another_system(db, row):
        reason = "evidence"
    else:
        tenant_id = agent.tenant_id
        tiers = await tool_tiers(db, tenant_id=tenant_id, connection=key.connection, tool=key.tool)
        harm = await tool_harm(db, tenant_id=tenant_id, connection=key.connection, tool=key.tool)
        stored = row.proposal if isinstance(row.proposal, Mapping) else {}
        try:
            target = _target_of(row)
        except ValueError:
            reason = "evidence"
        if reason is None and (
            # Per the row's pattern: "always" and "up to" exactly today's
            # gate; "domains" also on an irreversible send (decision 4).
            refuses_suggestion(tiers, harm, tier=key.tier, pattern=cast(Any, row.pattern))
            # The class the person was shown is the one they accept.
            or (domains and stored.get("irreversible_send") is not (harm == "irreversible_send"))
            or (domains and not await catalog_offers_recipients(db, agent, key))
            or (key.own_action is not None and await catalog_tier(db, agent, key) != key.tier)
            or (
                target is not None
                and not any(
                    r.id == target.rule_id
                    and rule_hash(r) == target.rule_hash
                    and _governs_only_the_tier(r, key, tiers)
                    for r in published.rules
                )
            )
        ):
            reason = "evidence"
    if reason is not None:
        await supersede(db, row, reason=reason, now=dt.datetime.now(dt.UTC))
        raise SuggestionRefused("stale")
    return target, harm


async def accept_suggestion(
    db: AsyncSession,
    *,
    suggestion_id: uuid.UUID,
    agent: m.Agent,
    member_id: uuid.UUID,
    token_role: str | None = None,
    may_publish: bool = False,
    bound: Decimal | None = None,
    outward_acknowledged: bool = False,
    domains: Sequence[str] | None = None,
    irreversible_acknowledged: bool = False,
) -> Accepted:
    """Accept the suggestion for `agent` as `member_id`, in the caller's
    transaction; see the module docstring. `may_publish`: they hold
    `agent_version:publish` for the agent's department; `bound`: "Grenze
    ändern"; `outward_acknowledged`: the extra tick on an outward one;
    `domains`: "Domains ändern" (the domains kept, a "domains" one only);
    `irreversible_acknowledged`: the stronger acknowledgement on a "domains"
    one for an irreversible-send tool (`IRREVERSIBLE_ACKNOWLEDGEMENT`).
    Raises `NotEligible`, `SuggestionRefused` or `validate.RuleRefused` and
    writes nothing then (a `stale` row is superseded)."""
    from oc8.agents.versioning import draft_status
    from oc8.audit import append_event
    from oc8.guardrails.card_rule import publish_owners_change
    from oc8.guardrails.legacy import guardrails_json
    from oc8.guardrails.status import schedule_refresh, upsert_statuses
    from oc8.guardrails.validate import RuleRefused, validate_for_agent
    from oc8.learning.calls import learning_switched_on
    from oc8.learning.rule_suggestions import suggestion_key

    row, agent = await _decidable(
        db, suggestion_id=suggestion_id, agent=agent, member_id=member_id, token_role=token_role
    )
    key = suggestion_key(row)
    if not await learning_switched_on(db, agent=agent, tenant_id=agent.tenant_id):
        raise SuggestionRefused("learning_off")
    target, harm = await _still_fits(db, row, agent, key)
    is_domains = row.pattern == "domains"
    # Decision 4: on an irreversible send the stronger acknowledgement
    # replaces the outward tick, and the rule records it.
    risky_send = is_domains and harm == "irreversible_send"
    if risky_send:
        if not irreversible_acknowledged:
            raise SuggestionRefused(
                "irreversible_not_acknowledged", IRREVERSIBLE_ACKNOWLEDGEMENT["en"]
            )
    elif key.tier == "outward" and not outward_acknowledged:
        raise SuggestionRefused("outward_not_acknowledged")
    if bound is not None:
        if row.pattern != "up_to":
            raise SuggestionRefused("bound_not_allowed")
        if not bound.is_finite() or bound <= 0 or bound.adjusted() >= MAX_BOUND_DIGITS:
            raise SuggestionRefused("bound_invalid")
    if domains is not None and not is_domains:
        raise SuggestionRefused("domains_not_allowed")
    kept = _kept_domains(row, domains) if is_domains else []
    if not agent.guardrails:
        # Rules from before 0164 (`guardrails_of` derives them): writing a set
        # over them would drop what they hold.
        raise SuggestionRefused("not_converted")
    stored = parse_guardrails(agent.guardrails, strict=False)
    if stored.broken:
        # Rewriting a broken set would persist what lenient parsing dropped.
        raise SuggestionRefused("unreadable")
    own = learned_rule_id(key)
    allowed = {own} if target is None else {own, target.rule_id}
    if any(names_action(r, key) and r.id not in allowed for r in stored.rules):
        raise SuggestionRefused("rule_exists")
    earlier = next((r for r in stored.rules if r.id == own), None)
    if earlier is not None and (learned_pattern(earlier) == "domains") != is_domains:
        # A learned rule of the other family (`suggestion_fits`): replacing
        # it would silently drop what the person accepted before.
        raise SuggestionRefused("rule_exists", "another learned rule holds the action")
    limit = bound if bound is not None else row.bound
    bound_change: tuple[Decimal, Decimal] | None = None
    if target is not None:
        person = next((r for r in stored.rules if r.id == target.rule_id), None)
        if person is None or rule_hash(person) != target.rule_hash or not person.accepted:
            raise SuggestionRefused("stale", "the bound's rule changed in the working copy")
        dept = await db.get(m.Department, agent.department_id)
        if person.id in admin_rule_ids(stored, admin_frame_of(dept)):
            index = stored.rules.index(person)
            raise RuleRefused("admin_rule_locked", index, person.id)
        if limit is None:
            raise SuggestionRefused("stale", "a raise needs its bound")
        rule = with_raised_bound(person, target, limit)
        if rule.origin in _HAND_EDITED_ORIGINS:
            # A changed rule never keeps a reserved origin but `learned`: the
            # raise is the person's edit, as by hand.
            rule = rule.model_copy(update={"origin": "user"})
        rules = [rule if r.id == rule.id else r for r in stored.rules]
        bound_change = (target.old_bound, limit)
    else:
        try:
            rule = learned_rule(
                key,
                _proposal_of(row),
                bound=bound,
                domains=kept if is_domains else None,
                risk_acknowledged=risky_send,
            )
        except ValueError as exc:
            raise SuggestionRefused("stale", str(exc)) from exc
        rules = [r for r in stored.rules if r.id != rule.id] + [rule]
    before = next((r for r in stored.rules if r.id == rule.id), None)
    if before is not None and before.accepted and rule_hash(before) == rule_hash(rule):
        # Nothing would change: an accepted row would wait for a publish that
        # never comes and block the action's suggestions.
        if is_domains:
            raise SuggestionRefused("domains_invalid", "those are already the domains")
        raise SuggestionRefused("bound_invalid", "that is already the bound")
    after = stored.model_copy(update={"rules": rules})
    index = next(i for i, r in enumerate(after.rules) if r.id == rule.id)
    # The checks `parse_for_save` runs on a new or changed rule.
    try:
        GuardrailRule.model_validate(rule.model_dump(mode="json"))
    except ValidationError as exc:
        raise RuleRefused("invalid_rule", index, str(exc)) from exc
    problems = rule_misfits(rule)
    if problems:
        raise RuleRefused("invalid_rule", index, "; ".join(problems))
    dangling = own_action_problems(after.model_copy(update={"rules": [rule]}))
    if dangling:
        raise RuleRefused("unknown_own_action", index, "; ".join(dangling))
    await validate_for_agent(db, agent, after)

    # Read now: a refused publish rolls its savepoint back and expires the rows.
    agent_id, tenant_id = agent.id, agent.tenant_id
    digest = rule_hash(rule)
    clean = not (await draft_status(db, agent)).dirty
    agent.guardrails = guardrails_json(after)
    catalog = await action_catalog(db, tenant_id=tenant_id, connections=[key.connection])
    await upsert_statuses(db, agent=agent, gs=after, catalog=catalog, member_id=member_id)
    now = dt.datetime.now(dt.UTC)
    resource: dict[str, Any] = {
        "agent_id": str(agent_id),
        "suggestion_id": str(row.id),
        "rule_id": rule.id,
        "rule_hash": digest,
        "connection": key.connection,
        "tool": key.tool,
        "own_action": key.own_action,
        "tier": key.tier,
        "pattern": row.pattern,
        "change": (
            "new_rule"
            if bound_change is None
            else "change_bound"
            if bound_change[1] < bound_change[0]
            else "raise_bound"
        ),
        "bound": {
            "suggested": _plain(row.bound),
            "before": _plain(target.old_bound) if target is not None else None,
            "after": _plain(limit) if row.pattern == "up_to" else None,
        },
        "shown": _shown(row),
    }
    if is_domains:
        # Domains only, never an address (D1).
        resource["domains"] = {"suggested": list(_suggested_domains(row)), "after": kept}
    # The accepted shape first: the publish's `after_publish` then marks it
    # published and never supersedes it.
    row.state = "accepted"
    row.decided_by = member_id
    row.decided_at = now
    row.rule_id = rule.id
    row.rule_hash = digest
    row.published = False
    row.updated_at = now
    if is_domains:
        # What "Domains ändern" took out is declined: never proposed again
        # (`rule_suggestions._declined_domains`). A new dict, so the JSONB
        # change is seen.
        removed = set(_suggested_domains(row)) - set(kept)
        row.proposal = {**(row.proposal or {}), "removed": sorted(removed)}
    await db.flush()
    published = (
        clean
        and may_publish
        and await publish_owners_change(db, agent, member_id, note=PUBLISH_NOTE)
    )
    member = await db.get(m.OrgMember, member_id)
    await append_event(
        db,
        tenant_id=tenant_id,
        actor_type="operator",
        actor_id=member_id,
        category="authz",
        action=AUDIT_ACCEPTED,
        resource={
            **resource,
            "published": published,
            "by": member.subject if member is not None else None,
        },
    )
    schedule_refresh(tenant_id, agent_id, db=db)
    return Accepted(rule=rule, published=published, bound_change=bound_change)


async def decline_suggestion(
    db: AsyncSession,
    *,
    suggestion_id: uuid.UUID,
    agent: m.Agent,
    member_id: uuid.UUID,
    token_role: str | None = None,
) -> m.RuleSuggestion:
    """Decline the suggestion for `agent` as `member_id`, in the caller's
    transaction: the row keeps its pattern and bound, which is the stored
    decline (module docstring), and is audited. Raises `NotEligible`,
    `SuggestionRefused("not_open")` or, checked after the row as on accept,
    `SuggestionRefused("learning_off")`, and writes nothing then."""
    from oc8.audit import append_event
    from oc8.learning.calls import learning_switched_on

    row, agent = await _decidable(
        db, suggestion_id=suggestion_id, agent=agent, member_id=member_id, token_role=token_role
    )
    if not await learning_switched_on(db, agent=agent, tenant_id=agent.tenant_id):
        raise SuggestionRefused("learning_off")
    now = dt.datetime.now(dt.UTC)
    row.state = "declined"
    row.decided_by = member_id
    row.decided_at = now
    row.updated_at = now
    await db.flush()
    member = await db.get(m.OrgMember, member_id)
    await append_event(
        db,
        tenant_id=agent.tenant_id,
        actor_type="operator",
        actor_id=member_id,
        category="authz",
        action=AUDIT_DECLINED,
        resource={
            "agent_id": str(agent.id),
            "suggestion_id": str(row.id),
            "connection": row.connection,
            "tool": row.tool,
            "own_action": row.own_action or None,
            "tier": row.tier,
            "pattern": row.pattern,
            # No bound, no domain: what its runs read, as when it was made.
            "shown": _shown(row),
            "by": member.subject if member is not None else None,
        },
    )
    return row

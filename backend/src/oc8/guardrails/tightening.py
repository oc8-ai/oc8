"""When an agent's rules only tighten what a person confirmed.

A confirmation (`connections.confirmation`) stores the rules it was given
on, as the grant's `rules` part: `{"set": <the published set>,
"in_effect": [its accepted rule ids]}`. It keeps holding while the rules
now are at least as strict; anyone but the confirming person making them
looser breaks it.

Sound, not complete: anything it cannot prove counts as looser.

- **Unconditional states.** For every connection a rule names (and one no
  rule names, which stands for every other), every tool a rule names (and
  one none names), and every tier and right a call can have, the state the
  rules give without looking at a call's arguments (`evaluate.static_state`:
  basic setting, rows, scopes, risk floor) is not milder now.
- **Conditions, limits, yielding, own actions.** Every rule that has
  conditions or a limit, yields to conditions, or is scoped to an own
  action, and was confirmed is still there exactly (same `rule_hash`) --
  or only its thresholds moved to hold more calls, whether or not it is
  still accepted. A domain set (`all_in_domains`) holds more calls with
  fewer domains where it loosens and with more where it holds. A rule of
  that kind that is new, or accepted since, must not loosen: no condition
  whose `then` is milder than its own state or `auto`, and no own-action
  rule that says `auto` (it would rank above the
  generic tool's row). Removing a confirmed own-action rule counts as
  looser too: its calls fall back to the generic tool's row, which may be
  milder. The static view leaves own-action rules out
  (`evaluate.static_state`), so this is where they are judged. An own
  action's id pins its signature, so a changed signature is a changed
  scope: new content. A confirmed rule whose own action was missing (a
  doubt floor) counts as new once its own action is there.
- **Status is not content** (ruling I2). Both sides are judged with every
  accepted rule in effect: a check that passes later never breaks a
  confirmation, and a pending rule is never milder at run time.
- Only the connections the agent has now are judged: a rule on one it
  lost grants nothing (the grant's `tools` judges losing and gaining one).
- An unreadable part counts as looser unless it is unchanged.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import TYPE_CHECKING, Any

from oc8.guardrails.model import (
    STATE_RANK,
    GuardrailRule,
    GuardrailSet,
    RuleStatus,
    parse_guardrails,
    rule_hash,
)

if TYPE_CHECKING:
    from oc8.agent.harness.stages.b_risk_tier import RiskTier

#: A connection and a tool no rule names: every other one.
_PROBE = "\x00"

#: Every (tier, right) a call can have.
_EVERY_CALL: tuple[tuple[RiskTier, str], ...] = (
    ("read", "read"),
    ("read", "modify"),
    ("write", "modify"),
    ("outward", "modify"),
    ("destructive", "modify"),
    ("irreversible", "modify"),
)


def snapshot(gs: GuardrailSet, statuses: Mapping[str, RuleStatus] | None = None) -> dict[str, Any]:
    """The grant's `rules` part for a set: its content only. A rule's check
    status is not part of what a person confirms (ruling I2): `in_effect`
    names every accepted rule, as if each were checked -- the runtime never
    gives a milder state while one is still pending
    (`test_no_status_is_milder_than_every_accepted_rule_in_effect`).
    `statuses` is accepted and ignored, so callers need not know."""
    del statuses
    from oc8.guardrails.legacy import guardrails_json

    stored = guardrails_json(gs)
    if gs.broken:
        stored["broken"] = True
    return {"set": stored, "in_effect": sorted(r.id for r in gs.rules if r.accepted)}


def _read(part: Mapping[str, Any]) -> tuple[GuardrailSet, dict[str, RuleStatus]] | None:
    """A stored part, with every accepted rule in effect (`snapshot`)."""
    raw = part.get("set")
    if not isinstance(raw, Mapping) or not isinstance(part.get("in_effect"), list):
        return None
    broken = raw.get("broken") is True
    gs = parse_guardrails({k: v for k, v in raw.items() if k != "broken"}, strict=False)
    if broken:
        gs = gs.model_copy(update={"broken": True})
    statuses = {
        r.id: RuleStatus(rule_hash=rule_hash(r), check="checkable", detail={})
        for r in gs.rules
        if r.accepted
    }
    return gs, statuses


def _conditional(rule: GuardrailRule) -> bool:
    return (
        bool(rule.conditions)
        or rule.limit is not None
        or rule.yields_to_conditions
        or rule.scope.own_action is not None
    )


def _loosening_condition(rule: GuardrailRule) -> bool:
    if rule.scope.own_action is not None and rule.state == "auto":
        return True
    for cond in rule.conditions:
        if cond.then is None:
            continue
        if cond.then == "auto":
            return True
        if rule.state is not None and STATE_RANK[cond.then] < STATE_RANK[rule.state]:
            return True
    return False


def _names(gs: GuardrailSet) -> tuple[set[str], set[str]]:
    connections: set[str] = set()
    tools: set[str] = set()
    for rule in gs.rules:
        if rule.scope.connection:
            connections.add(rule.scope.connection)
        if rule.scope.tool:
            tools.add(rule.scope.tool)
        tools.update(rule.scope.except_tools)
        if rule.limit is not None and rule.limit.tools:
            tools.update(rule.limit.tools)
    return connections, tools


def _static_looser(
    conf: tuple[GuardrailSet, dict[str, RuleStatus]],
    cur: tuple[GuardrailSet, dict[str, RuleStatus]],
    connections: Iterable[str],
    tools: Iterable[str],
) -> list[str]:
    from oc8.guardrails.evaluate import static_state

    looser: set[str] = set()
    for connection in connections:
        for tool in tools:
            for tier, right in _EVERY_CALL:
                was = static_state(
                    conf[0],
                    conf[1],
                    connection=connection,
                    tool=tool,
                    tier=tier,
                    right=right,
                ).state
                now = static_state(
                    cur[0],
                    cur[1],
                    connection=connection,
                    tool=tool,
                    tier=tier,
                    right=right,
                ).state
                if STATE_RANK[now] < STATE_RANK[was]:
                    looser.add(connection)
    return sorted(looser)


#: A threshold that holds more calls when its bound moves this way.
_STRICTER_BOUND: dict[str, int] = {"gt": -1, "gte": -1, "lt": 1, "lte": 1}


def _is_number(value: Any) -> bool:
    return isinstance(value, int | float) and not isinstance(value, bool)


def _domains_tightened(rule: GuardrailRule, was: Any, now: Any) -> bool:
    """`now` is the same `all_in_domains` condition with a set that holds
    more calls: fewer domains where a match loosens (every recipient must
    be in them), more where it holds (any one recipient in them)."""
    from oc8.guardrails.evaluate import condition_loosens

    if was.model_dump(exclude={"value"}) != now.model_dump(exclude={"value"}):
        return False
    if not (isinstance(was.value, list) and isinstance(now.value, list)):
        return False
    before, after = set(was.value), set(now.value)
    if condition_loosens(now, rule):
        return after <= before
    # Unlike a threshold (one bound), a holding set matches any recipient in
    # it, so a superset can only hold more calls; loosening ones return above.
    return now.then in ("approval", "never") and after >= before


def _condition_tightened(rule: GuardrailRule, was: Any, now: Any) -> bool:
    """`now` is `was`, the same tightening threshold with a stricter bound
    (a lower `over`, a higher `under`), or the same domain set changed to
    hold more calls (`_domains_tightened`)."""
    if was == now:
        return True
    if was.op == "all_in_domains":
        return _domains_tightened(rule, was, now)
    direction = _STRICTER_BOUND.get(was.op)
    if (
        direction is None
        or was.model_dump(exclude={"value"}) != now.model_dump(exclude={"value"})
        or not (_is_number(was.value) and _is_number(now.value))
        or was.then not in ("approval", "never")
        or _loosening_condition(rule)
    ):
        return False
    return bool((now.value - was.value) * direction >= 0)


def _rule_tightened(was: GuardrailRule, now: GuardrailRule) -> bool:
    """`now` is `was` with thresholds only made stricter. Acceptance does not
    excuse a change: an unaccepted rule's content is still compared."""
    keep = {"conditions", "text", "understood_as", "accepted", "origin"}
    if was.model_dump(exclude=keep) != now.model_dump(exclude=keep):
        return False
    if now.accepted and not was.accepted and _loosening_condition(now):
        return False
    if len(was.conditions) != len(now.conditions):
        return False
    return all(
        _condition_tightened(now, a, b) for a, b in zip(was.conditions, now.conditions, strict=True)
    )


def rules_loosenings(
    confirmed: Mapping[str, Any],
    current: Mapping[str, Any],
    *,
    connections: Iterable[str] | None = None,
) -> list[str]:
    """Everything the current rules allow beyond the confirmed ones, as
    `rules:<connection>` (`rules:*` for a rule of no connection, `rules`
    for an unreadable part); empty when they only tighten. See the module
    docstring. `connections`: the ones the agent has now (the grant's
    `tools`); a rule on any other grants nothing and is not judged. None
    judges every connection a rule names."""
    conf, cur = _read(confirmed), _read(current)
    if conf is None or cur is None:
        return [] if dict(confirmed) == dict(current) else ["rules"]
    conf_conns, conf_tools = _names(conf[0])
    cur_conns, cur_tools = _names(cur[0])
    named = conf_conns | cur_conns
    if connections is not None:
        named &= set(connections)
    judged = named | {_PROBE}
    connections = sorted(judged)
    tools = sorted(conf_tools | cur_tools | {_PROBE})
    out = {
        f"rules:{c}" if c != _PROBE else "rules:*"
        for c in _static_looser(conf, cur, connections, tools)
    }

    def where(rule: GuardrailRule) -> str:
        return f"rules:{rule.scope.connection or '*'}"

    def judged_rule(rule: GuardrailRule) -> bool:
        return rule.scope.connection is None or rule.scope.connection in judged

    now = {(r.id, rule_hash(r)): r for r in cur[0].rules}
    by_id = {r.id: r for r in cur[0].rules}
    for rule in conf[0].rules:
        if not _conditional(rule) or not judged_rule(rule):
            continue
        successor = now.get((rule.id, rule_hash(rule))) or by_id.get(rule.id)
        if successor is None or not _rule_tightened(rule, successor):
            out.add(where(rule))
    # A new conditional rule, or one accepted since, judged on its own.
    was = {(r.id, rule_hash(r)): r for r in conf[0].rules}
    was_by_id = {r.id: r for r in conf[0].rules}
    conf_own = {a.id for a in conf[0].own_actions}
    cur_own = {a.id for a in cur[0].own_actions}
    for rule in cur[0].rules:
        if not _conditional(rule) or not judged_rule(rule) or not rule.accepted:
            continue
        before = was.get((rule.id, rule_hash(rule)))
        if before is None:
            # A confirmed, accepted rule only made to hold more calls (a
            # smaller loosening domain set) is no new loosening.
            prior = was_by_id.get(rule.id)
            if prior is not None and prior.accepted and _rule_tightened(prior, rule):
                before = prior
        # A rule that dangled when confirmed held every call: new content now.
        ref = rule.scope.own_action
        regained = ref is not None and ref in cur_own and ref not in conf_own
        if (before is None or not before.accepted or regained) and _loosening_condition(rule):
            out.add(where(rule))
    return sorted(out)

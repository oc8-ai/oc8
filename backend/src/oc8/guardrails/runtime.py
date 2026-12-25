"""The guardrail layer every runtime asks: the in-process engine, the
isolated runtime and the tool gateway decide, offer and count a connection
call only through this module, so they cannot drift apart.

A `GuardrailContext` is built once per run (or per held-call resolution)
by `load_guardrail_context`: the agent's rules from the run's pinned
payload (`guardrails_of`, which turns a payload from before rules into the
rules its old settings mean), the check status of each rule's published
version, the admin floor and the assignment.

Three layers, outermost first:

1. **Assignment** (`assigned_policies`): which connections the agent has,
   with the rights and the `only` surface its narrowing still carries,
   both held as a hard floor. A closed (personal) frame is the old
   intersection. Denied with the old reason codes
   (`connection_not_in_frame`, `right_not_granted`, `tool_not_in_frame`).

   A shared (open) department frame is no longer intersected as a ceiling:
   it is dormant for guardrails, as the owner decided for Stage 1. Its
   restrictions were copied into each agent's rules by migration 0164 (and
   `guardrails_of` copies them for a payload from before rules); a ceiling
   the department holds over its agents returns in a later stage. Only
   assignment survives: a connection the frame switched off stays off for
   every agent, including one whose narrowing switched it back on, and a
   connection the frame grants and the agent never overrode stays
   assigned, as the old intersection had it.
2. **The rules** (`evaluate.evaluate_rules`), the basic setting included.
3. **The floor** (`evaluate.floor_verdict`): a closed admin frame and the
   active skills' thresholds. No rule loosens it; `combine` takes the
   stricter. A closed frame's usage limits are counted as a floor too
   (`usage_limits`), even where the person deleted the migrated rule that
   copied them.

Dates are compared in the tenant's timezone (Europe/Berlin when the tenant
has none), read when the call is decided, so a run that crosses midnight
sees the new day.
"""

from __future__ import annotations

import datetime as dt
import json
import uuid
import zoneinfo
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from types import MappingProxyType
from typing import Any, Literal

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m
from oc8.agent.bulk_calls import counted_limits, stands_for
from oc8.agent.harness.stages.b_risk_tier import RiskTier, classify_tier
from oc8.authz import pdp
from oc8.authz.pdp import Decision, Effect, ToolPolicy, UsageLimit
from oc8.data_rights.releases import shared_names
from oc8.guardrails.card_rule import LEARNABLE_SOURCES
from oc8.guardrails.compare import condition_outcome
from oc8.guardrails.evaluate import (
    Verdict,
    basic_state,
    combine,
    evaluate_rules,
    floor_verdict,
    kinds_of,
    limits_for,
    static_state,
)
from oc8.guardrails.facts import VALUE_EUR, CallFacts, field_key
from oc8.guardrails.legacy import guardrails_of
from oc8.guardrails.model import (
    BasicSetting,
    GuardrailSet,
    RuleCondition,
    RuleStatus,
    rule_hash,
)

#: The zone dates are read in when the tenant has none.
DEFAULT_TZ = zoneinfo.ZoneInfo("Europe/Berlin")

#: The reason codes a rule verdict carries. An admin floor passes the PDP's
#: own codes through unchanged (`connection_not_in_frame`,
#: `right_not_granted`, `condition_matched`, `value_threshold_exceeded`, ...).
#: A matched rule condition speaks the approval card's existing codes too
#: (`condition_matched`, or `value_threshold_exceeded` for a euro threshold);
#: `guardrail_condition` is left for a condition the card cannot name.
GUARDRAIL_CODES: frozenset[str] = frozenset(
    {
        "guardrail_never",
        "guardrail_approval",
        "guardrail_condition",
        "guardrail_strict",
        "guardrail_doubt",
    }
)

_SOURCE_CODES: dict[str, str] = {
    "condition": "guardrail_condition",
    "strict": "guardrail_strict",
    "broken": "guardrail_strict",
    "doubt": "guardrail_doubt",
}

#: The approval card's operator vocabulary (`authz.pdp.ConditionOperator`).
_CARD_OPERATORS: dict[str, str] = {
    "gt": ">",
    "gte": ">=",
    "lt": "<",
    "lte": "<=",
    "eq": "==",
    "neq": "!=",
    "one_of": "in",
    "not_one_of": "not_in",
    # Every recipient's domain is one of the set.
    "all_in_domains": "in",
}

#: Every (tier, right) a connection's tools can be called with.
_EVERY_CALL: tuple[tuple[RiskTier, str], ...] = (
    ("read", "read"),
    ("write", "modify"),
    ("outward", "modify"),
    ("destructive", "modify"),
    ("irreversible", "modify"),
)

_CHANGE_TIERS: tuple[RiskTier, ...] = ("write", "outward", "destructive", "irreversible")

#: A call without arguments (an immutable default).
_NO_ARGUMENTS: Mapping[str, Any] = MappingProxyType({})

_OPEN_ENTRY: dict[str, Any] = {"enabled": True, "read": True, "modify": True}


@dataclass(frozen=True)
class GuardrailContext:
    rules: GuardrailSet
    #: rule id -> the status of the rule's published version (absent: not
    #: yet in effect).
    statuses: Mapping[str, RuleStatus]
    #: The closed admin (personal) frame, or None.
    admin_frame: Mapping[str, Any] | None
    #: The connections the agent has (`assigned_policies`).
    assigned: Mapping[str, ToolPolicy]
    #: The tenant's timezone, for date conditions.
    tz: dt.tzinfo = field(default=DEFAULT_TZ)
    #: The connection names in the rules that more than one system has. A
    #: rule names its connection by nothing else, so it allows nothing there.
    shared_names: frozenset[str] = frozenset()


def _tools(raw: Mapping[str, Any] | None) -> Mapping[str, Any]:
    tools = (raw or {}).get("tools")
    return tools if isinstance(tools, Mapping) else {}


def assigned_policies(
    frame: Mapping[str, Any], narrowing: Mapping[str, Any]
) -> dict[str, ToolPolicy]:
    """The connections the agent has; see the module docstring. A closed
    frame gives the old intersection. An open frame's rights, thresholds and
    conditions stay dormant: only its `enabled: false` holds, for every
    agent, including one whose narrowing switched the connection back on."""
    frame = frame or {}
    narrowing = narrowing or {}
    if pdp.frame_is_closed(dict(frame)):
        return pdp.effective_tool_policies(dict(frame), dict(narrowing))
    frame_tools = _tools(frame)
    off = {
        key
        for key, raw in frame_tools.items()
        if not ToolPolicy.from_json(raw if isinstance(raw, dict) else None).enabled
    }
    merged: dict[str, Any] = dict(_tools(narrowing))
    for key in frame_tools:
        if key not in merged and key not in off:
            merged[key] = dict(_OPEN_ENTRY)
    out = pdp.effective_tool_policies({}, {"tools": merged})
    return {key: policy for key, policy in out.items() if key not in off}


def _stored(payload: Mapping[str, Any]) -> bool:
    return bool(payload.get("guardrails"))


def _published(gs: GuardrailSet, rows: Iterable[tuple[str, RuleStatus]]) -> dict[str, RuleStatus]:
    """Per rule id, the status row of the version `gs` holds; a rule without
    one is not in effect."""
    wanted = {rule.id: rule_hash(rule) for rule in gs.rules}
    out: dict[str, RuleStatus] = {}
    for rule_id, status in rows:
        if wanted.get(rule_id) == status.rule_hash:
            out[rule_id] = status
    return out


def _legacy_statuses(gs: GuardrailSet) -> dict[str, RuleStatus]:
    """A payload from before rules: its rules are exactly what the old
    settings decided (`rules_from_legacy`, never looser), so they count as
    checked, as migration 0164 marks them."""
    return {
        rule.id: RuleStatus(rule_hash=rule_hash(rule), check="checkable", detail={"legacy": True})
        for rule in gs.rules
    }


def context_from(
    *,
    payload: Mapping[str, Any],
    frame: Mapping[str, Any],
    statuses: Mapping[str, RuleStatus],
    agent_threshold_eur: float | None,
    tz: dt.tzinfo | None = None,
) -> GuardrailContext:
    """The context for `payload` under `frame` (pure). `statuses` is keyed by
    rule id; a status for another version than the payload's is dropped."""
    frame = frame or {}
    closed = pdp.frame_is_closed(dict(frame))
    gs = guardrails_of(payload, frame, admin_frame=closed, agent_threshold_eur=agent_threshold_eur)
    narrowing = payload.get("narrowing")
    return GuardrailContext(
        rules=gs,
        statuses=(_published(gs, statuses.items()) if _stored(payload) else _legacy_statuses(gs)),
        admin_frame=frame if closed else None,
        assigned=assigned_policies(frame, narrowing if isinstance(narrowing, Mapping) else {}),
        tz=tz or DEFAULT_TZ,
    )


async def _tenant_tz(db: AsyncSession, tenant_id: uuid.UUID) -> dt.tzinfo:
    name = (
        await db.execute(select(m.Organization.timezone).where(m.Organization.id == tenant_id))
    ).scalar_one_or_none()
    if not name:
        return DEFAULT_TZ
    try:
        return zoneinfo.ZoneInfo(name)
    except (zoneinfo.ZoneInfoNotFoundError, ValueError):
        return DEFAULT_TZ


async def load_guardrail_context(
    db: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    agent_id: uuid.UUID,
    payload: Mapping[str, Any],
    frame: Mapping[str, Any],
    agent_threshold_eur: float | None,
) -> GuardrailContext:
    """The context for one run of `agent_id` on `payload` (its pinned
    version): statuses from the row of each rule's published version, never
    the newest row (a draft save writes a row for another version)."""
    ctx = context_from(
        payload=payload,
        frame=frame,
        statuses={},
        agent_threshold_eur=agent_threshold_eur,
        tz=await _tenant_tz(db, tenant_id),
    )
    if not ctx.rules.rules:
        return ctx
    named = {rule.scope.connection for rule in ctx.rules.rules if rule.scope.connection}
    ctx = replace(ctx, shared_names=await shared_names(db, tenant_id, named))
    if not _stored(payload):
        return ctx
    ids = [rule.id for rule in ctx.rules.rules]
    rows = (
        await db.execute(
            select(m.AgentGuardrailRuleStatus).where(
                m.AgentGuardrailRuleStatus.agent_id == agent_id,
                m.AgentGuardrailRuleStatus.rule_id.in_(ids),
            )
        )
    ).scalars()
    statuses = _published(
        ctx.rules,
        (
            (
                row.rule_id,
                RuleStatus(
                    rule_hash=row.rule_hash,
                    check=row.check,  # type: ignore[arg-type]
                    detail=dict(row.detail or {}),
                ),
            )
            for row in rows
        ),
    )
    return replace(ctx, statuses=statuses)


def threshold_of(presentation: Mapping[str, Any] | None) -> float | None:
    """The agent's own `approval_value_eur` (its presentation), as a number;
    None when unset or unreadable. Only a payload from before rules reads it
    (`guardrails_of`); a stored rule set already carries it."""
    raw = (presentation or {}).get("approval_value_eur")
    if isinstance(raw, bool) or raw is None:
        return None
    try:
        return float(raw)
    except (TypeError, ValueError):
        return None


#: Where `request_guardrail_context` keeps its contexts: the session's own
#: `info`, so a context never outlives the request that loaded it.
_REQUEST_CACHE = "oc8.guardrails.contexts"


def _request_key(
    agent_id: uuid.UUID,
    payload: Mapping[str, Any],
    frame: Mapping[str, Any],
    agent_threshold_eur: float | None,
) -> str:
    parts = {
        "agent": str(agent_id),
        "guardrails": payload.get("guardrails"),
        "narrowing": payload.get("narrowing"),
        "definition": payload.get("definition"),
        "frame": frame,
        "threshold": agent_threshold_eur,
    }
    return json.dumps(parts, sort_keys=True, default=str)


async def request_guardrail_context(
    db: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    agent_id: uuid.UUID,
    payload: Mapping[str, Any],
    frame: Mapping[str, Any],
    agent_threshold_eur: float | None,
) -> GuardrailContext:
    """`load_guardrail_context`, loaded once per request: every part of one
    request (the tool gateway's listing, its call and a relisting) that asks
    for the same agent, payload and frame shares one context."""
    cache = db.info.setdefault(_REQUEST_CACHE, {})
    key = _request_key(agent_id, payload, frame, agent_threshold_eur)
    found = cache.get(key)
    if isinstance(found, GuardrailContext):
        return found
    ctx = await load_guardrail_context(
        db,
        tenant_id=tenant_id,
        agent_id=agent_id,
        payload=payload,
        frame=frame,
        agent_threshold_eur=agent_threshold_eur,
    )
    cache[key] = ctx
    return ctx


def _admin_policies(ctx: GuardrailContext) -> dict[str, ToolPolicy] | None:
    if ctx.admin_frame is None:
        return None
    return pdp.effective_tool_policies(dict(ctx.admin_frame), {})


def _matched_condition(
    ctx: GuardrailContext, v: Verdict, facts: CallFacts, today: dt.date
) -> RuleCondition | None:
    """The condition of the verdict's rule that matched with its state."""
    rule = next((r for r in ctx.rules.rules if r.id == v.rule_id), None)
    if rule is None:
        return None
    for cond in rule.conditions:
        if cond.then != v.state:
            continue
        fv = facts.values.get(field_key(cond.field))
        if fv is None:
            continue
        outcome = condition_outcome(cond, fv, today=today, loosens=False, tz=ctx.tz)
        if outcome == "match":
            return cond
    return None


def _is_threshold(cond: RuleCondition) -> bool:
    """A euro threshold (`value_eur` at or over an amount): the approval
    card's "exceeds the limit" sentence, as before rules."""
    return (
        cond.field.source == "capa"
        and cond.field.key == VALUE_EUR
        and cond.type == "number"
        and cond.op in ("gte", "gt")
    )


def _attribute(cond: RuleCondition) -> str:
    """The name the approval card shows for a condition's field: the
    argument path, the capa key, the record field a check path compares, or
    the call's recipients."""
    ref = cond.field
    if ref.source == "recipients":
        return "recipients"
    if ref.check_path is not None:
        return ref.check_path.field
    return ref.key or ref.path or ""


def _condition_terms(cond: RuleCondition, facts: CallFacts) -> tuple[str, dict[str, Any]]:
    """The approval card's code and terms for a matched condition. The card
    translates `condition_matched` and `value_threshold_exceeded`
    (`approvals-widget.tsx`), so a rule condition speaks those. `actual`
    (a looked-up record value too) is for the person on the card only; the
    decision's reason, which the model reads, never carries it."""
    fv = facts.values.get(field_key(cond.field))
    actual = fv.value if fv is not None and fv.present else None
    if _is_threshold(cond):
        return "value_threshold_exceeded", {"threshold": cond.value, "actual": actual}
    return "condition_matched", {
        "attribute": _attribute(cond),
        "operator": _CARD_OPERATORS.get(cond.op, cond.op),
        "threshold": cond.value,
        "actual": actual,
    }


def _compared(
    verdict: Verdict,
    facts: CallFacts,
    value_eur: float | None,
    cond: RuleCondition | None,
) -> dict[str, Any] | None:
    """The one value a held call was compared on, for learning from the
    decision on its card: the matched number condition's (`cond`) field and
    its fact, or a plain hold's `value_eur`. Nothing else of the call (D1)."""
    if verdict.source == "condition":
        if cond is None or cond.type != "number":
            return None
        fv = facts.values.get(field_key(cond.field))
        if fv is None or not fv.present:
            return None
        value = fv.value
        if isinstance(value, bool) or not isinstance(value, int | float):
            return None
        return {
            "field": cond.field.model_dump(mode="json", exclude_defaults=True),
            "value": float(value),
        }
    if verdict.source in LEARNABLE_SOURCES and value_eur is not None:
        return {
            "field": {"source": "capa", "key": VALUE_EUR},
            "value": round(float(value_eur), 2),
        }
    return None


def _learning_terms(
    verdict: Verdict,
    facts: CallFacts,
    value_eur: float | None,
    cond: RuleCondition | None,
) -> dict[str, Any]:
    """What a held call's card keeps for learning from its decision
    (`context["guardrail"]`): the compared value (`_compared`), the own
    actions the call is, and its recipients (`_recipient_term`). For the
    person's card only: the decision's reason, which the model reads, never
    carries any of them."""
    if verdict.state != "approval":
        return {}
    terms: dict[str, Any] = {}
    compared = _compared(verdict, facts, value_eur, cond)
    if compared is not None:
        terms["compared"] = compared
    if facts.own_actions:
        terms["own_actions"] = sorted(facts.own_actions)
    recipients = _recipient_term(facts)
    if recipients is not None:
        terms["recipients"] = recipients
    return terms


def _recipient_term(facts: CallFacts) -> dict[str, Any] | None:
    """A held call's recipients, from the read its decision used
    (`CallFacts.recipients`): the sorted domains when the read is clear,
    else only that it is unclear -- never an address (D1). Only on a tool
    the capa declares recipient paths for: an undeclared tool's read is
    never trusted, so nothing is learned from it, and a tool declared
    without recipients has none."""
    if not facts.recipient_fields or facts.recipients is None:
        return None
    if facts.recipients.clear:
        return {"domains": sorted(facts.recipients.domains)}
    return {"unclear": True}


def _judged_as(facts: CallFacts) -> dict[str, str]:
    """The single tool a bulk call was held as: allowing the bulk tool for
    good would not lift that, so its card offers no such thing
    (`card_rule`)."""
    return {} if facts.called_as is None else {"judged_as": facts.tool}


#: Why a verdict was reached, in words for a person and the model -- never
#: a rule id (that stays in `context["guardrail"]`, for the audit).
_BECAUSE: dict[str, str] = {
    "basic": "the agent's basic setting",
    "row": "the agent's guardrails",
    "own_action": "the agent's guardrails",
    "rule": "the agent's guardrails",
    "condition": "a condition in the agent's guardrails",
    "strict": "a guardrail that is not in effect yet",
    "doubt": "a guardrail that could not be checked for this call",
    "broken": "the agent's guardrails could not be read",
    "shared_name": "the agent's guardrails name a system whose name another system has too",
    "risk_floor": "a delete or irreversible action always needs approval",
    "admin": "the administrator's limits",
}


def _reason(v: Verdict, facts: CallFacts) -> str:
    what = f"{(facts.called_as or facts.tool)!r} on {facts.connection!r}"
    by = _BECAUSE.get(v.source, "the agent's guardrails")
    if v.source == "skill":
        threshold, actual = v.context.get("threshold"), v.context.get("actual")
        by = f"value €{actual:g} meets an active skill's threshold €{threshold:g}"
    if v.state == "never":
        return f"{what} is never allowed ({by})"
    if v.state == "approval":
        return f"{what} needs approval ({by})"
    return f"{what} is allowed ({by})"


def _code(v: Verdict) -> str | None:
    if v.source in ("admin", "skill"):
        return v.reason_code or None
    if v.state == "never":
        return "guardrail_never"
    if v.state == "approval":
        return _SOURCE_CODES.get(v.source, "guardrail_approval")
    return None


def decide_connection_call(
    ctx: GuardrailContext,
    *,
    facts: CallFacts,
    skill_thresholds: Sequence[float | None],
    value_eur: float | None,
    attributes: Mapping[str, Any],
) -> Decision:
    """The verdict on one connection call: assignment, then the rules
    against the floor; see the module docstring."""
    denied = pdp.frame_denial(
        ctx.assigned, connection_key=facts.connection, right=facts.right, tool=facts.tool
    )
    if denied is not None:
        return denied
    today = dt.datetime.now(ctx.tz).date()
    verdict = combine(
        evaluate_rules(
            ctx.rules,
            ctx.statuses,
            facts,
            today=today,
            tz=ctx.tz,
            name_shared=facts.connection in ctx.shared_names,
        ),
        floor_verdict(
            admin_frame=ctx.admin_frame,
            skill_thresholds=skill_thresholds,
            facts=facts,
            value_eur=value_eur,
            attributes=attributes,
        ),
    )
    # The condition that held the call, read once for the card's sentence
    # and its compared value.
    cond = (
        _matched_condition(ctx, verdict, facts, today)
        if verdict.source == "condition" and verdict.state == "approval"
        else None
    )
    context: dict[str, Any] = {
        "guardrail": {
            "source": verdict.source,
            "rule_id": verdict.rule_id,
            "state": verdict.state,
            **_learning_terms(verdict, facts, value_eur, cond),
            **_judged_as(facts),
        },
        **verdict.context,
    }
    code = _code(verdict)
    if cond is not None:
        code, terms = _condition_terms(cond, facts)
        context.update(terms)
    if verdict.state == "never":
        # The denial's terms, as the PDP names its own: which tool on which
        # connection, for the person (`oc8.connections.tool_denied`).
        for key, value in (
            ("connection", facts.connection),
            ("tool", facts.tool),
            ("right", facts.right),
        ):
            context.setdefault(key, value)
    effect = {
        "never": Effect.DENY,
        "approval": Effect.REQUIRE_APPROVAL,
        "auto": Effect.ALLOW,
    }[verdict.state]
    return Decision(effect, _reason(verdict, facts), reason_code=code, context=context)


def withheld_by_department(
    frame: Mapping[str, Any] | None,
    *,
    narrowing: Mapping[str, Any] | None = None,
    connection: str,
    right: str,
    tool: str | None,
) -> bool:
    """Whether the department itself withholds a connection call, so only an
    administrator can allow it: a closed (personal) frame that does not
    grant it, or a shared frame that does not list the connection or
    switched it off. Every other restriction is the agent's own -- a shared
    frame's rights and `only` are dormant, copied into the agent's rules --
    and so is a connection only the agent's own `narrowing` brings in."""
    frame = frame or {}
    if pdp.frame_is_closed(dict(frame)):
        return (
            pdp.frame_denial(
                pdp.effective_tool_policies(dict(frame), {}),
                connection_key=connection,
                right=right,
                tool=tool,
            )
            is not None
        )
    raw = _tools(frame).get(connection)
    if raw is None:
        return connection not in _tools(narrowing)
    return not ToolPolicy.from_json(raw if isinstance(raw, dict) else None).enabled


#: Marks a decision a person approved (`approved`).
_APPROVED = "approved_by_person"


def approved(decision: Decision) -> Decision:
    """`decision`, approved by a person for exactly this call: an ALLOW that
    keeps the rules' context (so the gate does not ask the person again)
    and says it was approved (`approved_by_person`)."""
    return Decision(
        Effect.ALLOW, "operator approved", context={**decision.context, _APPROVED: True}
    )


def approved_by_person(decision: Decision) -> bool:
    """Whether a person approved this call (`approved`): nothing about it
    runs unasked any more, so the missing-facts check is not for it."""
    return decision.context.get(_APPROVED) is True


def rules_decided(decision: Decision) -> bool:
    """Whether the rules decided this call (`decide_connection_call`), so the
    gate's basic posture must not ask again."""
    return isinstance(decision.context.get("guardrail"), Mapping)


def offers(
    ctx: GuardrailContext, *, connection: str | None, tool: str, tier: RiskTier, right: str
) -> bool:
    """Whether a connection's tool is offered at all: assigned, not withheld
    by the admin floor, and not set to `never` unconditionally (a `never`
    that depends on the call's arguments does not hide it)."""
    if connection is None:
        return False
    if pdp.frame_denial(ctx.assigned, connection_key=connection, right=right, tool=tool):
        return False
    admin = _admin_policies(ctx)
    if admin is not None and pdp.frame_denial(
        admin, connection_key=connection, right=right, tool=tool
    ):
        return False
    verdict = static_state(
        ctx.rules, ctx.statuses, connection=connection, tool=tool, tier=tier, right=right
    )
    return verdict.state != "never"


def offers_listed(
    ctx: GuardrailContext,
    *,
    connection: str | None,
    tool: str,
    scopes: Mapping[str, Any] | None,
    config: Mapping[str, Any] | None,
    annotations: Mapping[str, Any] | None,
) -> bool:
    """`offers` for a tool as a server lists it: tiered and classified the
    way the gate tiers a call of it without arguments. A bulk tool
    (`agent.bulk_calls`) is offered only where its single tool may run too:
    every call of it is judged as calls of that one."""
    tier = classify_tier(
        tool,
        scopes=dict(scopes) if scopes is not None else None,
        config=dict(config or {}),
        annotations=dict(annotations) if annotations is not None else None,
        arguments={},
        core=False,
    )
    single = stands_for(config, tool)
    return all(
        offers(
            ctx,
            connection=connection,
            tool=name,
            tier=tier,
            right=pdp.required_right(name, scopes),
        )
        for name in (tool, single)
        if name is not None
    )


def _never_everywhere(ctx: GuardrailContext, connection: str) -> bool:
    """Whether every call of every tool of `connection` is `never`. A rule
    that leaves tools out (`except_tools`) never hides the connection."""
    if any(
        rule.scope.connection == connection and rule.scope.except_tools for rule in ctx.rules.rules
    ):
        return False
    # No tool of this name exists; only scopes wider than one tool apply.
    probe = "\x00"
    return all(
        static_state(
            ctx.rules, ctx.statuses, connection=connection, tool=probe, tier=tier, right=right
        ).state
        == "never"
        for tier, right in _EVERY_CALL
    )


def reachable(ctx: GuardrailContext) -> list[str]:
    """The connections whose tools can be offered at all, sorted -- the run
    context's "Systems you can reach"."""
    keys = pdp.reachable_connections(ctx.assigned)
    admin = _admin_policies(ctx)
    if admin is not None:
        allowed = set(pdp.reachable_connections(admin))
        keys = [key for key in keys if key in allowed]
    return [key for key in keys if not _never_everywhere(ctx, key)]


def reachable_of(payload: Mapping[str, Any], frame: Mapping[str, Any]) -> list[str]:
    """`reachable` for a payload read outside a run (the roster, the run
    context): nothing it asks depends on a rule's check status, since an
    unconditional `never` holds whether or not the rule is in effect."""
    return reachable(
        context_from(payload=payload, frame=frame, statuses={}, agent_threshold_eur=None)
    )


def usage_limits(
    ctx: GuardrailContext,
    *,
    connection: str | None,
    tool: str,
    tier: RiskTier,
    right: str,
    config: Mapping[str, Any] | None = None,
    arguments: Mapping[str, Any] = _NO_ARGUMENTS,
) -> tuple[UsageLimit, ...]:
    """The usage limits a call of `tool` counts against: the rules' and, as a
    floor, a closed admin frame's. Two limits on the same tools and window
    share one counter (the tighter `max`). With the connection's `config`, a
    call that stands for several counts as often (`bulk_calls.counted_limits`)."""
    if connection is None:
        return ()
    admin = _admin_policies(ctx)

    def _on(name: str) -> tuple[UsageLimit, ...]:
        own = limits_for(ctx.rules, connection=connection, tool=name, kinds=kinds_of(tier, right))
        floor = pdp.usage_limits_for(admin.get(connection), name) if admin is not None else ()
        return tuple(lim for lim in pdp.merge_limits(own, floor) if lim.covers(name))

    return counted_limits(_on, config=config, tool=tool, arguments=arguments)


def basic_posture(
    basic: BasicSetting, tier: str, *, always_ask_writes: bool = False
) -> Literal["allow", "ask"]:
    """The gate's posture for a call no rule decides (a control tool):
    `allow` where the basic setting lets the tier run on its own.
    `always_ask_writes`: every non-read tier asks (the Copilot's direct
    access, §1: every write approved individually)."""
    if tier == "read":
        return "allow"
    if always_ask_writes:
        return "ask"
    for known in _CHANGE_TIERS:
        if tier == known:
            return "allow" if basic_state(basic, known) == "auto" else "ask"
    return "ask"

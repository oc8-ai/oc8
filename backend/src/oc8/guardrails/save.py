"""The one way an agent's rules are written, and the rules a new agent
starts from.

`save_guardrails` is shared by `PUT /agents/{id}/guardrails` and the
Copilot (`copilot.capabilities`): the strict parse rule by rule
(`validate.parse_for_save`), the checks against the agent
(`validate.validate_for_agent`), the write to the working copy, a status
row per rule version (`status.upsert_statuses`), the audit event
`agent.guardrails.updated` and the background check
(`status.schedule_refresh`, after the save commits). Whoever calls it has
already decided that the caller may edit the agent.

`starting_rules` is what a new agent starts from: its department's
settings, converted exactly as migration 0164 converted every existing
agent's (`legacy.rules_from_legacy`), plus a `never` for every connection
the department switched off -- so a new agent is never looser than its
colleagues. The hire route and the Copilot's `agent.create` both use it;
a template hire through `start_template_rules`.

`copy_rules` is what a copy of another agent starts from
(`agents.hire_copy`): the same floor, plus the source's own published rules
and own actions as far as they still fit the copy (`plan_copy_rules`).
"""

from __future__ import annotations

import hashlib
import uuid
from collections.abc import Mapping
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m
from oc8.audit import append_event
from oc8.auth import Principal
from oc8.authz.pdp import ToolPolicy
from oc8.guardrails.catalog import ConnectionActions, action_catalog, admin_rule_ids
from oc8.guardrails.legacy import guardrails_json, rules_from_legacy
from oc8.guardrails.model import (
    GuardrailRule,
    GuardrailSet,
    OwnAction,
    RuleScope,
    own_action_problems,
    parse_guardrails,
    rule_hash,
)
from oc8.guardrails.runtime import assigned_policies
from oc8.guardrails.status import schedule_refresh, upsert_statuses
from oc8.guardrails.validate import (
    RuleRefused,
    check_against,
    parse_for_save,
    validate_for_agent,
)
from oc8.models.core import DEPARTMENT_KIND_PERSONAL


def rule_changes(before: GuardrailSet, after: GuardrailSet) -> dict[str, list[str]]:
    """The rule ids a save added, removed and changed, for the audit."""
    old = {r.id: r.model_dump(mode="json") for r in before.rules}
    new = {r.id: r.model_dump(mode="json") for r in after.rules}
    return {
        "added": sorted(set(new) - set(old)),
        "removed": sorted(set(old) - set(new)),
        "changed": sorted(k for k in set(old) & set(new) if old[k] != new[k]),
    }


async def save_guardrails(
    db: AsyncSession,
    agent: m.Agent,
    raw: Any,
    *,
    actor_type: str,
    actor_id: uuid.UUID | None,
    by: str,
    principal: Principal | None,
    via: str | None = None,
) -> GuardrailSet:
    """Validate `raw` (the stored, snake_case form) against `agent` and save
    it to the working copy; see the module docstring. Raises
    `validate.RuleRefused` and writes nothing then. `via` names the path
    when it is not the agent's page ("copilot")."""
    before = parse_guardrails(agent.guardrails or None, strict=False)
    gs = parse_for_save(raw, stored=before)
    await validate_for_agent(db, agent, gs)
    agent.guardrails = guardrails_json(gs)
    connections = sorted({r.scope.connection for r in gs.rules if r.scope.connection})
    catalog = await action_catalog(db, tenant_id=agent.tenant_id, connections=connections)
    await upsert_statuses(db, agent=agent, gs=gs, catalog=catalog, member_id=actor_id)
    resource: dict[str, Any] = {
        "agent_id": str(agent.id),
        "basic": {"before": before.basic, "after": gs.basic},
        **rule_changes(before, gs),
        "by": by,
    }
    if via is not None:
        resource["via"] = via
    await append_event(
        db,
        tenant_id=agent.tenant_id,
        actor_type=actor_type,
        actor_id=actor_id,
        category="authz",
        action="agent.guardrails.updated",
        resource=resource,
        principal=principal,
    )
    schedule_refresh(agent.tenant_id, agent.id, db=db)
    return gs


def department_off(frame: Mapping[str, Any], converted: GuardrailSet) -> list[GuardrailRule]:
    """A `never` rule for every connection the department switched off that
    the conversion has none for: off stays off for every agent of it."""
    have = {
        rule.scope.connection
        for rule in converted.rules
        if rule.state == "never" and rule.scope.tool is None and rule.scope.kind is None
    }
    out: list[GuardrailRule] = []
    raw_tools = frame.get("tools")
    tools: Mapping[str, Any] = raw_tools if isinstance(raw_tools, Mapping) else {}
    for key, raw in sorted(tools.items()):
        if key in have or ToolPolicy.from_json(raw if isinstance(raw, dict) else None).enabled:
            continue
        seed = f"{key}|||off"
        out.append(
            GuardrailRule(
                id="m-" + hashlib.sha1(seed.encode()).hexdigest()[:12],
                scope=RuleScope(connection=key),
                state="never",
                accepted=True,
                origin="migrated",
            )
        )
    return out


def starting_rules(
    frame: Mapping[str, Any],
    *,
    narrowing_tools: Mapping[str, Any],
    agent_threshold_eur: Any,
    personal: bool,
    definition: Mapping[str, Any] | None = None,
) -> GuardrailSet:
    """The rules a new agent starts from (module docstring): `frame` its
    department's, `narrowing_tools` the tools of the narrowing it is hired
    with, `personal` whether the department is a personal one. `definition`
    only for a fixture still written in the old `autonomy`/`b5_grants`
    words (the eval suites): its basic setting is mapped from them as
    migration 0164 maps them; a hire has none and starts at the default."""
    converted = rules_from_legacy(
        frame=frame,
        narrowing={"tools": dict(narrowing_tools)},
        definition=dict(definition or {}),
        agent_threshold_eur=agent_threshold_eur,
        admin_frame=personal,
    )
    return converted.model_copy(
        update={"rules": converted.rules + department_off(frame, converted)}
    )


def seed_statuses(db: AsyncSession, agent: m.Agent, converted: GuardrailSet) -> None:
    """Status rows for `converted`'s rules: exactly the old settings, so
    checked as such (as 0164 marks them). The caller flushes."""
    for rule in converted.rules:
        db.add(
            m.AgentGuardrailRuleStatus(
                tenant_id=agent.tenant_id,
                agent_id=agent.id,
                rule_id=rule.id,
                rule_hash=rule_hash(rule),
                check="checkable",
                detail={"converted": "hire"},
            )
        )


async def start_template_rules(db: AsyncSession, agent: m.Agent, dept: m.Department) -> None:
    """The rules of an agent a template hires (`capas.service`, the
    personal-template hire included), written onto `agent` before its v1 is
    published: its department's settings and the template's narrowing,
    converted as `POST /agents` converts a hire (`starting_rules`), with a
    status row each. The template's narrowing is left as it is: its limits
    are now also rules, and at the assignment layer they only ever hold
    more back (`runtime.assigned_policies`). Never an empty set: an agent
    without rules would read the live department frame instead
    (`legacy.guardrails_of`). `agent` is flushed (it needs its id)."""
    frame = dict(dept.frame or {})
    narrowing = dict(agent.narrowing) if isinstance(agent.narrowing, dict) else {}
    raw = narrowing.get("tools")
    raw_tools: dict[str, Any] = dict(raw) if isinstance(raw, dict) else {}
    converted = starting_rules(
        frame,
        narrowing_tools=raw_tools,
        agent_threshold_eur=None,
        personal=dept.kind == DEPARTMENT_KIND_PERSONAL,
    )
    agent.guardrails = guardrails_json(converted)
    seed_statuses(db, agent, converted)
    await db.flush()


#: The origins of a source's rules a copy carries: what a person (or the
#: Copilot, an approval card, or a suggestion the person accepted, for them)
#: decided for that agent. `migrated` rules are the source department's
#: settings, which the copy's own floor replaces.
_COPIED_ORIGINS: frozenset[str] = frozenset({"user", "copilot", "approval_card", "learned"})


def _runs_owner_risk(rule: GuardrailRule, actions: Mapping[str, ConnectionActions]) -> bool:
    """Whether `rule` would let a delete or irreversible action run on its
    own: it says `auto` (as its state or a condition's `then`) and is
    acknowledged, scoped to deletes, or on a tool the catalog tiers
    destructive or irreversible."""
    lets_run = rule.state == "auto" or any(c.then == "auto" for c in rule.conditions)
    if not lets_run:
        return False
    if rule.risk_acknowledged or rule.scope.kind == "delete":
        return True
    conn = actions.get(rule.scope.connection or "")
    if conn is None or rule.scope.tool is None:
        return False
    entry = next((a for a in conn.actions if a.tool == rule.scope.tool), None)
    return entry is not None and entry.tier in ("destructive", "irreversible")


def _ask_instead(rule: GuardrailRule) -> GuardrailRule:
    """`rule` with every `auto` lowered to approval ("ask")."""
    return rule.model_copy(
        update={
            "state": "approval" if rule.state == "auto" else rule.state,
            "conditions": [
                c.model_copy(update={"then": "approval"}) if c.then == "auto" else c
                for c in rule.conditions
            ],
        }
    )


async def plan_copy_rules(
    db: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    dept: m.Department,
    narrowing: Mapping[str, Any],
    source_rules: GuardrailSet,
) -> tuple[GuardrailSet, GuardrailSet, int]:
    """The rules a copy of an agent starts with in `dept`, hired with
    `narrowing` (already fitted to `dept`'s frame), and how many of the
    source's own rules it leaves out. Writes nothing. Returns (all rules,
    the floor among them, dropped).

    1. The floor: `starting_rules` for `dept` -- its settings and its "off"
       connections stay, as for every hire.
    2. The source's basic setting.
    3. The source's rules a person decided (`_COPIED_ORIGINS`); never its
       `migrated` ones (its department's, not the copy's).
    4. Only those on a connection the copy still has (or on none). The
       source's own actions come along on the same terms, each checked as
       a save checks one; a rule on an own action the copy does not carry
       is left out (a save would refuse it, `unknown_own_action`), never
       kept dangling. Check paths travel as they are: they name the
       connection and its tools, no login. The source's check statuses
       never do: a copied record rule starts untested (`copy_rules`).
    5. A rule that let a delete or irreversible action run on its own asks
       instead, and its acknowledged risk is cleared: that was the source
       owner's acknowledgment, not the hirer's.
    6. Each one checked as a save would check it (`validate.check_against`,
       against the floor as stored); a refused one is left out."""
    frame = dict(dept.frame or {})
    raw_tools = narrowing.get("tools")
    floor = starting_rules(
        frame,
        narrowing_tools=dict(raw_tools) if isinstance(raw_tools, Mapping) else {},
        agent_threshold_eur=None,
        personal=dept.kind == DEPARTMENT_KIND_PERSONAL,
    )
    assigned = {k for k, p in assigned_policies(frame, dict(narrowing)).items() if p.enabled}
    taken = [r for r in source_rules.rules if r.origin in _COPIED_ORIGINS]
    dropped = 0
    candidates: list[GuardrailRule] = []
    for rule in taken:
        if rule.scope.connection is not None and rule.scope.connection not in assigned:
            dropped += 1
            continue
        candidates.append(rule)
    named = sorted(
        {r.scope.connection for r in candidates if r.scope.connection}
        | {a.connection for a in source_rules.own_actions if a.connection in assigned}
    )
    catalog = await action_catalog(db, tenant_id=tenant_id, connections=named)
    by_conn = {c.connection: c for c in catalog}
    locked_ids = admin_rule_ids(floor, frame)
    locked = {r.id: rule_hash(r) for r in floor.rules if r.id in locked_ids}
    unchanged = frozenset((r.id, rule_hash(r)) for r in floor.rules)
    own: list[OwnAction] = []
    for action in source_rules.own_actions:
        try:
            check_against(
                floor.model_copy(update={"own_actions": [action]}),
                assigned=assigned,
                catalog=catalog,
                locked=locked,
                unchanged=unchanged,
            )
        except RuleRefused:
            continue
        own.append(action)
    with_own = floor.model_copy(update={"own_actions": own})
    ids = {r.id for r in floor.rules}
    kept: list[GuardrailRule] = []
    for rule in candidates:
        if rule.id in ids or own_action_problems(with_own.model_copy(update={"rules": [rule]})):
            dropped += 1
            continue
        if _runs_owner_risk(rule, by_conn):
            rule = _ask_instead(rule)
        rule = rule.model_copy(update={"risk_acknowledged": False})
        try:
            check_against(
                with_own.model_copy(update={"rules": [*floor.rules, rule]}),
                assigned=assigned,
                catalog=catalog,
                locked=locked,
                unchanged=unchanged,
            )
        except RuleRefused:
            dropped += 1
            continue
        ids.add(rule.id)
        kept.append(rule)
    # Only the own actions a kept rule is on: one without a rule decides nothing.
    used = {r.scope.own_action for r in kept if r.scope.own_action is not None}
    gs = GuardrailSet(
        basic=source_rules.basic,
        rules=[*floor.rules, *kept],
        own_actions=[a for a in own if a.id in used],
    )
    return gs, floor, dropped


async def copy_rules(
    db: AsyncSession,
    agent: m.Agent,
    dept: m.Department,
    *,
    source_rules: GuardrailSet,
    member_id: uuid.UUID | None,
) -> int:
    """The rules of a copy of another agent (`agents.hire_copy`), written
    onto `agent` before its v1 is published, in place of
    `start_template_rules`: `plan_copy_rules`, checked once more as a save
    would check it -- the strict parse with its own actions
    (`validate.parse_for_save`; every rule counts as stored, since a copy
    carries the source's `approval_card` rules as they are) and against the
    agent (`validate_for_agent`); should either refuse, the copy keeps only
    the floor and every source rule counts as left out.
    The floor's rules get their status rows as a template hire's do
    (`seed_statuses`), the copied ones as a save's by `member_id`,
    who hires (`upsert_statuses`), and the background check runs once the
    hire commits. Returns how many of
    the source's rules were left out. `agent` is flushed."""
    narrowing = dict(agent.narrowing) if isinstance(agent.narrowing, dict) else {}
    gs, floor, dropped = await plan_copy_rules(
        db,
        tenant_id=agent.tenant_id,
        dept=dept,
        narrowing=narrowing,
        source_rules=source_rules,
    )
    agent.guardrails = guardrails_json(floor)
    try:
        gs = parse_for_save(guardrails_json(gs), stored=gs)
        await validate_for_agent(db, agent, gs)
    except RuleRefused:
        dropped += len(gs.rules) - len(floor.rules)
        gs = floor.model_copy(update={"basic": source_rules.basic})
    agent.guardrails = guardrails_json(gs)
    seed_statuses(db, agent, floor)
    await db.flush()
    copied = gs.model_copy(update={"rules": gs.rules[len(floor.rules) :]})
    if copied.rules:
        connections = sorted({r.scope.connection for r in copied.rules if r.scope.connection})
        catalog = await action_catalog(db, tenant_id=agent.tenant_id, connections=connections)
        await upsert_statuses(db, agent=agent, gs=copied, catalog=catalog, member_id=member_id)
        schedule_refresh(agent.tenant_id, agent.id, db=db)
    await db.flush()
    return dropped

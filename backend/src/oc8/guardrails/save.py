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
from oc8.guardrails.catalog import action_catalog
from oc8.guardrails.legacy import guardrails_json, rules_from_legacy
from oc8.guardrails.model import GuardrailRule, GuardrailSet, RuleScope, parse_guardrails, rule_hash
from oc8.guardrails.status import schedule_refresh, upsert_statuses
from oc8.guardrails.validate import parse_for_save, validate_for_agent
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
    await upsert_statuses(db, agent=agent, gs=gs, catalog=catalog)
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

"""Check statuses of an agent's rules (`agent_guardrail_rule_status`).

`check_rule` is a stub until the real check lands (Task 8): a rule without
conditions or a limit is `checkable`, one with either is `pending`, and a
Stage 2 slot is `uncheckable`. A pending rule counts strictly
(`evaluate.in_effect`), so the stub never lets anything run unasked that
the real check might not.

`upsert_statuses` writes a row for every rule version a save introduces.
`took_effect` runs at publish: every accepted rule of the published
version whose status is `checkable` and has not taken effect before gets
its `effective_since` and an `agent.guardrail_rule.took_effect` audit event.
`schedule_refresh` will re-check pending rules in the background (Task 8);
here it does nothing.
"""

from __future__ import annotations

import datetime as dt
import uuid
from collections.abc import Mapping, Sequence
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m
from oc8.audit import append_event
from oc8.guardrails.catalog import ConnectionActions
from oc8.guardrails.model import (
    GuardrailRule,
    GuardrailSet,
    RuleStatus,
    parse_guardrails,
    rule_hash,
)


def check_rule(rule: GuardrailRule, catalog: Sequence[ConnectionActions]) -> RuleStatus:
    """The stub check; see the module docstring."""
    del catalog
    digest = rule_hash(rule)
    if rule.scope.own_action is not None or any(
        c.field.check_path is not None for c in rule.conditions
    ):
        return RuleStatus(digest, "uncheckable", {"reason": "stage_not_available"})
    if rule.conditions or rule.limit is not None:
        return RuleStatus(digest, "pending", {})
    return RuleStatus(digest, "checkable", {})


async def stored_statuses(
    db: AsyncSession, *, agent_id: uuid.UUID
) -> dict[tuple[str, str], m.AgentGuardrailRuleStatus]:
    """Every status row of the agent, by (rule id, rule hash)."""
    rows = (
        await db.execute(
            select(m.AgentGuardrailRuleStatus).where(
                m.AgentGuardrailRuleStatus.agent_id == agent_id
            )
        )
    ).scalars()
    return {(row.rule_id, row.rule_hash): row for row in rows}


async def upsert_statuses(
    db: AsyncSession,
    *,
    agent: m.Agent,
    gs: GuardrailSet,
    catalog: Sequence[ConnectionActions],
) -> None:
    """A status row for each rule version of `gs` that has none yet. A row
    that exists keeps its verdict: the hash pins what was checked."""
    known = await stored_statuses(db, agent_id=agent.id)
    for rule in gs.rules:
        status = check_rule(rule, catalog)
        if (rule.id, status.rule_hash) in known:
            continue
        db.add(
            m.AgentGuardrailRuleStatus(
                tenant_id=agent.tenant_id,
                agent_id=agent.id,
                rule_id=rule.id,
                rule_hash=status.rule_hash,
                check=status.check,
                detail=dict(status.detail),
            )
        )
    await db.flush()


def schedule_refresh(tenant_id: uuid.UUID, agent_id: uuid.UUID) -> None:
    """Re-check the agent's pending rules in the background (Task 8)."""
    del tenant_id, agent_id


async def took_effect(
    db: AsyncSession, agent: m.Agent, payload: Mapping[str, Any], *, by: uuid.UUID | None
) -> list[str]:
    """Mark and audit the rules that take effect with `payload` (the version
    just published); see the module docstring. Returns their ids."""
    stored = payload.get("guardrails")
    if not stored:
        return []
    gs = parse_guardrails(stored, strict=False)
    known = await stored_statuses(db, agent_id=agent.id)
    now = dt.datetime.now(dt.UTC)
    started: list[str] = []
    for rule in gs.rules:
        row = known.get((rule.id, rule_hash(rule)))
        if not rule.accepted or row is None or row.check != "checkable":
            continue
        if row.effective_since is not None:
            continue
        row.effective_since = now
        started.append(rule.id)
        await append_event(
            db,
            tenant_id=agent.tenant_id,
            actor_type="operator",
            actor_id=by,
            category="authz",
            action="agent.guardrail_rule.took_effect",
            resource={"agent_id": str(agent.id), "rule_id": rule.id, "rule_hash": row.rule_hash},
        )
    await db.flush()
    return started

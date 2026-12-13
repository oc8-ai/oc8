""" "Immer erlauben" with an approval decision, shared by the approvals inbox
and the chat's direct-access door.

Whoever may edit the agent (`api.deps.authorize_agent_write`) and asks for it
(`asRule`, which only the inbox pane sends, when it shows the rule wording)
gets one of the agent's rules (`guardrails.card_rule`), published when they
may also publish (`agent_version:publish` for its department) and nothing
else waits in the working copy. Every other request -- the chat's door
included -- gets today's personal standing approval
(`approvals.allow_rules`), on the person's own card only. Asked before the
decision: a refusal must not leave a decision behind.
"""

from __future__ import annotations

import uuid
from collections.abc import Awaitable, Sequence
from dataclasses import dataclass

from fastapi import HTTPException, Request, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m
from oc8.api.deps import agent_write_allowed, authorize_agent_write, authorize_in_department
from oc8.approvals.allow_rules import create_rule_from_approval, rule_eligible
from oc8.authz.authority import authority_for_principal
from oc8.authz.permissions import AGENT_VERSION_PUBLISH
from oc8.authz.scope import HumanActor
from oc8.guardrails.card_rule import (
    card_action,
    card_rule_possible,
    rule_from_approval,
    rule_offered,
    rule_published,
)

#: What the two checks below raise for "you may not" (never shown).
_REFUSED = HTTPException(status.HTTP_404_NOT_FOUND)


@dataclass(frozen=True)
class AlwaysAllow:
    #: The agent's rule (True) or the person's own standing approval.
    as_rule: bool
    may_publish: bool = False


async def _passes(check: Awaitable[None]) -> bool:
    try:
        await check
    except HTTPException as exc:
        if exc.status_code in (status.HTTP_403_FORBIDDEN, status.HTTP_404_NOT_FOUND):
            return False
        raise
    return True


def _token_role(actor: HumanActor) -> str | None:
    return actor.principal.role or None


async def may_publish_agent(
    request: Request, db: AsyncSession, actor: HumanActor, agent: m.Agent
) -> bool:
    """Whether `actor` may publish the agent's version: `agent_version:
    publish` for its department. A change they may make but not publish
    waits in the working copy."""
    return await _passes(
        authorize_in_department(
            request,
            db,
            actor.principal,
            AGENT_VERSION_PUBLISH,
            agent.department_id,
            not_found=_REFUSED,
            scope=actor.scope,
        )
    )


async def writable_agents(
    request: Request, db: AsyncSession, actor: HumanActor, agent_ids: set[uuid.UUID]
) -> set[uuid.UUID]:
    """The agents among `agent_ids` that `actor` may edit (`agent_write_
    allowed`, as `authorize_agent_write` decides it), in one read."""
    if not agent_ids:
        return set()
    authority = await authority_for_principal(request, db, actor.principal)
    found = (
        await db.execute(
            select(m.Agent.id, m.Agent.department_id, m.Department.kind)
            .join(m.Department, m.Department.id == m.Agent.department_id)
            .where(m.Agent.id.in_(agent_ids))
        )
    ).all()
    return {
        agent_id
        for agent_id, department_id, kind in found
        if agent_write_allowed(
            kind=kind or "", department_id=department_id, scope=actor.scope, authority=authority
        )
    }


async def plan_always_allow(
    request: Request,
    db: AsyncSession,
    actor: HumanActor,
    approval: m.ApprovalRequest,
    *,
    as_rule: bool,
) -> AlwaysAllow | None:
    """What "Immer erlauben" makes of this card for `actor`; None when it
    makes nothing (the routes answer 400). An agent rule only when the
    client asked for one (`as_rule`, the request's `asRule`): every other
    client keeps the personal "for me" approval."""
    if as_rule and rule_offered(approval) and approval.agent_id is not None:
        agent = await db.get(m.Agent, approval.agent_id)
        if (
            agent is not None
            and await _passes(
                authorize_agent_write(request, db, actor, agent.department_id, not_found=_REFUSED)
            )
            and await card_rule_possible(
                db, approval=approval, member_id=actor.member.id, token_role=_token_role(actor)
            )
        ):
            may_publish = await may_publish_agent(request, db, actor, agent)
            return AlwaysAllow(as_rule=True, may_publish=may_publish)
    if rule_eligible(approval):
        return AlwaysAllow(as_rule=False)
    return None


async def apply_always_allow(
    db: AsyncSession, actor: HumanActor, approval: m.ApprovalRequest, plan: AlwaysAllow
) -> bool | None:
    """Make it, in the decision's transaction, once the card is approved.
    Returns `rulePending` for an agent rule, None for a personal one. Raises
    `NotEligible`."""
    if not plan.as_rule:
        await create_rule_from_approval(db, approval=approval, member_id=actor.member.id)
        return None
    rule = await rule_from_approval(
        db,
        approval=approval,
        member_id=actor.member.id,
        token_role=_token_role(actor),
        may_publish=plan.may_publish,
    )
    assert approval.agent_id is not None  # rule_offered
    return not await rule_published(db, approval.agent_id, rule)


async def rule_offers(
    request: Request,
    db: AsyncSession,
    actor: HumanActor,
    rows: Sequence[m.ApprovalRequest],
) -> set[uuid.UUID]:
    """The pending cards among `rows` on which "Immer erlauben" adds an agent
    rule for `actor` (`ApprovalDTO.always_allow_as_rule`)."""
    offered = [a for a in rows if a.status == "pending" and rule_offered(a)]
    agent_ids = {a.agent_id for a in offered if a.agent_id is not None}
    writable = await writable_agents(request, db, actor, agent_ids)
    if not writable:
        return set()
    # Once per agent and action, not per card: a queue holds many alike.
    possible: dict[tuple[uuid.UUID | None, tuple[str, str] | None], bool] = {}
    out: set[uuid.UUID] = set()
    for approval in offered:
        if approval.agent_id not in writable:
            continue
        key = (approval.agent_id, card_action(approval))
        if key not in possible:
            possible[key] = await card_rule_possible(
                db, approval=approval, member_id=actor.member.id, token_role=_token_role(actor)
            )
        if possible[key]:
            out.add(approval.id)
    return out

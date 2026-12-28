"""Which agents a watch of a member's may start: those they may start themselves and may set
a trigger of, as at `api.v1.triggers`, as long as they may look at the map. It goes on while
they are away and with the rights of the agent, so the right to start it once by hand is not
enough."""

from __future__ import annotations

import uuid
from collections.abc import Collection
from dataclasses import dataclass
from typing import Literal

from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m
from oc8.agents.pause import is_paused
from oc8.agents.repo import RunReach, agent_runnable_in, start_reach
from oc8.authz.authority import Authority, authority_for_member
from oc8.authz.permissions import MANAGE, TRIGGER, VIEW, WORLD, perm
from oc8.authz.scope import DepartmentScope, holds_in_department, scope_for_member
from oc8.modelrouter.subscription_guard import models_on_subscription

#: `only_by_hand`: its model may serve only what a person starts
#: (`modelrouter.subscription_guard`).
Rests = Literal["not_allowed", "only_by_hand", "paused"]


@dataclass(frozen=True, slots=True)
class Starter:
    """What somebody may, by the role they have here: what a token said when they were signed
    in last is not good enough to start an agent."""

    authority: Authority
    scope: DepartmentScope
    #: Without the personal agents of others, whoever asks.
    reach: RunReach
    #: The models that may serve only what a person starts.
    by_hand: Collection[uuid.UUID]

    def why_not(self, agent: m.Agent) -> Rests | None:
        """None: a watch of theirs may start it now."""
        may = (
            not agent.is_tenant_assistant
            and perm(WORLD, VIEW) in self.authority.tenant_wide
            and agent_runnable_in(self.reach, agent)
            and holds_in_department(
                self.authority, self.scope, perm(TRIGGER, MANAGE), agent.department_id
            )
        )
        if not may:
            return "not_allowed"
        if agent.model_config_id in self.by_hand:
            return "only_by_hand"
        return "paused" if is_paused(agent) else None


async def starter(db: AsyncSession, member_id: uuid.UUID) -> Starter | None:
    """None: there is no such member any more."""
    member = await db.get(m.OrgMember, member_id)
    if member is None or member.deleted_at is not None:
        return None
    authority = await authority_for_member(db, member)
    scope = await scope_for_member(db, member)
    reach = await start_reach(db, authority=authority, scope=scope)
    return Starter(authority, scope, reach, await models_on_subscription(db))


async def why_not(db: AsyncSession, member_id: uuid.UUID, agent: m.Agent) -> Rests | None:
    who = await starter(db, member_id)
    return who.why_not(agent) if who is not None else "not_allowed"


__all__ = ["Rests", "Starter", "starter", "why_not"]

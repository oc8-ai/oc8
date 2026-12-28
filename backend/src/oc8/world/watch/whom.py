"""Which agents a watch of a member's may start: those they may start themselves and may set
a trigger of, as at `api.v1.triggers`, as long as they may look at the map. It goes on while
they are away and with the rights of the agent, so the right to start it once by hand is not
enough.

And as whom the map is asked then (`sight_of`, `sight_of_run`). An agent has what is released
to its department, which for somebody's personal agent is nothing: it has what its owner has,
as far as it may use the systems, and never by their own login. That is so for the work of
their own watches alone, and for nothing in it but the map: the run is nobody's request."""

from __future__ import annotations

import uuid
from collections.abc import Collection
from dataclasses import dataclass
from typing import Literal

from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m
from oc8.agents.pause import is_paused
from oc8.agents.repo import RunReach, agent_runnable_in, start_reach, visible_agent
from oc8.authz.authority import Authority, authority_for_member, tenant_wide_read
from oc8.authz.permissions import AGENT, MANAGE, TRIGGER, VIEW, WORLD, perm
from oc8.authz.scope import DepartmentScope, holds_in_department, scope_for_member
from oc8.data_rights.asker import AUTOMATIC, Asker
from oc8.ids import uuid_or_none
from oc8.modelrouter.subscription_guard import models_on_subscription
from oc8.models.core import DEPARTMENT_KIND_PERSONAL
from oc8.triggers.world import is_watch, start_key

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

    async def sees(self, db: AsyncSession, agent: m.Agent) -> bool:
        """Whether the list of the agents shows it to them, if need be among the archived."""
        found = await visible_agent(
            db,
            scope=self.scope,
            tenant_wide=tenant_wide_read(self.authority, perm(AGENT, VIEW)),
            agent_id=agent.id,
            include_archived=True,
        )
        return found is not None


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


async def sight_of(db: AsyncSession, maker_id: uuid.UUID | None, agent: m.Agent) -> Asker:
    """As whom the map is asked for what a watch of `maker_id` has `agent` do."""
    team = await db.get(m.Department, agent.department_id, populate_existing=True)
    if (
        maker_id is None
        or team is None
        or team.kind != DEPARTMENT_KIND_PERSONAL
        or team.owner_member_id != maker_id
    ):
        return AUTOMATIC
    return Asker("person", maker_id)


async def sight_of_run(db: AsyncSession, run: m.AgentRun, agent: m.Agent, asker: Asker) -> Asker:
    """As whom `run` asks the map, which answers to `asker`: only for the run that the watch
    itself started, as long as its maker may have the agent started. Not for one it hands
    work on to, nor once somebody else wrote into it."""
    trigger_id = uuid_or_none((run.context or {}).get("trigger_id"))
    if asker != AUTOMATIC or run.source != "event" or trigger_id is None:
        return asker
    if not (run.idempotency_key or "").startswith(start_key(trigger_id, "")):
        return asker
    trigger = await db.get(m.Trigger, trigger_id, populate_existing=True)
    now = await db.get(m.Agent, run.agent_id, populate_existing=True)
    if trigger is None or now is None or not is_watch(trigger) or trigger.agent_id != now.id:
        return asker
    maker_id = trigger.created_by_member_id
    sees = await sight_of(db, maker_id, now)
    if maker_id is None or sees == AUTOMATIC:
        return asker
    return sees if await why_not(db, maker_id, now) != "not_allowed" else asker


__all__ = ["Rests", "Starter", "sight_of", "sight_of_run", "starter", "why_not"]

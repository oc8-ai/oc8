"""The names a flow trigger shows, by what its reader may see.

A finished-event's source agent is named only within the reader's
`run:view` reach (as saving the trigger judges its creator), a source flow
only when the reader may see it (`may_view_flow`: `flow:view` tenant-wide,
or a seat in the flow's owning department), and a listening agent only when
the reader may see the agent. Anything else is None: the reader learns the trigger points
somewhere, never what is there. Shared by the flow editor's triggers
(`flow_triggers`) and the Copilot card (`copilot_solutions`)."""

from __future__ import annotations

import uuid
from dataclasses import dataclass

from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m
from oc8.agents.repo import RunReach, run_reach, run_reachable_agent, visible_agent
from oc8.authz.authority import Authority, tenant_wide_read
from oc8.authz.flow_access import flow_department, may_view_flow
from oc8.authz.permissions import AGENT, RUN, VIEW, perm
from oc8.authz.scope import DepartmentScope
from oc8.copilot.solutions import tenant_row
from oc8.ids import uuid_or_none


@dataclass(frozen=True)
class TriggerNames:
    """One reader's view of trigger sources and listeners. Without an
    authority (`for_reader(authority=None)`) it names nothing."""

    db: AsyncSession
    tenant_id: uuid.UUID
    scope: DepartmentScope | None
    authority: Authority | None
    reach: RunReach | None

    @classmethod
    async def for_reader(
        cls,
        db: AsyncSession,
        *,
        tenant_id: uuid.UUID,
        scope: DepartmentScope | None,
        authority: Authority | None,
    ) -> TriggerNames:
        reach = (
            await run_reach(db, authority=authority, scope=scope, permission=perm(RUN, VIEW))
            if authority is not None and scope is not None
            else None
        )
        return cls(db, tenant_id, scope, authority, reach)

    async def source_agent(self, ref: object) -> str | None:
        """A source agent's name, only within the reader's `run:view` reach."""
        agent_id = uuid_or_none(ref)
        if agent_id is None or self.reach is None:
            return None
        row = await run_reachable_agent(
            self.db, reach=self.reach, tenant_id=self.tenant_id, agent_id=agent_id
        )
        return row.name if row is not None else None

    async def listener(self, ref: object) -> str | None:
        """A listening agent's name, only when the reader may see the agent."""
        agent_id = uuid_or_none(ref)
        if agent_id is None or self.authority is None or self.scope is None:
            return None
        row = await visible_agent(
            self.db,
            scope=self.scope,
            tenant_wide=tenant_wide_read(self.authority, perm(AGENT, VIEW)),
            agent_id=agent_id,
            include_archived=True,
        )
        return row.name if row is not None else None

    async def flow(self, ref: object) -> str | None:
        """A source flow's name, only when the reader may see the flow."""
        flow_id = uuid_or_none(ref)
        if flow_id is None or self.authority is None or self.scope is None:
            return None
        row = await tenant_row(self.db, m.Flow, flow_id, self.tenant_id)
        if row is None or not may_view_flow(
            self.authority, self.scope, await flow_department(self.db, row)
        ):
            return None
        return row.name

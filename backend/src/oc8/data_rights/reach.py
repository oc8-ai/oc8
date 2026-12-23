"""Who reaches which areas of a system, and through which agent, for the
administrators who release them.

Nothing here decides: the systems an agent works with come from the executor's
and the gateway's own steps, the login from the resolver, the verdict from
`decide.judge` on the releases the gates read. Only what is the same for every
cell is read once. No answer carries contents, a login's name, or an agent of
somebody else's personal department.
"""

from __future__ import annotations

import uuid
from collections.abc import Collection
from dataclasses import dataclass, field
from functools import cached_property

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m
from oc8.agents.repo import visible_agents
from oc8.agents.versioning import resolve_version
from oc8.authz.authority import authority_for_member, tenant_wide_read
from oc8.authz.permissions import AGENT, COPILOT_USE, VIEW, perm
from oc8.authz.scope import scope_for_member
from oc8.data_rights.areas import declared_areas, is_data_system
from oc8.data_rights.asker import UNIDENTIFIED, Asker
from oc8.data_rights.decide import judge, login_behind
from oc8.data_rights.releases import (
    ALL_AREAS,
    Released,
    agents_in_review,
    areas_by_department,
    areas_through_agents,
    system_of,
)
from oc8.departments.repo import member_departments
from oc8.models.core import DEPARTMENT_KIND_PERSONAL

#: The reasons an agent shows somebody more than their own departments and
#: login do.
_FURTHER = frozenset({"agent_released", "review"})


@dataclass(frozen=True)
class System:
    """A name data is released under, with every connection that has it."""

    key: str
    rows: tuple[m.McpConnection, ...]

    @cached_property
    def _systems(self) -> frozenset[tuple[str, str]]:
        return frozenset(system_of(row) for row in self.rows)

    @cached_property
    def shared(self) -> bool:
        """Several systems have the name, so no release under it applies."""
        return len(self._systems) > 1

    def releases_apply_to(self, conn: m.McpConnection) -> bool:
        """`releases.shares_name`, on the rows already read."""
        return not self._systems - {system_of(conn)}

    @cached_property
    def areas(self) -> list[str]:
        return list(dict.fromkeys(area for row in self.rows for area in declared_areas(row)))

    @cached_property
    def label(self) -> str:
        from oc8.connections.integrations import integration_for_connection

        found = None if self.shared else integration_for_connection(self.rows[0])
        return found.label if found is not None else self.key


@dataclass(frozen=True)
class AgentReach:
    agent: m.Agent
    #: Each area the person reaches through the agent, with the verdict's reason.
    areas: dict[str, str]
    #: Why the agent also answers with what no area lists; None: it does not.
    everything: str | None

    @property
    def further(self) -> bool:
        return not _FURTHER.isdisjoint({*self.areas.values(), self.everything})


@dataclass(frozen=True)
class SystemReach:
    system: System
    own_login: bool
    #: The person's departments each area is released to.
    departments: dict[str, list[m.Department]]
    agents: list[AgentReach] = field(default_factory=list)


async def data_systems(db: AsyncSession, tenant_id: uuid.UUID) -> dict[str, System]:
    """Every system of the organisation that holds data, by name: those with a
    connection in use, and an enabled one nobody used yet. Stores nothing."""
    from oc8.capas.materialise import tool_pack_row
    from oc8.connections.integrations import enabled_tool_pack_connection, installed_integrations
    from oc8.connections.tool_connection import not_retired

    rows: dict[str, list[m.McpConnection]] = {}
    for row in await db.scalars(
        select(m.McpConnection)
        .where(m.McpConnection.tenant_id == tenant_id, not_retired())
        .order_by(m.McpConnection.created_at, m.McpConnection.id)
    ):
        rows.setdefault(row.name, []).append(row)
    for installed in await installed_integrations(db):
        key = installed.integration.tool_key
        if key in rows or not installed.available:
            continue
        template = await enabled_tool_pack_connection(db, key)
        if template is not None:
            manifest, conn, _ = template
            rows[key] = [await tool_pack_row(db, tenant_id=tenant_id, manifest=manifest, conn=conn)]
    return {
        key: System(key, tuple(rows[key]))
        for key in sorted(rows)
        if any(is_data_system(row) for row in rows[key])
    }


async def askable_agents(
    db: AsyncSession, member: m.OrgMember, *, for_themselves: bool
) -> list[m.Agent]:
    """The agents the member may open a chat with (`chat.reach`), Oscar
    included. Those of a personal department only when the member looks at
    themselves: nobody else learns that there are any."""
    from oc8.chat.reach import reachable_chat_agent
    from oc8.copilot.privacy import oscar_agent_ids

    authority = await authority_for_member(db, member, token_role=member.last_token_role)
    scope = await scope_for_member(db, member, token_role=member.last_token_role)
    found, _ = await visible_agents(
        db, scope=scope, tenant_wide=tenant_wide_read(authority, perm(AGENT, VIEW))
    )
    if not for_themselves:
        personal = await _personal_departments(db, {agent.department_id for agent in found})
        found = [agent for agent in found if agent.department_id not in personal]
    if COPILOT_USE in authority.tenant_wide:
        for oscar in await db.scalars(oscar_agent_ids().where(m.Agent.deleted_at.is_(None))):
            row = await reachable_chat_agent(db, authority=authority, scope=scope, agent_id=oscar)
            if row is not None:
                found.append(row)
    return found


async def _personal_departments(
    db: AsyncSession, department_ids: Collection[uuid.UUID]
) -> frozenset[uuid.UUID]:
    return frozenset(
        await db.scalars(
            select(m.Department.id).where(
                m.Department.id.in_(department_ids),
                m.Department.kind == DEPARTMENT_KIND_PERSONAL,
            )
        )
    )


async def member_reach(
    db: AsyncSession, member: m.OrgMember, *, for_themselves: bool
) -> list[SystemReach]:
    """What the live `member` reaches in each system, and through which agent."""
    systems = await data_systems(db, member.tenant_id)
    teams = {team.id: team for team in await member_departments(db, member=member)}
    agents = await askable_agents(db, member, for_themselves=for_themselves)
    ids = [agent.id for agent in agents]
    by_team = await areas_by_department(db, tenant_id=member.tenant_id, department_ids=teams)
    by_agent = await areas_through_agents(
        db, tenant_id=member.tenant_id, agent_ids=ids, department_ids=teams
    )
    in_review = await agents_in_review(db, ids)
    asker = Asker("person", member.id)

    found: dict[str, SystemReach] = {}
    for key, system in systems.items():
        released_by = {
            area: [
                team
                for team_id, team in teams.items()
                if not system.shared and area in by_team.get((team_id, key), ())
            ]
            for area in system.areas
        }
        found[key] = SystemReach(system, await _has_own_login(db, system, member), released_by)

    for agent in agents:
        for conn, owner in await _logins(db, agent, systems, member):
            system = systems[conn.name]
            released = (
                Released(
                    frozenset(a for a, by in found[conn.name].departments.items() if by),
                    by_agent.get((agent.id, conn.name), frozenset()),
                )
                if system.releases_apply_to(conn)
                else Released()
            )

            def reason(
                placed: frozenset[str] | None,
                *,
                own: bool = owner == member.id,
                released: Released = released,
                review: bool = agent.id in in_review,
            ) -> str | None:
                verdict = judge(
                    asker,
                    placed,
                    own_account=own,
                    released=released.covers(placed),
                    in_review=review,
                )
                return verdict.reason if verdict.allowed else None

            declared = declared_areas(conn)
            areas = {a: why for a in declared if (why := reason(frozenset({a})))}
            # Without a mapping every call is of the one area.
            everything = reason(None) if declared != [ALL_AREAS] else None
            if areas or everything:
                found[conn.name].agents.append(AgentReach(agent, areas, everything))
    for entry in found.values():
        entry.agents.sort(key=lambda one: (one.agent.name.lower(), str(one.agent.id)))
    return list(found.values())


async def _has_own_login(db: AsyncSession, system: System, member: m.OrgMember) -> bool:
    """Whether calls the member asks for can run on a login of their own: one
    they connected, or the one the system's connection is pinned to."""
    from oc8.connections.access import ToolAccess
    from oc8.connections.integrations import integration_for_connection
    from oc8.connections.login import own_login

    for row in system.rows:
        integration = integration_for_connection(row)
        if integration is not None:
            if await own_login(db, integration, member.id) is not None:
                return True
        else:
            _, owner = await login_behind(db, row, ToolAccess("legacy", None, member.id))
            if owner == member.id:
                return True
    return False


async def _logins(
    db: AsyncSession, agent: m.Agent, systems: dict[str, System], person: m.OrgMember | None
) -> list[tuple[m.McpConnection, uuid.UUID | None]]:
    """The data systems a chat turn of `person` (None: of nobody identified)
    with the agent can call, each with the owner of the login it would run on
    (None: the organisation's). One for which no login resolves is left out:
    the call fails."""
    from oc8.connections.access import (
        ConnectionRequired,
        live_chat,
        resolve_direct_access,
        resolve_tool_access,
    )

    if agent.is_tenant_assistant:
        if person is None:
            return []
        conns = await _direct_connections(db, agent, systems, person)
    else:
        conns = await _connections(db, agent, systems)
    asker = Asker("person", person.id) if person is not None else UNIDENTIFIED
    run = live_chat(agent, person.id if person is not None else None)
    found: list[tuple[m.McpConnection, uuid.UUID | None]] = []
    for conn in conns:
        try:
            if agent.is_tenant_assistant and person is not None:
                access = await resolve_direct_access(db, member_id=person.id, conn=conn)
            else:
                access = await resolve_tool_access(db, run=run, agent=agent, conn=conn, asker=asker)
        except (ConnectionRequired, PermissionError):
            continue
        _, owner = await login_behind(db, conn, access)
        found.append((conn, owner))
    return found


async def shared_logins(
    db: AsyncSession, agent: m.Agent, systems: dict[str, System]
) -> list[m.McpConnection]:
    """The data systems the agent reaches for somebody without a login of
    their own: with the organisation's, or the one it is bound to."""
    return [conn for conn, _ in await _logins(db, agent, systems, None)]


async def _connections(
    db: AsyncSession, agent: m.Agent, systems: dict[str, System]
) -> list[m.McpConnection]:
    """The connections to data systems a run of the agent gets, one per name:
    the executor's choice, or else its department's own, then the integrations
    its policy names (`mcp_gateway._connections`)."""
    from oc8.connections.integrations import integration_for_connection
    from oc8.connections.tool_connection import tool_connections
    from oc8.connections.usable import department_connections
    from oc8.guardrails.runtime import reachable_of
    from oc8.runtime.executor import _resolve_mcp_connection

    if agent.status == "pending_approval":
        return []  # its runs fail until it is hired
    department = await db.get(m.Department, agent.department_id)
    if department is None:
        return []
    published = await resolve_version(db, None, agent)
    reachable = [key for key in reachable_of(published, department.frame or {}) if key in systems]
    if not reachable:
        return []
    choice = await _resolve_mcp_connection(
        db, agent=agent, run_context={}, narrowing=published["narrowing"] or {}
    )
    if choice.error is not None:
        return []  # its runs fail
    if choice.pinned:
        first = choice.connections or ((choice.connection,) if choice.connection else ())
    else:
        first = tuple(await db.scalars(department_connections(department.id)))
    found: dict[str, m.McpConnection] = {}
    for conn in first:
        found.setdefault(conn.name, conn)
    missing = [key for key in reachable if key not in found]
    rows = {
        conn.name: conn
        for conn in await tool_connections(
            db, names=missing, department_id=agent.department_id, connected_only=False
        )
    }
    for key in missing:
        # Without a row for this department: the one a run would make.
        row = rows.get(key) or await _unused(db, agent.tenant_id, systems[key])
        if row is not None and integration_for_connection(row) is not None:
            found[key] = row
    return [found[key] for key in reachable if key in found and is_data_system(found[key])]


async def _unused(db: AsyncSession, tenant_id: uuid.UUID, system: System) -> m.McpConnection | None:
    from oc8.capas.materialise import tool_pack_row
    from oc8.connections.integrations import enabled_tool_pack_connection

    template = await enabled_tool_pack_connection(db, system.key)
    if template is None:
        return None
    manifest, conn, _ = template
    return await tool_pack_row(db, tenant_id=tenant_id, manifest=manifest, conn=conn)


async def _direct_connections(
    db: AsyncSession, oscar: m.Agent, systems: dict[str, System], person: m.OrgMember
) -> list[m.McpConnection]:
    """The connections Oscar can ask the person to let him use: he reaches a
    system for them only by direct access, never by his own department."""
    from oc8.connections.direct_access import DirectAccessRun
    from oc8.connections.usable import direct_connection, member_departments_for
    from oc8.copilot.direct_access import copilot_may_read

    narrowing = (await resolve_version(db, None, oscar))["narrowing"] or {}
    # He may offer it in any conversation of theirs; no stored one is looked at.
    direct = DirectAccessRun(member_id=person.id, session_id=uuid.uuid4())
    found = []
    for key in systems:
        if not await copilot_may_read(db, direct=direct, tool_key=key, narrowing=narrowing):
            continue
        conn = await direct_connection(
            db,
            tenant_id=person.tenant_id,
            tool_key=key,
            departments=await member_departments_for(db, member_id=person.id, tool_key=key),
            right="read",
            store=False,
        )
        if conn is not None and is_data_system(conn):
            found.append(conn)
    return found

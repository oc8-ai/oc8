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
from collections.abc import Awaitable, Callable, Collection
from dataclasses import dataclass, field
from functools import cached_property
from typing import TYPE_CHECKING, Any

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

if TYPE_CHECKING:
    from oc8.connections.access import ToolAccess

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
    systems = {
        key: system
        for key, system in (await data_systems(db, member.tenant_id)).items()
        if await _in_use(db, system)
    }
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


async def _callable(db: AsyncSession, row: m.McpConnection) -> bool:
    """Not one of an integration that is switched off, whose tools act through
    nobody (`access.agent_login`)."""
    from oc8.connections.integrations import integration_enabled, integration_for_connection

    integration = integration_for_connection(row)
    return integration is None or await integration_enabled(db, integration)


async def _in_use(db: AsyncSession, system: System) -> bool:
    """Whether any call into the system can be answered."""
    for row in system.rows:
        if await _callable(db, row):
            return True
    return False


async def _has_own_login(db: AsyncSession, system: System, member: m.OrgMember) -> bool:
    """Whether calls the member asks for can run on a login of their own: one
    they connected, or the one the system's connection is pinned to."""
    from oc8.connections.access import ToolAccess
    from oc8.connections.integrations import integration_for_connection
    from oc8.connections.login import own_login

    for row in system.rows:
        if not await _callable(db, row):
            continue
        integration = integration_for_connection(row)
        if integration is not None:
            if await own_login(db, integration, member.id) is not None:
                return True
        else:
            _, owner = await login_behind(db, row, ToolAccess("legacy", None, member.id))
            if owner == member.id:
                return True
    return False


#: A connection to a data system, and the owner of the login a run would use
#: on it (None: the organisation's).
_Login = tuple[m.McpConnection, uuid.UUID | None]


async def _logins(
    db: AsyncSession, agent: m.Agent, systems: dict[str, System], person: m.OrgMember
) -> list[_Login]:
    """The data systems a chat turn of `person` with the agent can call."""
    from oc8.connections.access import live_chat, resolve_direct_access

    if agent.is_tenant_assistant:
        return [
            login
            for conn in await _direct_connections(db, agent, systems, person)
            if (login := await _login(db, conn, resolve_direct_access, member_id=person.id))
        ]
    return await _logins_of(
        db,
        agent,
        await _connections(db, agent, systems),
        live_chat(agent, person.id),
        Asker("person", person.id),
    )


async def _logins_of(
    db: AsyncSession,
    agent: m.Agent,
    conns: list[m.McpConnection],
    run: m.AgentRun,
    asker: Asker,
) -> list[_Login]:
    from oc8.connections.access import resolve_tool_access

    return [
        login
        for conn in conns
        if (login := await _login(db, conn, resolve_tool_access, run=run, agent=agent, asker=asker))
    ]


async def _login(
    db: AsyncSession,
    conn: m.McpConnection,
    resolve: Callable[..., Awaitable[ToolAccess]],
    **who: Any,
) -> _Login | None:
    """None when no login resolves: the call fails."""
    from oc8.connections.access import ConnectionRequired

    try:
        access = await resolve(db, conn=conn, **who)
    except (ConnectionRequired, PermissionError):
        return None
    _, owner = await login_behind(db, conn, access)
    return conn, owner


async def shared_logins(
    db: AsyncSession, agent: m.Agent, systems: dict[str, System]
) -> list[m.McpConnection]:
    """The data systems the agent reaches for somebody without a login of
    their own: with the organisation's, the one it is bound to, or that of the
    person whose trigger brings in what others wrote."""
    from oc8.connections.access import live_chat

    if agent.is_tenant_assistant:
        return []
    conns = await _connections(db, agent, systems)
    found = await _logins_of(db, agent, conns, live_chat(agent, None), UNIDENTIFIED)
    return [conn for conn, _ in found + await _trigger_logins(db, agent, conns)]


async def ends_for_owner(
    db: AsyncSession, agent: m.Agent, systems: dict[str, System], owner: m.OrgMember
) -> list[System] | None:
    """What the end of the review changes for an agent of `owner`'s personal
    department, which nothing is released for. None: nothing, as their chats
    run on their own login and no trigger answers anybody else. Else the
    systems it is felt in that they could connect a login of their own to, and
    have not."""
    from oc8.connections.integrations import integration_for_connection
    from oc8.connections.login import own_login

    chats = await _logins(db, agent, systems, owner)
    ending = [conn for conn, login_owner in chats if login_owner != owner.id]
    conns = await _connections(db, agent, systems)
    # Whoever a trigger answers, it is not the owner: whose login it uses does
    # not matter.
    ending += [conn for conn, _ in await _trigger_logins(db, agent, conns)]
    if not ending:
        return None
    missing: set[str] = set()
    for conn in {conn.name: conn for conn in ending}.values():
        integration = integration_for_connection(conn)
        if integration is not None and await own_login(db, integration, owner.id) is None:
            missing.add(conn.name)
    return [system for key, system in systems.items() if key in missing]


async def _trigger_logins(
    db: AsyncSession, agent: m.Agent, conns: list[m.McpConnection]
) -> list[_Login]:
    """What the runs of the agent's triggers reach that answer to somebody
    outside, or to nobody known. In a flow only the agent its trigger listens
    through uses its creator's login, and that is the trigger's agent, too."""
    from oc8.connections.access import triggered_run
    from oc8.events.sources import trigger_asker

    found: list[_Login] = []
    if not conns:
        return found
    for trigger in await db.scalars(
        select(m.Trigger).where(m.Trigger.agent_id == agent.id, m.Trigger.enabled.is_(True))
    ):
        asker = await trigger_asker(db, trigger)
        if asker.kind != "automatic":
            found += await _logins_of(db, agent, conns, triggered_run(agent, trigger), asker)
    return found


async def _connections(
    db: AsyncSession, agent: m.Agent, systems: dict[str, System]
) -> list[m.McpConnection]:
    from oc8.connections.usable import agent_connections

    return [
        conn
        for conn in await agent_connections(db, agent, names=systems.keys())
        if is_data_system(conn)
    ]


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
        conn = await direct_connection(
            db,
            tenant_id=person.tenant_id,
            tool_key=key,
            departments=await member_departments_for(db, member_id=person.id, tool_key=key),
            right="read",
            store=False,
        )
        if (
            conn is not None
            and is_data_system(conn)
            and await copilot_may_read(
                db,
                direct=direct,
                tool_key=key,
                narrowing=narrowing,
                scopes=conn.scopes if isinstance(conn.scopes, dict) else None,
            )
        ):
            found.append(conn)
    return found

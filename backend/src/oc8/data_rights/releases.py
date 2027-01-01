"""What an administrator released to people without a login of their own: areas
of a system to a department, and an agent as a source of information for
departments or for the people outside it answers.

A release names its system by the tool key (`McpConnection.name`), the key a
frame, an agent's access row and a direct access grant name it by. The caller
of a `set_*` function has checked the administrator's permission.
"""

from __future__ import annotations

import datetime as dt
import uuid
from collections.abc import Collection
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Literal

from sqlalchemy import ColumnElement, and_, delete, false, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m
from oc8.audit import append_event
from oc8.data_rights.areas import declared_areas
from oc8.departments.repo import live_department, member_departments
from oc8.models.core import DEPARTMENT_KIND_STANDARD

if TYPE_CHECKING:
    from oc8.auth import Principal
    from oc8.authz.scope import HumanActor

#: On an agent release: everything the agent can reach in the system, calls
#: nobody can place included. On a department's it is only the one area of a
#: system without a mapping, never a wildcard.
ALL_AREAS = "all"


class ReleaseRefused(ValueError):
    """A release that cannot be saved. `code` is stable, the text is not."""

    def __init__(
        self,
        code: Literal[
            "unknown_agent",
            "unknown_area",
            "unknown_department",
            "unknown_system",
            "no_audience",
            "name_shared",
            "changed",
            "review_ended",
        ],
        text: str,
    ) -> None:
        super().__init__(text)
        self.code = code


def _changed(tool_key: str) -> ReleaseRefused:
    return ReleaseRefused("changed", f"the releases for {tool_key} changed meanwhile")


@dataclass(frozen=True)
class SeenRelease:
    """What somebody saw of an agent and a system before they change it."""

    #: As `agent_set` gives it.
    release: dict[str, Any]
    in_review: bool


async def lock_systems(db: AsyncSession, tenant_id: uuid.UUID, names: Collection[str]) -> None:
    """Hold these system names until the transaction ends: a release is saved
    for a name, or the name changes hands (`data_rights.systems`), one after
    the other. Always taken before the rows of a department, an agent or a
    connection, and in one order."""
    for name in sorted(names):
        key = f"data-rights-system:{tenant_id}:{name}"
        await db.execute(select(func.pg_advisory_xact_lock(func.hashtextextended(key, 0))))


async def live_connections(
    db: AsyncSession, tenant_id: uuid.UUID, name: str
) -> list[m.McpConnection]:
    """Every connection of that name in use."""
    from oc8.connections.tool_connection import not_retired

    return list(
        await db.scalars(
            select(m.McpConnection).where(
                m.McpConnection.tenant_id == tenant_id,
                m.McpConnection.name == name,
                not_retired(),
            )
        )
    )


def system_of(conn: m.McpConnection) -> tuple[str, str]:
    """Which system a connection is of: the capa and its connection key, one
    for all departments' rows, or a server added by hand, each its own."""
    config = conn.config if isinstance(conn.config, dict) else {}
    return system_place(conn.id, config.get("_plugin_name"), config.get("_connection_key"))


def system_place(conn_id: uuid.UUID, capa: Any, key: Any) -> tuple[str, str]:
    return (str(capa), str(key or "default")) if capa else ("", str(conn_id))


async def shares_name(db: AsyncSession, conn: m.McpConnection) -> bool:
    """Whether another system has the connection's name too. A release names
    nothing but the name, so it applies to neither."""
    stored = await _systems_named(db, conn.tenant_id, {conn.name})
    return bool(stored.get(conn.name, set()) - {system_of(conn)})


async def shared_names(
    db: AsyncSession, tenant_id: uuid.UUID, names: Collection[str]
) -> frozenset[str]:
    """Those of `names` that more than one system of the organisation has."""
    if not names:
        return frozenset()
    stored = await _systems_named(db, tenant_id, names)
    return frozenset(name for name, systems in stored.items() if len(systems) > 1)


async def _systems_named(
    db: AsyncSession, tenant_id: uuid.UUID, names: Collection[str]
) -> dict[str, set[tuple[str, str]]]:
    from oc8.connections.tool_connection import not_retired

    rows = (
        await db.execute(
            select(
                m.McpConnection.name,
                m.McpConnection.id,
                m.McpConnection.config["_plugin_name"].astext,
                m.McpConnection.config["_connection_key"].astext,
            ).where(
                m.McpConnection.tenant_id == tenant_id,
                m.McpConnection.name.in_(names),
                not_retired(),
            )
        )
    ).tuples()
    found: dict[str, set[tuple[str, str]]] = {}
    for name, *system in rows:
        found.setdefault(name, set()).add(system_place(*system))
    return found


async def set_department_areas(
    db: AsyncSession,
    *,
    actor: HumanActor,
    department_id: uuid.UUID,
    tool_key: str,
    areas: set[str],
    seen: Collection[str] | None = None,
) -> None:
    """Replace what the department's people see of the system without a login
    of their own; empty withdraws it. Raises `ReleaseRefused` for a department
    or system that is not the organisation's, an undeclared area, a name more
    than one system has, and when something else is stored than the areas the
    person saw (`seen`; None: nobody looked)."""
    tenant_id = actor.principal.tenant_id
    await lock_systems(db, tenant_id, {tool_key})
    # Locked: of two saves at once the second replaces the first one's set.
    await _lock_team(db, tenant_id, department_id)
    mine = (
        m.DataAreaRelease.tenant_id == tenant_id,
        m.DataAreaRelease.department_id == department_id,
        m.DataAreaRelease.tool_key == tool_key,
    )
    before = set(await db.scalars(select(m.DataAreaRelease.area).where(*mine)))
    if areas or not before:
        _refuse_undeclared(tool_key, areas, await _system_areas(db, tenant_id, tool_key, areas))
    if seen is not None and (unlike := before ^ set(seen)):
        # An area the system declares no longer is on no page, and no change.
        shown = await _system_areas(db, tenant_id, tool_key, set())
        if unlike - before or unlike & shown:
            raise _changed(tool_key)
    await db.execute(delete(m.DataAreaRelease).where(*mine))
    for area in sorted(areas):
        db.add(
            m.DataAreaRelease(
                tenant_id=tenant_id,
                department_id=department_id,
                tool_key=tool_key,
                area=area,
                released_by=actor.member.id,
            )
        )
    await audit_change(
        db,
        tenant_id,
        actor.principal,
        actor.member.id,
        "data_rights.department_changed",
        {
            "department_id": str(department_id),
            "tool_key": tool_key,
            "before": sorted(before),
            "after": sorted(areas),
        },
    )


async def set_agent_release(
    db: AsyncSession,
    *,
    actor: HumanActor,
    agent_id: uuid.UUID,
    tool_key: str,
    areas: set[str],
    department_ids: set[uuid.UUID],
    conversations: bool,
    seen: SeenRelease | None = None,
) -> None:
    """Replace whom the agent answers with which areas of the system, whatever
    they may see otherwise: the people of `department_ids` and, with
    `conversations`, the outside people it talks to. No areas withdraws it.
    `ALL_AREAS` is taken for every system. Raises `ValueError` as
    `set_department_areas`, for areas without an audience, and when the agent's
    review ended since the person looked. A department archived since is left
    out, so that a stored set can be saved again."""
    tenant_id = actor.principal.tenant_id
    await lock_systems(db, tenant_id, {tool_key})
    agent = await db.scalar(
        select(m.Agent.id)
        .where(m.Agent.id == agent_id, m.Agent.tenant_id == tenant_id, m.Agent.deleted_at.is_(None))
        .with_for_update()
    )
    if agent is None:
        raise ReleaseRefused("unknown_agent", "no such agent")
    if seen is not None and seen.in_review and not await agents_in_review(db, [agent_id]):
        raise ReleaseRefused("review_ended", "the agent's review ended meanwhile")
    if areas and not department_ids and not conversations:
        raise ReleaseRefused("no_audience", "name who the agent may answer")
    department_ids = await _live_teams(db, tenant_id, department_ids)
    mine = (
        m.AgentDataRelease.tenant_id == tenant_id,
        m.AgentDataRelease.agent_id == agent_id,
        m.AgentDataRelease.tool_key == tool_key,
    )
    rows = (
        await db.execute(
            select(m.AgentDataRelease.area, m.AgentDataRelease.department_id).where(*mine)
        )
    ).tuples()
    before = set(rows)
    if areas or not before:
        known = await _system_areas(db, tenant_id, tool_key, areas)
        _refuse_undeclared(tool_key, areas, known | {ALL_AREAS})
    if seen is not None:
        teams = {team for _, team in before if team is not None}
        live: set[uuid.UUID | None] = {None, *await _live_teams(db, tenant_id, teams)}
        if agent_set({row for row in before if row[1] in live}) != seen.release:
            raise _changed(tool_key)
    audiences: set[uuid.UUID | None] = {*department_ids, *([None] if conversations else [])}
    after = {(area, audience) for area in areas for audience in audiences}
    await db.execute(delete(m.AgentDataRelease).where(*mine))
    for area, department in after:
        db.add(
            m.AgentDataRelease(
                tenant_id=tenant_id,
                agent_id=agent_id,
                tool_key=tool_key,
                area=area,
                department_id=department,
                audience="conversation" if department is None else "department",
                released_by=actor.member.id,
            )
        )
    await audit_change(
        db,
        tenant_id,
        actor.principal,
        actor.member.id,
        "data_rights.agent_changed",
        {
            "agent_id": str(agent_id),
            "tool_key": tool_key,
            "before": agent_set(before),
            "after": agent_set(after),
        },
    )


async def released_areas(
    db: AsyncSession, *, member_id: uuid.UUID, tool_key: str
) -> frozenset[str]:
    """The areas of the system the member sees through a team department."""
    member = await live_member(db, member_id)
    if member is None:
        return frozenset()
    departments = await team_departments(db, member)
    return await areas_of_departments(
        db, tenant_id=member.tenant_id, department_ids=departments, tool_key=tool_key
    )


async def live_member(db: AsyncSession, member_id: uuid.UUID) -> m.OrgMember | None:
    """The member as stored now, also when the session loaded them before."""
    found: m.OrgMember | None = await db.scalar(
        select(m.OrgMember)
        .where(m.OrgMember.id == member_id, m.OrgMember.deleted_at.is_(None))
        .execution_options(populate_existing=True)
    )
    return found


async def team_departments(db: AsyncSession, member: m.OrgMember) -> frozenset[uuid.UUID]:
    """The departments whose releases the member has: those with a seat of
    theirs. `all_departments` lets them see and decide there, and gives no data."""
    return frozenset(d.id for d in await member_departments(db, member=member, seats_only=True))


async def areas_by_department(
    db: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    department_ids: Collection[uuid.UUID],
    tool_key: str | None = None,
) -> dict[tuple[uuid.UUID, str], frozenset[str]]:
    """What is released to each of the departments, which the caller knows to
    be live, by department and system name. `tool_key`: only of this one."""
    if not department_ids:
        return {}
    release = m.DataAreaRelease
    rows = await db.execute(
        select(release.department_id, release.tool_key, release.area).where(
            release.tenant_id == tenant_id,
            release.department_id.in_(department_ids),
            *([release.tool_key == tool_key] if tool_key is not None else []),
        )
    )
    found: dict[tuple[uuid.UUID, str], set[str]] = {}
    for department_id, name, area in rows.tuples():
        found.setdefault((department_id, name), set()).add(area)
    return {key: frozenset(areas) for key, areas in found.items()}


async def areas_of_departments(
    db: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    department_ids: Collection[uuid.UUID],
    tool_key: str,
) -> frozenset[str]:
    """The areas released to any of the departments, which the caller knows
    to be live."""
    found = await areas_by_department(
        db, tenant_id=tenant_id, department_ids=department_ids, tool_key=tool_key
    )
    return frozenset[str]().union(*found.values())


async def areas_through_agents(
    db: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    agent_ids: Collection[uuid.UUID],
    department_ids: Collection[uuid.UUID] | None,
    tool_key: str | None = None,
) -> dict[tuple[uuid.UUID, str], frozenset[str]]:
    """The areas each agent may answer somebody of these (live) departments
    with, or, None, the people of an outside conversation, by agent and system
    name. `tool_key`: only of this one."""
    release = m.AgentDataRelease
    audience = (
        release.audience == "conversation"
        if department_ids is None
        else release.department_id.in_(department_ids)
    )
    rows = await db.execute(
        select(release.agent_id, release.tool_key, release.area).where(
            release.tenant_id == tenant_id,
            release.agent_id.in_(agent_ids),
            audience,
            *([release.tool_key == tool_key] if tool_key is not None else []),
        )
    )
    found: dict[tuple[uuid.UUID, str], set[str]] = {}
    for agent_id, name, area in rows.tuples():
        found.setdefault((agent_id, name), set()).add(area)
    return {key: frozenset(areas) for key, areas in found.items()}


async def agents_released_in_full(
    db: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    department_ids: Collection[uuid.UUID],
    tool_keys: Collection[str],
) -> frozenset[tuple[uuid.UUID, str]]:
    """The agents that answer people of these (live) departments with everything
    of a system, by its name. Never an agent that is gone: nobody can ask it."""
    release = m.AgentDataRelease
    rows = await db.execute(
        select(release.agent_id, release.tool_key)
        .join(m.Agent, m.Agent.id == release.agent_id)
        .where(
            release.tenant_id == tenant_id,
            release.tool_key.in_(tool_keys),
            release.area == ALL_AREAS,
            release.audience == "department",
            release.department_id.in_(department_ids),
            m.Agent.deleted_at.is_(None),
        )
        .distinct()
    )
    return frozenset(rows.tuples())


async def areas_through_agent(
    db: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    agent_id: uuid.UUID,
    department_ids: Collection[uuid.UUID] | None,
    tool_key: str,
) -> frozenset[str]:
    """`areas_through_agents` for one agent and system."""
    found = await areas_through_agents(
        db,
        tenant_id=tenant_id,
        agent_ids=[agent_id],
        department_ids=department_ids,
        tool_key=tool_key,
    )
    return found.get((agent_id, tool_key), frozenset())


@dataclass(frozen=True)
class Released:
    """What is released to one asker under a system's name: to a department of
    theirs, and through the agent asked. Nothing for a name several systems
    have, whatever is stored."""

    to_departments: frozenset[str] = frozenset()
    through_agent: frozenset[str] = frozenset()

    def covers(self, areas: frozenset[str] | None) -> Literal["released", "agent_released"] | None:
        """What lets the asker see `areas` (None: nobody can tell which)."""
        if areas is not None and areas <= self.to_departments:
            return "released"
        if ALL_AREAS in self.through_agent or (areas is not None and areas <= self.through_agent):
            return "agent_released"
        return None


async def release_for(
    db: AsyncSession,
    *,
    conn: m.McpConnection,
    departments: frozenset[uuid.UUID],
    outside: bool,
    areas: frozenset[str] | None,
    agent: m.Agent | None = None,
) -> Literal["released", "agent_released"] | None:
    """What lets somebody of these (live) departments, or somebody outside, see
    `areas` of the system (None: nobody can tell which): a release to a
    department, or `agent`'s own. Nothing does for a name several systems have."""
    if not (outside or departments) or await shares_name(db, conn):
        return None
    if areas is not None:
        to_departments = await areas_of_departments(
            db, tenant_id=conn.tenant_id, department_ids=departments, tool_key=conn.name
        )
        if found := Released(to_departments).covers(areas):
            return found
    if agent is None:
        return None
    through = await areas_through_agent(
        db,
        tenant_id=conn.tenant_id,
        agent_id=agent.id,
        department_ids=None if outside else departments,
        tool_key=conn.name,
    )
    return Released(through_agent=through).covers(areas)


async def released_by_name(
    db: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    names: Collection[str],
    departments: frozenset[uuid.UUID],
    agent: m.Agent | None = None,
) -> dict[str, Released]:
    """What `release_for` finds for somebody of these (live) departments, for
    many connections in use at once, by their name. No name without anything."""
    if not departments or not names:
        return {}
    alone = set(names) - await shared_names(db, tenant_id, names)
    of_teams = await areas_by_department(db, tenant_id=tenant_id, department_ids=departments)
    through: dict[tuple[uuid.UUID, str], frozenset[str]] = {}
    if agent is not None:
        through = await areas_through_agents(
            db, tenant_id=tenant_id, agent_ids=[agent.id], department_ids=departments
        )
    to_departments: dict[str, frozenset[str]] = {}
    for (_, name), areas in of_teams.items():
        to_departments[name] = to_departments.get(name, frozenset()) | areas
    through_agent = {name: areas for (_, name), areas in through.items()}
    return {
        name: Released(to_departments.get(name, frozenset()), through_agent.get(name, frozenset()))
        for name in alone & (to_departments.keys() | through_agent.keys())
    }


def in_review_sql(now: dt.datetime | None = None) -> ColumnElement[bool]:
    """Whether the queried agent existed before data rights and its review
    still runs. Never the organisation's assistant's, nor a deleted agent's."""
    return func.coalesce(
        and_(
            m.Agent.deleted_at.is_(None),
            m.Agent.is_tenant_assistant.is_(False),
            m.Agent.data_rights_review_until > (now or dt.datetime.now(dt.UTC)),
        ),
        false(),
    )


async def agents_in_review(
    db: AsyncSession, agent_ids: Collection[uuid.UUID]
) -> frozenset[uuid.UUID]:
    """Those of the agents `in_review_sql` holds for, as stored now."""
    if not agent_ids:
        return frozenset()
    return frozenset(
        await db.scalars(select(m.Agent.id).where(m.Agent.id.in_(agent_ids), in_review_sql()))
    )


async def agent_in_review(
    db: AsyncSession, agent: m.Agent, now: dt.datetime | None = None
) -> bool | None:
    """`in_review_sql` for one agent as stored now: a run holds its agent for as
    long as it works, and an administrator may have ended the review or archived
    the agent since. None: the agent is gone."""
    found: bool | None = await db.scalar(
        select(in_review_sql(now)).where(
            m.Agent.id == agent.id,
            m.Agent.tenant_id == agent.tenant_id,
            m.Agent.deleted_at.is_(None),
        )
    )
    return found


async def _lock_team(db: AsyncSession, tenant_id: uuid.UUID, department_id: uuid.UUID) -> None:
    row = await live_department(
        db, tenant_id=tenant_id, department_id=department_id, for_update=True
    )
    if row is None or row.kind != DEPARTMENT_KIND_STANDARD:
        raise ReleaseRefused("unknown_department", "no such department")


async def _live_teams(
    db: AsyncSession, tenant_id: uuid.UUID, department_ids: set[uuid.UUID]
) -> set[uuid.UUID]:
    """The departments without the archived ones. Raises `ValueError` for one
    that is no team of the organisation, archived or not."""
    if not department_ids:
        return set()
    teams = {
        department_id: deleted_at
        for department_id, deleted_at in (
            await db.execute(
                select(m.Department.id, m.Department.deleted_at).where(
                    m.Department.tenant_id == tenant_id,
                    m.Department.id.in_(department_ids),
                    m.Department.kind == DEPARTMENT_KIND_STANDARD,
                )
            )
        ).tuples()
    }
    if department_ids - teams.keys():
        raise ReleaseRefused("unknown_department", "no such department")
    return {department_id for department_id, deleted_at in teams.items() if deleted_at is None}


async def _system_areas(
    db: AsyncSession, tenant_id: uuid.UUID, tool_key: str, wanted: set[str]
) -> frozenset[str]:
    """The areas the organisation's system declares; one enabled but not used
    yet has no connection, and its manifest answers. Refuses to release
    (`wanted`) a name more than one system has."""
    from oc8.capas.materialise import tool_pack_row
    from oc8.connections.integrations import enabled_tool_pack_connection

    rows = await live_connections(db, tenant_id, tool_key)
    if wanted and len({system_of(row) for row in rows}) > 1:
        raise ReleaseRefused(
            "name_shared", f"more than one system is called {tool_key}: remove the others first"
        )
    if not rows:
        template = await enabled_tool_pack_connection(db, tool_key)
        if template is None:
            raise ReleaseRefused("unknown_system", f"no such system: {tool_key}")
        manifest, conn, _ = template
        rows = [await tool_pack_row(db, tenant_id=tenant_id, manifest=manifest, conn=conn)]
    return frozenset(area for row in rows for area in declared_areas(row))


def _refuse_undeclared(tool_key: str, areas: set[str], known: frozenset[str]) -> None:
    if unknown := areas - known:
        raise ReleaseRefused(
            "unknown_area", f"{tool_key} does not declare {', '.join(sorted(unknown))}"
        )


def agent_set(rows: set[tuple[str, uuid.UUID | None]]) -> dict[str, Any]:
    return {
        "areas": sorted({area for area, _ in rows}),
        "department_ids": sorted({str(d) for _, d in rows if d is not None}),
        "conversations": any(d is None for _, d in rows),
    }


async def audit_change(
    db: AsyncSession,
    tenant_id: uuid.UUID,
    principal: Principal | None,
    member_id: uuid.UUID | None,
    action: str,
    resource: dict[str, Any],
) -> None:
    """`principal` None: no person did it, but the system's own upkeep."""
    await append_event(
        db,
        tenant_id=tenant_id,
        actor_type="system" if principal is None else "operator",
        actor_id=member_id,
        category="data_rights",
        action=action,
        resource=resource,
        principal=principal,
    )

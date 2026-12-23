"""The review of the agents that existed before data rights: which of them
wait for an administrator's decision, and ending it for one.

Until its date such an agent answers everybody who may ask it, as it did. Only
an administrator ends that earlier; nothing here starts or extends one.
"""

from __future__ import annotations

import datetime as dt
import logging
import uuid
from collections.abc import Collection
from dataclasses import dataclass
from typing import Any, Final

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m
from oc8.agents.repo import visible_agents
from oc8.authz.authority import authority_for_member, tenant_wide_read
from oc8.authz.permissions import AGENT, VIEW, perm
from oc8.authz.scope import HumanActor, scope_for_member
from oc8.data_rights.reach import System, data_systems, logins_not_the_owners, shared_logins
from oc8.data_rights.releases import (
    ReleaseRefused,
    agent_set,
    agents_in_review,
    audit_change,
    in_review_sql,
)
from oc8.departments.repo import teams_of_members
from oc8.models.core import DEPARTMENT_KIND_PERSONAL, DEPARTMENT_KIND_STANDARD

logger = logging.getLogger(__name__)

#: The deployment-wide once-a-day gate of the notices (Redis).
NOTICE_GATE_KEY: Final = "oc8:data_rights:review_notice:last_run"
NOTICE_INTERVAL_S: Final = 24 * 3600


@dataclass(frozen=True)
class Audience:
    """A department with people who can ask an agent, and how many of them."""

    department: m.Department
    can_ask: int
    members: int


@dataclass(frozen=True)
class Reviewed:
    agent: m.Agent
    until: dt.datetime
    #: None: archived.
    department: m.Department | None
    systems: list[System]
    audiences: list[Audience]
    #: Per system what is saved for the agent already (`releases.agent_set`).
    releases: dict[str, dict[str, Any]]


def _administered() -> Any:
    """The agents an administrator decides about: not one in somebody's
    personal department, which nobody else learns of."""
    return (
        m.Agent.deleted_at.is_(None),
        m.Agent.department_id.not_in(
            select(m.Department.id).where(m.Department.kind == DEPARTMENT_KIND_PERSONAL)
        ),
    )


async def require_administered(
    db: AsyncSession, *, tenant_id: uuid.UUID, agent_id: uuid.UUID
) -> None:
    """Raises `ReleaseRefused` for an agent an administrator has no say in."""
    found = await db.scalar(
        select(m.Agent.id).where(
            m.Agent.id == agent_id, m.Agent.tenant_id == tenant_id, *_administered()
        )
    )
    if found is None:
        raise ReleaseRefused("unknown_agent", "no such agent")


async def end_review(db: AsyncSession, *, actor: HumanActor, agent_id: uuid.UUID) -> None:
    """The releases alone decide from now on. Without a running review nothing
    changes. Raises `ReleaseRefused` for an unknown agent, and for the
    organisation's assistant, which never had one."""
    tenant_id = actor.principal.tenant_id
    # Locked: of two calls at once the second finds the review ended.
    agent = await db.scalar(
        select(m.Agent)
        .where(
            m.Agent.id == agent_id,
            m.Agent.tenant_id == tenant_id,
            m.Agent.is_tenant_assistant.is_(False),
            *_administered(),
        )
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if agent is None:
        raise ReleaseRefused("unknown_agent", "no such agent")
    until = agent.data_rights_review_until
    if until is None or agent.id not in await agents_in_review(db, [agent.id]):
        return
    agent.data_rights_review_until = None
    await audit_change(
        db,
        tenant_id,
        actor.principal,
        actor.member.id,
        "data_rights.review_ended",
        {"agent_id": str(agent.id), "review_until": until.isoformat()},
    )


async def waiting_agents(
    db: AsyncSession,
    tenant_id: uuid.UUID,
    systems: dict[str, System],
    now: dt.datetime | None = None,
) -> list[tuple[m.Agent, dt.datetime, list[System]]]:
    """The agents whose review runs and that reach a data system with a login
    that is not the asker's own, the first to end first: the organisation's,
    one they are bound to, or that of the person whose trigger brings in what
    others wrote. The others answer nobody with more than that person's own
    login shows, so there is nothing to decide."""
    agents = await db.scalars(
        select(m.Agent)
        .where(m.Agent.tenant_id == tenant_id, in_review_sql(now), *_administered())
        .order_by(m.Agent.data_rights_review_until, m.Agent.name, m.Agent.id)
    )
    found = []
    for agent in list(agents):
        reached = {conn.name for conn in await shared_logins(db, agent, systems)}
        if reached and agent.data_rights_review_until is not None:
            using = [system for key, system in systems.items() if key in reached]
            found.append((agent, agent.data_rights_review_until, using))
    return found


async def waiting_personal_agents(
    db: AsyncSession, tenant_id: uuid.UUID, now: dt.datetime | None = None
) -> list[tuple[m.OrgMember, list[tuple[m.Agent, dt.datetime, list[System]]]]]:
    """Per person who was not reminded yet, the agents of their personal
    department whose review runs and that reach a data system with a login
    that is not theirs, the first to end first. For their eyes only."""
    rows = await db.execute(
        select(m.Agent, m.OrgMember)
        .join(m.Department, m.Department.id == m.Agent.department_id)
        .join(m.OrgMember, m.OrgMember.id == m.Department.owner_member_id)
        .where(
            m.Agent.tenant_id == tenant_id,
            m.Agent.deleted_at.is_(None),
            in_review_sql(now),
            m.Department.kind == DEPARTMENT_KIND_PERSONAL,
            m.OrgMember.tenant_id == tenant_id,
            m.OrgMember.deleted_at.is_(None),
            m.OrgMember.data_rights_review_reminded_at.is_(None),
        )
        .order_by(m.Agent.data_rights_review_until, m.Agent.name, m.Agent.id)
    )
    found: dict[uuid.UUID, tuple[m.OrgMember, list[tuple[m.Agent, dt.datetime, list[System]]]]] = {}
    systems: dict[str, System] | None = None
    for agent, owner in rows.tuples().all():
        if systems is None:
            systems = await data_systems(db, tenant_id)
        reached = {conn.name for conn in await logins_not_the_owners(db, agent, systems, owner)}
        if reached and agent.data_rights_review_until is not None:
            using = [system for key, system in systems.items() if key in reached]
            found.setdefault(owner.id, (owner, []))[1].append(
                (agent, agent.data_rights_review_until, using)
            )
    return list(found.values())


async def open_reviews(db: AsyncSession, tenant_id: uuid.UUID) -> list[Reviewed]:
    waiting = await waiting_agents(db, tenant_id, await data_systems(db, tenant_id))
    if not waiting:
        return []
    departments = {
        department.id: department
        for department in await db.scalars(
            select(m.Department)
            .where(
                m.Department.tenant_id == tenant_id,
                m.Department.kind == DEPARTMENT_KIND_STANDARD,
                m.Department.deleted_at.is_(None),
            )
            .order_by(m.Department.name, m.Department.id)
        )
    }
    ids = [agent.id for agent, _, _ in waiting]
    releases = await _releases_of(db, tenant_id, ids, departments.keys())
    members, asking = await _who_can_ask(db, tenant_id, ids)
    return [
        Reviewed(
            agent,
            until,
            departments.get(agent.department_id),
            systems,
            [
                Audience(department, can_ask, members[department_id])
                for department_id, department in departments.items()
                if (can_ask := asking.get((agent.id, department_id), 0))
            ],
            {
                # Under a name several systems have, nothing stored applies.
                s.key: agent_set(set() if s.shared else releases.get((agent.id, s.key), set()))
                for s in systems
            },
        )
        for agent, until, systems in waiting
    ]


async def _releases_of(
    db: AsyncSession,
    tenant_id: uuid.UUID,
    agent_ids: Collection[uuid.UUID],
    departments: Collection[uuid.UUID],
) -> dict[tuple[uuid.UUID, str], set[tuple[str, uuid.UUID | None]]]:
    """What is saved for each agent and system, without archived departments."""
    release = m.AgentDataRelease
    rows = await db.execute(
        select(release.agent_id, release.tool_key, release.area, release.department_id).where(
            release.tenant_id == tenant_id, release.agent_id.in_(agent_ids)
        )
    )
    found: dict[tuple[uuid.UUID, str], set[tuple[str, uuid.UUID | None]]] = {}
    for agent_id, key, area, department_id in rows.tuples():
        if department_id is None or department_id in departments:
            found.setdefault((agent_id, key), set()).add((area, department_id))
    return found


async def _who_can_ask(
    db: AsyncSession, tenant_id: uuid.UUID, agent_ids: Collection[uuid.UUID]
) -> tuple[dict[uuid.UUID, int], dict[tuple[uuid.UUID, uuid.UUID], int]]:
    """How many people each department has, and how many of them can open a
    chat with each agent. The scoped repository says who can, asked once for
    all people with the same standing."""
    people = list(
        await db.scalars(
            select(m.OrgMember).where(
                m.OrgMember.tenant_id == tenant_id, m.OrgMember.deleted_at.is_(None)
            )
        )
    )
    teams = await teams_of_members(db, tenant_id=tenant_id, members=people)
    visible: dict[tuple[bool, frozenset[uuid.UUID]], frozenset[uuid.UUID]] = {}
    members: dict[uuid.UUID, int] = {}
    asking: dict[tuple[uuid.UUID, uuid.UUID], int] = {}
    for person in people:
        if not teams[person.id]:
            continue
        role = person.last_token_role
        authority = await authority_for_member(db, person, token_role=role)
        scope = await scope_for_member(db, person, token_role=role)
        everywhere = tenant_wide_read(authority, perm(AGENT, VIEW))
        standing = (everywhere, frozenset(scope.viewable))
        if standing not in visible:
            rows, _ = await visible_agents(db, scope=scope, tenant_wide=everywhere)
            visible[standing] = frozenset(row.id for row in rows).intersection(agent_ids)
        for department_id in teams[person.id]:
            members[department_id] = members.get(department_id, 0) + 1
            for agent_id in visible[standing]:
                key = (agent_id, department_id)
                asking[key] = asking.get(key, 0) + 1
    return members, asking


@dataclass(frozen=True)
class Holders:
    """Who holds a release under a name, whether or not it applies now."""

    departments: list[tuple[m.Department, list[str]]]
    #: An agent, its areas, the departments and whether outside people get them.
    agents: list[tuple[m.Agent, list[str], list[m.Department], bool]]


async def release_holders(db: AsyncSession, tenant_id: uuid.UUID, tool_key: str) -> Holders:
    """Archived departments and agents are left out, and so is an agent of a
    personal department."""
    areas = m.DataAreaRelease
    by_department: dict[m.Department, set[str]] = {}
    for department, area in (
        await db.execute(
            select(m.Department, areas.area)
            .join(areas, areas.department_id == m.Department.id)
            .where(
                areas.tenant_id == tenant_id,
                areas.tool_key == tool_key,
                m.Department.deleted_at.is_(None),
            )
            .order_by(m.Department.name, m.Department.id)
        )
    ).tuples():
        by_department.setdefault(department, set()).add(area)

    release = m.AgentDataRelease
    by_agent: dict[m.Agent, tuple[set[str], dict[uuid.UUID, m.Department], bool]] = {}
    for agent, area, audience, department in (
        await db.execute(
            select(m.Agent, release.area, release.audience, m.Department)
            .join(release, release.agent_id == m.Agent.id)
            .outerjoin(m.Department, m.Department.id == release.department_id)
            .where(
                release.tenant_id == tenant_id,
                release.tool_key == tool_key,
                m.Department.deleted_at.is_(None),
                *_administered(),
            )
            .order_by(m.Agent.name, m.Agent.id, m.Department.name)
        )
    ).tuples():
        names, teams, outside = by_agent.get(agent, (set(), {}, False))
        names.add(area)
        if department is not None:
            teams[department.id] = department
        by_agent[agent] = (names, teams, outside or audience == "conversation")
    return Holders(
        [(department, sorted(found)) for department, found in by_department.items()],
        [
            (agent, sorted(names), list(teams.values()), outside)
            for agent, (names, teams, outside) in by_agent.items()
        ],
    )


async def _claim_daily_run() -> bool:
    """Whether this tick is the one of the day (as `learning.archive`); not
    without Redis."""
    from oc8.runtime.job_record import redis_client

    try:
        client = redis_client()
        try:
            stamp = dt.datetime.now(dt.UTC).isoformat()
            return bool(await client.set(NOTICE_GATE_KEY, stamp, nx=True, ex=NOTICE_INTERVAL_S))
        finally:
            await client.aclose()
    except Exception:
        logger.warning("data rights: notice gate unavailable; skipping", exc_info=True)
        return False


async def tell_all_administrators() -> None:
    """One housekeeping tick: once a day, tell or remind the administrators of
    every organisation where agents wait for a decision. Never raises. Each
    organisation is its own transaction. The gate only saves work: that nobody
    is told twice is remembered on the organisation."""
    from oc8.db.session import tenant_session
    from oc8.notifications.events import on_agents_wait_for_a_decision
    from oc8.triggers.scheduler import list_active_tenant_ids

    if not await _claim_daily_run():
        return
    try:
        tenants = await list_active_tenant_ids()
    except Exception:
        logger.warning("data rights: could not list tenants; skipping", exc_info=True)
        return
    for tenant_id in tenants:
        try:
            async with tenant_session(tenant_id) as db:
                await on_agents_wait_for_a_decision(db, tenant_id=tenant_id)
        except Exception:
            logger.warning("data rights: notice failed for %s", tenant_id, exc_info=True)

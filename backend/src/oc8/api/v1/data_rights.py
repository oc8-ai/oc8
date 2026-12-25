"""Data rights for administrators: what each department sees of a system, who
reaches what through which agent, and the review of the agents there were
before. Every route needs `department:manage` tenant-wide, checked before
anything is looked up. No answer carries contents (`data_rights.reach`).
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Query, status

from oc8 import models as m
from oc8.api.deps import DbSession, require_departmental, require_permission
from oc8.authz.permissions import DEPARTMENT, MANAGE, perm
from oc8.authz.scope import HumanActor
from oc8.data_rights.reach import System, data_systems, member_reach
from oc8.data_rights.releases import (
    ReleaseRefused,
    SeenRelease,
    areas_by_department,
    live_member,
    set_agent_release,
    set_department_areas,
)
from oc8.data_rights.review import (
    Reviewed,
    agent_rights,
    end_review,
    open_reviews,
    release_holders,
    require_administered,
)
from oc8.data_rights.systems import is_shipped, lost_on_delete
from oc8.db.once import each_query_once
from oc8.departments.repo import live_department
from oc8.models.core import DEPARTMENT_KIND_STANDARD
from oc8.schemas.dto import (
    AgentDataRightsDTO,
    AgentReleaseDTO,
    AskingDepartmentDTO,
    DepartmentDataRightsDTO,
    DepartmentSystemDTO,
    MemberAreaDTO,
    MemberDataRightsDTO,
    MemberSystemDTO,
    NamedDTO,
    ReachedAreaDTO,
    ReachingAgentDTO,
    ReleasedAgentDTO,
    ReleasedAreaDTO,
    ReleasedDepartmentDTO,
    ReviewedSystemDTO,
    SystemReleasesDTO,
    UnmarkedWebhookDTO,
)
from oc8.schemas.requests import SetAgentReleaseRequest, SetDepartmentAreasRequest

_MANAGE = perm(DEPARTMENT, MANAGE)
# On the router too: tenant-wide is what it asks, whatever a seat may hold.
router = APIRouter(prefix="/data-rights", dependencies=[Depends(require_permission(_MANAGE))])
Admin = Annotated[HumanActor, Depends(require_departmental(_MANAGE))]

_STATUS = {
    "unknown_area": status.HTTP_422_UNPROCESSABLE_ENTITY,
    "no_audience": status.HTTP_422_UNPROCESSABLE_ENTITY,
    "name_shared": status.HTTP_409_CONFLICT,
    "changed": status.HTTP_409_CONFLICT,
    "review_ended": status.HTTP_409_CONFLICT,
}


def _refusal(code: str) -> HTTPException:
    return HTTPException(_STATUS.get(code, status.HTTP_404_NOT_FOUND), {"code": code})


@contextmanager
def _refusals() -> Iterator[None]:
    try:
        yield
    except ReleaseRefused as exc:
        raise _refusal(exc.code) from exc


def _named(row: m.Department) -> NamedDTO:
    return NamedDTO(id=row.id, name=row.name)


def _system(system: System) -> dict[str, Any]:
    return {"tool_key": system.key, "label": system.label, "name_shared": system.shared}


@router.get("/departments/{department_id}", response_model=DepartmentDataRightsDTO)
async def department_data_rights(
    department_id: uuid.UUID, db: DbSession, actor: Admin
) -> DepartmentDataRightsDTO:
    tenant_id = actor.principal.tenant_id
    department = await live_department(db, tenant_id=tenant_id, department_id=department_id)
    if department is None or department.kind != DEPARTMENT_KIND_STANDARD:
        raise _refusal("unknown_department")
    released = await areas_by_department(db, tenant_id=tenant_id, department_ids=[department.id])
    return DepartmentDataRightsDTO(
        id=department.id,
        name=department.name,
        systems=[
            DepartmentSystemDTO(
                **_system(system),
                areas=[
                    ReleasedAreaDTO(
                        area=area,
                        released=not system.shared
                        and area in released.get((department.id, key), ()),
                    )
                    for area in system.areas
                ],
            )
            for key, system in (await data_systems(db, tenant_id)).items()
        ],
    )


@router.put("/departments/{department_id}/{tool_key:path}", status_code=status.HTTP_204_NO_CONTENT)
async def release_to_department(
    department_id: uuid.UUID,
    tool_key: str,
    body: SetDepartmentAreasRequest,
    db: DbSession,
    actor: Admin,
) -> None:
    with _refusals():
        await set_department_areas(
            db,
            actor=actor,
            department_id=department_id,
            tool_key=tool_key,
            areas=set(body.areas),
            seen=body.seen,
        )
    await db.commit()


@router.get("/members/{member_id}", response_model=MemberDataRightsDTO)
async def member_data_rights(
    member_id: uuid.UUID, db: DbSession, actor: Admin
) -> MemberDataRightsDTO:
    """What the person reaches in each system, on what grounds, and through
    which agent. Their personal agents are named to nobody but themselves."""
    member = await live_member(db, member_id)
    if member is None or member.tenant_id != actor.principal.tenant_id:
        raise _refusal("unknown_member")
    with each_query_once(db):
        reach = await member_reach(db, member, for_themselves=member.id == actor.member.id)
    return MemberDataRightsDTO(
        id=member.id,
        name=member.display_name or member.subject,
        systems=[
            MemberSystemDTO(
                **_system(entry.system),
                own_login=entry.own_login,
                areas=[
                    MemberAreaDTO(area=area, departments=[_named(row) for row in by])
                    for area, by in entry.departments.items()
                ],
                agents=[
                    ReachingAgentDTO(
                        id=one.agent.id,
                        name=one.agent.name,
                        is_assistant=one.agent.is_tenant_assistant,
                        areas=[ReachedAreaDTO(area=a, reason=why) for a, why in one.areas.items()],
                        everything_reason=one.everything,
                        further=one.further,
                    )
                    for one in entry.agents
                ],
            )
            for entry in reach
        ],
    )


def _agent_dto(found: Reviewed) -> AgentDataRightsDTO:
    return AgentDataRightsDTO(
        id=found.agent.id,
        name=found.agent.name,
        department=_named(found.department) if found.department is not None else None,
        review_until=found.until,
        systems=[
            ReviewedSystemDTO(
                **_system(system),
                areas=system.areas,
                release=AgentReleaseDTO(**found.releases[system.key]),
            )
            for system in found.systems
        ],
        departments=[
            AskingDepartmentDTO(
                id=one.department.id,
                name=one.department.name,
                can_ask=one.can_ask,
                members=one.members,
            )
            for one in found.audiences
        ],
        without_department=found.without_department,
        outside=found.outside,
        webhooks=[
            UnmarkedWebhookDTO(
                id=one.trigger.id,
                name=one.trigger.name,
                flow=NamedDTO(id=one.flow.id, name=one.flow.name) if one.flow else None,
            )
            for one in found.webhooks
        ],
    )


@router.get("/review", response_model=list[AgentDataRightsDTO])
async def agents_under_review(db: DbSession, actor: Admin) -> list[AgentDataRightsDTO]:
    return [_agent_dto(one) for one in await open_reviews(db, actor.principal.tenant_id)]


@router.get("/agents/{agent_id}", response_model=AgentDataRightsDTO)
async def agent_data_rights(agent_id: uuid.UUID, db: DbSession, actor: Admin) -> AgentDataRightsDTO:
    """Whom the agent answers with what beyond their own rights, whether or
    not its review runs. 404 for an agent of a personal department."""
    with _refusals():
        found = await agent_rights(db, tenant_id=actor.principal.tenant_id, agent_id=agent_id)
    return _agent_dto(found)


@router.put("/agents/{agent_id}/{tool_key:path}", status_code=status.HTTP_204_NO_CONTENT)
async def release_agent(
    agent_id: uuid.UUID,
    tool_key: str,
    body: SetAgentReleaseRequest,
    db: DbSession,
    actor: Admin,
) -> None:
    """Replace whom the agent answers with what. Its review goes on: it may
    have further systems (`enforce` ends it)."""
    with _refusals():
        await require_administered(db, tenant_id=actor.principal.tenant_id, agent_id=agent_id)
        await set_agent_release(
            db,
            actor=actor,
            agent_id=agent_id,
            tool_key=tool_key,
            areas=set(body.areas),
            department_ids=set(body.department_ids),
            conversations=body.conversations,
            seen=SeenRelease(
                {
                    "areas": sorted(set(body.seen.areas)),
                    "department_ids": sorted({str(one) for one in body.seen.department_ids}),
                    "conversations": body.seen.conversations,
                },
                in_review=body.seen.in_review,
            ),
        )
    await db.commit()


@router.post("/agents/{agent_id}/enforce", status_code=status.HTTP_204_NO_CONTENT)
async def enforce_agent(agent_id: uuid.UUID, db: DbSession, actor: Admin) -> None:
    with _refusals():
        await end_review(db, actor=actor, agent_id=agent_id)
    await db.commit()


@router.get("/systems/{tool_key:path}/releases", response_model=SystemReleasesDTO)
async def system_releases(
    tool_key: str,
    db: DbSession,
    actor: Admin,
    connection_id: Annotated[uuid.UUID | None, Query(alias="connectionId")] = None,
) -> SystemReleasesDTO:
    """Who holds a release under the name, to warn before its connection is
    renamed, removed or pointed elsewhere. Also what does not apply while
    another system has the name (`nameShared`): it would be lost, too.
    `connectionId`: say whether deleting this connection loses them."""
    tenant_id = actor.principal.tenant_id
    system = (await data_systems(db, tenant_id)).get(tool_key)
    if system is None:
        raise _refusal("unknown_system")
    lost: bool | None = None
    if connection_id is not None:
        conn = await db.get(m.McpConnection, connection_id)
        if conn is None or conn.tenant_id != tenant_id or conn.name != tool_key:
            raise _refusal("unknown_connection")
        lost = await lost_on_delete(db, conn)
    holders = await release_holders(db, tenant_id, tool_key)
    return SystemReleasesDTO(
        **_system(system),
        departments=[
            ReleasedDepartmentDTO(id=row.id, name=row.name, areas=areas)
            for row, areas in holders.departments
        ],
        agents=[
            ReleasedAgentDTO(
                id=agent.id,
                name=agent.name,
                areas=areas,
                departments=[_named(row) for row in departments],
                conversations=outside,
            )
            for agent, areas, departments, outside in holders.agents
        ],
        lost_on_delete=lost,
        target_may_change=not all(is_shipped(row) for row in system.rows),
    )

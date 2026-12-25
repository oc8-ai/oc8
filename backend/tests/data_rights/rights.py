"""An organisation with teams, people, an agent and a system, for the tests of
releases and of the decision."""

from __future__ import annotations

import datetime as dt
import uuid
from collections.abc import Collection
from dataclasses import dataclass, field
from typing import Any, Final

from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m
from oc8.auth import Principal
from oc8.authz.scope import HumanActor, scope_for_member
from oc8.capas.discovery import find_plugin
from oc8.capas.manifest import parse_manifest
from oc8.capas.materialise import unbound_connection
from oc8.data_rights.asker import AUTOMATIC, asker_stamp
from oc8.data_rights.releases import ALL_AREAS
from oc8.models.core import DEPARTMENT_KIND_PERSONAL
from oc8.runtime.person import FOR_MEMBER
from tests.conftest import AppSessionFactory
from tests.connections.helpers import member

ALL_ODOO = {"contacts", "sales", "accounting", "support", "projects"}


def odoo(tenant: uuid.UUID, capa: str = "odoo_mcp") -> m.McpConnection:
    """The mapped system's shared row, from the shipped manifest (or that of
    another `capa`)."""
    found = find_plugin(capa)
    assert found is not None and found.manifest is not None
    manifest = parse_manifest(found.manifest)
    assert manifest.tool_pack is not None
    return unbound_connection(
        tenant_id=tenant, manifest=manifest, conn=manifest.tool_pack.connections[0]
    )


def custom(tenant: uuid.UUID, name: str = "billing") -> m.McpConnection:
    """A server added by hand: no mapping, the single area `all`."""
    return m.McpConnection(
        tenant_id=tenant, name=name, server_url="https://x.example", transport="http", config={}
    )


#: The context of a run nobody asked for (a schedule's, an automatic event's):
#: data rights do not limit it.
NOBODY_ASKED: Final[dict[str, Any]] = asker_stamp(AUTOMATIC)


async def release_agent(
    db: AsyncSession, agent: m.Agent, team: uuid.UUID | None, tool_key: str, area: str = ALL_AREAS
) -> None:
    """`agent` answers the people of `team` (None: the outside people it
    talks to) with `area` of the system."""
    db.add(
        m.AgentDataRelease(
            tenant_id=agent.tenant_id,
            agent_id=agent.id,
            tool_key=tool_key,
            area=area,
            department_id=team,
            audience="department" if team is not None else "conversation",
        )
    )
    await db.flush()


async def released_chat(db: AsyncSession, agent: m.Agent, tool_key: str) -> m.ChatSession:
    """A chat with `agent` of a member of its team, which it is released to
    answer with everything of the system."""
    assert agent.department_id is not None
    person = m.OrgMember(
        tenant_id=agent.tenant_id, subject="asker", subject_uuid=uuid.uuid4(), display_name="Asker"
    )
    db.add(person)
    await db.flush()
    db.add(
        m.OrgMemberDepartment(
            tenant_id=agent.tenant_id,
            member_id=person.id,
            department_id=agent.department_id,
            seat_role="dept_viewer",
        )
    )
    await release_agent(db, agent, agent.department_id, tool_key)
    session = m.ChatSession(tenant_id=agent.tenant_id, agent_id=agent.id, member_id=person.id)
    db.add(session)
    await db.flush()
    return session


def turn_in(chat: m.ChatSession) -> dict[str, Any]:
    """What the context of a run carries that answers the chat's member. A
    turn without its writer's id is nobody's (`runtime.person`)."""
    return {"chat_session_id": str(chat.id), FOR_MEMBER: str(chat.member_id)}


@dataclass
class World:
    app_session: AppSessionFactory
    tenant: uuid.UUID = field(default_factory=uuid.uuid4)

    async def team(self, name: str = "Sales", **fields: Any) -> uuid.UUID:
        async with self.app_session(self.tenant) as db:
            row = m.Department(tenant_id=self.tenant, name=name, **{"frame": {}, **fields})
            db.add(row)
            await db.flush()
            return row.id

    async def personal(self, owner: uuid.UUID) -> uuid.UUID:
        return await self.team(
            "Mine", kind=DEPARTMENT_KIND_PERSONAL, owner_member_id=owner, frame={"closed": True}
        )

    async def person(self, name: str, *teams: uuid.UUID, **fields: Any) -> uuid.UUID:
        member_id = await member(self.app_session, self.tenant, name)
        async with self.app_session(self.tenant) as db:
            for team in teams:
                db.add(
                    m.OrgMemberDepartment(
                        tenant_id=self.tenant,
                        member_id=member_id,
                        department_id=team,
                        seat_role="dept_viewer",
                    )
                )
            row = await db.get(m.OrgMember, member_id)
            assert row is not None
            for key, value in fields.items():
                setattr(row, key, value)
        return member_id

    async def agent(self, team: uuid.UUID, **fields: Any) -> m.Agent:
        async with self.app_session(self.tenant) as db:
            row = m.Agent(tenant_id=self.tenant, department_id=team, name="Nora", **fields)
            db.add(row)
            await db.flush()
            return row

    async def system(self, conn: m.McpConnection) -> m.McpConnection:
        async with self.app_session(self.tenant) as db:
            db.add(conn)
            await db.flush()
            return conn

    async def release(self, team: uuid.UUID, tool_key: str, areas: Collection[str]) -> None:
        async with self.app_session(self.tenant) as db:
            for area in areas:
                db.add(
                    m.DataAreaRelease(
                        tenant_id=self.tenant, department_id=team, tool_key=tool_key, area=area
                    )
                )

    async def release_agent(
        self, agent: m.Agent, tool_key: str, areas: Collection[str], team: uuid.UUID | None
    ) -> None:
        """`team` None: the outside people the agent answers."""
        async with self.app_session(self.tenant) as db:
            for area in areas:
                db.add(
                    m.AgentDataRelease(
                        tenant_id=self.tenant,
                        agent_id=agent.id,
                        tool_key=tool_key,
                        area=area,
                        department_id=team,
                        audience="department" if team is not None else "conversation",
                    )
                )

    async def add_access(self, agent: m.Agent, tool_key: str = "odoo", **fields: Any) -> None:
        """Which login the agent uses."""
        async with self.app_session(self.tenant) as db:
            db.add(
                m.AgentToolAccess(
                    tenant_id=self.tenant, agent_id=agent.id, tool_key=tool_key, **fields
                )
            )

    async def change(self, model: type[Any], row_id: uuid.UUID, **fields: Any) -> None:
        async with self.app_session(self.tenant) as db:
            row = await db.get(model, row_id)
            assert row is not None
            for key, value in fields.items():
                setattr(row, key, value)

    async def actor(self, member_id: uuid.UUID) -> HumanActor:
        async with self.app_session(self.tenant) as db:
            row = await db.get(m.OrgMember, member_id)
            assert row is not None
            principal = Principal(
                subject=row.subject, tenant_id=self.tenant, role="org_admin", kind="operator"
            )
            return HumanActor(principal, row, await scope_for_member(db, row))


def in_days(days: float) -> dt.datetime:
    return dt.datetime.now(dt.UTC) + dt.timedelta(days=days)

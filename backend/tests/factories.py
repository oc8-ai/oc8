"""Shared test factories.

Plain async functions, not fixtures -- a caller supplies the `app_session`
factory (see `tests/conftest.py::AppSessionFactory`) the same way every other
test in this suite does, so a factory here cannot accidentally create rows
under a tenant different from the one a caller's own session is bound to.
"""

from __future__ import annotations

import uuid
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m
from oc8.agents.versioning import publish_version
from oc8.runtime.person import FOR_MEMBER, person_behind
from tests.conftest import AppSessionFactory


async def _make_agent(app_session: AppSessionFactory, **overrides: Any) -> m.Agent:
    """Create a fresh tenant + department + agent, publish it as v1 via
    `publish_version`, and return the (detached) agent.

    `overrides` are passed straight to `m.Agent(...)`, so a caller can set
    e.g. `mission="…"` or `is_team_lead=True` without this helper growing a
    parameter per column. `tenant_id` may be overridden too, to put the
    agent in a caller-chosen tenant (e.g. one it also seeded other rows
    into); by default each call gets its own fresh tenant so tests never
    collide the way a shared tenant would (see `ACME_TENANT_ID` note in
    tests/conftest.py).
    """
    tenant_id = overrides.pop("tenant_id", None) or uuid.uuid4()
    name = overrides.pop("name", "Test Agent")
    async with app_session(tenant_id) as db:
        dept = m.Department(tenant_id=tenant_id, name="Eng", frame={})
        db.add(dept)
        await db.flush()

        agent = m.Agent(
            tenant_id=tenant_id,
            department_id=dept.id,
            name=name,
            **overrides,
        )
        db.add(agent)
        await db.flush()

        await publish_version(db, agent, origin="system")
    return agent


async def flow_owner_department(app_session: AppSessionFactory, tenant_id: uuid.UUID) -> uuid.UUID:
    """A live department a flow spec may name as its owner
    (`trigger.from_department_id`), which publishing now requires. One per
    tenant, deterministic, so shared tenants without per-test rollback (ACME)
    reuse it."""
    department_id = uuid.uuid5(tenant_id, "tests/flow-owner")
    async with app_session(tenant_id) as db:
        if await db.get(m.Department, department_id) is None:
            db.add(m.Department(id=department_id, tenant_id=tenant_id, name="Flow owner"))
            await db.flush()
    return department_id


async def with_person_id(
    db: AsyncSession, tenant_id: uuid.UUID, context: dict[str, Any], *, mint: bool = False
) -> dict[str, Any]:
    """`context` as core stores it: beside the sign-in name of a run's person,
    their member id -- the id it acts through, when it names whom it acts for.
    For a chat's run it is who wrote the turn. Unchanged when no live member has
    the name, unless `mint` creates one (a member whose first request
    comes later)."""
    name = person_behind(context)
    if name is None:
        return context
    member_id = await db.scalar(
        select(m.OrgMember.id).where(
            m.OrgMember.tenant_id == tenant_id,
            m.OrgMember.subject == name,
            m.OrgMember.deleted_at.is_(None),
        )
    )
    if member_id is None and mint:
        member = m.OrgMember(tenant_id=tenant_id, subject=name, subject_uuid=uuid.uuid4())
        db.add(member)
        await db.flush()
        member_id = member.id
    if member_id is None:
        return context
    acts = context.get("originating_operator") and not context.get("chat_session_id")
    key = "on_behalf_of" if acts else FOR_MEMBER
    return {key: str(member_id), **context}

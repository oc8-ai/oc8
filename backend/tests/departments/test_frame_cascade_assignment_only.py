"""The department tool cascade writes each agent's assignment only: on or
off as the department now has it, the agent's login kept, never a
guardrail field (those live in the agent's rules)."""

from __future__ import annotations

import uuid

import pytest

from oc8 import models as m
from oc8.departments.frames import cascade_department_tools_change
from tests.conftest import AppSessionFactory

pytestmark = pytest.mark.asyncio

RICH = {
    "enabled": True,
    "read": True,
    "modify": False,
    "approval_eur": 0,
    "approval_actions": ["read"],
    "only": ["mail_read"],
    "limits": [{"tools": ["mail_read"], "max": 3, "per": "day"}],
}


async def _agent(db: object, tenant: uuid.UUID, dept: m.Department, narrowing: dict) -> m.Agent:
    agent = m.Agent(
        tenant_id=tenant,
        department_id=dept.id,
        name=f"A-{uuid.uuid4().hex[:6]}",
        narrowing=narrowing,
        definition={},
        guardrails={"schema_version": 1, "basic": "ausgewogen", "rules": []},
    )
    db.add(agent)  # type: ignore[attr-defined]
    return agent


async def test_cascade_writes_assignment_only(app_session: AppSessionFactory) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        dept = m.Department(tenant_id=tenant, name="Support", frame={"tools": {}})
        db.add(dept)
        await db.flush()
        fresh = await _agent(db, tenant, dept, {})
        logged_in = await _agent(
            db, tenant, dept, {"tools": {"mail": {"enabled": False, "connection_id": "c-1"}}}
        )
        await db.flush()
        await cascade_department_tools_change(
            db, old_tools={}, new_tools={"mail": RICH}, agents=[fresh, logged_in]
        )
        assert fresh.narrowing["tools"]["mail"] == {"enabled": True, "read": True, "modify": True}
        assert logged_in.narrowing["tools"]["mail"] == {
            "enabled": True,
            "read": True,
            "modify": True,
            "connection_id": "c-1",
        }


async def test_personal_cascade_takes_the_closed_frames_rights(
    app_session: AppSessionFactory,
) -> None:
    """A closed frame is the admin's floor: the entry claims no more than it."""
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        dept = m.Department(tenant_id=tenant, name="Mine", frame={"closed": True, "tools": {}})
        db.add(dept)
        await db.flush()
        agent = await _agent(db, tenant, dept, {})
        await db.flush()
        await cascade_department_tools_change(
            db, old_tools={}, new_tools={"mail": RICH}, agents=[agent], clip_to_frame=True
        )
        assert agent.narrowing["tools"]["mail"] == {
            "enabled": True,
            "read": True,
            "modify": False,
            "approval_eur": 0,
        }

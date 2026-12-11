"""PUT /agents/{id}/template-sharing -- an owner shares an agent as an
organisation template. The flag is an operational setting like `test_gate`:
written straight to the column, never versioned, never a working-copy change."""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import pytest
from asgi_lifespan import LifespanManager
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select

from oc8 import models as m
from oc8.agents.versioning import draft_status
from oc8.auth import get_identity_provider
from oc8.authz.permissions import SEAT_VIEWER
from oc8.main import create_app
from tests.conftest import AppSessionFactory
from tests.factories import _make_agent

pytestmark = pytest.mark.asyncio


def _h(tenant: uuid.UUID, subject: str = "u", role: str = "org_admin") -> dict[str, str]:
    token = get_identity_provider().mint(tenant_id=tenant, subject=subject, role=role)
    return {"Authorization": f"Bearer {token}"}


@asynccontextmanager
async def _http() -> AsyncIterator[AsyncClient]:
    app = create_app()
    async with LifespanManager(app):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
            yield c


def _url(agent_id: uuid.UUID) -> str:
    return f"/api/v1/agents/{agent_id}/template-sharing"


async def test_owner_can_share_personal_agent(app_session: AppSessionFactory) -> None:
    agent = await _make_agent(app_session)
    async with _http() as c:
        r = await c.put(_url(agent.id), json={"enabled": True}, headers=_h(agent.tenant_id))
        assert r.status_code == 200, r.text
        assert r.json()["sharedAsTemplate"] is True
        read = await c.get(f"/api/v1/agents/{agent.id}", headers=_h(agent.tenant_id))
        assert read.json()["sharedAsTemplate"] is True

    async with app_session(agent.tenant_id) as db:
        row = await db.get(m.Agent, agent.id)
        assert row is not None
        assert row.shared_as_template is True
        events = (
            (
                await db.execute(
                    select(m.AuditEvent).where(
                        m.AuditEvent.action == "agent.template_sharing.updated"
                    )
                )
            )
            .scalars()
            .all()
        )
        assert len(events) == 1
        assert events[0].resource["agent_id"] == str(agent.id)
        assert events[0].resource["before"] == {"shared_as_template": False}
        assert events[0].resource["after"] == {"shared_as_template": True}


async def test_non_writer_cannot_share(app_session: AppSessionFactory) -> None:
    """A toggle holder in another department is refused like a missing agent."""
    agent = await _make_agent(app_session)
    async with app_session(agent.tenant_id) as db:
        other = m.Department(tenant_id=agent.tenant_id, name="Other", frame={})
        db.add(other)
        member = m.OrgMember(
            tenant_id=agent.tenant_id,
            subject="elsewhere",
            subject_uuid=uuid.uuid5(uuid.NAMESPACE_URL, "oc8:subject:elsewhere"),
        )
        db.add(member)
        await db.flush()
        db.add(
            m.OrgMemberDepartment(
                tenant_id=agent.tenant_id,
                member_id=member.id,
                department_id=other.id,
                seat_role=SEAT_VIEWER,
                agent_manage=True,
            )
        )
    async with _http() as c:
        r = await c.put(
            _url(agent.id),
            json={"enabled": True},
            headers=_h(agent.tenant_id, "elsewhere", "member"),
        )
    assert r.status_code == 404, r.text
    async with app_session(agent.tenant_id) as db:
        row = await db.get(m.Agent, agent.id)
        assert row is not None
        assert row.shared_as_template is False


async def test_tenant_assistant_refused(app_session: AppSessionFactory) -> None:
    agent = await _make_agent(app_session, is_tenant_assistant=True)
    async with _http() as c:
        r = await c.put(_url(agent.id), json={"enabled": True}, headers=_h(agent.tenant_id))
    assert r.status_code == 409, r.text


async def test_sharing_is_not_versioned(app_session: AppSessionFactory) -> None:
    agent = await _make_agent(app_session)
    async with app_session(agent.tenant_id) as db:
        row = await db.get(m.Agent, agent.id)
        assert row is not None
        before = row.current_version_id
        assert (await draft_status(db, row)).dirty is False
    async with _http() as c:
        r = await c.put(_url(agent.id), json={"enabled": True}, headers=_h(agent.tenant_id))
        assert r.status_code == 200, r.text
    async with app_session(agent.tenant_id) as db:
        row = await db.get(m.Agent, agent.id)
        assert row is not None
        status = await draft_status(db, row)
        assert status.dirty is False
        assert status.changed_fields == ()
        assert row.current_version_id == before

"""PUT /agents/{id}/web-search -- an agent's own "Web search" switch
(`definition["web_search"]`): on for an agent that never had it set, written
to the working copy like every other behavioural field, and not offered for
the tenant Assistant, whose web search is the person's per-message switch."""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import pytest
from asgi_lifespan import LifespanManager
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select

from oc8 import models as m
from oc8.auth import get_identity_provider
from oc8.main import create_app
from oc8.websearch.service import agent_switch
from tests.conftest import AppSessionFactory

pytestmark = pytest.mark.asyncio


def _h(tenant: uuid.UUID, role: str = "org_admin") -> dict[str, str]:
    token = get_identity_provider().mint(tenant_id=tenant, subject="u", role=role)
    return {"Authorization": f"Bearer {token}"}


@asynccontextmanager
async def _http() -> AsyncIterator[AsyncClient]:
    app = create_app()
    async with LifespanManager(app):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
            yield c


async def _agent(
    app_session: AppSessionFactory,
    tenant: uuid.UUID,
    *,
    definition: dict[str, Any] | None = None,
    assistant: bool = False,
) -> uuid.UUID:
    async with app_session(tenant) as db:
        dept = m.Department(tenant_id=tenant, name="Support", frame={})
        db.add(dept)
        await db.flush()
        agent = m.Agent(
            tenant_id=tenant,
            department_id=dept.id,
            name="Nora",
            definition={"oc8_agent": 1, "max_steps": 12} if definition is None else definition,
            is_tenant_assistant=assistant,
        )
        db.add(agent)
        await db.flush()
        return agent.id


async def test_an_agent_without_the_key_reads_as_on(app_session: AppSessionFactory) -> None:
    tenant = uuid.uuid4()
    agent_id = await _agent(app_session, tenant)
    async with _http() as c:
        r = await c.get(f"/api/v1/agents/{agent_id}", headers=_h(tenant))
    assert r.status_code == 200, r.text
    assert r.json()["webSearch"] is True


async def test_an_admin_switches_it_off_and_on_again(app_session: AppSessionFactory) -> None:
    tenant = uuid.uuid4()
    agent_id = await _agent(app_session, tenant)
    async with _http() as c:
        r = await c.put(
            f"/api/v1/agents/{agent_id}/web-search", json={"enabled": False}, headers=_h(tenant)
        )
        assert r.status_code == 200, r.text
        assert r.json()["webSearch"] is False
        read = await c.get(f"/api/v1/agents/{agent_id}", headers=_h(tenant))
        assert read.json()["webSearch"] is False

    async with app_session(tenant) as db:
        agent = await db.get(m.Agent, agent_id)
        assert agent is not None
        assert agent.definition["web_search"] is False
        assert not agent_switch(agent.definition)
        # Other definition keys survive.
        assert agent.definition["max_steps"] == 12
        events = (
            (
                await db.execute(
                    select(m.AuditEvent).where(m.AuditEvent.action == "agent.web_search.updated")
                )
            )
            .scalars()
            .all()
        )
        assert len(events) == 1
        assert events[0].resource["agent_id"] == str(agent_id)
        assert events[0].resource["before"] == {"web_search": True}
        assert events[0].resource["after"] == {"web_search": False}

    async with _http() as c:
        r = await c.put(
            f"/api/v1/agents/{agent_id}/web-search", json={"enabled": True}, headers=_h(tenant)
        )
        assert r.status_code == 200, r.text
        assert r.json()["webSearch"] is True
    async with app_session(tenant) as db:
        agent = await db.get(m.Agent, agent_id)
        assert agent is not None
        assert agent.definition["web_search"] is True


@pytest.mark.parametrize("body", [{}, {"enabled": "sometimes"}, {"enabled": None}])
async def test_anything_but_a_boolean_is_refused(
    app_session: AppSessionFactory, body: dict[str, object]
) -> None:
    tenant = uuid.uuid4()
    agent_id = await _agent(app_session, tenant)
    async with _http() as c:
        r = await c.put(f"/api/v1/agents/{agent_id}/web-search", json=body, headers=_h(tenant))
    assert r.status_code == 422, r.text


async def test_the_assistant_has_no_switch_of_its_own(app_session: AppSessionFactory) -> None:
    tenant = uuid.uuid4()
    agent_id = await _agent(app_session, tenant, assistant=True)
    async with _http() as c:
        r = await c.put(
            f"/api/v1/agents/{agent_id}/web-search", json={"enabled": False}, headers=_h(tenant)
        )
    assert r.status_code == 409, r.text
    async with app_session(tenant) as db:
        agent = await db.get(m.Agent, agent_id)
        assert agent is not None
        assert "web_search" not in agent.definition


async def test_a_member_without_agent_write_may_not(app_session: AppSessionFactory) -> None:
    tenant = uuid.uuid4()
    agent_id = await _agent(app_session, tenant)
    async with _http() as c:
        r = await c.put(
            f"/api/v1/agents/{agent_id}/web-search",
            json={"enabled": False},
            headers=_h(tenant, role="member"),
        )
    assert r.status_code == 403, r.text

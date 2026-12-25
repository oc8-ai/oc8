"""`POST /agents/{id}/run` with a connection named: only one the agent's own
runs get, and no word on whether any other exists."""

from __future__ import annotations

import uuid
from typing import Any

import pytest
from httpx import Response
from sqlalchemy import func, select

from oc8 import models as m
from oc8.connections.tool_connection import CONNECTED_KEY, RETIRED_KEY
from tests.conftest import AppSessionFactory
from tests.connections.helpers import api, credential_row, enable_plugin_row, headers
from tests.data_rights.rights import World, custom, odoo
from tests.events.polled import organisation

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("shipped_capas", "_queue")]

OPEN = {"enabled": True, "read": True, "modify": True}


@pytest.fixture
def _queue(monkeypatch: pytest.MonkeyPatch) -> None:
    class _Queue:
        async def enqueue(self, *, run_id: uuid.UUID, tenant_id: uuid.UUID) -> None:
            return None

    monkeypatch.setattr("oc8.runtime.intake.get_run_queue", _Queue)


@pytest.fixture
async def world(app_session: AppSessionFactory) -> World:
    world = World(app_session)
    await organisation(app_session, world.tenant)
    await enable_plugin_row(app_session, world.tenant, "odoo_mcp")
    await credential_row(app_session, world.tenant, owner=None)
    return world


async def _server(world: World, name: str, team: uuid.UUID | None, **fields: Any) -> uuid.UUID:
    row = custom(world.tenant, name)
    row.connected, row.department_id = True, team
    for key, value in fields.items():
        setattr(row, key, value)
    return (await world.system(row)).id


async def _run(world: World, agent: m.Agent, conn: uuid.UUID | None) -> Response:
    body = {"task": "go"} | ({"mcpConnectionId": str(conn)} if conn else {})
    async with api() as client:
        return await client.post(
            f"/api/v1/agents/{agent.id}/run",
            json=body,
            headers=headers(world.tenant, "admin@acme.test", "org_admin"),
        )


async def test_only_a_connection_the_agent_gets_by_itself_can_be_named(world: World) -> None:
    keys = ("billing", "theirs", "stock", "closed", "loose", "old", "odoo")
    frame = {"tools": dict.fromkeys(keys, OPEN)}
    sales = await world.team("Sales", frame=frame)
    support = await world.team("Support", frame=frame)
    narrowing = {"tools": {"closed": {"enabled": False}}}
    agent = await world.agent(sales, status="running", narrowing=narrowing)
    shared = odoo(world.tenant)
    shared.connected = True
    allowed = {
        "its department's": await _server(world, "billing", sales),
        "the shared one of an integration": (await world.system(shared)).id,
    }
    elsewhere = World(world.app_session)
    refused = {
        "another department's": await _server(world, "theirs", support),
        "another department's of a name it has": await _server(world, "billing", support),
        "one its frame does not list": await _server(world, "unlisted", support),
        "one switched off for it": await _server(world, "closed", sales),
        "one in no department": await _server(world, "loose", None),
        "a retired one": await _server(
            world, "old", None, connected=False, config={RETIRED_KEY: str(uuid.uuid4())}
        ),
        "another organisation's": await _server(elsewhere, "billing", sales),
        "none": uuid.uuid4(),
    }
    for what, conn in allowed.items():
        r = await _run(world, agent, conn)
        assert r.status_code == 200, (what, r.text)
    answers = {}
    for what, conn in refused.items():
        r = await _run(world, agent, conn)
        answers[what] = (r.status_code, r.text)
    assert set(answers.values()) == {(422, '{"detail":{"code":"connection_not_available"}}')}, (
        answers
    )
    assert (await _run(world, agent, None)).status_code == 200
    async with world.app_session(world.tenant) as db:
        stored = await db.scalars(select(m.AgentRun.context["mcp_connection_id"].astext))
        assert sorted(filter(None, stored)) == sorted(str(c) for c in allowed.values())
        # Asking stores no connection either.
        assert await db.scalar(select(func.count()).select_from(m.McpConnection)) == 8


async def test_a_login_the_agent_was_given_can_be_named_and_another_cannot(world: World) -> None:
    ours = await credential_row(world.app_session, world.tenant, owner=None, name="ours")
    other = await credential_row(world.app_session, world.tenant, owner=None, name="other")
    mine = await _server(world, "crm", None, credential_id=ours)
    not_mine = await _server(world, "crm", None, credential_id=other)
    sales = await world.team("Sales", frame={"tools": {"crm": OPEN}})
    agent = await world.agent(
        sales, status="running", narrowing={"tools": {"crm": {**OPEN, "connection_id": str(mine)}}}
    )
    assert (await _run(world, agent, mine)).status_code == 200
    r = await _run(world, agent, not_mine)
    assert (r.status_code, r.json()["detail"]) == (422, {"code": "connection_not_available"})


async def test_the_run_knows_whether_the_named_system_was_connected(world: World) -> None:
    """Disconnected while the run is queued is disconnected for it; a shipped
    tool that was not connected when it was named is not."""
    sales = await world.team("Sales", frame={"tools": {"billing": OPEN, "odoo": OPEN}})
    agent = await world.agent(sales, status="running")
    billing = await _server(world, "billing", sales)
    shipped = (await world.system(odoo(world.tenant))).id
    noted = {}
    for conn in (billing, shipped):
        r = await _run(world, agent, conn)
        assert r.status_code == 200, r.text
        async with world.app_session(world.tenant) as db:
            run = await db.get_one(m.AgentRun, uuid.UUID(r.json()["id"]))
            noted[conn] = run.context.get(CONNECTED_KEY)
    assert noted == {billing: [str(billing)], shipped: None}

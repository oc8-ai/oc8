"""A row made on the fly for a custom capa's tool carries the server's mark,
as the row made on enabling does: without it the system belongs to no data
area and every call of it is blocked (`oc8.data_rights.areas`)."""

from __future__ import annotations

import pytest
from sqlalchemy import select, update

from oc8 import models as m
from oc8.authz.pdp import ToolPolicy
from oc8.connections.access import binding_fingerprint
from oc8.connections.usable import direct_connection
from oc8.data_rights.areas import CUSTOM_CAPA_KEY
from tests.conftest import AppSessionFactory
from tests.connections.test_login_resolver import (  # noqa: F401 -- `_test_pack` is autouse
    KEY,
    PLUGIN,
    _login,
    _test_pack,
)
from tests.connections.test_tool_connection import _offered, _world

pytestmark = pytest.mark.asyncio


async def _origin(app_session: AppSessionFactory, agent: m.Agent, origin: str) -> None:
    async with app_session(agent.tenant_id) as db:
        await db.execute(update(m.Capa).where(m.Capa.name == PLUGIN).values(origin=origin))


async def _digest(app_session: AppSessionFactory, agent: m.Agent) -> str:
    async with app_session(agent.tenant_id) as db:
        live = await db.get(m.Agent, agent.id)
        assert live is not None
        return await binding_fingerprint(db, live, KEY, version_id=agent.current_version_id)


@pytest.mark.parametrize(("origin", "marked"), [("custom", True), ("local", False)])
@pytest.mark.parametrize("door", ["agent", "copilot"])
async def test_a_row_made_on_the_fly_is_marked_by_its_capas_origin(
    app_session: AppSessionFactory, door: str, origin: str, marked: bool
) -> None:
    agent, _other = await _world(app_session)
    tenant = agent.tenant_id
    await _origin(app_session, agent, origin)
    await _login(app_session, tenant, name="Everyone", all_departments=True)
    before = await _digest(app_session, agent)
    if door == "agent":
        assert len(await _offered(app_session, agent)) == 1
    else:
        policy = ToolPolicy.from_json({"enabled": True, "read": True})
        async with app_session(tenant) as db:
            assert await direct_connection(
                db,
                tenant_id=tenant,
                tool_key=KEY,
                departments=[(agent.department_id, policy)],
                right="read",
            )
    async with app_session(tenant) as db:
        row = (await db.scalars(select(m.McpConnection))).one()
        assert (row.config.get(CUSTOM_CAPA_KEY) is True) is marked
    assert await _digest(app_session, agent) == before


@pytest.mark.parametrize("owned", [True, False])
async def test_the_mark_leaves_a_confirmation_standing(
    app_session: AppSessionFactory, owned: bool
) -> None:
    """The upgrade adds it to existing rows; nobody changed the setup."""
    agent, _other = await _world(app_session)
    await _login(app_session, agent.tenant_id, name="Everyone", all_departments=True)
    await _offered(app_session, agent)
    async with app_session(agent.tenant_id) as db:
        row = (await db.scalars(select(m.McpConnection))).one()
        row.department_id = agent.department_id if owned else None
    before = await _digest(app_session, agent)
    async with app_session(agent.tenant_id) as db:
        row = (await db.scalars(select(m.McpConnection))).one()
        row.config = {**row.config, CUSTOM_CAPA_KEY: True}
    assert await _digest(app_session, agent) == before
    async with app_session(agent.tenant_id) as db:
        row = (await db.scalars(select(m.McpConnection))).one()
        row.config = {**row.config, "command": "other"}
    assert await _digest(app_session, agent) != before

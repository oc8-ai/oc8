"""The Odoo login's switch between the add-on and the direct way, from the
stored login to the environment the bridge starts with."""

from __future__ import annotations

import json
import uuid
from collections.abc import AsyncIterator, Iterator
from pathlib import Path
from typing import Any

import pytest

from oc8 import models as m
from oc8.agent import mcp_pool
from oc8.capas.discovery import find_plugin, invalidate_discovery_cache
from oc8.capas.manifest import parse_manifest
from oc8.connections.runtime_env import McpLaunchEnv, pool_launch, run_mcp_env
from oc8.credentials.enablement import set_departments
from oc8.credentials.service import create_credential, update_credential
from tests.agents.test_mcp_pool import _FakeSession
from tests.conftest import AppSessionFactory
from tests.connections.helpers import enable_plugin_row

pytestmark = pytest.mark.asyncio

CAPAS = Path(__file__).resolve().parents[3] / "capas"
FRAME = {"tools": {"odoo": {"enabled": True, "read": True, "modify": True}}}
LOGIN = {
    "url": "https://odoo.acme.test",
    "database": "acme",
    "username": "bot@acme.test",
    "password": "pw",
}
AREAS = '{"area_contacts":"write","area_crm":"read"}'


@pytest.fixture(autouse=True)
def _fresh_discovery(_connection_settings: None) -> Iterator[None]:
    invalidate_discovery_cache()
    yield
    invalidate_discovery_cache()


@pytest.fixture(autouse=True)
async def _pool(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[None]:
    monkeypatch.setattr("oc8.agent.mcp_client.McpSession", _FakeSession)
    _FakeSession.opened = _FakeSession.closed = 0
    await mcp_pool.close_all()
    yield
    await mcp_pool.close_all()


def _shipped_config() -> dict[str, Any]:
    found = find_plugin("odoo_mcp", [str(CAPAS)])
    assert found is not None and found.manifest is not None, found and found.error
    pack = parse_manifest(found.manifest).tool_pack
    assert pack is not None
    config = dict(pack.connections[0].config)
    return {**config, "_plugin_name": "odoo_mcp", "_connection_key": "primary"}


async def _tool(
    app_session: AppSessionFactory, tenant: uuid.UUID, *, env: dict[str, str] | None = None
) -> uuid.UUID:
    """The tool's one row. `env`: what an earlier setup may have left on it."""
    config = _shipped_config()
    config["env"] = {**config["env"], **(env or {})}
    async with app_session(tenant) as db:
        row = m.McpConnection(
            tenant_id=tenant, name="odoo", server_url="", transport="stdio", config=config
        )
        db.add(row)
        await db.flush()
        row_id = row.id
    await enable_plugin_row(app_session, tenant, "odoo_mcp")
    return row_id


async def _department_run(
    app_session: AppSessionFactory, tenant: uuid.UUID, login: uuid.UUID, name: str = "Sales"
) -> uuid.UUID:
    """A run of an agent in a department of its own that `login` is enabled for."""
    async with app_session(tenant) as db:
        department = m.Department(tenant_id=tenant, name=name, frame=FRAME)
        db.add(department)
        await db.flush()
        agent = m.Agent(tenant_id=tenant, department_id=department.id, name=f"{name} agent")
        db.add(agent)
        await db.flush()
        run = m.AgentRun(tenant_id=tenant, agent_id=agent.id, source="manual", context={})
        db.add(run)
        cred = await db.get(m.Credential, login)
        assert cred is not None
        await set_departments(db, cred, department_ids={department.id}, all_departments=False)
        await db.flush()
        return run.id


async def _new_login(
    app_session: AppSessionFactory, tenant: uuid.UUID, name: str = "Odoo", **values: str
) -> uuid.UUID:
    async with app_session(tenant) as db:
        cred = await create_credential(
            db,
            tenant_id=tenant,
            name=name,
            credential_type="odoo_login",
            field_values={**LOGIN, **values},
        )
        return cred.id


async def _login_from_before(app_session: AppSessionFactory, tenant: uuid.UUID) -> uuid.UUID:
    """Saved when the login type had no switch."""
    login = await _new_login(app_session, tenant)
    async with app_session(tenant) as db:
        cred = await db.get(m.Credential, login)
        assert cred is not None
        kept = ("url", "database", "username")
        cred.field_values = {key: cred.field_values[key] for key in kept}
    return login


async def _launch(
    app_session: AppSessionFactory, tenant: uuid.UUID, row: uuid.UUID, run: uuid.UUID
) -> tuple[McpLaunchEnv, dict[str, Any]]:
    async with app_session(tenant) as db:
        conn, run_row = await db.get(m.McpConnection, row), await db.get(m.AgentRun, run)
        assert conn is not None and run_row is not None
        launch = await run_mcp_env(db, run=run_row, conn=conn, tool="search_records")
        return launch, pool_launch(conn, launch)


async def test_a_login_from_before_the_switch_stays_on_the_add_on(
    app_session: AppSessionFactory,
) -> None:
    tenant = uuid.uuid4()
    row = await _tool(app_session, tenant)
    login = await _login_from_before(app_session, tenant)
    run = await _department_run(app_session, tenant, login)
    launch, _ = await _launch(app_session, tenant, row, run)
    assert launch.env["ODOO_URL"] == LOGIN["url"] and launch.env["ODOO_API_KEY"] == "pw"
    assert not {"ODOO_ACCESS", "ODOO_MODELS"} & set(launch.env)

    async with app_session(tenant) as db:
        await update_credential(
            db,
            tenant_id=tenant,
            credential_id=login,
            name="Renamed",
            field_values={"password": "new", "access": "module"},
        )
    launch, _ = await _launch(app_session, tenant, row, run)
    assert launch.env["ODOO_API_KEY"] == "new"
    assert not {"ODOO_ACCESS", "ODOO_MODELS"} & set(launch.env)


async def test_what_is_left_on_the_tools_row_does_not_replace_the_logins_choice(
    app_session: AppSessionFactory,
) -> None:
    tenant = uuid.uuid4()
    left = {"ODOO_ACCESS": "direct", "ODOO_MODELS": '{"area_sales":"delete"}'}
    row = await _tool(app_session, tenant, env=left)
    login = await _login_from_before(app_session, tenant)
    run = await _department_run(app_session, tenant, login)
    launch, _ = await _launch(app_session, tenant, row, run)
    assert not {"ODOO_ACCESS", "ODOO_MODELS"} & set(launch.env)

    async with app_session(tenant) as db:
        await update_credential(
            db, tenant_id=tenant, credential_id=login, field_values={"access": "direct"}
        )
    launch, _ = await _launch(app_session, tenant, row, run)
    # No area chosen, so nothing is open: never what the row had.
    assert launch.env["ODOO_ACCESS"] == "direct" and "ODOO_MODELS" not in launch.env


async def test_a_direct_login_brings_its_areas(app_session: AppSessionFactory) -> None:
    tenant = uuid.uuid4()
    row = await _tool(app_session, tenant)
    login = await _new_login(app_session, tenant, access="direct", models=AREAS)
    run = await _department_run(app_session, tenant, login)
    launch, _ = await _launch(app_session, tenant, row, run)
    assert launch.env["ODOO_ACCESS"] == "direct"
    assert json.loads(launch.env["ODOO_MODELS"]) == json.loads(AREAS)


async def test_switching_a_login_starts_a_new_bridge_on_the_next_call(
    app_session: AppSessionFactory,
) -> None:
    tenant = uuid.uuid4()
    row = await _tool(app_session, tenant)
    login = await _login_from_before(app_session, tenant)
    run = await _department_run(app_session, tenant, login)

    async def call() -> dict[str, str]:
        launch, pooled = await _launch(app_session, tenant, row, run)
        await mcp_pool.call(row, tool="search_records", arguments={}, **pooled)
        await mcp_pool.drain_closes()
        return launch.env

    async def edit(**values: str) -> None:
        async with app_session(tenant) as db:
            # Without the password: neither field asks for it again.
            await update_credential(
                db, tenant_id=tenant, credential_id=login, field_values=dict(values)
            )

    await call()
    await call()
    assert (_FakeSession.opened, _FakeSession.closed) == (1, 0)

    await edit(access="direct", models=AREAS)
    assert (await call())["ODOO_ACCESS"] == "direct"
    assert (_FakeSession.opened, _FakeSession.closed) == (2, 1)

    await edit(models='{"area_crm":"read"}')
    assert (await call())["ODOO_MODELS"] == '{"area_crm":"read"}'
    assert (_FakeSession.opened, _FakeSession.closed) == (3, 2)

    await edit(access="module")
    assert (await call()).get("ODOO_ACCESS") in (None, "module")
    assert (_FakeSession.opened, _FakeSession.closed) == (4, 3)


async def test_two_departments_use_one_tool_each_its_own_way(
    app_session: AppSessionFactory,
) -> None:
    tenant = uuid.uuid4()
    row = await _tool(app_session, tenant)
    old = await _login_from_before(app_session, tenant)
    new = await _new_login(app_session, tenant, "Direct", access="direct", models=AREAS)
    through = await _department_run(app_session, tenant, old, "Service")
    direct = await _department_run(app_session, tenant, new, "Sales")
    ways = []
    for run in (through, direct, through, direct):
        launch, pooled = await _launch(app_session, tenant, row, run)
        await mcp_pool.call(row, tool="search_records", arguments={}, **pooled)
        ways.append(launch.env.get("ODOO_ACCESS", ""))
    assert ways == ["", "direct", "", "direct"]
    # Neither takes the other's session, nor closes it.
    assert (_FakeSession.opened, _FakeSession.closed) == (2, 0)

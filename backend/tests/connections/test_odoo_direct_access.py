"""The Odoo login's switch between the add-on and the direct way, from the
stored login to the environment the bridge starts with."""

from __future__ import annotations

import json
import uuid
from collections.abc import AsyncIterator, Iterator
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import select

from oc8 import models as m
from oc8.agent import engine, mcp_pool
from oc8.agent.mcp_env import resolve_mcp_env
from oc8.auth import get_identity_provider
from oc8.capas.discovery import find_plugin, invalidate_discovery_cache
from oc8.capas.manifest import parse_manifest
from oc8.connections.access import ConnectionRequired
from oc8.connections.runtime_env import McpLaunchEnv, listing_notice, pool_launch, run_mcp_env
from oc8.credentials.enablement import set_departments
from oc8.credentials.service import create_credential, update_credential
from oc8.guardrails import setup_read
from tests.agents.test_mcp_pool import _FakeSession
from tests.conftest import AppSessionFactory
from tests.connections.helpers import api, enable_plugin_row, headers
from tests.data_rights.rights import NOBODY_ASKED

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
    app_session: AppSessionFactory,
    tenant: uuid.UUID,
    *,
    env: dict[str, str] | None = None,
    launch: dict[str, Any] | None = None,
    name: str = "odoo",
) -> uuid.UUID:
    """The tool's one row. `env`: what an earlier setup may have left on it.
    `launch`: what it starts instead of the capa's own."""
    config = {**_shipped_config(), **(launch or {})}
    config["env"] = {**config["env"], **(env or {})}
    async with app_session(tenant) as db:
        row = m.McpConnection(
            tenant_id=tenant, name=name, server_url="", transport="stdio", config=config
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


#: What the capa shipped before its own bridge: it knows no switch.
OLD_LAUNCH = {"command": "uv", "args": ["tool", "run", "mcp-server-odoo==0.9.0"]}


async def test_an_old_launch_refuses_a_direct_login(app_session: AppSessionFactory) -> None:
    tenant = uuid.uuid4()
    row = await _tool(app_session, tenant, launch=OLD_LAUNCH)
    login = await _new_login(app_session, tenant, access="direct", models=AREAS)
    run = await _department_run(app_session, tenant, login)
    async with app_session(tenant) as db:
        conn, run_row = await db.get(m.McpConnection, row), await db.get(m.AgentRun, run)
        assert conn is not None and run_row is not None
        with pytest.raises(ConnectionRequired) as refused:
            await run_mcp_env(db, run=run_row, conn=conn, tool="search_records")
        assert refused.value.reason == "update_required"
        assert "update" in str(refused.value).lower()
        assert run_row.context["connection_required"]["reason"] == "update_required"

    # Once the row starts what the capa declares, the same login works.
    async with app_session(tenant) as db:
        conn = await db.get(m.McpConnection, row)
        assert conn is not None
        conn.config = _shipped_config()
    launch, _ = await _launch(app_session, tenant, row, run)
    assert launch.env["ODOO_ACCESS"] == "direct"


@pytest.mark.parametrize("key", [None, "gone"])
async def test_a_row_that_names_no_connection_of_the_capa_is_refused_too(
    app_session: AppSessionFactory, key: str | None
) -> None:
    """It gets the login's values all the same (`integration_for_connection`)."""
    tenant = uuid.uuid4()
    row = await _tool(app_session, tenant, launch={**OLD_LAUNCH, "_connection_key": key})
    login = await _new_login(app_session, tenant, access="direct", models=AREAS)
    run = await _department_run(app_session, tenant, login)
    with pytest.raises(ConnectionRequired) as refused:
        await _launch(app_session, tenant, row, run)
    assert refused.value.reason == "update_required"


async def test_an_old_launch_keeps_serving_logins_through_the_add_on(
    app_session: AppSessionFactory,
) -> None:
    tenant = uuid.uuid4()
    row = await _tool(app_session, tenant, launch=OLD_LAUNCH, env={"ODOO_ACCESS": "direct"})
    before = await _login_from_before(app_session, tenant)
    chosen = await _new_login(app_session, tenant, "Module", access="module", models=AREAS)
    for login, name in ((before, "Service"), (chosen, "Sales")):
        run = await _department_run(app_session, tenant, login, name)
        launch, pooled = await _launch(app_session, tenant, row, run)
        assert launch.env["ODOO_API_KEY"] == "pw" and pooled["command"] == "uv"


async def test_a_listing_says_why_it_leaves_the_tool_out(app_session: AppSessionFactory) -> None:
    tenant = uuid.uuid4()
    row = await _tool(app_session, tenant, launch=OLD_LAUNCH)
    login = await _new_login(app_session, tenant, access="direct", models=AREAS)
    run = await _department_run(app_session, tenant, login)
    async with app_session(tenant) as db:
        conn, run_row = await db.get(m.McpConnection, row), await db.get(m.AgentRun, run)
        assert conn is not None and run_row is not None
        with pytest.raises(ConnectionRequired):
            await run_mcp_env(db, run=run_row, conn=conn, listing=True)
        assert "connection_required" not in run_row.context
        assert [n["reason"] for n in run_row.context["tool_notices"]] == ["update_required"]
        run_row.context = {}
        notice = await listing_notice(db, run=run_row, conn=conn)
        assert notice is not None and notice.reason == "update_required"


async def test_no_other_way_of_starting_the_server_gets_past_it(
    app_session: AppSessionFactory,
) -> None:
    """The record lookup, an engine session with a run, and every start
    without one: the row's own values, wherever they came from."""
    tenant = uuid.uuid4()
    row = await _tool(app_session, tenant, launch=OLD_LAUNCH)
    held = await _tool(
        app_session, tenant, launch=OLD_LAUNCH, env={"ODOO_ACCESS": "direct"}, name="odoo_old"
    )
    login = await _new_login(app_session, tenant, access="direct", models=AREAS)
    run = await _department_run(app_session, tenant, login)
    async with app_session(tenant) as db:
        conn, run_row = await db.get(m.McpConnection, row), await db.get(m.AgentRun, run)
        old = await db.get(m.McpConnection, held)
        assert conn is not None and run_row is not None and old is not None
        agent = await db.get(m.Agent, run_row.agent_id)
        assert agent is not None
        starts = [
            setup_read._pool_launch(db, agent, conn),
            engine._open_mcp_session(db, tenant_id=tenant, mcp_conn=conn, run=run_row),
            engine._open_mcp_session(db, tenant_id=tenant, mcp_conn=old),
            resolve_mcp_env(db, tenant_id=tenant, cfg=old.config, connection_name=old.name),
        ]
        for start in starts:
            with pytest.raises(ConnectionRequired) as refused:
                await start
            assert refused.value.reason == "update_required"
    assert _FakeSession.opened == 0


async def test_the_connection_test_refuses_it_before_it_asks_the_system(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    tenant = uuid.uuid4()
    row = await _tool(app_session, tenant, launch=OLD_LAUNCH)
    login = await _new_login(app_session, tenant, access="direct", models=AREAS)

    async def never(*args: Any, **kwargs: Any) -> None:
        raise AssertionError("nothing may be asked or started")

    monkeypatch.setattr("oc8.api.v1.mcp._login_check_failure", never)
    monkeypatch.setattr("oc8.api.v1.mcp.open_tool_session", never)
    async with api() as client:
        answer = await client.post(
            f"/api/v1/mcp/connections/{row}/test?credentialId={login}",
            headers=headers(tenant, "op", "org_admin"),
        )
    assert answer.status_code == 200, answer.text
    body = answer.json()
    assert body["connected"] is False and body["health"]["status"] == "error"
    assert "update" in body["health"]["error"].lower()
    assert "connection_required" not in body["health"]["error"]


async def test_the_agents_page_says_the_update_is_missing(app_session: AppSessionFactory) -> None:
    tenant = uuid.uuid4()
    row = await _tool(app_session, tenant, launch=OLD_LAUNCH)
    login = await _new_login(app_session, tenant, access="direct", models=AREAS)
    run = await _department_run(app_session, tenant, login)
    found = find_plugin("odoo_mcp", [str(CAPAS)])
    assert found is not None and found.manifest is not None
    async with app_session(tenant) as db:
        run_row = await db.get(m.AgentRun, run)
        capa = await db.scalar(select(m.Capa).where(m.Capa.name == "odoo_mcp"))
        assert run_row is not None and capa is not None
        agent_id = run_row.agent_id
        version = m.CapaVersion(
            tenant_id=tenant,
            capa_id=capa.id,
            semver="1.0.0",
            manifest=dict(found.manifest),
            artifact_hash=b"",
            permissions=[],
            capabilities=[],
            entry_points={},
        )
        db.add(version)
        await db.flush()
        capa.current_version_id = version.id

    async def shown() -> Any:
        async with api() as client:
            answer = await client.get(
                f"/api/v1/agents/{agent_id}/tool-access/odoo/effective",
                headers=headers(tenant, "root@acme.test", "org_admin"),
            )
        assert answer.status_code == 200, answer.text
        assert answer.json()["credentialId"] == str(login)
        return answer.json()["reason"]

    assert await shown() == "update_required"
    async with app_session(tenant) as db:
        conn = await db.get(m.McpConnection, row)
        assert conn is not None
        conn.config = _shipped_config()
    assert await shown() is None


@pytest.mark.parametrize("own", [False, True], ids=["old-launch", "own-launch"])
@pytest.mark.parametrize("runtime", ["gateway", "isolated"])
async def test_a_runtime_in_a_container_gets_the_same_answer(
    app_session: AppSessionFactory, runtime: str, own: bool
) -> None:
    """Through the routes a container talks to; the capa's own launch shows
    that the call gets as far as the server otherwise."""
    tenant = uuid.uuid4()
    row = await _tool(app_session, tenant, launch={} if own else OLD_LAUNCH)
    login = await _new_login(app_session, tenant, access="direct", models=AREAS)
    run = await _department_run(app_session, tenant, login)
    async with app_session(tenant) as db:
        run_row = await db.get(m.AgentRun, run)
        conn = await db.get(m.McpConnection, row)
        assert run_row is not None and conn is not None
        agent = await db.get(m.Agent, run_row.agent_id)
        assert agent is not None
        agent.status = "running"
        conn.connected = True
        task = m.Task(
            tenant_id=tenant,
            department_id=agent.department_id,
            assigned_agent_id=agent.id,
            title="Look it up",
            state="in_progress",
        )
        db.add(task)
        await db.flush()
        run_row.task_id = task.id
        run_row.state = "running"
        run_row.context = {
            **NOBODY_ASKED,
            "task": "x",
            "mcp_connection_id": str(row),
            "tool_file_arguments": {},
            "tool_file_connections": ["odoo"],
        }
        token = get_identity_provider().mint(
            tenant_id=tenant,
            subject=f"agent:{agent.id}",
            role="agent_default",
            kind="agent",
            scopes=[f"run:{run}"],
        )
    call = {"name": "search_records", "arguments": {"model": "crm.lead"}}
    async with api() as client:
        if runtime == "gateway":
            url = "/mcp"
            body = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": call}
        else:
            url, body = f"/api/v1/internal/agent/{run}/tool", {"id": "c1", **call}
        answer = await client.post(url, json=body, headers={"Authorization": f"Bearer {token}"})
    assert answer.status_code == 200, answer.text
    refused = "connection_required" in answer.text and "under Capas" in answer.text
    assert refused is not own, answer.text
    assert _FakeSession.opened == (1 if own else 0)

"""An Odoo login chooses its way to Odoo and the models it opens (`access`,
`models`). That limits what the login reaches; the areas here limit who may
learn it. Neither opens or stands in for the other."""

from __future__ import annotations

import base64
import re
import uuid
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import select

import oc8
from oc8 import models as m
from oc8.agent import mcp_pool
from oc8.config import get_settings
from oc8.data_rights.releases import system_of
from oc8.data_rights.systems import target_of
from oc8.modelrouter import NeutralTool
from tests.conftest import AppSessionFactory
from tests.connections.helpers import api, credential_row, enable_plugin_row, headers, install
from tests.data_rights.gates import GATES, READ_INVOICES, Gate
from tests.data_rights.rights import World, in_days, odoo

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("shipped_capas", "redis_url")]

INVOICES = '{"account.move":"delete"}'
CONTACTS = '{"area_contacts":"read"}'
#: What the capa started before its own bridge: it knows no direct way.
OLD_LAUNCH = {"command": "uv", "args": ["tool", "run", "mcp-server-odoo==0.9.0"]}


@pytest.fixture(params=GATES)
async def gate(
    request: pytest.FixtureRequest, app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> Any:
    await mcp_pool.close_all()
    yield Gate(request.param, World(app_session), monkeypatch)
    await mcp_pool.close_all()


async def _direct(world: World, login: uuid.UUID, models: str) -> None:
    """The login takes the direct way, open for `models`."""
    async with world.app_session(world.tenant) as db:
        row = await db.get_one(m.Credential, login)
        row.field_values = {**row.field_values, "access": "direct", "models": models}


async def _own_login(gate: Gate) -> uuid.UUID:
    world = gate.world
    return await credential_row(world.app_session, world.tenant, owner=gate.anna, name="Mine")


# ------------------------------------------------------------------ the releases


@pytest.mark.parametrize(
    "edit",
    [
        {"access": "direct", "models": CONTACTS},
        {"access": "module"},
        {"models": INVOICES},
        {"url": "https://other.acme.test", "database": "other", "password": "new"},
    ],
    ids=["direct", "add-on", "models", "address"],
)
async def test_editing_a_login_leaves_the_releases_and_the_review(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch, edit: dict[str, str]
) -> None:
    """Also its address: a shipped capa's login is no part of its system."""
    monkeypatch.setattr(get_settings(), "secret_kek", base64.b64encode(bytes(32)).decode())
    world = World(app_session)
    admin = headers(world.tenant, "boss", "org_admin")
    until = in_days(3)
    async with api() as client:
        await install(client, admin, "odoo_mcp")
        team = await world.team()
        agent = await world.agent(team, data_rights_review_until=until)
        await world.release(team, "odoo", {"sales"})
        await world.release_agent(agent, "odoo", {"all"}, team)
        login = await credential_row(app_session, world.tenant, owner=None)
        await _direct(world, login, CONTACTS if edit.get("models") != CONTACTS else INVOICES)
        r = await client.patch(
            f"/api/v1/credentials/{login}", json={"fieldValues": edit}, headers=admin
        )
        assert r.status_code == 200, r.text
    async with app_session(world.tenant) as db:
        stored = (await db.get_one(m.Credential, login)).field_values
        assert stored.items() >= {k: v for k, v in edit.items() if k != "password"}.items()
        assert (await db.get_one(m.Agent, agent.id)).data_rights_review_until == until
    assert await _released(world) == {("team", "sales"), ("agent", "all")}


async def _released(world: World) -> set[tuple[str, str]]:
    async with world.app_session(world.tenant) as db:
        return {
            *(("team", area) for area in await db.scalars(select(m.DataAreaRelease.area))),
            *(("agent", area) for area in await db.scalars(select(m.AgentDataRelease.area))),
        }


async def test_a_login_copied_onto_the_row_is_no_other_system_either(
    app_session: AppSessionFactory,
) -> None:
    """An older setup keeps the login's values on the connection."""
    world = World(app_session)
    admin = headers(world.tenant, "boss", "org_admin")
    conn = await world.system(odoo(world.tenant))
    before = (system_of(conn), target_of(conn))
    team = await world.team()
    await world.release(team, "odoo", {"sales"})
    env = {**conn.config.get("env", {}), "ODOO_ACCESS": "direct", "ODOO_MODELS": INVOICES}
    async with api() as client:
        r = await client.patch(
            f"/api/v1/mcp/connections/{conn.id}", json={"env": env}, headers=admin
        )
        assert r.status_code == 200, r.text
    async with app_session(world.tenant) as db:
        row = await db.get_one(m.McpConnection, conn.id)
        assert row.config["env"]["ODOO_MODELS"] == INVOICES
        assert (system_of(row), target_of(row)) == before
    assert await _released(world) == {("team", "sales")}


# --------------------------------------------------------------------- the gates


async def test_a_persons_own_direct_login_is_still_her_own(gate: Gate) -> None:
    await gate.office()
    mine = await _own_login(gate)
    await _direct(gate.world, mine, CONTACTS)
    # Nothing is released, and what the login opens is for the bridge to say.
    result = await gate.call("search_records", READ_INVOICES)
    assert gate.bridge.logins == [mine]
    assert "INV-1" in result.text


@pytest.mark.parametrize("released", [False, True])
async def test_the_organisations_direct_login_still_needs_a_release(
    gate: Gate, released: bool
) -> None:
    await gate.office()
    await _direct(gate.world, gate.org_login, INVOICES)
    if released:
        await gate.world.release(gate.team, "odoo", {"accounting"})
    result = await gate.call("search_records", READ_INVOICES)
    assert len(gate.bridge.calls) == released
    assert ("INV-1" in result.text) is released


@pytest.mark.parametrize("own", [True, False], ids=["own-login", "released"])
async def test_a_login_the_server_does_not_understand_runs_nothing(gate: Gate, own: bool) -> None:
    await enable_plugin_row(gate.world.app_session, gate.world.tenant, "odoo_mcp")
    conn = odoo(gate.world.tenant)
    conn.config = {**conn.config, **OLD_LAUNCH}
    await gate.office(conn=conn)
    login = await _own_login(gate) if own else gate.org_login
    if not own:
        await gate.world.release(gate.team, "odoo", {"accounting"})
    # Through the add-on it works, so only the way it takes is refused.
    assert "INV-1" in (await gate.call("search_records", READ_INVOICES)).text
    await mcp_pool.close_all()
    await gate.goes_on()
    gate.bridge.calls.clear()
    await _direct(gate.world, login, INVOICES)
    result = await gate.call("search_records", {**READ_INVOICES, "limit": 3})
    assert gate.bridge.calls == []
    assert "INV-1" not in result.text


# --------------------------------------------------- whoever else asks the bridge


async def test_checking_a_connection_reads_no_record(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    asked: list[str] = []

    class Session:
        tools = [NeutralTool(name="search_records", description="", parameters={})]

        async def __aenter__(self) -> Session:
            return self

        async def __aexit__(self, *_: Any) -> None:
            return None

        def __getattr__(self, name: str) -> Any:
            asked.append(name)
            raise AttributeError(name)

    async def opened(**_: Any) -> Session:
        return Session()

    async def passed(*_: Any) -> None:
        return None

    async def no_env(*_: Any, **_kw: Any) -> dict[str, str]:
        return {}

    monkeypatch.setattr("oc8.api.v1.mcp.open_tool_session", opened)
    monkeypatch.setattr("oc8.api.v1.mcp._login_check_failure", passed)
    monkeypatch.setattr("oc8.api.v1.mcp.resolve_mcp_env", no_env)
    world = World(app_session)
    await enable_plugin_row(app_session, world.tenant, "odoo_mcp")
    conn = await world.system(odoo(world.tenant))
    login = await credential_row(app_session, world.tenant, owner=None)
    await _direct(world, login, INVOICES)
    async with api() as client:
        r = await client.post(
            f"/api/v1/mcp/connections/{conn.id}/test?credentialId={login}",
            headers=headers(world.tenant, "boss", "org_admin"),
        )
    assert r.status_code == 200, r.text
    assert r.json()["health"]["tools"] == ["search_records"]
    assert asked == []


#: Every module that calls a tool or reads a resource of a tool server, and
#: what holds it to the data rights.
ASKS_A_SERVER = {
    "agent/control_tools.py": "check_data",
    "agent/engine.py": "check_data",
    "api/mcp_gateway.py": "check_data",
    "api/v1/internal_agent.py": "check_data",
    "guardrails/setup_read.py": "decide_data",
    # Hand a checked call on.
    "agent/mcp_client.py": None,
    "agent/mcp_pool.py": None,
    "agent/mcp_warm.py": None,
    "agent/tool_routing.py": None,
    "connections/read_only.py": None,
    # Asks for the organisation: what it fetches reaches people only through
    # `world/sight.py` and `world/read.py`; `test_only_these_read_the_tables_of_the_map`
    # holds everything else to that. With a person's own login it asks for them alone.
    "world/fetch.py": None,
}


async def test_every_module_that_asks_a_server_is_known() -> None:
    root = Path(oc8.__file__).parent
    asks = re.compile(r"(?:await [\w.\[\]]+|mcp_pool)\.(?:call|call_tool|read_resource)\(")
    found = {
        str(path.relative_to(root)): source
        for path in root.rglob("*.py")
        if asks.search(source := path.read_text())
    }
    assert found.keys() == ASKS_A_SERVER.keys()
    for name, check in ASKS_A_SERVER.items():
        assert check is None or f"{check}(" in found[name]

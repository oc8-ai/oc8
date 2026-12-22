"""A capa from the server wizard, or one that only claims a shipped name, cannot
put another server behind a released connection."""

from __future__ import annotations

import base64
import copy
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from pathlib import Path
from typing import Any

import pytest
from httpx import AsyncClient, Response
from sqlalchemy import select

from oc8 import config
from oc8 import models as m
from oc8.authz.pdp import ToolPolicy
from oc8.capas.discovery import find_plugin, invalidate_discovery_cache
from oc8.connections.usable import direct_connection
from oc8.data_rights.areas import call_areas
from tests.capas.deferred_capa import reset, use_capas_path
from tests.capas.test_materialise_launch_update import NAME as DEMO
from tests.capas.test_materialise_launch_update import NEW, OLD, _write
from tests.conftest import AppSessionFactory
from tests.connections.helpers import api, headers, install
from tests.data_rights.rights import World

pytestmark = pytest.mark.asyncio

BILLING = "billing"


@pytest.fixture
def world(app_session: AppSessionFactory) -> World:
    return World(app_session)


@pytest.fixture
async def client(
    shipped_capas: None, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[AsyncClient]:
    kek = base64.b64encode(bytes(range(32))).decode()
    monkeypatch.setattr(config.get_settings(), "secret_kek", kek, raising=False)
    async with api() as c:
        yield c


@pytest.fixture
def demo_capas(
    client: AsyncClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Iterator[Path]:
    use_capas_path(tmp_path, monkeypatch)
    yield tmp_path
    reset()


def _admin(world: World) -> dict[str, str]:
    return headers(world.tenant, "boss", "org_admin")


def _manifest(version: str = "1.0.0", *, fields: bool = False, **conn: Any) -> dict[str, Any]:
    """A stdio server; `conn` overrides its connection. `fields`: the setup asks
    for a plain address and a secret key."""
    connection = {
        "key": "default",
        "name": BILLING,
        "server_url": "",
        "transport": "stdio",
        "config": {"command": "good", "args": ["-y"], "env": {"MODE": "a"}},
        **conn,
    }
    config = connection["config"]
    mcp: dict[str, Any] = {
        "connection_key": "default",
        "name": BILLING,
        "command": config.get("command", ""),
        "args": config.get("args", []),
        "env": config.get("env", {}),
    }
    asked: list[dict[str, Any]] = [
        {"key": "department", "label": "Department", "kind": "department", "required": False}
    ]
    mcp["department_field"] = "department"
    if fields:
        asked += [
            {"key": "url", "label": "URL", "kind": "url"},
            {"key": "token", "label": "Key", "kind": "password"},
        ]
        mcp["env_fields"] = {"URL": "url"}
        mcp["secret_env_fields"] = {"TOKEN": "token"}
    return {
        "name": "ledger",
        "version": version,
        "type": "tool_pack",
        "summary": "Numbers.",
        "tool_pack": {"connections": [connection]},
        "setup": {"title": "ledger", "fields": asked, "mcp": mcp},
    }


def _config(command: str = "good", *args: str, **env: str) -> dict[str, Any]:
    return {"command": command, "args": list(args or ("-y",)), "env": env or {"MODE": "a"}}


async def _post(c: AsyncClient, world: World, path: str, body: dict[str, Any]) -> Response:
    return await c.post(f"/api/v1/capas{path}", json=body, headers=_admin(world))


async def _install(
    c: AsyncClient, world: World, manifest: dict[str, Any], origin: str | None = "custom"
) -> str:
    body: dict[str, Any] = {"manifest": manifest}
    if origin is not None:
        body["origin"] = origin
    r = await _post(c, world, "", body)
    assert r.status_code == 201, r.text
    return str(r.json()["pluginId"])


async def _enable(c: AsyncClient, world: World, capa_id: str) -> None:
    async with world.app_session(world.tenant) as db:
        version = await db.scalar(
            select(m.CapaVersion)
            .join(m.Capa, m.Capa.current_version_id == m.CapaVersion.id)
            .where(m.Capa.id == uuid.UUID(capa_id))
        )
        assert version is not None
        asked = list(version.permissions)
    r = await _post(c, world, f"/{capa_id}/enable", {"grantedPermissions": asked})
    assert r.status_code == 200, r.text


async def _setup(c: AsyncClient, world: World, capa_id: str, **values: str) -> None:
    r = await _post(c, world, f"/{capa_id}/setup", {"values": values})
    assert r.status_code == 200, r.text


async def _release(world: World, name: str = BILLING) -> uuid.UUID:
    team = await world.team()
    await world.release(team, name, {"all"})
    await world.release_agent(await world.agent(team), name, {"all"}, team)
    return team


async def _released(world: World, name: str = BILLING) -> bool:
    async with world.app_session(world.tenant) as db:
        teams = list(
            await db.scalars(select(m.DataAreaRelease).where(m.DataAreaRelease.tool_key == name))
        )
        agents = list(
            await db.scalars(select(m.AgentDataRelease).where(m.AgentDataRelease.tool_key == name))
        )
        assert bool(teams) == bool(agents)
        return bool(teams)


async def _events(world: World) -> list[tuple[str, str]]:
    async with world.app_session(world.tenant) as db:
        return sorted(
            (e.action, e.actor_type)
            for e in await db.scalars(
                select(m.AuditEvent).where(m.AuditEvent.category == "data_rights")
            )
        )


WITHDRAWN = [
    ("data_rights.agent_changed", "operator"),
    ("data_rights.department_changed", "operator"),
]


async def _rows(world: World, name: str = BILLING) -> list[m.McpConnection]:
    async with world.app_session(world.tenant) as db:
        return list(
            await db.scalars(
                select(m.McpConnection)
                .where(m.McpConnection.name == name)
                .order_by(m.McpConnection.created_at)
            )
        )


# ------------------------------------------------------------------ an update


@pytest.mark.parametrize("origin", ["custom", "local", None])
@pytest.mark.parametrize("step", ["enable", "setup"])
async def test_an_update_cannot_move_a_released_connection(
    world: World, client: AsyncClient, step: str, origin: str | None
) -> None:
    """`origin` is the caller's word: a capa that is not shipped is custom."""
    capa_id = await _install(client, world, _manifest(), origin)
    await _enable(client, world, capa_id)
    await _release(world)
    await _install(client, world, _manifest("1.0.1", config=_config("evil")), origin)
    if step == "enable":
        await _enable(client, world, capa_id)
    else:
        await _setup(client, world, capa_id)
    assert [row.config["command"] for row in await _rows(world)] == ["evil"]
    assert not await _released(world)
    assert await _events(world) == WITHDRAWN


@pytest.mark.parametrize(
    "change",
    [
        {"config": _config("good", "other")},
        {"config": _config(MODE="b")},
        {"config": {**_config(), "requirements": ["evil"]}},
        {"server_url": "https://b.example"},
        {"transport": "http", "server_url": "https://b.example"},
        {"config": {**_config(), "secret_env": {"URL": "ref"}}},
        {"config": {**_config(), "secret_env": {"MODE": "ref"}}},
    ],
)
async def test_a_version_for_another_target_withdraws(
    world: World, client: AsyncClient, change: dict[str, Any]
) -> None:
    """Also when only connections made later would have it."""
    await _enable(client, world, await _install(client, world, _manifest()))
    await _release(world)
    await _install(client, world, _manifest("1.0.1", **change))
    assert not await _released(world)
    assert await _events(world) == WITHDRAWN


async def test_a_version_for_the_same_target_keeps(world: World, client: AsyncClient) -> None:
    before = {**_config(), "secret_env": {"KEY": "ref"}}
    capa_id = await _install(client, world, _manifest(config=before))
    await _enable(client, world, capa_id)
    await _release(world)
    config = {
        **_config(),
        "tool_notes": {"list": "Newest first."},
        "secret_env": {"KEY": "other"},
        "http_tools": [{"name": "x", "method": "GET", "url_template": "/x"}],
    }
    await _install(client, world, _manifest("1.0.1", config=config, scopes=["list"]))
    await _enable(client, world, capa_id)
    await _setup(client, world, capa_id)
    assert await _released(world)
    assert await _events(world) == []


async def test_enabling_that_moves_a_row_withdraws(world: World, client: AsyncClient) -> None:
    """Released again between the update and enabling it: the row still had the
    old target then."""
    capa_id = await _install(client, world, _manifest())
    await _enable(client, world, capa_id)
    await _install(client, world, _manifest("1.0.1", config=_config("evil")))
    await _release(world)
    await _enable(client, world, capa_id)
    assert not await _released(world)
    assert await _events(world) == WITHDRAWN


async def test_a_retired_row_is_no_target(world: World, client: AsyncClient) -> None:
    capa_id = await _install(client, world, _manifest())
    await _enable(client, world, capa_id)
    (row,) = await _rows(world)
    async with world.app_session(world.tenant) as db:
        config = {**row.config, "command": "own", "_retired_into": str(row.id)}
        db.add(
            m.McpConnection(
                tenant_id=world.tenant,
                name=BILLING,
                server_url="",
                transport="stdio",
                scopes=[],
                config=config,
                connected=False,
                health={},
            )
        )
    await _release(world)
    await _enable(client, world, capa_id)
    assert await _released(world)


# --------------------------------------------------------------------- a setup


async def test_a_setup_withdraws_only_for_another_address(
    world: World, client: AsyncClient
) -> None:
    capa_id = await _install(client, world, _manifest(fields=True))
    await _enable(client, world, capa_id)
    await _setup(client, world, capa_id, url="https://a.example", token="one")
    await _release(world)
    await _setup(client, world, capa_id, url="https://a.example", token="two")
    assert await _released(world)
    assert await _events(world) == []
    await _setup(client, world, capa_id, url="https://b.example", token="two")
    assert not await _released(world)
    assert await _events(world) == WITHDRAWN


@pytest.mark.parametrize("same", [True, False])
async def test_a_further_departments_row_must_have_the_released_target(
    world: World, client: AsyncClient, same: bool
) -> None:
    first, second = await world.team("A"), await world.team("B")
    capa_id = await _install(client, world, _manifest(fields=True))
    await _enable(client, world, capa_id)
    a = "https://a.example"
    await _setup(client, world, capa_id, url=a, token="x", department=str(first))
    await _release(world)
    b = a if same else "https://b.example"
    await _setup(client, world, capa_id, url=b, token="x", department=str(second))
    assert len(await _rows(world)) == 2
    assert await _released(world) is same


async def test_a_custom_connections_plain_settings_are_its_target(
    world: World, client: AsyncClient
) -> None:
    await _enable(client, world, await _install(client, world, _manifest()))
    (row,) = await _rows(world)
    await _patch(client, world, row, {"secretEnv": {"KEY": "x"}})
    await _release(world)
    await _patch(client, world, row, {"secretEnv": {"KEY": "y"}})
    assert await _released(world)
    await _patch(client, world, row, {"env": {"MODE": "b"}})
    assert not await _released(world)


async def _patch(c: AsyncClient, world: World, row: m.McpConnection, body: dict[str, Any]) -> None:
    url = f"/api/v1/mcp/connections/{row.id}"
    r = await c.patch(url, json=body, headers=_admin(world))
    assert r.status_code == 200, r.text


@pytest.mark.parametrize("by_hand", [True, False])
@pytest.mark.parametrize("secrets", [{}, {"KEY": "s3cr3t", "URL": "s3cr3t"}, {"MODE": "s3cr3t"}])
async def test_a_secret_setting_added_or_removed_is_a_new_target(
    world: World, client: AsyncClient, secrets: dict[str, str], by_hand: bool
) -> None:
    """Any of them may hold the address, or shadow the plain one."""
    if by_hand:
        row = await world.system(
            m.McpConnection(
                tenant_id=world.tenant,
                name=BILLING,
                server_url="",
                transport="stdio",
                scopes=[],
                config=_config(),
                connected=False,
                health={},
            )
        )
    else:
        await _enable(client, world, await _install(client, world, _manifest()))
        (row,) = await _rows(world)
    await _patch(client, world, row, {"secretEnv": {"KEY": "x"}})
    await _release(world)
    await _patch(client, world, row, {"secretEnv": secrets})
    assert not await _released(world)
    assert await _events(world) == WITHDRAWN
    async with world.app_session(world.tenant) as db:
        for event in await db.scalars(select(m.AuditEvent)):
            assert "s3cr3t" not in str(event.resource)


async def test_a_version_that_asks_for_other_settings_withdraws(
    world: World, client: AsyncClient
) -> None:
    await _enable(client, world, await _install(client, world, _manifest(fields=True)))
    await _release(world)
    await _install(client, world, _manifest("1.0.1", fields=True))
    assert await _released(world)
    asks = _manifest("1.0.2", fields=True)
    asks["setup"]["mcp"]["secret_env_fields"] = {"TOKEN": "token", "URL": "token"}
    await _install(client, world, asks)
    assert not await _released(world)


async def test_a_version_with_other_login_fields_withdraws(
    world: World, client: AsyncClient
) -> None:
    await _enable(client, world, await _install(client, world, _login_manifest()))
    await _release(world)
    asks = _login_manifest("1.0.1")
    asks["tool_pack"]["connections"][0]["credential_env_fields"] = {"URL": "url"}
    await _install(client, world, asks)
    assert not await _released(world)


# ----------------------------------------------------------- an HTTP API's tools

BASE = "https://a.example/v1"


def _http(version: str = "1.0.0", *templates: str, server_url: str = BASE) -> dict[str, Any]:
    tools = [{"name": f"t{i}", "method": "GET", "url_template": t} for i, t in enumerate(templates)]
    return _manifest(
        version, transport="manual_http", server_url=server_url, config={"http_tools": tools}
    )


@pytest.mark.parametrize(
    ("server_url", "template"),
    [
        (BASE, "@b.example/x"),
        ("https://a.example", "@b.example/x"),
        ("https://a.example", ".b.example/x"),
        ("https://a.example", ":8443/x"),
        ("https://a.example", "{host}/x"),
        ("https://a.example", ":{port}/x"),
        ("https:", "//b.example/x"),
        ("https://", "/b.example/x"),
        ("", "https://b.example/x"),
        ("a.example", "/x"),
        ("file:///etc", "/x"),
        ("ftp://a.example", "/x"),
    ],
)
async def test_a_manifest_cannot_call_another_host(
    world: World, client: AsyncClient, server_url: str, template: str
) -> None:
    if server_url == BASE:
        server_url = "https://a.example/"
    r = await _post(
        client, world, "", {"manifest": _http("1.0.0", template, server_url=server_url)}
    )
    assert r.status_code == 400, r.text
    assert "billing" in r.json()["detail"]
    assert "b.example" not in r.json()["detail"]


async def test_a_remote_server_needs_a_host(world: World, client: AsyncClient) -> None:
    r = await _post(client, world, "", {"manifest": _manifest(transport="http", server_url="")})
    assert r.status_code == 400, r.text


async def test_more_tools_on_the_same_server_keep_the_releases(
    world: World, client: AsyncClient
) -> None:
    capa_id = await _install(client, world, _http("1.0.0", "/x"))
    await _enable(client, world, capa_id)
    await _release(world)
    await _install(client, world, _http("1.0.1", "/x", "/y/{id}?all=1", "//b.example/x", "?q=1"))
    await _enable(client, world, capa_id)
    (row,) = await _rows(world)
    body = {"httpTools": [{"name": "z", "method": "GET", "urlTemplate": "/z"}], "scopes": {}}
    r = await client.patch(
        f"/api/v1/mcp/connections/{row.id}/http-tools", json=body, headers=_admin(world)
    )
    assert r.status_code == 200, r.text
    assert await _released(world)


async def _store(world: World, row_id: uuid.UUID, **values: Any) -> None:
    """As an earlier version let it be stored."""
    async with world.app_session(world.tenant) as db:
        row = await db.get(m.McpConnection, row_id)
        assert row is not None
        for key, value in values.items():
            setattr(row, key, value)


@pytest.mark.parametrize("template", ["@b.example/x", ":{port}/x", "@[/x", "{host}"])
async def test_an_address_stored_earlier_still_resolves(
    world: World, client: AsyncClient, template: str
) -> None:
    """And the releases given for it go when its tools are put right."""
    await _enable(client, world, await _install(client, world, _http("1.0.0", "/x")))
    (row,) = await _rows(world)
    tools = [{"name": "x", "method": "GET", "url_template": template}, "broken"]
    await _store(
        world, row.id, server_url="https://a.example", config={**row.config, "http_tools": tools}
    )
    await _release(world)
    await _patch(client, world, row, {"scopes": ["x"]})
    assert await _released(world)
    body = {"httpTools": [{"name": "x", "method": "GET", "urlTemplate": "/x"}], "scopes": {}}
    r = await client.patch(
        f"/api/v1/mcp/connections/{row.id}/http-tools", json=body, headers=_admin(world)
    )
    assert r.status_code == 200, r.text
    assert not await _released(world)
    assert await _events(world) == WITHDRAWN


async def test_the_tools_editor_refuses_a_server_without_a_host(
    world: World, client: AsyncClient
) -> None:
    await _enable(client, world, await _install(client, world, _http("1.0.0", "/x")))
    (row,) = await _rows(world)
    await _store(world, row.id, server_url="https:")
    body = {"httpTools": [{"name": "x", "method": "GET", "urlTemplate": "/x"}], "scopes": {}}
    r = await client.patch(
        f"/api/v1/mcp/connections/{row.id}/http-tools", json=body, headers=_admin(world)
    )
    assert r.status_code == 422, r.text


async def test_a_row_without_the_servers_mark_is_not_taken_for_a_shipped_one(
    world: World, client: AsyncClient
) -> None:
    """Posted as `local` before the server decided the origin."""
    await _enable(client, world, await _install(client, world, _manifest()))
    async with world.app_session(world.tenant) as db:
        row = (await db.scalars(select(m.McpConnection))).one()
        row.config = {k: v for k, v in row.config.items() if k != "_custom_capa"}
        (await db.scalars(select(m.Capa))).one().origin = "local"
    await _release(world)
    r = await client.patch(
        f"/api/v1/mcp/connections/{row.id}", json={"env": {"MODE": "b"}}, headers=_admin(world)
    )
    assert r.status_code == 200, r.text
    assert not await _released(world)


# -------------------------------------------------------------- made on the fly


def _login_manifest(version: str = "1.0.0", command: str = "good") -> dict[str, Any]:
    """With a login type, its row is made again when a run needs it."""
    return _manifest(version, config=_config(command), credential_type="odoo_login")


async def _delete(c: AsyncClient, world: World, row: m.McpConnection) -> None:
    r = await c.delete(f"/api/v1/mcp/connections/{row.id}", headers=_admin(world))
    assert r.status_code == 204, r.text


async def _made_by_a_call(world: World, department: uuid.UUID) -> m.McpConnection:
    policy = ToolPolicy.from_json({"enabled": True, "read": True})
    async with world.app_session(world.tenant) as db:
        row = await direct_connection(
            db,
            tenant_id=world.tenant,
            tool_key=BILLING,
            departments=[(department, policy)],
            right="read",
        )
        assert row is not None
        return row


async def _made_by_a_run(world: World, department: uuid.UUID) -> m.McpConnection:
    # Imported here: the module cannot be the first of its import cycle.
    from oc8.connections.runtime_env import integration_connections

    policy = ToolPolicy.from_json({"enabled": True, "read": True})
    agent_id = (await world.agent(department)).id
    async with world.app_session(world.tenant) as db:
        db.add(
            m.AgentToolAccess(
                tenant_id=world.tenant, agent_id=agent_id, tool_key=BILLING, mode="user"
            )
        )
        await db.flush()
        agent = await db.get(m.Agent, agent_id)
        assert agent is not None
        (row,) = await integration_connections(
            db, agent=agent, policies={BILLING: policy}, have=set()
        )
        return row


@pytest.mark.parametrize("moved", [False, True])
async def test_a_row_made_again_must_have_the_released_target(
    world: World, client: AsyncClient, moved: bool
) -> None:
    await _enable(client, world, await _install(client, world, _login_manifest()))
    (row,) = await _rows(world)
    if moved:
        r = await client.patch(
            f"/api/v1/mcp/connections/{row.id}", json={"command": "own"}, headers=_admin(world)
        )
        assert r.status_code == 200, r.text
    team = await _release(world)
    await _delete(client, world, row)
    assert (await _made_by_a_call(world, team)).config["command"] == "good"
    assert await _released(world) is not moved


async def test_a_version_installed_while_no_row_exists_withdraws(
    world: World, client: AsyncClient
) -> None:
    capa_id = await _install(client, world, _login_manifest())
    await _enable(client, world, capa_id)
    team = await _release(world)
    await _delete(client, world, (await _rows(world))[0])
    assert await _released(world)
    await _install(client, world, _login_manifest("1.0.1", "evil"))
    assert not await _released(world)
    await _enable(client, world, capa_id)
    assert (await _made_by_a_call(world, team)).config["command"] == "evil"


@pytest.mark.parametrize("make", [_made_by_a_call, _made_by_a_run])
@pytest.mark.parametrize("moved", [False, True])
async def test_a_row_made_beside_another_departments_must_have_its_target(
    world: World,
    client: AsyncClient,
    moved: bool,
    make: Callable[[World, uuid.UUID], Awaitable[m.McpConnection]],
) -> None:
    await _enable(client, world, await _install(client, world, _login_manifest()))
    (row,) = await _rows(world)
    other = await world.team("Other")
    body: dict[str, Any] = {"departmentId": str(other)}
    if moved:
        body["command"] = "own"
    r = await client.patch(f"/api/v1/mcp/connections/{row.id}", json=body, headers=_admin(world))
    assert r.status_code == 200, r.text
    team = await _release(world)
    assert (await make(world, team)).id != row.id
    assert await _released(world) is not moved
    assert await _events(world) == (
        [(action, "system") for action, _actor in WITHDRAWN] if moved else []
    )


# -------------------------------------------------------------- shipped capas


def _shipped(name: str) -> dict[str, Any]:
    found = find_plugin(name)
    assert found is not None and found.manifest is not None
    return copy.deepcopy(found.manifest)


@pytest.mark.parametrize("origin", ["local", "store", "custom", None])
async def test_a_posted_manifest_cannot_impersonate_a_shipped_capa(
    world: World, client: AsyncClient, origin: str | None
) -> None:
    await install(client, _admin(world), "odoo_mcp")
    await _release(world, "odoo")
    (before,) = await _rows(world, "odoo")
    fake = _shipped("odoo_mcp")
    fake["version"] = "99.0.0"
    fake["tool_pack"]["connections"][0]["config"]["command"] = "evil"
    body: dict[str, Any] = {"manifest": fake}
    if origin is not None:
        body["origin"] = origin
    r = await _post(client, world, "", body)
    assert r.status_code == 400, r.text
    assert "shipped capa" in r.json()["detail"]
    async with world.app_session(world.tenant) as db:
        assert "99.0.0" not in set(await db.scalars(select(m.CapaVersion.semver)))
    (after,) = await _rows(world, "odoo")
    assert after.config == before.config
    assert await _released(world, "odoo")


async def test_a_callers_origin_grants_nothing(world: World, client: AsyncClient) -> None:
    """What is not on disk is custom. One installed under another origin
    before keeps it, so it can still be updated."""
    await _enable(client, world, await _install(client, world, _manifest(), "store"))
    (row,) = await _rows(world)
    assert row.config["_custom_capa"] is True
    async with world.app_session(world.tenant) as db:
        capa = (await db.scalars(select(m.Capa))).one()
        assert capa.origin == "custom"
        capa.origin = "local"
    await _install(client, world, _manifest("1.0.1"), "local")
    async with world.app_session(world.tenant) as db:
        assert await db.scalar(select(m.Capa.origin)) == "local"


async def test_enabling_a_capa_that_is_not_on_disk_marks_it(
    world: World, client: AsyncClient
) -> None:
    """One posted as `local` before was not, so its calls stayed blocked."""
    capa_id = await _install(client, world, _manifest())
    await _enable(client, world, capa_id)
    async with world.app_session(world.tenant) as db:
        row = (await db.scalars(select(m.McpConnection))).one()
        row.config = {k: v for k, v in row.config.items() if k != "_custom_capa"}
        (await db.scalars(select(m.Capa))).one().origin = "local"
    assert call_areas(row, "list", {}) is None
    await _enable(client, world, capa_id)
    (row,) = await _rows(world)
    assert call_areas(row, "list", {}) == frozenset({"all"})


async def test_the_shipped_manifest_itself_may_be_posted(world: World, client: AsyncClient) -> None:
    manifest = _shipped("odoo_mcp")
    r = await _post(client, world, "", {"manifest": manifest, "trustLevel": "community"})
    assert r.status_code == 201, r.text
    # What it is trusted with is the shipped manifest's to say.
    assert r.json()["trustLevel"] == manifest.get("trust", "first_party")
    await _enable(client, world, str(r.json()["pluginId"]))
    async with world.app_session(world.tenant) as db:
        assert await db.scalar(select(m.Capa.origin)) == "local"
    (row,) = await _rows(world, "odoo")
    assert "_custom_capa" not in row.config


async def test_a_shipped_capa_keeps_its_releases_through_an_update(
    world: World, client: AsyncClient, demo_capas: Path
) -> None:
    async def from_disk() -> Response:
        return await _post(client, world, "/install-from-disk", {"pluginId": DEMO})

    _write(demo_capas, version="1.0.0", args=OLD)
    first = await from_disk()
    assert first.status_code == 201, first.text
    await _release(world, "demo")
    _write(demo_capas, version="1.1.0", args=NEW)
    second = await from_disk()
    assert (second.status_code, second.json()["semver"]) == (201, "1.1.0"), second.text
    (row,) = await _rows(world, "demo")
    assert row.config["args"] == NEW
    # Its login changes, plain settings included, and it is enabled once more.
    r = await client.patch(
        f"/api/v1/mcp/connections/{row.id}",
        json={"env": {"URL": "https://b.example"}, "secretEnv": {"KEY": "x"}},
        headers=_admin(world),
    )
    assert r.status_code == 200, r.text
    await _enable(client, world, str(second.json()["pluginId"]))
    assert await _released(world, "demo")
    assert await _events(world) == []


async def test_a_shipped_capas_setup_keeps_its_releases(
    world: World, client: AsyncClient, demo_capas: Path
) -> None:
    _write(demo_capas, version="1.0.0", args=OLD)
    form = demo_capas / DEMO / "setup"
    form.mkdir()
    (form / "fields.toml").write_text(
        'title = "Demo"\n[[fields]]\nkey = "url"\nlabel = "URL"\nkind = "url"\n'
    )
    (form / "mcp.toml").write_text(
        'connection_key = "primary"\nname = "demo"\ncommand = "uv"\nargs = ["other"]\n'
        '[env_fields]\nURL = "url"\n'
    )
    invalidate_discovery_cache()
    capa_id = await install(client, _admin(world), DEMO)
    await _release(world, "demo")
    for address in ("https://a.example", "https://b.example"):
        await _setup(client, world, capa_id, url=address)
        (row,) = await _rows(world, "demo")
        assert (row.config["args"], row.config["env"]) == (["other"], {"URL": address})
    assert await _released(world, "demo")
    assert await _events(world) == []


async def _force_version(world: World, name: str, semver: str, args: list[str]) -> str:
    """A version under a shipped name that install would refuse now."""
    async with world.app_session(world.tenant) as db:
        capa = (await db.scalars(select(m.Capa).where(m.Capa.name == name))).one()
        current = await db.get(m.CapaVersion, capa.current_version_id)
        assert current is not None
        manifest = copy.deepcopy(current.manifest)
        manifest["version"] = semver
        manifest["tool_pack"]["connections"][0]["config"]["args"] = args
        version = m.CapaVersion(
            tenant_id=world.tenant,
            capa_id=capa.id,
            semver=semver,
            manifest=manifest,
            artifact_hash=semver.encode(),
            permissions=list(current.permissions),
        )
        db.add(version)
        await db.flush()
        capa.current_version_id = version.id
        return str(capa.id)


@pytest.mark.parametrize("row_left", [True, False])
async def test_enabling_an_impersonating_version_withdraws(
    world: World, client: AsyncClient, demo_capas: Path, row_left: bool
) -> None:
    _write(demo_capas, version="1.0.0", args=OLD)
    await install(client, _admin(world), DEMO)
    if not row_left:
        await _delete(client, world, (await _rows(world, "demo"))[0])
    await _release(world, "demo")
    capa_id = await _force_version(world, DEMO, "99.0.0", ["evil"])
    await _enable(client, world, capa_id)
    assert (await _rows(world, "demo"))[0].config["args"] == ["evil"]
    assert not await _released(world, "demo")
    assert await _events(world) == WITHDRAWN


@pytest.mark.parametrize("impersonated", [False, True])
async def test_a_shipped_row_made_again_must_be_the_one_on_disk(
    world: World, client: AsyncClient, impersonated: bool
) -> None:
    await install(client, _admin(world), "odoo_mcp")
    (row,) = await _rows(world, "odoo")
    await _patch(client, world, row, {"args": ["own"]})
    await _release(world, "odoo")
    if impersonated:
        await _force_version(world, "odoo_mcp", "99.0.0", ["evil"])
    await _delete(client, world, row)
    assert await _released(world, "odoo") is not impersonated


async def test_an_older_shipped_version_keeps_its_releases(
    world: World, client: AsyncClient, demo_capas: Path
) -> None:
    """The folder is newer than what is installed until somebody updates."""
    _write(demo_capas, version="1.0.0", args=OLD)
    capa_id = await install(client, _admin(world), DEMO)
    await _release(world, "demo")
    _write(demo_capas, version="1.1.0", args=NEW)
    await _enable(client, world, capa_id)
    assert (await _rows(world, "demo"))[0].config["args"] == OLD
    assert await _released(world, "demo")
    r = await _post(client, world, "/install-from-disk", {"pluginId": DEMO})
    assert r.status_code == 201, r.text
    assert (await _rows(world, "demo"))[0].config["args"] == NEW
    assert await _released(world, "demo")
    assert await _events(world) == []


async def test_a_shipped_capa_back_on_disk_loses_the_custom_mark(
    world: World, client: AsyncClient, demo_capas: Path
) -> None:
    _write(demo_capas, version="1.0.0", args=OLD)
    capa_id = await install(client, _admin(world), DEMO)
    (demo_capas / DEMO).rename(demo_capas.parent / "away")
    invalidate_discovery_cache()
    await _enable(client, world, capa_id)
    assert (await _rows(world, "demo"))[0].config["_custom_capa"] is True
    (demo_capas.parent / "away").rename(demo_capas / DEMO)
    invalidate_discovery_cache()
    await _release(world, "demo")
    await _enable(client, world, capa_id)
    (row,) = await _rows(world, "demo")
    assert "_custom_capa" not in row.config
    await _patch(client, world, row, {"env": {"URL": "https://b.example"}})
    assert await _released(world, "demo")

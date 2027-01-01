"""A release belongs to the system it was given for: its name passes to no
other system, and it goes when the system does."""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncIterator
from typing import Any

import pytest
from httpx import AsyncClient, Response
from sqlalchemy import delete, select, text

from oc8 import models as m
from oc8.connections.blocked import BLOCKED_SYSTEMS_SETTING, blocked_systems, is_blocked
from oc8.connections.tool_connection import RETIRED_KEY
from oc8.copilot.capabilities import InvalidOperation, apply_operation
from oc8.data_rights.releases import lock_systems, set_department_areas
from tests.conftest import AppSessionFactory
from tests.connections.helpers import api, headers, install
from tests.data_rights.rights import World, custom

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("shipped_capas")]

BILLING = "billing"
ODOO = "odoo"


@pytest.fixture
def world(app_session: AppSessionFactory) -> World:
    return World(app_session)


@pytest.fixture
async def client() -> AsyncIterator[AsyncClient]:
    async with api() as c:
        yield c


def _admin(world: World) -> dict[str, str]:
    return headers(world.tenant, "boss", "org_admin")


async def _released(world: World, name: str, kind: str = "department") -> None:
    team = await world.team()
    if kind == "department":
        await world.release(team, name, {"all"})
    elif kind == "agent":
        await world.release_agent(await world.agent(team), name, {"all"}, team)
    else:
        await world.release_agent(await world.agent(team), name, {"all"}, None)


async def _names(world: World) -> set[str]:
    """The systems anything is released of."""
    async with world.app_session(world.tenant) as db:
        return {
            *await db.scalars(select(m.DataAreaRelease.tool_key)),
            *await db.scalars(select(m.AgentDataRelease.tool_key)),
        }


async def _connections(world: World) -> list[str]:
    async with world.app_session(world.tenant) as db:
        return sorted(await db.scalars(select(m.McpConnection.name)))


async def _audit(world: World) -> list[m.AuditEvent]:
    async with world.app_session(world.tenant) as db:
        return list(
            await db.scalars(
                select(m.AuditEvent)
                .where(m.AuditEvent.category == "data_rights")
                .order_by(m.AuditEvent.seq)
            )
        )


async def _create(c: AsyncClient, world: World, name: str) -> Response:
    body = {"name": name, "transport": "http", "serverUrl": "https://other.example"}
    return await c.post("/api/v1/mcp/connections", json=body, headers=_admin(world))


async def _patch(c: AsyncClient, world: World, conn: m.McpConnection, **body: Any) -> Response:
    return await c.patch(f"/api/v1/mcp/connections/{conn.id}", json=body, headers=_admin(world))


async def _delete(c: AsyncClient, world: World, conn_id: uuid.UUID) -> None:
    """What administrators are told before is what happens."""
    async with world.app_session(world.tenant) as db:
        name = (await db.get_one(m.McpConnection, conn_id)).name
    held = name in await _names(world)
    told = await _holders(c, world, name, connectionId=str(conn_id))
    r = await c.delete(f"/api/v1/mcp/connections/{conn_id}", headers=_admin(world))
    assert r.status_code == 204, r.text
    if held:
        assert told["lostOnDelete"] is (name not in await _names(world))


async def _holders(c: AsyncClient, world: World, name: str, **params: str) -> Any:
    r = await c.get(
        f"/api/v1/data-rights/systems/{name}/releases", params=params, headers=_admin(world)
    )
    assert r.status_code == 200, r.text
    return r.json()


def _taken(r: Response) -> None:
    assert r.status_code == 409, r.text
    # The code and the name are what the app says it in its own words from.
    assert r.json() == {
        "detail": (
            f"data of another system is released under the name '{BILLING}'; "
            "give your own server another name, or withdraw those releases first"
        ),
        "code": "system_name_taken",
        "name": BILLING,
    }


# --------------------------------------------------------------------- by hand


@pytest.mark.parametrize("kind", ["department", "agent", "conversation"])
async def test_a_released_name_is_taken(world: World, client: AsyncClient, kind: str) -> None:
    await world.system(custom(world.tenant))
    other = await world.system(custom(world.tenant, "other"))
    await _released(world, BILLING, kind)
    _taken(await _create(client, world, BILLING))
    _taken(await _patch(client, world, other, name=BILLING))
    assert await _connections(world) == [BILLING, "other"]
    assert await _names(world) == {BILLING}


async def test_a_name_without_releases_here_is_free(world: World, client: AsyncClient) -> None:
    foreign = World(world.app_session)
    await _released(foreign, BILLING)
    await _released(world, "crm")
    assert (await _create(client, world, BILLING)).status_code == 201
    assert (await _create(client, world, BILLING)).status_code == 201
    assert await _names(foreign) == {BILLING}


async def test_saving_without_a_new_name_is_never_refused(
    world: World, client: AsyncClient
) -> None:
    conn = await world.system(custom(world.tenant))
    await _released(world, BILLING)
    r = await _patch(client, world, conn, name=BILLING, scopes=["list"])
    assert r.status_code == 200, r.text
    assert await _names(world) == {BILLING}


# ------------------------------------------------------------------- withdrawn


@pytest.mark.parametrize("how", ["rename", "delete"])
async def test_the_releases_go_with_the_last_connection(
    world: World, client: AsyncClient, how: str
) -> None:
    """Audited as the withdrawals they are; the name is free afterwards."""
    capa_id = await _added(client, world, _manifest("ledger"))
    team, other = await world.team(), await world.team("Other")
    boss = await world.person("boss")
    agent = await world.agent(team)
    # Two departments' rows of one capa: one system.
    first = await _row(world, BILLING)
    second = custom(world.tenant)
    second.config = dict(first.config)
    conns = [first, await world.system(second)]
    assert (await _post(client, world, capa_id, "disable")).status_code == 200
    await world.release(team, BILLING, {"all"})
    await world.release(team, "crm", {"all"})
    await world.release_agent(agent, BILLING, {"all"}, other)
    await world.release_agent(agent, BILLING, {"all"}, None)

    async def leave(conn: m.McpConnection) -> None:
        if how == "delete":
            await _delete(client, world, conn.id)
        else:
            r = await _patch(client, world, conn, name="new")
            assert r.status_code == 200, r.text

    await leave(conns[0])
    assert await _names(world) == {BILLING, "crm"}
    assert await _audit(world) == []
    await leave(conns[1])
    assert await _names(world) == {"crm"}
    events = {event.action: event for event in await _audit(world)}
    assert len(events) == 2
    assert events["data_rights.department_changed"].resource == {
        "department_id": str(team),
        "tool_key": BILLING,
        "before": ["all"],
        "after": [],
    }
    assert events["data_rights.agent_changed"].resource == {
        "agent_id": str(agent.id),
        "tool_key": BILLING,
        "before": {"areas": ["all"], "department_ids": [str(other)], "conversations": True},
        "after": {"areas": [], "department_ids": [], "conversations": False},
    }
    for event in events.values():
        assert event.actor_id == boss
        assert (event.responsible_type, event.responsible_id) == ("operator", "boss")
    assert (await _create(client, world, BILLING)).status_code == 201


async def test_a_retired_row_is_no_connection_left(world: World, client: AsyncClient) -> None:
    conn = await world.system(custom(world.tenant))
    retired = custom(world.tenant)
    retired.config = {RETIRED_KEY: str(conn.id)}
    await world.system(retired)
    await _released(world, BILLING)
    await _delete(client, world, conn.id)
    assert await _names(world) == set()


async def test_the_warning_is_about_a_connection_of_that_name(
    world: World, client: AsyncClient
) -> None:
    conn = await world.system(custom(world.tenant))
    other = await world.system(custom(world.tenant, "other"))
    theirs = World(world.app_session)
    foreign = await theirs.system(custom(theirs.tenant))
    path = f"/api/v1/data-rights/systems/{BILLING}/releases"
    for some in (other.id, foreign.id, uuid.uuid4()):
        r = await client.get(path, params={"connectionId": str(some)}, headers=_admin(world))
        assert (r.status_code, r.json()) == (404, {"detail": {"code": "unknown_connection"}})
    # Not asked about a connection: not told.
    assert (await _holders(client, world, BILLING))["lostOnDelete"] is None
    assert (await _holders(client, world, BILLING, connectionId=str(conn.id)))["lostOnDelete"]


async def test_only_a_shipped_capas_target_stays_the_same_whatever_its_setup(
    world: World, client: AsyncClient
) -> None:
    await install(client, _admin(world), "odoo_mcp")
    await _added(client, world, _manifest("ledger"))
    assert (await _holders(client, world, ODOO))["targetMayChange"] is False
    assert (await _holders(client, world, BILLING))["targetMayChange"] is True


async def test_a_refused_rename_withdraws_nothing(world: World, client: AsyncClient) -> None:
    conn = await world.system(custom(world.tenant))
    await _released(world, BILLING)
    r = await _patch(client, world, conn, name="new", departmentId=str(uuid.uuid4()))
    assert r.status_code == 404, r.text
    assert await _names(world) == {BILLING}


# ----------------------------------------------------------------------- capas


def _manifest(capa: str, *, connection: str = BILLING, version: str = "1.0.0") -> dict[str, Any]:
    return {
        "name": capa,
        "version": version,
        "type": "tool_pack",
        "summary": "Numbers.",
        "tool_pack": {
            "connections": [
                {
                    "key": "default",
                    "name": connection,
                    "server_url": f"https://{capa}.example",
                    "transport": "http",
                    "config": {},
                }
            ]
        },
        "setup": {
            "title": capa,
            "fields": [],
            "mcp": {"connection_key": "default", "name": connection},
        },
    }


async def _install(
    c: AsyncClient, world: World, manifest: dict[str, Any], origin: str = "custom"
) -> Response:
    body = {"manifest": manifest, "origin": origin, "trustLevel": "community"}
    return await c.post("/api/v1/capas", json=body, headers=_admin(world))


async def _post(c: AsyncClient, world: World, capa_id: str, step: str) -> Response:
    body = {"enable": {"grantedPermissions": []}, "disable": {}, "setup": {"values": {}}}[step]
    return await c.post(f"/api/v1/capas/{capa_id}/{step}", json=body, headers=_admin(world))


async def _added(c: AsyncClient, world: World, manifest: dict[str, Any]) -> str:
    r = await _install(c, world, manifest)
    assert r.status_code == 201, r.text
    capa_id = str(r.json()["pluginId"])
    r = await _post(c, world, capa_id, "enable")
    assert r.status_code == 200, r.text
    return capa_id


async def _row(world: World, name: str) -> m.McpConnection:
    async with world.app_session(world.tenant) as db:
        return (await db.scalars(select(m.McpConnection).where(m.McpConnection.name == name))).one()


async def test_a_capas_life_changes_no_release(world: World, client: AsyncClient) -> None:
    capa_id = await _added(client, world, _manifest("ledger"))
    await _released(world, BILLING)
    for step in ("enable", "setup", "disable", "enable"):
        r = await _post(client, world, capa_id, step)
        assert r.status_code == 200, (step, r.text)
        assert await _names(world) == {BILLING}, step
    r = await _install(client, world, _manifest("ledger", version="1.1.0"))
    assert r.status_code == 201, r.text
    assert (await _post(client, world, capa_id, "enable")).status_code == 200
    assert await _names(world) == {BILLING}
    assert await _audit(world) == []


async def test_a_lazy_row_may_go_while_its_capa_is_enabled(
    world: World, client: AsyncClient
) -> None:
    capa_id = await install(client, _admin(world), "odoo_mcp")
    await _released(world, ODOO)
    await _delete(client, world, (await _row(world, ODOO)).id)
    assert await _names(world) == {ODOO}
    # Enabling makes the row again: still the same system.
    assert (await _post(client, world, capa_id, "disable")).status_code == 200
    async with world.app_session(world.tenant) as db:
        permissions = await db.scalar(select(m.CapaVersion.permissions))
    r = await client.post(
        f"/api/v1/capas/{capa_id}/enable",
        json={"grantedPermissions": permissions},
        headers=_admin(world),
    )
    assert r.status_code == 200, r.text
    assert await _names(world) == {ODOO}
    assert await _connections(world) == [ODOO]


async def test_a_disabled_capas_last_row_takes_the_releases(
    world: World, client: AsyncClient
) -> None:
    capa_id = await install(client, _admin(world), "odoo_mcp")
    await _released(world, ODOO)
    assert (await _post(client, world, capa_id, "disable")).status_code == 200
    assert await _names(world) == {ODOO}
    await _delete(client, world, (await _row(world, ODOO)).id)
    assert await _names(world) == set()


async def _name_shared(c: AsyncClient, world: World) -> bool:
    return bool((await _holders(c, world, BILLING))["nameShared"])


async def test_an_own_server_gives_a_shared_name_back(world: World, client: AsyncClient) -> None:
    """What the app advises first. The wizard installs an own server as a capa;
    it need not be switched off, and goes on under another name."""
    await _added(client, world, _manifest("ledger"))
    await _added(client, world, _manifest("own", connection="own"))
    own = await _row(world, "own")
    assert (await _patch(client, world, own, name=BILLING)).status_code == 200
    assert await _name_shared(client, world) is True
    await _delete(client, world, own.id)
    assert await _name_shared(client, world) is False
    await _released(world, BILLING)
    await _added(client, world, _manifest("own-again", connection="own-again"))
    assert await _connections(world) == [BILLING, "own-again"]
    assert await _names(world) == {BILLING}


async def test_of_two_capas_with_one_name_the_one_removed_stays_out(
    world: World, client: AsyncClient
) -> None:
    """What the app says it costs when both come from capas."""
    await _added(client, world, _manifest("ledger"))
    twin = await _added(client, world, _manifest("twin", connection="twin"))
    row = await _row(world, "twin")
    assert (await _patch(client, world, row, name=BILLING)).status_code == 200
    await _install(client, world, _manifest("twin", version="1.1.0"))
    await _released(world, BILLING)
    assert (await _post(client, world, twin, "disable")).status_code == 200
    await _delete(client, world, row.id)
    assert await _names(world) == set()
    assert await _name_shared(client, world) is False
    await _released(world, BILLING)
    _taken(await _post(client, world, twin, "enable"))


async def test_an_enabled_capa_keeps_no_release_of_another_system(
    world: World, client: AsyncClient
) -> None:
    """A server added by hand under the name of a capa's tool was the system."""
    by_hand = await world.system(custom(world.tenant, ODOO))
    await install(client, _admin(world), "odoo_mcp")
    assert await _connections(world) == [ODOO]
    await _released(world, ODOO)
    await _delete(client, world, by_hand.id)
    assert await _names(world) == set()


async def test_a_row_two_enabled_capas_could_make_keeps_no_release(
    world: World, client: AsyncClient
) -> None:
    await install(client, _admin(world), "odoo_mcp")
    await _added(client, world, _manifest("twin", connection=ODOO))
    await _released(world, ODOO)
    await _delete(client, world, (await _row(world, ODOO)).id)
    assert await _names(world) == set()


@pytest.mark.parametrize("origin", ["custom", "local"])
async def test_a_new_capa_cannot_take_a_released_name(
    world: World, client: AsyncClient, origin: str
) -> None:
    await world.system(custom(world.tenant))
    await _released(world, BILLING)
    _taken(await _install(client, world, _manifest("ledger"), origin))
    # Nor by the name its setup gives the connection.
    manifest = _manifest("ledger", connection="ledger")
    manifest["setup"]["mcp"]["name"] = BILLING
    _taken(await _install(client, world, manifest, origin))


async def test_a_capas_update_cannot_take_a_released_name(
    world: World, client: AsyncClient
) -> None:
    await _added(client, world, _manifest("ledger", connection="ledger"))
    await world.system(custom(world.tenant))
    await _released(world, BILLING)
    _taken(await _install(client, world, _manifest("ledger", version="1.1.0")))


async def test_enabling_cannot_take_a_name_released_since_the_install(
    world: World, client: AsyncClient
) -> None:
    installed = await _install(client, world, _manifest("ledger"))
    await world.system(custom(world.tenant))
    await _released(world, BILLING)
    capa_id = str(installed.json()["pluginId"])
    _taken(await _post(client, world, capa_id, "enable"))
    async with world.app_session(world.tenant) as db:
        assert "enabled" not in set(await db.scalars(select(m.CapaInstallation.status)))


@pytest.mark.parametrize("operation", ["capa.install", "plugin.enable"])
async def test_an_oscar_proposal_is_refused_the_same_way(
    world: World, client: AsyncClient, operation: str
) -> None:
    data: dict[str, Any] = {"type": operation}
    if operation == "capa.install":
        data |= {"diskPluginId": "odoo_mcp"}
        name = ODOO
    else:
        installed = await _install(client, world, _manifest("ledger"))
        data |= {"pluginId": installed.json()["pluginId"], "grantedPermissions": []}
        name = BILLING
    await world.system(custom(world.tenant, name))
    await _released(world, name)
    async with world.app_session(world.tenant) as db:
        with pytest.raises(InvalidOperation) as refused:
            await apply_operation(db, tenant_id=world.tenant, data=data, actor_member_id=None)
        assert refused.value.reason == "system_name_taken"
        await db.rollback()


async def test_a_name_kept_for_one_capa_is_not_anothers(world: World, client: AsyncClient) -> None:
    """Both were installed while the name was free; the row of the first is
    gone, so nothing but its manifest says whose the release is."""
    second = await _install(client, world, _manifest("second"))
    await _added(client, world, _manifest("ledger"))
    await _released(world, BILLING)
    async with world.app_session(world.tenant) as db:
        await db.execute(delete(m.McpConnection))
    _taken(await _post(client, world, str(second.json()["pluginId"]), "enable"))


async def test_a_block_goes_with_the_name_a_setup_gives_back(
    world: World, client: AsyncClient
) -> None:
    capa_id = await _added(client, world, _manifest("ledger"))
    by_hand = await _patch(client, world, await _row(world, BILLING), name="by hand")
    assert by_hand.status_code == 200, by_hand.text
    async with world.app_session(world.tenant) as db:
        db.add(
            m.Organization(
                id=world.tenant,
                slug=world.tenant.hex,
                name="Acme",
                settings={BLOCKED_SYSTEMS_SETTING: ["by hand"]},
            )
        )
    r = await _post(client, world, capa_id, "setup")
    assert r.status_code == 200, r.text
    conn = await _row(world, BILLING)
    async with world.app_session(world.tenant) as db:
        assert await is_blocked(db, conn)
        assert await blocked_systems(db, world.tenant) == {BILLING}
        said = await db.scalar(
            select(m.AuditEvent.resource).where(
                m.AuditEvent.action == "organization.settings.updated"
            )
        )
    assert said is not None
    assert (said["before"], said["after"], said["by"]) == (
        {BLOCKED_SYSTEMS_SETTING: ["by hand"]},
        {BLOCKED_SYSTEMS_SETTING: [BILLING]},
        "boss",
    )


async def test_a_setup_gives_a_renamed_row_no_released_name(
    world: World, client: AsyncClient
) -> None:
    capa_id = await _added(client, world, _manifest("ledger"))
    row = await _row(world, BILLING)
    assert (await _patch(client, world, row, name="mine")).status_code == 200
    await world.system(custom(world.tenant))
    await _released(world, BILLING)
    _taken(await _post(client, world, capa_id, "setup"))
    assert await _connections(world) == [BILLING, "mine"]


async def test_a_setup_that_renames_the_last_row_withdraws(
    world: World, client: AsyncClient
) -> None:
    capa_id = await _added(client, world, _manifest("ledger"))
    row = await _row(world, BILLING)
    assert (await _patch(client, world, row, name="mine")).status_code == 200
    await _released(world, "mine")
    r = await _post(client, world, capa_id, "setup")
    assert r.status_code == 200, r.text
    assert await _connections(world) == [BILLING]
    assert await _names(world) == set()


# ------------------------------------------------------------------------ race


@pytest.mark.parametrize("how", ["rename", "delete", "target", "secret"])
async def test_a_release_saved_meanwhile_does_not_outlive_its_system(
    world: World, client: AsyncClient, how: str
) -> None:
    """The save holds the system's name until it commits: the rename waits,
    and withdraws what was saved."""
    changes: dict[str, dict[str, Any]] = {
        "rename": {"name": "new"},
        "target": {"command": "other"},
        "secret": {"secretEnv": {"URL": "ref"}},
    }
    team = await world.team()
    boss = await world.actor(await world.person("boss", team))
    conn = await world.system(custom(world.tenant))
    async with world.app_session(world.tenant) as db:
        await set_department_areas(
            db, actor=boss, department_id=team, tool_key=BILLING, areas={"all"}
        )
        leaving = asyncio.create_task(
            _patch(client, world, conn, **changes[how])
            if how in changes
            else client.delete(f"/api/v1/mcp/connections/{conn.id}", headers=_admin(world))
        )
        _done, waiting = await asyncio.wait({leaving}, timeout=1)
        assert waiting
    assert (await leaving).status_code in (200, 204)
    assert await _names(world) == set()


async def test_a_secret_change_waits_and_keeps_what_was_stored_meanwhile(
    world: World, client: AsyncClient
) -> None:
    conn = await world.system(custom(world.tenant))
    async with world.app_session(world.tenant) as db:
        await lock_systems(db, world.tenant, {BILLING})
        changing = asyncio.create_task(_patch(client, world, conn, secretEnv={"KEY": "ref"}))
        _done, waiting = await asyncio.wait({changing}, timeout=1)
        assert waiting
        stored = await db.get(m.McpConnection, conn.id)
        assert stored is not None
        stored.config = {**(stored.config or {}), "env": {"URL": "https://b.example"}}
    assert (await changing).status_code == 200
    config = (await _row(world, BILLING)).config
    assert config["env"] == {"URL": "https://b.example"}
    assert config["secret_env"] == {"KEY": "ref"}


async def test_a_name_is_not_given_away_while_it_is_released(
    world: World, client: AsyncClient
) -> None:
    team = await world.team()
    boss = await world.actor(await world.person("boss", team))
    await world.system(custom(world.tenant))
    async with world.app_session(world.tenant) as db:
        await set_department_areas(
            db, actor=boss, department_id=team, tool_key=BILLING, areas={"all"}
        )
        creating = asyncio.create_task(_create(client, world, BILLING))
        _done, waiting = await asyncio.wait({creating}, timeout=1)
        assert waiting
    _taken(await creating)


# ---------------------------------------------------------- one name, two systems


@pytest.mark.parametrize("how", ["rename", "delete"])
async def test_a_release_does_not_pass_to_a_namesake_left_over(
    world: World, client: AsyncClient, how: str
) -> None:
    """Two servers got one name by a path without the lock. Nobody can tell
    whose the release was, so it does not open the one that stays."""
    leaving = await world.system(custom(world.tenant))
    await _released(world, BILLING)
    await world.system(custom(world.tenant))
    if how == "rename":
        assert (await _patch(client, world, leaving, name="new")).status_code == 200
    else:
        await _delete(client, world, leaving.id)
    assert await _names(world) == set()
    assert len(await _audit(world)) == 1


# ------------------------------------------------------------------ new target


TARGET = {"command": "npx", "args": ["-y", "billing"], "env": {"URL": "https://a.example"}}


async def _stored(world: World) -> m.McpConnection:
    conn = custom(world.tenant)
    conn.config = {**TARGET, "secret_env": {"KEY": "ref"}}
    return await world.system(conn)


@pytest.mark.parametrize(
    "change",
    [
        {"command": "uvx"},
        {"args": ["-y", "payroll"]},
        {"env": {"URL": "https://b.example"}},
        {"env": {}},
    ],
)
async def test_another_target_is_another_system(
    world: World, client: AsyncClient, change: dict[str, Any]
) -> None:
    conn = await _stored(world)
    await _released(world, BILLING)
    await _released(world, BILLING, "agent")
    await _released(world, "crm")
    assert (await _patch(client, world, conn, **change)).status_code == 200
    assert await _names(world) == {"crm"}
    assert {event.action for event in await _audit(world)} == {
        "data_rights.department_changed",
        "data_rights.agent_changed",
    }


async def test_a_new_secret_or_the_same_target_keeps_the_releases(
    world: World, client: AsyncClient
) -> None:
    conn = await _stored(world)
    await _released(world, BILLING)
    changes: list[dict[str, Any]] = [
        {"secretEnv": {"KEY": "other"}},
        TARGET,
        {"name": BILLING, **TARGET},
    ]
    for change in changes:
        assert (await _patch(client, world, conn, **change)).status_code == 200
        assert await _names(world) == {BILLING}, change
    assert await _audit(world) == []


async def test_an_unset_command_is_the_empty_one(world: World, client: AsyncClient) -> None:
    conn = await world.system(custom(world.tenant))
    await _released(world, BILLING)
    r = await _patch(client, world, conn, command="", args=[], env={})
    assert r.status_code == 200, r.text
    assert await _names(world) == {BILLING}


async def test_a_capas_connection_keeps_its_releases_with_a_new_login(
    world: World, client: AsyncClient
) -> None:
    await install(client, _admin(world), "odoo_mcp")
    await _released(world, ODOO)
    row = await _row(world, ODOO)
    r = await _patch(client, world, row, env={**row.config.get("env", {}), "ODOO_USERNAME": "b"})
    assert r.status_code == 200, r.text
    assert await _names(world) == {ODOO}
    # Another program is no login.
    assert (await _patch(client, world, row, command="other")).status_code == 200
    assert await _names(world) == set()


async def test_the_endpoint_editor_cannot_leave_the_host(world: World, client: AsyncClient) -> None:
    manifest = _manifest("ledger")
    manifest["tool_pack"]["connections"][0]["transport"] = "manual_http"
    await _added(client, world, manifest)
    await _released(world, BILLING)
    row = await _row(world, BILLING)

    async def edit(template: str) -> int:
        tool = {"name": "list", "method": "GET", "urlTemplate": template}
        r = await client.patch(
            f"/api/v1/mcp/connections/{row.id}/http-tools",
            json={"httpTools": [tool], "scopes": {"read": ["list"], "modify": []}},
            headers=_admin(world),
        )
        return r.status_code

    for template in ("https://b.example/x", "//b.example/x", "@b.example/x", ".b.example/x"):
        assert await edit(template) == 422, template
    assert await edit("/invoices") == 200
    assert (await _row(world, BILLING)).server_url == row.server_url
    assert await _names(world) == {BILLING}


async def test_a_setup_holds_all_its_names_or_waits_for_them(
    world: World, client: AsyncClient
) -> None:
    """Taken one after the other, two setups with crossed names deadlock."""
    manifest = _manifest("ledger", connection="b")
    second = {**manifest["tool_pack"]["connections"][0], "key": "more", "name": "a"}
    manifest["tool_pack"]["connections"].append(second)
    capa_id = await _added(client, world, manifest)
    async with world.app_session(world.tenant) as db:
        await lock_systems(db, world.tenant, {"a"})
        setting_up = asyncio.create_task(_post(client, world, capa_id, "setup"))
        _done, waiting = await asyncio.wait({setting_up}, timeout=1)
        assert waiting
        async with world.app_session(world.tenant) as other:
            await other.execute(text("SET LOCAL lock_timeout = '1s'"))
            await lock_systems(other, world.tenant, {"b"})
    assert (await setting_up).status_code == 200


async def test_a_setup_waits_for_the_name_it_takes_away(world: World, client: AsyncClient) -> None:
    capa_id = await _added(client, world, _manifest("ledger"))
    assert (await _patch(client, world, await _row(world, BILLING), name="mine")).status_code == 200
    async with world.app_session(world.tenant) as db:
        await lock_systems(db, world.tenant, {"mine"})
        setting_up = asyncio.create_task(_post(client, world, capa_id, "setup"))
        _done, waiting = await asyncio.wait({setting_up}, timeout=1)
        assert waiting
    assert (await setting_up).status_code == 200
    assert await _connections(world) == [BILLING]

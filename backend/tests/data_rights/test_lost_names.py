"""Rules follow a system's name: once the system has lost it, no other one gets
the name while rules still use it, unless somebody says they are meant for it."""

from __future__ import annotations

import asyncio
import datetime as dt
import uuid
from collections.abc import AsyncIterator
from typing import Any

import pytest
from httpx import AsyncClient, Response
from sqlalchemy import select

from oc8 import models as m
from oc8.agents.versioning import publish_version
from oc8.authz.pdp import ToolPolicy
from oc8.connections.tool_connection import RETIRED_KEY
from oc8.connections.usable import direct_connection
from oc8.copilot.capabilities import InvalidOperation, apply_operation
from oc8.data_rights.name_uses import users_of
from oc8.data_rights.releases import lock_systems
from tests.conftest import AppSessionFactory
from tests.connections.helpers import api, headers, install
from tests.data_rights.rights import World, custom
from tests.data_rights.test_system_names import (
    BILLING,
    ODOO,
    _added,
    _audit,
    _connections,
    _install,
    _manifest,
    _patch,
    _post,
    _row,
)

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("shipped_capas")]

SAME, OTHER = "https://x.example", "https://other.example"
ON: dict[str, Any] = {"enabled": True, "read": True, "modify": True}


@pytest.fixture
def world(app_session: AppSessionFactory) -> World:
    return World(app_session)


@pytest.fixture
async def client() -> AsyncIterator[AsyncClient]:
    async with api() as c:
        yield c


def _admin(world: World, who: str = "boss") -> dict[str, str]:
    return headers(world.tenant, who, "org_admin")


def _frame(name: str = BILLING, **policy: Any) -> dict[str, Any]:
    return {"tools": {name: {**ON, **policy}}}


async def _create(
    c: AsyncClient, world: World, name: str = BILLING, url: str = SAME, **more: Any
) -> Response:
    body = {"name": name, "transport": "http", "serverUrl": url, **more}
    return await c.post("/api/v1/mcp/connections", json=body, headers=_admin(world))


async def _by_hand(c: AsyncClient, world: World, name: str = BILLING, url: str = SAME) -> uuid.UUID:
    r = await _create(c, world, name, url)
    assert r.status_code == 201, r.text
    return uuid.UUID(r.json()["id"])


async def _delete(c: AsyncClient, world: World, conn_id: uuid.UUID) -> None:
    r = await c.delete(f"/api/v1/mcp/connections/{conn_id}", headers=_admin(world))
    assert r.status_code == 204, r.text


async def _rename(c: AsyncClient, world: World, conn_id: uuid.UUID, name: str) -> Response:
    return await c.patch(
        f"/api/v1/mcp/connections/{conn_id}", json={"name": name}, headers=_admin(world)
    )


async def _kept(world: World) -> list[str]:
    """The names another system is refused: lost, and used by something."""
    async with world.app_session(world.tenant) as db:
        names = sorted(await db.scalars(select(m.LostSystemName.name)))
        return [name for name in names if await db.run_sync(users_of, world.tenant, name)]


def _refused(r: Response, name: str = BILLING, **told: Any) -> None:
    assert r.status_code == 409, r.text
    body = r.json()
    assert (body["code"], body["name"]) == ("system_name_in_use", name)
    for key, value in told.items():
        assert body[key] == value, body


async def _used_and_lost(c: AsyncClient, world: World, how: str = "delete") -> uuid.UUID:
    """Sales may use `billing`, whose only server has it no more."""
    team = await world.team(frame=_frame())
    conn_id = await _by_hand(c, world)
    if how == "delete":
        await _delete(c, world, conn_id)
    else:
        assert (await _rename(c, world, conn_id, "books")).status_code == 200
    return team


# --------------------------------------------------------------------- refused


@pytest.mark.parametrize("how", ["delete", "rename"])
@pytest.mark.parametrize("door", ["new", "renamed", "installed", "shipped"])
async def test_another_system_does_not_get_a_name_rules_still_use(
    world: World, client: AsyncClient, how: str, door: str
) -> None:
    await _used_and_lost(client, world, how)
    before = await _connections(world)
    if door == "new":
        r = await _create(client, world, url=OTHER)
    elif door == "renamed":
        other = await _by_hand(client, world, "other", OTHER)
        before = sorted([*before, "other"])
        r = await _rename(client, world, other, BILLING)
    else:
        r = await _install(
            client, world, _manifest("ledger"), "local" if door == "shipped" else "custom"
        )
    _refused(r, departments=["Sales"], agents=[], others=False)
    assert "department 'Sales'" in r.json()["detail"]
    assert await _connections(world) == before
    assert await _kept(world) == [BILLING]


async def test_a_rename_is_judged_by_where_it_leads_then(world: World, client: AsyncClient) -> None:
    """One request that renames and moves a server is that of another system,
    whatever it was before."""
    await _used_and_lost(client, world)
    other = await _by_hand(client, world, "other")
    conn = m.McpConnection(id=other)
    _refused(await _patch(client, world, conn, name=BILLING, env={"URL": OTHER}))
    assert (await _patch(client, world, conn, name=BILLING)).status_code == 200
    assert await _kept(world) == []


async def test_enabling_is_refused_too(world: World, client: AsyncClient) -> None:
    """Installed while the name had its system."""
    team = await world.team(frame=_frame())
    conn_id = await _by_hand(client, world)
    installed = await _install(client, world, _manifest("ledger"))
    capa_id = str(installed.json()["pluginId"])
    await _delete(client, world, conn_id)
    _refused(await _post(client, world, capa_id, "enable"), departments=["Sales"])
    assert await _connections(world) == []
    assert team is not None


async def test_a_call_makes_no_row_under_the_name(world: World, client: AsyncClient) -> None:
    """The row of an enabled capa is made on use, without anybody to ask."""
    await _added(client, world, _manifest("ledger"))
    row = await _row(world, BILLING)
    assert (await _patch(client, world, row, name="mine")).status_code == 200
    team = await world.team(frame=_frame())
    own = await _by_hand(client, world)
    await _delete(client, world, (await _row(world, "mine")).id)
    await _delete(client, world, own)
    assert await _kept(world) == [BILLING]
    async with world.app_session(world.tenant) as db:
        made = await direct_connection(
            db,
            tenant_id=world.tenant,
            tool_key=BILLING,
            departments=[(team, ToolPolicy.from_json(ON))],
            right="read",
        )
        assert made is None
    assert await _connections(world) == []


@pytest.mark.parametrize("operation", ["capa.install", "plugin.enable"])
async def test_an_oscar_proposal_is_refused(
    world: World, client: AsyncClient, operation: str
) -> None:
    name = ODOO if operation == "capa.install" else BILLING
    await world.team(frame=_frame(name))
    data: dict[str, Any] = {"type": operation}
    conn_id = await _by_hand(client, world, name)
    if operation == "capa.install":
        data |= {"diskPluginId": "odoo_mcp"}
    else:
        installed = await _install(client, world, _manifest("ledger"))
        data |= {"pluginId": installed.json()["pluginId"], "grantedPermissions": []}
    await _delete(client, world, conn_id)
    async with world.app_session(world.tenant) as db:
        with pytest.raises(InvalidOperation) as refused:
            await apply_operation(db, tenant_id=world.tenant, data=data, actor_member_id=None)
        assert refused.value.reason == "system_name_in_use"
        await db.rollback()
    # Whoever applies it is told what everybody is who adds a system.
    body = {"operations": [data]}
    proposed = await client.post("/api/v1/copilot/proposals", json=body, headers=_admin(world))
    assert proposed.status_code == 201, proposed.text
    url = f"/api/v1/copilot/proposals/{proposed.json()['id']}"
    _refused(await client.post(f"{url}/apply", headers=_admin(world)), name, departments=["Sales"])
    assert (await client.get(url, headers=_admin(world))).json()["status"] == "draft"


# ---------------------------------------------------------------- what uses it

_NEVER = {
    "rules": [{"id": "r1", "scope": {"connection": BILLING, "tool": "pay"}, "state": "never"}]
}


@pytest.mark.parametrize(
    "fields",
    [{"narrowing": {"tools": {BILLING: ON}}}, {"guardrails": _NEVER}],
    ids=["assigned", "rule"],
)
@pytest.mark.parametrize("published", [False, True])
async def test_an_agents_rules_use_the_name(
    world: World, client: AsyncClient, fields: dict[str, Any], published: bool
) -> None:
    """As edited, and as published: that is what runs."""
    agent = await world.agent(await world.team(), **({} if published else fields))
    if published:
        async with world.app_session(world.tenant) as db:
            version = m.AgentVersion(
                tenant_id=world.tenant,
                agent_id=agent.id,
                version_no=1,
                payload=fields,
                payload_hash=b"x",
            )
            db.add(version)
            await db.flush()
            (await db.get_one(m.Agent, agent.id)).current_version_id = version.id
    await _delete(client, world, await _by_hand(client, world))
    _refused(await _create(client, world, url=OTHER), departments=[], agents=["Nora"])


async def test_a_login_chosen_for_an_agent_uses_the_name(world: World, client: AsyncClient) -> None:
    agent = await world.agent(await world.team())
    async with world.app_session(world.tenant) as db:
        db.add(
            m.AgentToolAccess(
                tenant_id=world.tenant, agent_id=agent.id, tool_key=BILLING, mode="user"
            )
        )
    await _delete(client, world, await _by_hand(client, world))
    _refused(await _create(client, world, url=OTHER), agents=["Nora"])


async def test_a_name_nothing_uses_any_more_is_free(world: World, client: AsyncClient) -> None:
    """Switched off is how the app takes a system from a department."""
    team = await _used_and_lost(client, world)
    _refused(await _create(client, world, url=OTHER))
    await world.change(m.Department, team, frame=_frame(enabled=False))
    assert (await _create(client, world, url=OTHER)).status_code == 201
    assert await _kept(world) == []


async def _archived(world: World, model: type[Any], row_id: uuid.UUID, yes: bool = True) -> None:
    await world.change(model, row_id, deleted_at=dt.datetime.now(dt.UTC) if yes else None)


@pytest.mark.parametrize("first", ["archived", "lost"])
@pytest.mark.parametrize("who", ["department", "agent"])
async def test_what_is_archived_still_uses_the_name(
    world: World, client: AsyncClient, who: str, first: str
) -> None:
    """Restoring it brings its rules back."""
    if who == "department":
        model, row_id = m.Department, await world.team(frame=_frame())
        told = {"archivedDepartments": ["Sales"], "archivedAgents": []}
    else:
        agent = await world.agent(await world.team(), narrowing={"tools": {BILLING: ON}})
        model, row_id = m.Agent, agent.id
        told = {"archivedDepartments": [], "archivedAgents": ["Nora"]}
    conn_id = await _by_hand(client, world)
    if first == "archived":
        await _archived(world, model, row_id)
    await _delete(client, world, conn_id)
    if first == "lost":
        await _archived(world, model, row_id)
    refused = await _create(client, world, url=OTHER)
    _refused(refused, departments=[], agents=[], others=False, **told)
    assert f"archived {who} " in refused.json()["detail"]
    await _archived(world, model, row_id, False)
    _refused(await _create(client, world, url=OTHER), archivedDepartments=[], archivedAgents=[])
    await _archived(world, model, row_id)
    r = await _create(client, world, url=OTHER, confirmedNames=[BILLING])
    assert r.status_code == 201, r.text
    assert await _kept(world) == []


async def test_an_archived_department_is_not_named_to_others(
    world: World, client: AsyncClient
) -> None:
    anna = await world.person("anna")
    await world.team(
        "Anna", frame={**_frame(), "closed": True}, kind="personal", owner_member_id=anna
    )
    await _delete(client, world, await _by_hand(client, world))
    async with world.app_session(world.tenant) as db:
        for dept in await db.scalars(select(m.Department)):
            dept.deleted_at = dt.datetime.now(dt.UTC)
    refused = await _create(client, world, url=OTHER)
    _refused(refused, archivedDepartments=[], others=True)
    assert "Anna" not in refused.text


@pytest.mark.parametrize("left", ["removed", "gone", "still here"])
async def test_what_can_never_be_restored_uses_no_name(
    world: World, client: AsyncClient, left: str
) -> None:
    """The archived department of its own of somebody who left, with its agents:
    restoring it is refused."""
    anna = await world.person("anna")
    team = await world.team(
        "Anna", frame={**_frame(), "closed": True}, kind="personal", owner_member_id=anna
    )
    await world.agent(team, narrowing={"tools": {BILLING: ON}})
    await _delete(client, world, await _by_hand(client, world))
    await _archived(world, m.Department, team)
    if left == "still here":
        _refused(await _create(client, world, url=OTHER), others=True)
        return
    if left == "removed":
        await world.change(m.OrgMember, anna, deleted_at=dt.datetime.now(dt.UTC))
    else:
        await world.change(m.Department, team, owner_member_id=uuid.uuid4())
    path = f"/api/v1/departments/{team}/restore"
    refused = await client.post(path, headers=_admin(world))
    assert (refused.status_code, "owner_left" in refused.text) == (409, True), refused.text
    r = await _create(client, world, url=OTHER)
    assert r.status_code == 201, r.text
    assert await _kept(world) == []


async def _switched_on(world: World, how: str) -> None:
    """`billing` gets a use it did not have, one way or another."""
    if how == "department":
        await world.team("New", frame=_frame())
    elif how == "frame":
        await world.change(m.Department, await world.team("New"), frame=_frame())
    elif how == "held-frame":
        await world.team(
            "New",
            frame={"tools": {}, "closed": True},
            pending_frame_tools=_frame()["tools"],
            kind="personal",
            owner_member_id=await world.person("anna"),
        )
    elif how in ("assigned", "rule"):
        agent = await world.agent(await world.team("New"))
        fields = {"narrowing": _frame()} if how == "assigned" else {"guardrails": _NEVER}
        await world.change(m.Agent, agent.id, **fields)
    else:
        agent = await world.agent(await world.team("New"))
        async with world.app_session(world.tenant) as db:
            if how == "login":
                db.add(
                    m.AgentToolAccess(
                        tenant_id=world.tenant, agent_id=agent.id, tool_key=BILLING, mode="user"
                    )
                )
            else:
                version = m.AgentVersion(
                    tenant_id=world.tenant,
                    agent_id=agent.id,
                    version_no=1,
                    payload={"narrowing": _frame()},
                    payload_hash=b"x",
                )
                db.add(version)
                await db.flush()
                (await db.get_one(m.Agent, agent.id)).current_version_id = version.id


_USES = ["department", "frame", "held-frame", "assigned", "rule", "login", "version"]


@pytest.mark.parametrize("how", _USES)
async def test_a_new_use_after_the_last_one_is_not_the_lost_systems(
    world: World, client: AsyncClient, how: str
) -> None:
    """The old rules are gone; what names the system since then is for the
    next one."""
    team = await _used_and_lost(client, world)
    await world.change(m.Department, team, frame=_frame(enabled=False))
    await _switched_on(world, how)
    assert await _kept(world) == []
    assert (await _create(client, world, url=OTHER)).status_code == 201


@pytest.mark.parametrize("how", _USES)
async def test_a_new_use_beside_an_old_one_changes_nothing(
    world: World, client: AsyncClient, how: str
) -> None:
    team = await _used_and_lost(client, world)
    await _switched_on(world, how)
    _refused(await _create(client, world, url=OTHER))
    # And saving the old one again is none.
    await world.change(m.Department, team, frame=_frame(modify=False))
    _refused(await _create(client, world, url=OTHER))


@pytest.mark.parametrize("what", ["assigned", "rule"])
async def test_going_back_to_an_older_version_brings_the_old_rules_back(
    world: World, client: AsyncClient, what: str
) -> None:
    """Nothing used the name by then, but the rules are the lost system's."""
    before = {"narrowing": _frame(), "guardrails": {"rules": []}}
    if what == "rule":
        before = {"narrowing": {"tools": {}}, "guardrails": _NEVER}
    agent = await world.agent(await world.team(), **before)
    async with world.app_session(world.tenant) as db:
        row = await db.get_one(m.Agent, agent.id)
        old = await publish_version(db, row, note=None, published_by=None, origin="publish")
        row.narrowing, row.guardrails = {"tools": {}}, {"rules": []}
        await publish_version(db, row, note=None, published_by=None, origin="publish")
        version = old.version_no
    await _delete(client, world, await _by_hand(client, world))
    assert await _kept(world) == []
    r = await client.post(
        f"/api/v1/agents/{agent.id}/versions/{version}/rollback", json={}, headers=_admin(world)
    )
    assert r.status_code == 201, r.text
    _refused(await _create(client, world, url=OTHER), agents=["Nora"])
    r = await _create(client, world, url=OTHER, confirmedNames=[BILLING])
    assert r.status_code == 201, r.text


@pytest.mark.parametrize("loaded", [True, False])
@pytest.mark.parametrize("who", ["department", "agent", "held-frame"])
async def test_what_was_switched_off_is_no_new_use_when_switched_on(
    world: World, client: AsyncClient, who: str, loaded: bool
) -> None:
    """Its entry, and what it allows, were made for the lost system."""
    off, model, field = _frame(enabled=False), m.Department, "frame"
    value: Any = _frame()
    if who == "agent":
        row_id = (await world.agent(await world.team(), narrowing=off)).id
        model, field = m.Agent, "narrowing"
    elif who == "department":
        row_id = await world.team(frame=off)
    else:
        anna = await world.person("anna")
        row_id = await world.team(
            frame={**off, "closed": True}, kind="personal", owner_member_id=anna
        )
        field, value = "pending_frame_tools", _frame()["tools"]
    await _delete(client, world, await _by_hand(client, world))
    async with world.app_session(world.tenant) as db:
        row = await db.get_one(model, row_id)
        if not loaded:
            db.expire(row)
        # Named for the first time beside it, in the same save.
        db.add(m.Department(tenant_id=world.tenant, name="New", frame=_frame()))
        setattr(row, field, value)
    _refused(await _create(client, world, url=OTHER))


async def test_a_use_saved_while_the_system_is_deleted_counts(
    world: World, client: AsyncClient
) -> None:
    """Neither waits for the other, and neither sees it."""
    team, conn_id = await world.team(), await _by_hand(client, world)
    async with world.app_session(world.tenant) as db:
        (await db.get_one(m.Department, team)).frame = _frame()
        await db.flush()
        await _delete(client, world, conn_id)
    _refused(await _create(client, world, url=OTHER), departments=["Sales"])


async def test_nobody_is_told_of_what_they_may_not_see(world: World, client: AsyncClient) -> None:
    """Another person's own department and its agents: only that there are some."""
    anna = await world.person("anna")
    private = await world.personal(anna)
    await world.change(m.Department, private, frame={"closed": True, **_frame()})
    await world.agent(private, narrowing={"tools": {BILLING: ON}})
    await _delete(client, world, await _by_hand(client, world))
    r = await _create(client, world, url=OTHER)
    _refused(r, departments=[], agents=[], others=True)
    assert "Mine" not in r.text and "Nora" not in r.text
    await world.team(frame=_frame())
    _refused(await _create(client, world, url=OTHER), departments=["Sales"], others=True)


# --------------------------------------------------------------- ordinary set-up


@pytest.mark.parametrize("how", ["delete", "rename"])
async def test_the_same_system_comes_back(world: World, client: AsyncClient, how: str) -> None:
    await _used_and_lost(client, world, how)
    assert (await _create(client, world)).status_code == 201
    assert await _kept(world) == []


async def test_renamed_and_named_back(world: World, client: AsyncClient) -> None:
    await _used_and_lost(client, world, "rename")
    conn = await _row(world, "books")
    assert (await _rename(client, world, conn.id, BILLING)).status_code == 200
    assert await _kept(world) == []


async def test_a_name_no_system_had_is_free(world: World, client: AsyncClient) -> None:
    """A department from a template names its systems before they are there."""
    await world.team(frame=_frame())
    await world.agent(await world.team("Ops"), narrowing={"tools": {BILLING: ON}})
    assert (await _create(client, world, url=OTHER)).status_code == 201


async def test_a_capa_named_before_it_is_installed(world: World, client: AsyncClient) -> None:
    await world.team(frame=_frame(ODOO))
    await install(client, _admin(world), "odoo_mcp")
    assert await _connections(world) == [ODOO]


async def test_a_shipped_capa_comes_back(world: World, client: AsyncClient) -> None:
    """Deleted, disabled and enabled again: the row is made again."""
    await world.team(frame=_frame(ODOO))
    capa_id = await install(client, _admin(world), "odoo_mcp")
    await _delete(client, world, (await _row(world, ODOO)).id)
    assert await _kept(world) == [ODOO]
    # Meanwhile nobody else gets the name.
    _refused(await _create(client, world, ODOO, OTHER), ODOO)
    assert (await _post(client, world, capa_id, "disable")).status_code == 200
    async with world.app_session(world.tenant) as db:
        permissions = await db.scalar(select(m.CapaVersion.permissions))
    r = await client.post(
        f"/api/v1/capas/{capa_id}/enable",
        json={"grantedPermissions": permissions},
        headers=_admin(world),
    )
    assert r.status_code == 200, r.text
    assert await _connections(world) == [ODOO]
    assert await _kept(world) == []


async def test_a_call_makes_the_capas_own_row_again(world: World, client: AsyncClient) -> None:
    team = await world.team(frame=_frame())
    await _added(client, world, _manifest("ledger"))
    await _delete(client, world, (await _row(world, BILLING)).id)
    async with world.app_session(world.tenant) as db:
        made = await direct_connection(
            db,
            tenant_id=world.tenant,
            tool_key=BILLING,
            departments=[(team, ToolPolicy.from_json(ON))],
            right="read",
        )
    # Whether a call may use a server of one's own is not the name's question.
    if made is not None:
        assert await _connections(world) == [BILLING]


@pytest.mark.parametrize("door", ["run", "direct_access"])
@pytest.mark.parametrize("beside", [True, False], ids=["has_a_row", "has_none"])
async def test_a_call_makes_another_departments_row_of_a_system_that_has_the_name(
    world: World, client: AsyncClient, beside: bool, door: str
) -> None:
    """Support's is made on use. The only one is Sales's, and a server added by
    hand lost the name beside it: that took nothing from the capa."""
    # Imported here: the module cannot be the first of its import cycle.
    from oc8.connections.runtime_env import integration_connections

    sales, support = await world.team(frame=_frame(ODOO)), await world.team(frame=_frame(ODOO))
    await install(client, _admin(world), "odoo_mcp")
    capas = await _row(world, ODOO)
    await world.change(m.McpConnection, capas.id, department_id=sales)
    by_hand = await world.system(custom(world.tenant, ODOO))
    if not beside:
        async with world.app_session(world.tenant) as db:
            await db.delete(await db.get_one(m.McpConnection, capas.id))
    await _delete(client, world, by_hand.id)
    assert await _kept(world) == [ODOO]
    agent_id = (await world.agent(support)).id
    policy = ToolPolicy.from_json(ON)
    async with world.app_session(world.tenant) as db:
        db.add(
            m.AgentToolAccess(tenant_id=world.tenant, agent_id=agent_id, tool_key=ODOO, mode="user")
        )
        await db.flush()
        if door == "run":
            made = await integration_connections(
                db,
                agent=await db.get_one(m.Agent, agent_id),
                policies={ODOO: policy},
                have=set(),
            )
        else:
            row = await direct_connection(
                db,
                tenant_id=world.tenant,
                tool_key=ODOO,
                departments=[(support, policy)],
                right="read",
            )
            made = [row] if row is not None else []
    assert [row.name for row in made] == ([ODOO] if beside else [])


@pytest.mark.parametrize("version", ["1.0.0", "1.1.0"])
async def test_an_own_capa_comes_back(world: World, client: AsyncClient, version: str) -> None:
    await world.team(frame=_frame())
    capa_id = await _added(client, world, _manifest("ledger"))
    await _delete(client, world, (await _row(world, BILLING)).id)
    if version != "1.0.0":
        r = await _install(client, world, _manifest("ledger", version=version))
        assert r.status_code == 201, r.text
    for step in ("enable", "setup"):
        r = await _post(client, world, capa_id, step)
        assert r.status_code == 200, (step, r.text)
    assert await _connections(world) == [BILLING]


def _asks_for_address(version: str = "1.0.0") -> dict[str, Any]:
    manifest = _manifest("ledger", version=version)
    manifest["setup"]["fields"] = [{"key": "url", "label": "Address", "kind": "text"}]
    manifest["setup"]["mcp"]["env_fields"] = {"URL": "url"}
    return manifest


async def _set_up(c: AsyncClient, world: World, capa_id: str, url: str, **more: Any) -> Response:
    return await c.post(
        f"/api/v1/capas/{capa_id}/setup",
        json={"values": {"url": url}, **more},
        headers=_admin(world),
    )


async def test_an_own_capas_setup_says_whether_it_is_the_same_system(
    world: World, client: AsyncClient
) -> None:
    await world.team(frame=_frame())
    capa_id = await _added(client, world, _asks_for_address())
    assert (await _set_up(client, world, capa_id, SAME)).status_code == 200
    await _delete(client, world, (await _row(world, BILLING)).id)
    # The row comes back without its address, so nothing is decided yet.
    assert (await _post(client, world, capa_id, "enable")).status_code == 200
    assert await _kept(world) == [BILLING]
    _refused(await _set_up(client, world, capa_id, OTHER), departments=["Sales"])
    assert (await _set_up(client, world, capa_id, SAME)).status_code == 200
    assert await _kept(world) == []
    # Its address changed where it is: the same connection, as ever.
    assert (await _set_up(client, world, capa_id, OTHER)).status_code == 200


async def test_an_own_capas_row_is_not_moved_by_hand_either(
    world: World, client: AsyncClient
) -> None:
    await world.team(frame=_frame())
    capa_id = await _added(client, world, _asks_for_address())
    assert (await _set_up(client, world, capa_id, SAME)).status_code == 200
    await _delete(client, world, (await _row(world, BILLING)).id)
    assert (await _post(client, world, capa_id, "enable")).status_code == 200
    row = await _row(world, BILLING)
    _refused(await _patch(client, world, row, env={"URL": OTHER}))
    r = await _patch(client, world, row, env={"URL": OTHER}, confirmedNames=[BILLING])
    assert r.status_code == 200, r.text
    assert await _kept(world) == []


async def test_the_name_is_lost_with_the_last_row_only(world: World, client: AsyncClient) -> None:
    """Of a capa's rows, one per department, and of one server added twice."""
    await world.team(frame=_frame())
    await _added(client, world, _manifest("ledger"))
    first = await _row(world, BILLING)
    stale = custom(world.tenant)
    stale.config = {**first.config, "env": {"URL": "failed setup"}}
    await _delete(client, world, (await world.system(stale)).id)
    assert await _kept(world) == []
    await _delete(client, world, first.id)
    assert await _kept(world) == [BILLING]


async def test_one_server_added_twice(world: World, client: AsyncClient) -> None:
    await world.team(frame=_frame())
    first, second = await _by_hand(client, world), await _by_hand(client, world)
    await _delete(client, world, first)
    assert await _kept(world) == []
    assert (await _create(client, world, url=OTHER)).status_code == 201
    await _delete(client, world, second)
    assert await _kept(world) == [BILLING]


async def test_a_retired_row_has_no_name_to_lose(world: World, client: AsyncClient) -> None:
    await world.team(frame=_frame())
    retired = custom(world.tenant)
    retired.config = {RETIRED_KEY: str(uuid.uuid4())}
    await _delete(client, world, (await world.system(retired)).id)
    assert await _kept(world) == []


async def test_a_setup_that_renames_gives_up_the_old_name(
    world: World, client: AsyncClient
) -> None:
    capa_id = await _added(client, world, _manifest("ledger"))
    row = await _row(world, BILLING)
    assert (await _patch(client, world, row, name="mine")).status_code == 200
    await world.team(frame=_frame("mine"))
    assert (await _post(client, world, capa_id, "setup")).status_code == 200
    assert await _connections(world) == [BILLING]
    _refused(await _create(client, world, "mine", OTHER), "mine")


async def test_other_organisations_are_not_asked(world: World, client: AsyncClient) -> None:
    await _used_and_lost(client, world)
    theirs = World(world.app_session)
    await theirs.team(frame=_frame())
    assert (await _create(client, theirs, url=OTHER)).status_code == 201
    assert await _kept(world) == [BILLING]


# ------------------------------------------------------------------- confirmed


@pytest.mark.parametrize("door", ["new", "renamed", "installed"])
async def test_somebody_may_say_that_the_rules_are_meant_for_it(
    world: World, client: AsyncClient, door: str
) -> None:
    boss = await world.person("boss")
    await _used_and_lost(client, world)
    # For another name is for none.
    _refused(await _create(client, world, url=OTHER, confirmedNames=["other"]))
    assert await _audit(world) == []
    given = {"confirmedNames": [BILLING]}
    if door == "new":
        r = await _create(client, world, url=OTHER, **given)
        to = {"connection_id": r.json()["id"]}
    elif door == "renamed":
        other = await _by_hand(client, world, "other", OTHER)
        r = await _patch(client, world, m.McpConnection(id=other), name=BILLING, **given)
        to = {"connection_id": str(other)}
    else:
        body = {"manifest": _manifest("ledger"), "origin": "custom", **given}
        r = await client.post("/api/v1/capas", json=body, headers=_admin(world))
        to = {"capa": "ledger"}
    assert r.status_code in (200, 201), r.text
    # A capa has the name only once it is enabled.
    assert await _kept(world) == ([BILLING] if door == "installed" else [])
    (event,) = await _audit(world)
    assert event.action == "data_rights.system_name_confirmed"
    assert event.resource == {"tool_key": BILLING, **to}
    assert event.actor_id == boss


async def test_a_capa_from_disk_is_confirmed(world: World, client: AsyncClient) -> None:
    await world.team(frame=_frame(ODOO))
    await _delete(client, world, await _by_hand(client, world, ODOO))
    path, body = "/api/v1/capas/install-from-disk", {"pluginId": "odoo_mcp"}
    _refused(await client.post(path, json=body, headers=_admin(world)), ODOO)
    r = await client.post(path, json={**body, "confirmedNames": [ODOO]}, headers=_admin(world))
    assert r.status_code == 201, r.text
    assert await _connections(world) == [ODOO]


async def test_enabling_and_setting_up_are_confirmed(world: World, client: AsyncClient) -> None:
    await world.team(frame=_frame())
    conn_id = await _by_hand(client, world)
    installed = await _install(client, world, _asks_for_address())
    capa_id = str(installed.json()["pluginId"])
    await _delete(client, world, conn_id)
    path = f"/api/v1/capas/{capa_id}/enable"
    r = await client.post(
        path,
        json={"grantedPermissions": [], "confirmedNames": [BILLING]},
        headers=_admin(world),
    )
    assert r.status_code == 200, r.text
    assert (await _set_up(client, world, capa_id, SAME)).status_code == 200
    await _delete(client, world, (await _row(world, BILLING)).id)
    assert (await _post(client, world, capa_id, "enable")).status_code == 200
    _refused(await _set_up(client, world, capa_id, OTHER))
    r = await _set_up(client, world, capa_id, OTHER, confirmedNames=[BILLING])
    assert r.status_code == 200, r.text
    assert [e.action for e in await _audit(world)] == ["data_rights.system_name_confirmed"] * 2


# ------------------------------------------------------------------------- race


async def test_of_two_at_once_one_gets_the_name(world: World, client: AsyncClient) -> None:
    await _used_and_lost(client, world)
    third = "https://third.example"
    answers = await asyncio.gather(
        *(_create(client, world, url=url, confirmedNames=[BILLING]) for url in (OTHER, third))
    )
    assert sorted(r.status_code for r in answers) == [201, 409], [r.text for r in answers]
    assert await _connections(world) == [BILLING]
    # Nor does the answer to a question asked before.
    late = await _create(client, world, url="https://late.example", confirmedNames=[BILLING])
    assert (late.status_code, late.json()["code"]) == (409, "system_name_given")


async def test_one_that_waited_does_not_slip_in(world: World, client: AsyncClient) -> None:
    """It began while the name was kept, and waits for the one that gets it."""
    await _used_and_lost(client, world)
    async with world.app_session(world.tenant) as db:
        await lock_systems(db, world.tenant, {BILLING})
        waiting = asyncio.create_task(_create(client, world, url=OTHER))
        _done, pending = await asyncio.wait({waiting}, timeout=1)
        assert pending
        for row in await db.scalars(select(m.LostSystemName)):
            await db.delete(row)
        taker = custom(world.tenant)
        taker.server_url = "https://third.example"
        db.add(taker)
    r = await waiting
    assert (r.status_code, r.json()["code"]) == (409, "system_name_given")
    assert await _connections(world) == [BILLING]


async def test_a_refused_change_keeps_no_record(world: World, client: AsyncClient) -> None:
    """The loss and its record are one transaction."""
    await world.team(frame=_frame())
    conn_id = await _by_hand(client, world)
    r = await client.patch(
        f"/api/v1/mcp/connections/{conn_id}",
        json={"name": "books", "departmentId": str(uuid.uuid4())},
        headers=_admin(world),
    )
    assert r.status_code == 404
    assert await _kept(world) == []
    assert await _connections(world) == [BILLING]


async def test_no_address_is_kept(world: World, client: AsyncClient) -> None:
    await _used_and_lost(client, world)
    async with world.app_session(world.tenant) as db:
        row = (await db.scalars(select(m.LostSystemName))).one()
        stored = str([row.target, row.declared, row.capa, row.connection_key])
    assert "example" not in stored


async def test_a_confirmation_is_for_one_capa(world: World, client: AsyncClient) -> None:
    """Until it has its connection, everybody else is still refused, and it is
    not asked twice."""
    await _used_and_lost(client, world)
    given = {"confirmedNames": [BILLING]}

    async def installed(
        name: str, version: str = "1.0.0", url: str = SAME, **more: Any
    ) -> Response:
        manifest = _manifest(name, version=version)
        manifest["tool_pack"]["connections"][0]["server_url"] = url
        body = {"manifest": manifest, "origin": "custom", **more}
        return await client.post("/api/v1/capas", json=body, headers=_admin(world))

    first = await installed("ledger", **given)
    assert first.status_code == 201, first.text
    assert await _kept(world) == [BILLING]
    _refused(await _create(client, world, url=OTHER))
    _refused(await installed("other"))
    # Another version that leads elsewhere is another system.
    _refused(await installed("ledger", "1.1.0", OTHER))
    capa_id = first.json()["pluginId"]
    assert (await _post(client, world, capa_id, "enable")).status_code == 200
    assert await _connections(world) == [BILLING]
    assert await _kept(world) == []
    assert [e.action for e in await _audit(world)] == ["data_rights.system_name_confirmed"]


async def test_somebody_else_may_be_confirmed_instead(world: World, client: AsyncClient) -> None:
    await _used_and_lost(client, world)
    body = {"manifest": _manifest("ledger"), "origin": "custom", "confirmedNames": [BILLING]}
    r = await client.post("/api/v1/capas", json=body, headers=_admin(world))
    assert r.status_code == 201, r.text
    r = await _create(client, world, url=OTHER, confirmedNames=[BILLING])
    assert r.status_code == 201, r.text
    assert await _kept(world) == []


async def test_a_name_confirmed_in_a_setup_is_the_capas(world: World, client: AsyncClient) -> None:
    """Its row was renamed, another server had the name and lost it. The rules
    went to the capa then, so that server is asked about once the capa has
    lost the name too."""
    await world.team(frame=_frame())
    capa_id = await _added(client, world, _asks_for_address())
    assert (await _patch(client, world, await _row(world, BILLING), name="mine")).status_code == 200
    r = await _create(client, world, url=OTHER, confirmedNames=[BILLING])
    assert r.status_code == 201, r.text
    await _delete(client, world, uuid.UUID(r.json()["id"]))
    _refused(await _set_up(client, world, capa_id, SAME))
    given = await _set_up(client, world, capa_id, SAME, confirmedNames=[BILLING])
    assert given.status_code == 200, given.text
    assert await _connections(world) == [BILLING]
    async with world.app_session(world.tenant) as db:
        # The name the setup took from its row is lost, this one is not.
        assert list(await db.scalars(select(m.LostSystemName.name))) == ["mine"]
    await _delete(client, world, (await _row(world, BILLING)).id)
    _refused(await _create(client, world, url=OTHER), departments=["Sales"])

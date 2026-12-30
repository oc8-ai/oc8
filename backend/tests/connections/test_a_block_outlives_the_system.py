"""A block names a system for as long as an administrator keeps it: what was read there stays
hidden when its connection is deleted or its capa is gone, and comes back with the block's end."""

from __future__ import annotations

import copy
import io
import json
import random
import shutil
import tarfile
import unicodedata
import uuid
from collections.abc import AsyncIterator, Callable, Collection, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
import pytest_asyncio
from asgi_lifespan import LifespanManager
from httpx import ASGITransport, AsyncClient
from sqlalchemy import delete, event, select
from sqlalchemy.engine import Engine

from oc8 import models as m
from oc8.approvals import EffectRefused, decide_approval
from oc8.auth import get_identity_provider
from oc8.auth.principal import Principal
from oc8.authz.scope import HumanActor, scope_for_principal
from oc8.backup.archive import export_archive
from oc8.backup.errors import BackupError
from oc8.backup.service import RestoreResult, preview_restore, restore_from_archive
from oc8.backup.tables import dependency_order, exported_tables, table_by_name
from oc8.capas.discovery import find_plugin, invalidate_discovery_cache
from oc8.capas.manifest import ManifestError, check_connection_names, parse_manifest
from oc8.capas.materialise import tool_pack_row
from oc8.capas.service import PluginError, install_plugin, install_with_dependencies
from oc8.config import get_settings
from oc8.connections.access import blocked_login
from oc8.connections.blocked import (
    GONE_SETTING,
    blocked_among,
    blocked_by,
    blocked_systems,
    integration_blocked_by,
    is_blocked,
)
from oc8.connections.consolidate import RETIRED_KEY, consolidate_tenant
from oc8.connections.direct_access import direct_connections, load_direct_access
from oc8.connections.integrations import enabled_tool_pack_connection, installed_integrations
from oc8.connections.usable import own_login_keys
from oc8.copilot.direct_access import execute_direct_access_tool
from oc8.data_rights.touched import system_key
from oc8.main import create_app
from oc8.modelrouter import ToolCall
from oc8.tenants.settings import change_settings
from tests.agent.test_engine_direct_access import _copilot
from tests.conftest import AppSessionFactory
from tests.connections.own_login import KEY, block, own_office, seat, ship
from tests.connections.test_blocked_reading import _answered, _shown
from tests.connections.test_own_login_rule import _turn_of
from tests.copilot.direct_access_helpers import READ_WRITE, approved_offer, grant

pytestmark = pytest.mark.asyncio

NAME = "By hand"
#: Where the person and Oscar meet what was read there (`_shown`).
EVERYWHERE = 10
#: The company overview has nothing of a system that is gone, blocked or not: neither his nor hers.
WITHOUT_THE_MAP = EVERYWHERE - 2


@pytest.fixture(autouse=True)
def pack(
    _connection_settings: None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Iterator[Path]:
    ship(tmp_path, monkeypatch)
    yield tmp_path / "made" / KEY
    get_settings.cache_clear()
    invalidate_discovery_cache()


@dataclass
class Office:
    sessions: AppSessionFactory
    client: AsyncClient
    tenant: uuid.UUID
    member_id: uuid.UUID
    office: Any

    async def call(self, method: str, path: str, body: Any = None) -> Any:
        token = get_identity_provider().mint(tenant_id=self.tenant, subject="op", role="org_admin")
        answer = await self.client.request(
            method, f"/api/v1{path}", json=body, headers={"Authorization": f"Bearer {token}"}
        )
        assert answer.status_code < 300, answer.text
        return answer.json() if answer.content else None

    async def by_hand(self, name: str = NAME, url: str = "https://a.test/mcp") -> uuid.UUID:
        async with self.sessions(self.tenant) as db:
            conn = m.McpConnection(
                tenant_id=self.tenant, name=name, transport="http", server_url=url
            )
            db.add(conn)
            await db.flush()
            return conn.id

    async def of_the_capa(self, name: str = KEY) -> uuid.UUID:
        async with self.sessions(self.tenant) as db:
            found = await enabled_tool_pack_connection(db, KEY)
            assert found is not None
            manifest, declared, _integration = found
            conn = await tool_pack_row(db, tenant_id=self.tenant, manifest=manifest, conn=declared)
            conn.name = name
            db.add(conn)
            await db.flush()
            return conn.id

    async def key_of(self, conn: uuid.UUID) -> str:
        async with self.sessions(self.tenant) as db:
            return system_key(await db.get_one(m.McpConnection, conn))

    async def read_there(self, system: str) -> uuid.UUID:
        """An answer, a note and a record cited, all from the person's login to it."""
        async with self.sessions(self.tenant) as db:
            run = await _turn_of(db, self.office)
            return (await _answered(db, run, [f"{system}:member:{self.member_id}"])).id

    async def seen(self, message: uuid.UUID) -> int:
        async with self.sessions(self.tenant) as db:
            agent = await _copilot(db, self.office)
            said = await db.get_one(m.ChatMessage, message)
            next_ = await _turn_of(db, self.office)
            return len(await _shown(db, agent, said, self.member_id, next_))

    async def block(self, name: str, blocked: bool = True) -> dict[str, bool]:
        """As the page does it: what it lists afterwards."""
        listed = await self.call(
            "PUT", "/settings/copilot/systems", {"toolKey": name, "blocked": blocked}
        )
        return {one["toolKey"]: one["blocked"] for one in listed}

    async def delete(self, conn: uuid.UUID) -> None:
        await self.call("DELETE", f"/mcp/connections/{conn}")

    async def closed(self, *systems: str) -> frozenset[str]:
        async with self.sessions(self.tenant) as db:
            return await blocked_among(db, self.tenant, systems)

    async def made(
        self, name: str, url: str = "https://a.test/mcp", env: dict[str, str] | None = None
    ) -> uuid.UUID:
        """As the page adds a server."""
        body = {"name": name, "transport": "http", "serverUrl": url, "scopes": [], "env": env or {}}
        return uuid.UUID((await self.call("POST", "/mcp/connections", body))["id"])

    async def barred(self, conn: uuid.UUID) -> bool:
        """For use, which is always as for what was read there."""
        async with self.sessions(self.tenant) as db:
            row = await db.get_one(m.McpConnection, conn)
            use, sight = (
                await is_blocked(db, row),
                await blocked_among(db, self.tenant, [system_key(row)]),
            )
            assert use == bool(sight)
            return use

    async def refusal(self, conn: uuid.UUID) -> str:
        async with self.sessions(self.tenant) as db:
            return str(await blocked_login(db, await db.get_one(m.McpConnection, conn)))

    async def own_keys(self) -> list[str]:
        async with self.sessions(self.tenant) as db:
            return await own_login_keys(db, member_id=self.member_id)

    async def listed(self) -> dict[str, tuple[bool, list[str]]]:
        page = await self.call("GET", "/settings/copilot/systems")
        return {one["toolKey"]: (one["blocked"], one["blockedBy"]) for one in page}

    async def names(self) -> Collection[str]:
        async with self.sessions(self.tenant) as db:
            return await blocked_systems(db, self.tenant)


@pytest_asyncio.fixture
async def acme(app_session: AppSessionFactory) -> AsyncIterator[Office]:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        office = await own_office(db, tenant)
    app = create_app()
    async with (
        LifespanManager(app),
        AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as client,
    ):
        yield Office(app_session, client, tenant, office.member_id, office)


async def tool_pack_row_of(db: Any, tenant: uuid.UUID, tool_key: str) -> uuid.UUID:
    found = await enabled_tool_pack_connection(db, tool_key)
    assert found is not None
    conn = await tool_pack_row(db, tenant_id=tenant, manifest=found[0], conn=found[1])
    db.add(conn)
    await db.flush()
    return conn.id


async def test_a_server_added_by_hand(acme: Office) -> None:
    conn = await acme.by_hand()
    message = await acme.read_there(await acme.key_of(conn))
    assert await acme.seen(message) == EVERYWHERE
    await acme.block(NAME)
    assert await acme.seen(message) == 0
    await acme.delete(conn)
    assert await acme.seen(message) == 0
    # The page still has it, by its name, and there it ends.
    assert (await acme.listed())[NAME] == (True, [])
    assert NAME not in await acme.block(NAME, False)
    assert await acme.seen(message) == WITHOUT_THE_MAP


async def test_a_new_one_of_the_same_name(acme: Office) -> None:
    conn = await acme.by_hand()
    old = await acme.read_there(await acme.key_of(conn))
    await acme.block(NAME)
    await acme.delete(conn)
    again = await acme.by_hand(url="https://b.test/mcp")
    new = await acme.read_there(await acme.key_of(again))
    assert [await acme.seen(one) for one in (old, new)] == [0, 0]
    await acme.delete(again)
    assert [await acme.seen(one) for one in (old, new)] == [0, 0]
    await acme.block(NAME, False)
    assert [await acme.seen(one) for one in (old, new)] == [WITHOUT_THE_MAP] * 2


async def test_a_new_one_that_is_renamed_leaves_the_block_of_the_old(acme: Office) -> None:
    """Its block goes with it. The one that is gone keeps the name it was blocked by."""
    first = await acme.by_hand()
    old = await acme.key_of(first)
    await acme.block(NAME)
    await acme.delete(first)
    again = await acme.by_hand(url="https://b.test/mcp")
    new = await acme.key_of(again)
    await acme.call("PATCH", f"/mcp/connections/{again}", {"name": "Third"})
    assert await acme.names() == {NAME, "Third"}
    await acme.delete(again)
    assert await acme.closed(old, new) == {old, new}
    await acme.block("Third", False)
    assert await acme.closed(old, new) == {old}


@pytest.mark.parametrize("name", [KEY, "Renamed"])
@pytest.mark.parametrize("gone", ["connection", "disabled", "disk"])
async def test_a_system_of_a_capa(acme: Office, pack: Path, gone: str, name: str) -> None:
    """Also one the administrator knows by another name than its capa gives it."""
    conn = await acme.of_the_capa()
    message = await acme.read_there(await acme.key_of(conn))
    if name != KEY:
        await acme.call("PATCH", f"/mcp/connections/{conn}", {"name": name})
        async with acme.sessions(acme.tenant) as db:
            await block(db, acme.tenant, name)
    else:
        await acme.block(name)
    assert await acme.seen(message) == 0
    await acme.delete(conn)
    if gone == "disabled":
        async with acme.sessions(acme.tenant) as db:
            (await db.scalars(select(m.CapaInstallation))).one().status = "disabled"
    elif gone == "disk":
        shutil.rmtree(pack)
        invalidate_discovery_cache()
    assert await acme.seen(message) == 0
    assert (await acme.block(name, False)).get(name) is not True
    assert await acme.seen(message) == WITHOUT_THE_MAP


async def test_a_row_folded_into_another_and_removed_later(acme: Office) -> None:
    """Retired by the clean-up at start, which deletes it once no run names it."""
    from oc8.connections.consolidate import ConsolidationReport, _consolidate

    async with acme.sessions(acme.tenant) as db:
        config = {"_plugin_name": "zz_gone", "_connection_key": "k", RETIRED_KEY: str(uuid.uuid4())}
        db.add(m.McpConnection(tenant_id=acme.tenant, name="Old", server_url="", config=config))
        await db.flush()
        await block(db, acme.tenant, "Old")
        assert await blocked_among(db, acme.tenant, ["zz_gone/k"]) == {"zz_gone/k"}
        report = ConsolidationReport(acme.tenant)
        await _consolidate(db, acme.tenant, report)
        assert report.purged == 1
    assert await acme.closed("zz_gone/k") == {"zz_gone/k"}


async def test_one_that_was_never_blocked(acme: Office) -> None:
    """Deleted beside a blocked one that leads to the same place."""
    conn, other = await acme.by_hand("Free"), await acme.by_hand()
    message = await acme.read_there(await acme.key_of(conn))
    await acme.block(NAME)
    await acme.delete(conn)
    assert await acme.seen(message) == WITHOUT_THE_MAP
    await acme.delete(other)
    assert await acme.seen(message) == WITHOUT_THE_MAP


async def test_a_name_that_is_blocked_only_later(acme: Office) -> None:
    """Whatever came from what went by it is hidden, also what was deleted before."""
    conn = await acme.by_hand()
    system = await acme.key_of(conn)
    await acme.delete(conn)
    await acme.by_hand(url="https://b.test/mcp")
    assert await acme.closed(system) == frozenset()
    await acme.block(NAME)
    assert await acme.closed(system) == {system}


# ------------------------------------------------- deleted before a block was kept


async def _as_before(acme: Office, conn: uuid.UUID) -> None:
    """Deleted by the version before, which had no blocks: only the lost name tells of it."""
    await acme.delete(conn)
    async with acme.sessions(acme.tenant) as db:
        await change_settings(db, acme.tenant, {}, without=[GONE_SETTING])


async def test_what_was_deleted_before_is_told_by_the_name_it_lost(acme: Office) -> None:
    conn = await acme.by_hand()
    system = await acme.key_of(conn)
    await _as_before(acme, conn)
    await acme.by_hand(url="https://b.test/mcp")
    assert await acme.closed(system) == frozenset()
    await acme.block(NAME)
    assert await acme.closed(system) == {system}
    elsewhere = f"/{uuid.uuid4()}#0123456789abcdef"
    assert await acme.closed(elsewhere) == frozenset()
    await acme.block(NAME, False)
    assert await acme.closed(system) == frozenset()


async def test_the_same_server_again_tells_of_the_one_deleted_before(acme: Office) -> None:
    """The lost name is forgotten with it, but it leads where the old one did."""
    conn = await acme.by_hand()
    system = await acme.key_of(conn)
    await _as_before(acme, conn)
    again = await acme.by_hand()
    async with acme.sessions(acme.tenant) as db:
        await db.execute(delete(m.LostSystemName))
    await acme.block(NAME)
    assert await acme.closed(system) == {system}
    await acme.call("PATCH", f"/mcp/connections/{again}", {"name": "Third"})
    assert await acme.names() == {"Third"}
    assert await acme.closed(system) == {system}
    await acme.block("Third", False)
    assert await acme.closed(system) == frozenset()


@pytest.mark.parametrize("blocked_last", [True, False])
async def test_the_name_it_had_last_counts(acme: Office, blocked_last: bool) -> None:
    first, last = ("Free", NAME) if blocked_last else (NAME, "Free")
    conn = await acme.by_hand(first)
    system = await acme.key_of(conn)
    await acme.call("PATCH", f"/mcp/connections/{conn}", {"name": last})
    await _as_before(acme, conn)
    await acme.by_hand(url="https://b.test/mcp")
    await acme.block(NAME)
    assert await acme.closed(system) == ({system} if blocked_last else frozenset())


async def test_a_new_name_does_not_open_what_was_deleted_before(acme: Office) -> None:
    conn = await acme.by_hand()
    system = await acme.key_of(conn)
    await _as_before(acme, conn)
    again = await acme.by_hand(url="https://b.test/mcp")
    await acme.block(NAME)
    await acme.call("PATCH", f"/mcp/connections/{again}", {"name": "Third"})
    assert await acme.closed(system) == {system}


async def test_a_lost_name_closes_nothing_of_a_server_that_goes_by_another(acme: Office) -> None:
    """It was only renamed, before anybody blocked who has the name now."""
    conn = await acme.by_hand()
    system = await acme.key_of(conn)
    await acme.call("PATCH", f"/mcp/connections/{conn}", {"name": "Free"})
    await acme.by_hand(url="https://b.test/mcp")
    await acme.block(NAME)
    async with acme.sessions(acme.tenant) as db:
        assert await db.scalar(select(m.LostSystemName.name)) == NAME
    assert await acme.closed(system) == frozenset()


# ------------------------------------------------------ nothing but its end opens it


async def test_a_rename_opens_nothing_of_one_that_is_live_again_elsewhere(acme: Office) -> None:
    """The old name stays as long as anything is closed by it alone."""
    first, second = await acme.by_hand(), await acme.by_hand(url="https://b.test/mcp")
    old, other = await acme.key_of(first), await acme.key_of(second)
    await acme.block(NAME)
    await acme.call("PATCH", f"/mcp/connections/{first}", {"name": "Third"})
    assert await acme.closed(old, other) == {old, other}
    await acme.delete(second)
    await acme.call("PATCH", f"/mcp/connections/{first}", {"name": NAME})
    await acme.call("PATCH", f"/mcp/connections/{first}", {"name": "Fourth"})
    assert await acme.closed(old, other) == {old, other}
    assert NAME in await acme.names()


async def test_a_lost_name_goes_and_what_it_closed_stays(acme: Office) -> None:
    """Another server at the same address, and one that takes the name and lets it go."""
    conn = await acme.by_hand()
    system = await acme.key_of(conn)
    await _as_before(acme, conn)
    second = await acme.by_hand(url="https://b.test/mcp")
    await acme.block(NAME)
    await acme.delete(await acme.by_hand("Free"))
    assert await acme.closed(system) == {system}
    body = {"name": NAME, "transport": "http", "serverUrl": "https://a.test/mcp", "scopes": []}
    await acme.call("POST", "/mcp/connections", body)
    async with acme.sessions(acme.tenant) as db:
        lost = select(m.LostSystemName.id).where(m.LostSystemName.name == NAME)
        assert await db.scalar(lost) is None
    moved = {"name": "Third", "env": {"A": "1"}}
    await acme.call("PATCH", f"/mcp/connections/{second}", moved)
    assert await acme.closed(system) == {system}


async def test_a_rename_beside_one_that_is_live_again(acme: Office) -> None:
    """What was deleted under the blocked name is there again under a free one: only the old
    name closes it, whoever else gives that name up."""
    gone = await acme.of_the_capa(NAME)
    system = await acme.key_of(gone)
    await acme.delete(gone)
    await acme.of_the_capa("Free")
    other = await acme.by_hand()
    await acme.block(NAME)
    assert await acme.closed(system) == {system}
    await acme.call("PATCH", f"/mcp/connections/{other}", {"name": "Third"})
    assert await acme.names() == {NAME, "Third"}
    assert await acme.closed(system) == {system}


async def test_a_capa_that_calls_its_system_by_another_name(acme: Office, pack: Path) -> None:
    conn = await acme.of_the_capa()
    system = await acme.key_of(conn)
    await acme.delete(conn)
    async with acme.sessions(acme.tenant) as db:
        await change_settings(db, acme.tenant, {}, without=[GONE_SETTING])
        await db.execute(delete(m.LostSystemName))
    await acme.block(KEY)
    declared = pack / "tool_pack.toml"
    declared.write_text(declared.read_text().replace(f'name = "{KEY}"', 'name = "zz_new"'))
    invalidate_discovery_cache()
    assert await acme.closed(system) == {system}


# ------------------------------------------------- closed for sight is closed for use


@pytest.mark.parametrize("first", ["deleted", "made"])
async def test_the_same_server_under_a_free_name(acme: Office, first: str) -> None:
    """Added once more before or after the blocked one goes."""
    old = await acme.by_hand()
    await acme.block(NAME)
    if first == "deleted":
        await acme.delete(old)
    again = await acme.made("Free")
    assert await acme.barred(again)
    if first == "made":
        await acme.delete(old)
        assert await acme.barred(again)
    assert "blocked under the name 'By hand'" in await acme.refusal(again)
    assert (await acme.listed())["Free"] == (False, [NAME])
    await acme.call("PATCH", f"/mcp/connections/{again}", {"name": "Freer"})
    assert await acme.barred(again)
    await acme.block(NAME, False)
    assert not await acme.barred(again)


@pytest.mark.parametrize("there", [True, False])
async def test_an_address_is_one_server_whatever_else_is_set(acme: Office, there: bool) -> None:
    """Nor does its spelling make it another; another host, port or path does."""
    old = await acme.by_hand(url="https://a.test/v1/mcp")
    await acme.block(NAME)
    if not there:
        await acme.delete(old)
    same = [
        await acme.made("Header", "https://a.test/v1/mcp", {"X-Token": "1"}),
        await acme.made("Spelt", "HTTPS://A.test:443/v1/x/../%6Dcp/"),
        await acme.made("Asked", "https://a.test/v1/mcp?key=1"),
    ]
    other = [
        await acme.made("Path", "https://a.test/v2/mcp"),
        await acme.made("Case", "https://a.test/v1/MCP"),
        await acme.made("Host", "https://b.test/v1/mcp"),
        await acme.made("Port", "https://a.test:8443/v1/mcp"),
    ]
    assert [await acme.barred(one) for one in same] == [True] * 3
    assert [await acme.barred(one) for one in other] == [False] * 4
    await acme.block(NAME, False)
    assert [await acme.barred(one) for one in same] == [False] * 3


async def test_a_rename_takes_the_address_along(acme: Office) -> None:
    old = await acme.by_hand()
    await acme.block(NAME)
    await acme.call("PATCH", f"/mcp/connections/{old}", {"name": "Third"})
    assert await acme.names() == {"Third"}
    await acme.delete(old)
    assert await acme.barred(await acme.made("Free", env={"A": "1"}))


async def test_a_command_is_another_server_with_other_settings(acme: Office) -> None:
    """The same program may lead to two systems, by what it is told."""

    async def started(name: str, url: str) -> uuid.UUID:
        body = {"name": name, "transport": "stdio", "command": "serve", "args": ["mcp"]}
        body |= {"serverUrl": "", "scopes": [], "env": {"URL": url}}
        return uuid.UUID((await acme.call("POST", "/mcp/connections", body))["id"])

    old = await started(NAME, "https://one.test")
    await acme.block(NAME)
    await acme.delete(old)
    other = await started("Other", "https://two.test")
    assert not await acme.barred(other)
    assert await acme.barred(await started("Free", "https://one.test"))
    await acme.call("PATCH", f"/mcp/connections/{other}", {"env": {"URL": "https://one.test"}})
    assert await acme.barred(other)


async def test_what_is_only_like_a_blocked_one_stays_open(acme: Office) -> None:
    """Another address, a twin that stood beside it when it was blocked, another connection of
    the same capa, and another capa."""
    twin = await acme.by_hand("Twin")
    old, of_capa = await acme.by_hand(), await acme.of_the_capa()
    await acme.block(NAME)
    await acme.block(KEY)
    async with acme.sessions(acme.tenant) as db:
        rows = [
            m.McpConnection(
                tenant_id=acme.tenant,
                name=f"{capa} {key}",
                server_url="",
                transport="stdio",
                config={"_plugin_name": capa, "_connection_key": key},
            )
            for capa, key in ((KEY, "second"), ("zz_other", "primary"))
        ]
        db.add_all(rows)
        await db.flush()
        others = [row.id for row in rows]
    others += [twin, await acme.made("Elsewhere", "https://b.test/mcp")]
    for gone in (None, old, of_capa):
        if gone is not None:
            await acme.delete(gone)
        assert [await acme.barred(one) for one in others] == [False] * 4
    page = await acme.listed()
    assert page["Twin"] == page["Elsewhere"] == (False, [])


async def test_a_capa_connection_made_anew_under_a_free_name(acme: Office, pack: Path) -> None:
    """And its capa calls the system by another name by then: neither his login nor Oscar."""
    old = await acme.of_the_capa()
    assert await acme.own_keys() == [KEY]
    await acme.block(KEY)
    assert await acme.own_keys() == []
    await acme.delete(old)
    declared = pack / "tool_pack.toml"
    declared.write_text(declared.read_text().replace(f'name = "{KEY}"', 'name = "zz_new"'))
    invalidate_discovery_cache()
    async with acme.sessions(acme.tenant) as db:
        version = (await db.scalars(select(m.CapaVersion))).one()
        found = find_plugin(KEY)
        assert found is not None and found.manifest is not None
        version.manifest = found.manifest
    async with acme.sessions(acme.tenant) as db:
        conn = await tool_pack_row_of(db, acme.tenant, "zz_new")
    assert await acme.barred(conn)
    assert await acme.own_keys() == []
    assert "blocked under the name 'zz_unknown'" in await acme.refusal(conn)
    assert (await acme.listed())["zz_new"] == (False, [KEY])
    mine = await acme.call("GET", "/connections/integrations")
    one = next(one for one in mine if one["name"] == KEY)
    assert (one["blocked"], one["blockedAs"]) == (True, [KEY])
    await acme.block(KEY, False)
    assert not await acme.barred(conn)
    assert await acme.own_keys() == ["zz_new"]


async def test_the_first_start_after_an_update_keeps_the_earlier_name(
    acme: Office, pack: Path
) -> None:
    """The disk has the new one already; the earlier one is in what is installed."""
    conn = await acme.of_the_capa("Renamed")
    system = await acme.key_of(conn)
    await acme.block(KEY)
    async with acme.sessions(acme.tenant) as db:
        # Blocked before what it closes was kept.
        await change_settings(db, acme.tenant, {}, without=[GONE_SETTING])
    declared = pack / "tool_pack.toml"
    declared.write_text(declared.read_text().replace(f'name = "{KEY}"', 'name = "zz_new"'))
    invalidate_discovery_cache()
    async with acme.sessions(acme.tenant) as db:
        await consolidate_tenant(db, acme.tenant)
    assert await acme.closed(system) == {system}
    assert await acme.barred(conn)


async def test_an_installed_update_keeps_the_name_it_declares(acme: Office, pack: Path) -> None:
    """Of a capa that ships with oc8 too: the next version may have another."""
    conn = await acme.by_hand("zz_new", "https://b.test/mcp")
    await acme.block("zz_new")
    await acme.delete(conn)
    declared, plugin = pack / "tool_pack.toml", pack / "plugin.toml"
    whole = declared.read_text()
    declared.write_text(whole.replace(f'name = "{KEY}"', 'name = "zz_new"'))
    plugin.write_text(plugin.read_text().replace("1.0.0", "1.1.0"))
    invalidate_discovery_cache()
    found = find_plugin(KEY)
    assert found is not None and found.manifest is not None
    async with acme.sessions(acme.tenant) as db:
        (await db.scalars(select(m.Capa))).one().origin = "local"
        await install_plugin(
            db, tenant_id=acme.tenant, manifest_data=found.manifest, origin="local"
        )
    declared.write_text(whole)
    invalidate_discovery_cache()
    assert await acme.closed(f"{KEY}/primary") == {f"{KEY}/primary"}


# --------------------------------------------- the ways past it that a review found


@pytest.mark.parametrize("name", [f"{NAME} ", " Other", "\tOther\n", "Cafe\u0301"])
async def test_a_name_with_a_blank_ends_no_block(acme: Office, name: str) -> None:
    """Nor one that is only written in another way."""
    conn = await acme.made(NAME)
    await acme.block(NAME)
    await acme.call("PATCH", f"/mcp/connections/{conn}", {"name": name})
    assert await acme.barred(conn)
    plain = unicodedata.normalize("NFC", name.strip())
    assert await acme.names() == {plain}
    # One stored so before the names were checked, and typed so on the page.
    async with acme.sessions(acme.tenant) as db:
        (await db.get_one(m.McpConnection, conn)).name = f" {name}"
    assert await acme.barred(conn)
    assert (await acme.listed())[plain] == (True, [])
    await acme.block(f" {name}", False)
    assert not await acme.barred(conn) and await acme.names() == frozenset()


@pytest.mark.parametrize("name", ["", "  ", "x" * 201])
async def test_a_connection_has_a_name_of_a_sound_length(acme: Office, name: str) -> None:
    conn = await acme.made(NAME)
    for method, path in (("PATCH", f"/mcp/connections/{conn}"), ("POST", "/mcp/connections")):
        with pytest.raises(AssertionError, match="name"):
            await acme.call(method, path, {"name": name})
    found = find_plugin(KEY)
    assert found is not None and found.manifest is not None
    for where in ("connections", "setup"):
        manifest = copy.deepcopy(found.manifest)
        if where == "connections":
            manifest["tool_pack"]["connections"][0]["name"] = name
        else:
            manifest["setup"] = {
                "title": "Set up",
                "mcp": {"connection_key": "primary", "name": name},
            }
        with pytest.raises(ManifestError, match="200 characters"):
            check_connection_names(parse_manifest(manifest), before=None)


async def test_a_capa_on_the_disk_with_such_a_name_is_refused_in_words(
    acme: Office, pack: Path
) -> None:
    declared = pack / "tool_pack.toml"
    declared.write_text(declared.read_text().replace(f'name = "{KEY}"', f'name = "{KEY} "'))
    invalidate_discovery_cache()
    found = find_plugin(KEY)
    assert found is not None and found.valid
    tenant = uuid.uuid4()
    async with acme.sessions(tenant) as db:
        db.add(m.Organization(id=tenant, name="New", slug=f"new-{tenant.hex[:8]}"))
        await db.flush()
        with pytest.raises(PluginError, match="without a blank"):
            await install_with_dependencies(db, tenant_id=tenant, found=found, origin="local")


async def test_a_long_name_that_is_stored_comes_off_the_list(acme: Office) -> None:
    conn, name = await acme.by_hand("x" * 300), "x" * 300
    await acme.block(name)
    assert await acme.barred(conn)
    await acme.block(name, False)
    assert not await acme.barred(conn)


async def _restored(acme: Office, archive: bytes, into: uuid.UUID | None = None) -> RestoreResult:
    tenant = into or acme.tenant
    async with acme.sessions(tenant) as db:
        return await restore_from_archive(
            db,
            tenant_id=tenant,
            archive_bytes=archive,
            passphrase=None,
            actor_type="human",
            actor_id=uuid.uuid4(),
        )


async def _backup(acme: Office) -> bytes:
    async with acme.sessions(acme.tenant) as db:
        return (await export_archive(db, tenant_id=acme.tenant, passphrase=None))[1]


def _with_manifest(archive: bytes, change: Callable[[dict[str, Any]], None]) -> bytes:
    out = io.BytesIO()
    with (
        tarfile.open(fileobj=io.BytesIO(archive)) as was,
        tarfile.open(fileobj=out, mode="w:gz") as now,
    ):
        for info in was.getmembers():
            content = was.extractfile(info)
            assert content is not None
            data = content.read()
            if info.name == "manifest.json":
                manifest = json.loads(data)
                change(manifest)
                data = json.dumps(manifest).encode()
            info.size = len(data)
            now.addfile(info, io.BytesIO(data))
    return out.getvalue()


def _of_before(manifest: dict[str, Any]) -> None:
    """As an archive was before it had the blocks."""
    del manifest["blocked_systems"], manifest["blocked_systems_gone"]


async def test_a_new_installation_gets_the_blocks_of_the_backup(acme: Office) -> None:
    """Also of a system that was gone by then, and nothing that stood open is closed."""
    old, twin = await acme.by_hand(), await acme.by_hand("Twin")
    gone = await acme.by_hand("Gone", "https://b.test/mcp")
    await acme.of_the_capa("Office")
    systems = [await acme.key_of(one) for one in (old, gone, twin)]
    for name in (NAME, "Gone", "Office"):
        await acme.block(name)
    await acme.delete(gone)
    archive = await _backup(acme)

    # The first installation is lost: an id is there once only.
    async with acme.sessions(acme.tenant) as db:
        for name in reversed(await dependency_order(db, exported_tables())):
            table = table_by_name(name)
            await db.execute(delete(table).where(table.c.tenant_id == acme.tenant))
    new = uuid.uuid4()
    async with acme.sessions(new) as db:
        db.add(m.Organization(id=new, name="New", slug=f"new-{new.hex[:8]}"))
    result = await _restored(acme, archive, into=new)
    assert "organization_settings" in result.excluded
    async with acme.sessions(new) as db:
        assert await blocked_systems(db, new) == {NAME, "Gone", "Office"}
        assert await blocked_among(db, new, systems) == set(systems[:2])
        assert await own_login_keys(db, member_id=acme.member_id) == []


async def test_a_block_that_was_ended_since_the_backup_is_back(acme: Office) -> None:
    """A restore can close and never open: what was blocked since stays blocked as well."""
    conn, other = await acme.by_hand(), await acme.by_hand("Second", "https://b.test/mcp")
    await acme.block(NAME)
    archive = await _backup(acme)
    await acme.block(NAME, False)
    await acme.block("Second")
    await _restored(acme, archive)
    assert await acme.names() == {NAME, "Second"}
    assert await acme.barred(conn) and await acme.barred(other)
    async with acme.sessions(acme.tenant) as db:
        said = await db.scalar(
            select(m.AuditEvent.resource).where(m.AuditEvent.action == "restore")
        )
    assert said is not None and said["blocked_systems"] == [NAME]


async def test_an_archive_without_the_blocks_restores_as_before(acme: Office) -> None:
    conn = await acme.by_hand()
    await acme.block(NAME)
    archive = _with_manifest(await _backup(acme), _of_before)
    await _restored(acme, archive)
    assert await acme.names() == {NAME} and await acme.barred(conn)
    await acme.block(NAME, False)
    await _restored(acme, archive)
    assert await acme.names() == frozenset() and not await acme.barred(conn)


@pytest.mark.parametrize(
    ("key", "wrong"),
    [
        ("blocked_systems", "By hand"),
        ("blocked_systems", [1]),
        ("blocked_systems_gone", []),
        ("blocked_systems_gone", {NAME: "/x"}),
        ("blocked_systems_gone", {NAME: [1]}),
    ],
)
async def test_a_damaged_list_is_not_passed_over(acme: Office, key: str, wrong: Any) -> None:
    archive = _with_manifest(await _backup(acme), lambda manifest: manifest.update({key: wrong}))
    async with acme.sessions(acme.tenant) as db:
        seen = await preview_restore(db, tenant_id=acme.tenant, archive_bytes=archive)
        assert any(key in one for one in seen.problems)
        # It says where a server led, which nobody is told.
        assert "blocked_systems_gone" not in seen.manifest
    with pytest.raises(BackupError, match=key):
        await _restored(acme, archive)


async def test_a_restore_renames_nothing(acme: Office) -> None:
    """Two spellings from before names were checked are two servers for whoever may use one."""
    long = "x" * 230
    named = {
        name: await acme.by_hand(name, f"https://{at}.test/mcp")
        for at, name in enumerate(("Sales", "Sales ", "", long, f"{long[:-1]}y"))
    }
    await _restored(acme, await _backup(acme))
    async with acme.sessions(acme.tenant) as db:
        rows = await db.scalars(
            select(m.McpConnection).where(m.McpConnection.id.in_(named.values()))
        )
        assert {row.name: row.id for row in rows} == named


@pytest.mark.parametrize(
    "change", [{"env": {"A": "1"}}, {"secretEnv": {"A": "x"}}, {"name": "New"}]
)
async def test_an_edit_that_leads_nowhere_else_closes_no_twin(acme: Office, change: Any) -> None:
    await acme.by_hand()
    twin = await acme.by_hand("Twin")
    await acme.block(NAME)
    await acme.call("PATCH", f"/mcp/connections/{twin}", change)
    assert not await acme.barred(twin)


async def test_an_edit_that_leads_to_a_blocked_one_closes(acme: Office) -> None:
    """Of a command the settings say where it leads."""

    async def run(name: str, env: dict[str, str]) -> uuid.UUID:
        body = {"name": name, "transport": "stdio", "command": "server", "scopes": [], "env": env}
        return uuid.UUID((await acme.call("POST", "/mcp/connections", body))["id"])

    await run(NAME, {"HOST": "a"})
    await acme.block(NAME)
    other = await run("Other", {"HOST": "b"})
    await acme.call("PATCH", f"/mcp/connections/{other}", {"env": {"HOST": "c"}})
    assert not await acme.barred(other)
    await acme.call("PATCH", f"/mcp/connections/{other}", {"env": {"HOST": "a"}})
    assert await acme.barred(other)


async def test_a_stored_capa_is_read_as_it_is(acme: Office) -> None:
    """A name with an outer blank from before: only a new one is refused."""
    found = find_plugin(KEY)
    assert found is not None and found.manifest is not None
    manifest = copy.deepcopy(found.manifest)
    manifest |= {"name": "zz_custom", "version": "1.0.0"}
    connection = manifest["tool_pack"]["connections"][0]
    connection["name"] = "My server"

    async def installed(version: str) -> str:
        async with acme.sessions(acme.tenant) as db:
            version_ = await install_plugin(
                db,
                tenant_id=acme.tenant,
                manifest_data={**manifest, "version": version},
                origin="custom",
            )
            return str(version_.manifest["tool_pack"]["connections"][0]["name"])

    assert await installed("1.0.0") == "My server"
    connection["name"] = "My server "
    with pytest.raises(ManifestError, match="blank"):
        await installed("1.0.1")
    async with acme.sessions(acme.tenant) as db:
        stored = (
            await db.scalars(
                select(m.CapaVersion)
                .join(m.Capa, m.Capa.current_version_id == m.CapaVersion.id)
                .where(m.Capa.name == "zz_custom")
            )
        ).one()
        stored.manifest = copy.deepcopy(manifest)
    pack = parse_manifest(manifest).tool_pack
    assert pack is not None and pack.connections[0].name == "My server "
    # It keeps its name in the next version: frames know the system by it.
    assert await installed("1.0.2") == "My server "


@pytest.mark.parametrize("whose", ["capa", "hand", "added since"])
async def test_a_restore_ends_no_block(acme: Office, whose: str) -> None:
    """The backup is from before the block, and calls the system by an earlier name."""
    if whose == "added since":
        archive = await _backup(acme)
    conn = await (acme.of_the_capa("Old") if whose == "capa" else acme.by_hand("Old"))
    if whose != "added since":
        archive = await _backup(acme)
    await acme.call("PATCH", f"/mcp/connections/{conn}", {"name": "Office"})
    await acme.block("Office")
    systems = {await acme.key_of(conn)}
    if whose != "capa":
        await acme.call("PATCH", f"/mcp/connections/{conn}", {"env": {"A": "1"}})
        systems.add(await acme.key_of(conn))
    await _restored(acme, archive)
    assert await acme.names() == {"Office"}
    assert await acme.closed(*systems) == systems
    if whose == "capa":
        assert await acme.own_keys() == []
    if whose == "added since":
        conn = await acme.made("Free", env={"B": "1"})
    assert await acme.barred(conn)
    await acme.block("Office", False)
    assert await acme.closed(*systems) == frozenset() and not await acme.barred(conn)


async def test_a_restore_blocks_nothing_that_stood_open(acme: Office) -> None:
    old, twin = await acme.by_hand(), await acme.by_hand("Twin")
    other = await acme.by_hand("Other", "https://b.test/mcp")
    archive = await _backup(acme)
    await acme.block(NAME)
    await _restored(acme, archive)
    assert [await acme.barred(one) for one in (old, twin, other)] == [True, False, False]


async def _of_one_name(acme: Office) -> tuple[uuid.UUID, uuid.UUID, uuid.UUID]:
    """A blocked and an open server, both called "Shared", and a department that may read them."""
    first = await acme.made(NAME)
    await acme.block(NAME)
    await acme.delete(first)
    shut = await acme.made("Shared")
    open_ = await acme.by_hand("Shared", "https://z.test/mcp")
    async with acme.sessions(acme.tenant) as db:
        team = await seat(db, acme.office, None)
        team.frame = {"tools": {"Shared": READ_WRITE}}
        for conn in (shut, open_):
            (await db.get_one(m.McpConnection, conn)).connected = True
        return shut, open_, team.id


@pytest.mark.parametrize("taken", ["blocked", "open"])
async def test_of_two_of_one_name_only_the_open_one_is_used(acme: Office, taken: str) -> None:
    shut, open_, _team = await _of_one_name(acme)
    assert await acme.barred(shut) and not await acme.barred(open_)
    assert (await acme.listed())["Shared"] == (False, [NAME])
    async with acme.sessions(acme.tenant) as db:
        # The one a call takes is the connected one.
        (await db.get_one(m.McpConnection, open_ if taken == "blocked" else shut)).connected = False
    async with acme.sessions(acme.tenant) as db:
        agent, run = await _copilot(db, acme.office), await _turn_of(db, acme.office)
        await grant(db, acme.office, tool_key="Shared")
        conns = await direct_connections(db, run=run, agent=agent, right="read")
        assert [one.id for one in conns if one.name == "Shared"] == (
            [] if taken == "blocked" else [open_]
        )


@pytest.mark.parametrize("taken", ["blocked", "open"])
async def test_nothing_is_offered_allowed_or_sent_on_the_blocked_one_of_a_name(
    acme: Office, taken: str
) -> None:
    """The name alone is open, as its other system is: the connection taken says it."""
    shut, open_, _team = await _of_one_name(acme)
    used, unused = (shut, open_) if taken == "blocked" else (open_, shut)
    async with acme.sessions(acme.tenant) as db:
        (await db.get_one(m.McpConnection, unused)).connected = False

    async with acme.sessions(acme.tenant) as db:
        agent, run = await _copilot(db, acme.office), await _turn_of(db, acme.office)
        said = await execute_direct_access_tool(
            db,
            tenant_id=acme.tenant,
            agent=agent,
            task=await db.get_one(m.Task, acme.office.task_id),
            tc=ToolCall(
                id="c",
                name="offer_direct_access",
                arguments={"connection": "Shared", "purpose": "look it up"},
            ),
            run_id=run.id,
        )
        assert said is not None
        if taken == "blocked":
            assert said.suspend is None and "administrator does not allow Shared" in said.output
        else:
            assert said.suspend == "waiting_for_approval", said.output
        await db.rollback()

    async def approved(kind: str) -> str:
        async with acme.sessions(acme.tenant) as db:
            run = await _turn_of(db, acme.office)
            if kind == "tool_send":
                await grant(db, acme.office, tool_key="Shared")
            card = await approved_offer(db, acme.office, tool_key="Shared", status="pending")
            card.action_type = kind
            card.payload = {
                **card.payload,
                "run_id": str(run.id),
                "connection_id": str(used),
                "tool": "update_record",
                "arguments": {"id": 7},
            }
            run.state = "waiting_for_approval"
            await db.flush()
            who = Principal(subject=acme.office.subject, tenant_id=acme.tenant, role="member")
            member, scope = await scope_for_principal(db, who, upsert=True)
            assert member is not None
            try:
                await decide_approval(
                    db,
                    card,
                    decision="approve",
                    tenant_id=acme.tenant,
                    actor=HumanActor(principal=who, member=member, scope=scope),
                )
            except EffectRefused as refused:
                return refused.code
            finally:
                await db.rollback()
            return "allowed"

    expected = "direct_access_blocked" if taken == "blocked" else "allowed"
    assert [await approved(kind) for kind in ("direct_access", "tool_send")] == [expected] * 2


async def test_a_name_blocked_again_closes_what_it_closed_before(acme: Office) -> None:
    """Though the system is gone. Between the two what is kept for the name closes nothing."""
    conn = await acme.by_hand()
    message = await acme.read_there(await acme.key_of(conn))
    kept: list[Any] = []
    await acme.block(NAME)
    await acme.delete(conn)
    for _ in range(2):
        assert await acme.seen(message) == 0
        async with acme.sessions(acme.tenant) as db:
            settings = (await db.get_one(m.Organization, acme.tenant)).settings
            kept.append(settings[GONE_SETTING])
        await acme.block(NAME, False)
        assert await acme.seen(message) == WITHOUT_THE_MAP
        await acme.block(NAME)
    assert await acme.seen(message) == 0
    # Nothing is kept twice.
    assert kept[0] == kept[1] and len(kept[0][NAME]) == len(set(kept[0][NAME]))
    assert await acme.barred(await acme.made("Other"))


async def test_a_capa_blocked_again_is_closed_for_use(acme: Office) -> None:
    conn = await acme.of_the_capa()
    await acme.block(KEY)
    await acme.delete(conn)
    assert await acme.own_keys() == []
    await acme.block(KEY, False)
    assert await acme.own_keys() == [KEY]
    await acme.block(KEY)
    assert await acme.own_keys() == []


async def test_a_check_reads_the_list_once(acme: Office) -> None:
    """However many systems there are; and again with the next one, as a block bites then."""
    said: list[str] = []

    def note(_conn: Any, _cursor: Any, statement: str, *_rest: Any) -> None:
        said.append(statement)

    async def asked() -> int:
        async with acme.sessions(acme.tenant) as db:
            agent, run = await _copilot(db, acme.office), await _turn_of(db, acme.office)
            said.clear()
            event.listen(Engine, "before_cursor_execute", note)
            try:
                await load_direct_access(db, run=run, agent=agent)
            finally:
                event.remove(Engine, "before_cursor_execute", note)
        return sum("organization.settings" in one for one in said)

    assert await asked() == 1
    await acme.block(KEY)
    assert await asked() == 1


@pytest.mark.parametrize("seed", range(8))
async def test_only_an_administrator_opens_a_system(acme: Office, pack: Path, seed: int) -> None:
    """Whatever else is done to connections and capas, nothing that is closed opens."""
    chance = random.Random(seed)
    names = [NAME, "Second", "Third", KEY]
    spelt = [*names, f"{NAME} ", " Second"]
    archives: list[bytes] = []
    urls = [f"https://{one}.test/mcp" for one in "ab"]
    declared, whole = pack / "tool_pack.toml", (pack / "tool_pack.toml").read_text()
    hidden = pack.parent.parent / "aside"
    on_disk = True
    ever: set[str] = set()

    async def started() -> None:
        """What is on the disk changes with a new start only."""
        invalidate_discovery_cache()
        async with acme.sessions(acme.tenant) as db:
            await consolidate_tenant(db, acme.tenant)

    async def rows() -> list[tuple[uuid.UUID, str]]:
        async with acme.sessions(acme.tenant) as db:
            found = list(await db.scalars(select(m.McpConnection)))
            ever.update(map(system_key, found))
            return [(row.id, row.name) for row in found]

    # Some that the version before deleted, of which only the lost names tell.
    for name in names[:2]:
        await acme.by_hand(name, chance.choice(urls))
    for conn, _name in await rows():
        await acme.delete(conn)
    async with acme.sessions(acme.tenant) as db:
        await change_settings(db, acme.tenant, {}, without=[GONE_SETTING])

    closed: frozenset[str] = frozenset()
    for step in range(60):
        live = await rows()
        do = chance.choice(
            ["rename", "rename", "move", "delete", "delete", "make", "make", "capa", "capa"]
            if step % 2
            else [
                "block",
                "block",
                "consolidate",
                "disk",
                "update",
                "open",
                "again",
                "backup",
                "restore",
            ]
        )
        said = do
        if do in ("rename", "move", "delete") and live:
            conn, was = chance.choice(live)
            if do == "delete":
                await acme.delete(conn)
            else:
                body: dict[str, Any] = {"name": chance.choice(spelt)} if do == "rename" else {}
                if do == "move" or chance.random() < 0.3:
                    body["env"] = {"A": str(step)}
                await acme.call("PATCH", f"/mcp/connections/{conn}", body)
                said = f"{do} {was} {body}"
        elif do == "make":
            body = {"name": chance.choice(names), "transport": "http", "scopes": []}
            body |= {"serverUrl": chance.choice(urls)}
            await acme.call("POST", "/mcp/connections", body)
        elif do == "capa" and on_disk:
            await acme.of_the_capa(chance.choice(names))
        elif do == "consolidate":
            async with acme.sessions(acme.tenant) as db:
                for row in await db.scalars(select(m.McpConnection)):
                    if chance.random() < 0.3:
                        row.config = {**row.config, RETIRED_KEY: str(uuid.uuid4())}
                await db.flush()
                await consolidate_tenant(db, acme.tenant)
        elif do == "disk":
            shutil.move(*((pack, hidden) if on_disk else (hidden, pack)))
            on_disk = not on_disk
            await started()
        elif do == "update" and on_disk:
            name = chance.choice([KEY, "zz_new"])
            declared.write_text(whole.replace(f'name = "{KEY}"', f'name = "{name}"'))
            await started()
        elif do == "backup":
            archives.append(await _backup(acme))
        elif do == "restore" and archives:
            await _restored(acme, chance.choice(archives))
        elif do in ("block", "open"):
            listed = await acme.call("GET", "/settings/copilot/systems")
            known = [one["toolKey"] for one in listed if one["blocked"] == (do == "open")]
            if known:
                await acme.block(chance.choice(known), do == "block")
        elif do == "again" and (blocked := sorted(await acme.names())):
            said = f"{do} {(name := chance.choice(blocked))}"
            await acme.block(name, False)
            await acme.block(name)
        await rows()
        now = await acme.closed(*ever)
        assert do == "open" or closed <= now, (step, said, closed - now)
        async with acme.sessions(acme.tenant) as db:
            for row in await db.scalars(select(m.McpConnection)):
                by = await blocked_by(db, row)
                assert bool(by) == (system_key(row) in now), (step, said, row.name)
                assert by <= await blocked_systems(db, acme.tenant)
            for one in await installed_integrations(db):
                there = f"{one.integration.name}/{one.integration.connection_key}"
                shut = await integration_blocked_by(db, acme.tenant, one.integration)
                closed_there = await blocked_among(db, acme.tenant, [there])
                assert bool(shut) == bool(closed_there), (step, said, there)
        closed = now
    assert ever

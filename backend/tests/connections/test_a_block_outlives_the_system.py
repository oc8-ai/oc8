"""A block names a system for as long as an administrator keeps it: what was read there stays
hidden when its connection is deleted or its capa is gone, and comes back with the block's end."""

from __future__ import annotations

import random
import shutil
import uuid
from collections.abc import AsyncIterator, Collection, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
import pytest_asyncio
from asgi_lifespan import LifespanManager
from httpx import ASGITransport, AsyncClient
from sqlalchemy import delete, select

from oc8 import models as m
from oc8.auth import get_identity_provider
from oc8.capas.discovery import invalidate_discovery_cache
from oc8.capas.materialise import tool_pack_row
from oc8.config import get_settings
from oc8.connections.blocked import (
    GONE_SETTING,
    blocked_among,
    blocked_systems,
)
from oc8.connections.consolidate import RETIRED_KEY, consolidate_tenant
from oc8.connections.integrations import enabled_tool_pack_connection
from oc8.data_rights.touched import system_key
from oc8.main import create_app
from oc8.tenants.settings import change_settings
from tests.agent.test_engine_direct_access import _copilot
from tests.conftest import AppSessionFactory
from tests.connections.own_login import KEY, block, own_office, ship
from tests.connections.test_blocked_reading import _answered, _shown
from tests.connections.test_own_login_rule import _turn_of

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


async def test_a_server_added_by_hand(acme: Office) -> None:
    conn = await acme.by_hand()
    message = await acme.read_there(await acme.key_of(conn))
    assert await acme.seen(message) == EVERYWHERE
    await acme.block(NAME)
    assert await acme.seen(message) == 0
    await acme.delete(conn)
    assert await acme.seen(message) == 0
    # The page still has it, by its name, and there it ends.
    listed = await acme.call("GET", "/settings/copilot/systems")
    assert {"toolKey": NAME, "label": NAME, "blocked": True} in listed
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


@pytest.mark.parametrize("seed", range(8))
async def test_only_an_administrator_opens_a_system(acme: Office, pack: Path, seed: int) -> None:
    """Whatever else is done to connections and capas, nothing that is closed opens."""
    chance = random.Random(seed)
    names = [NAME, "Second", "Third", KEY]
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
            else ["block", "block", "consolidate", "disk", "update", "open", "rename", "delete"]
        )
        said = do
        if do in ("rename", "move", "delete") and live:
            conn, was = chance.choice(live)
            if do == "delete":
                await acme.delete(conn)
            else:
                body: dict[str, Any] = {"name": chance.choice(names)} if do == "rename" else {}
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
        elif do in ("block", "open"):
            listed = await acme.call("GET", "/settings/copilot/systems")
            known = [one["toolKey"] for one in listed if one["blocked"] == (do == "open")]
            if known:
                await acme.block(chance.choice(known), do == "block")
        await rows()
        now = await acme.closed(*ever)
        assert do == "open" or closed <= now, (step, said, closed - now)
        closed = now
    assert ever

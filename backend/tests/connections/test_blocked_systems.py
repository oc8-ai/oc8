"""An administrator blocks a system for people's own logins: it is silent by every way a
person's login or Oscar could reach it. Agents on a login of the organisation go on."""

from __future__ import annotations

import datetime as dt
import uuid
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from asgi_lifespan import LifespanManager
from httpx import ASGITransport, AsyncClient
from sqlalchemy import delete, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m
from oc8.approvals.service import EffectRefused
from oc8.auth import get_identity_provider
from oc8.capas.discovery import invalidate_discovery_cache
from oc8.chat.service import _automatic_mode
from oc8.config import get_settings
from oc8.connections.access import ConnectionRequired, resolve_tool_access
from oc8.connections.blocked import BLOCKED_SYSTEMS_SETTING, blocked_systems
from oc8.connections.direct_access import direct_connections, load_direct_access
from oc8.connections.usable import own_login_keys
from oc8.copilot.direct_access import direct_access_block, execute_direct_access_tool
from oc8.data_rights.releases import ALL_AREAS
from oc8.db.session import bind_member
from oc8.main import create_app
from oc8.modelrouter import ToolCall
from oc8.world.own import sources
from oc8.world.own.read import _shown
from oc8.world.sight import world_sight
from tests.agent.test_engine_direct_access import _copilot
from tests.agent.test_engine_parallel_reads import _RecordingServer, _turn
from tests.audit.helpers import flush_audit
from tests.conftest import AppSessionFactory
from tests.connections.own_login import KEY, block, bridges, login, own_office, seat, ship
from tests.connections.test_own_login_rule import (
    _READ,
    DOORS,
    _cards,
    _change,
    _go,
    _made,
    _own,
    _told,
    _turn_of,
    _yes,
)
from tests.copilot.direct_access_helpers import READ_WRITE, DirectOffice, grant
from tests.world.own.rows import entry, source

pytestmark = pytest.mark.asyncio


@pytest.fixture(autouse=True)
def _capa(
    _connection_settings: None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Iterator[None]:
    ship(tmp_path, monkeypatch)
    yield
    get_settings.cache_clear()
    invalidate_discovery_cache()


async def _own_titles(db: AsyncSession, office: DirectOffice) -> list[str]:
    """What is shown of the person's own appointments, mails and chats."""
    from oc8.data_rights.asker import Asker

    sight = await world_sight(
        db, asker=Asker("person", office.member_id), agent=None, own_login=True
    )
    row, of = m.WorldOwnEntry, m.WorldOwnSource
    shown = await _shown(db, sight, office.member_id)
    await bind_member(db, office.member_id)
    found = await db.scalars(select(row.title).join(of, of.id == row.source_id).where(*shown))
    return list(found.all())


@pytest.mark.parametrize("way", ["own", "department"])
async def test_a_blocked_system_is_silent_everywhere(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch, way: str
) -> None:
    """With a login of one's own, and with the organisation's that a department lends."""
    recorder = _RecordingServer(delay_s=0)
    second = ToolCall(id="r2", name="search_records", arguments={"q": "y"})
    opened, _bus, _stream = bridges(
        monkeypatch,
        recorder,
        [_turn("", _change()), _turn("", _READ), _turn("", second), _turn("done")],
    )
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        office = await own_office(db, tenant, own=way == "own")
        team = await seat(db, office, READ_WRITE)
        await login(db, tenant, None)
        agent = await _copilot(db, office)
        if way == "department":
            db.add(
                m.DataAreaRelease(
                    tenant_id=tenant, department_id=team.id, tool_key=KEY, area=ALL_AREAS
                )
            )
            await grant(db, office, tool_key=KEY)
        asked = await _turn_of(db, office)
        first = await _go(db, office, agent, asked)
        assert first.status == "waiting_for_approval", first.tool_calls
        (card,) = await _cards(db)
        started = list(opened)

        await block(db, tenant, KEY)
        # The offer, and what he is told he reaches.
        for door in DOORS:
            run = await _turn_of(db, office, door)
            assert await direct_access_block(db, run=run, agent=agent) is None
            view = await load_direct_access(db, run=run, agent=agent)
            assert not view.reached and not view.reaches(KEY)
            assert await direct_connections(db, run=run, agent=agent, right=None) == []
        run = await _turn_of(db, office)
        offer = ToolCall(
            id="o1", name="offer_direct_access", arguments={"connection": KEY, "purpose": "to look"}
        )
        said = await execute_direct_access_tool(
            db,
            tenant_id=tenant,
            agent=agent,
            task=await db.get_one(m.Task, office.task_id),
            tc=offer,
            run_id=run.id,
        )
        assert said is not None and "administrator" in str(said.output)
        # A login for a call.
        conn = (await db.scalars(select(m.McpConnection))).one()
        for tool in ("search_records", "update_record", "*", None):
            with pytest.raises((ConnectionRequired, PermissionError)):
                await resolve_tool_access(db, run=run, agent=agent, conn=conn, tool=tool)
        assert await own_login_keys(db, member_id=office.member_id) == []
        session = await db.get_one(m.ChatSession, office.session_id)
        acting = (str(office.member_id), False)
        mode = await _automatic_mode(
            db, session=session, role="user", chat_channel=None, acting=acting
        )
        assert mode is None
        # The old card.
        with pytest.raises(EffectRefused, match="direct_access_blocked"):
            await _yes(db, office, card)
        # A run that wakes now.
        await _go(db, office, agent, await _turn_of(db, office, "followup"))
        assert opened == started and _made(recorder) == []


async def test_a_yes_from_before_the_block_carries_nothing(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Refused as the call of a system that was removed is."""
    recorder = _RecordingServer(delay_s=0)
    bridges(monkeypatch, recorder, [_turn("", _change()), _turn("", _change("w2")), _turn("ok")])
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        office = await own_office(db, tenant)
        agent = await _copilot(db, office)
        run = await _turn_of(db, office)
        await _go(db, office, agent, run)
        (card,) = await _cards(db)
        await _yes(db, office, card)
        await block(db, tenant, KEY)
        await db.refresh(run)
        result = await _go(db, office, agent, run, resumed=True)
        assert result.status == "done" and len(await _cards(db)) == 1
        await db.refresh(card)
        assert card.payload.get("system_changed") is True
    assert _made(recorder) == []


async def test_a_system_blocked_between_two_calls(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    recorder = _RecordingServer(delay_s=0)
    second = ToolCall(id="r2", name="search_records", arguments={"q": "y"})
    bridges(monkeypatch, recorder, [_turn("", _READ), _turn("", second), _turn("done")])
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        office = await own_office(db, tenant)
        await seat(db, office, READ_WRITE)
        await login(db, tenant, None)
        await grant(db, office, tool_key=KEY)
        agent = await _copilot(db, office)
        served = recorder.call

        async def _then_blocked(name: str, arguments: dict[str, Any]) -> str:
            out = await served(name, arguments)
            await block(db, tenant, KEY)
            return out

        monkeypatch.setattr(recorder, "call", _then_blocked)
        run = await _turn_of(db, office)
        result = await _go(db, office, agent, run)
        await db.refresh(run)
        assert run.context["connection_required"]["reason"] == "blocked"
    assert _made(recorder) == ["search_records"]
    assert "administrator" in _told(result, "r2")


async def test_what_was_read_there_is_hidden_and_comes_back(app_session: AppSessionFactory) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        office = await own_office(db, tenant)
        soon = dt.datetime.now(dt.UTC) + dt.timedelta(hours=1)
        read = await source(db, await _own(db, office))
        await entry(db, read, title="Lunch", starts_at=soon, ends_at=soon + dt.timedelta(hours=1))
        whose = {"tenant_id": tenant, "member_id": office.member_id}
        assert await _own_titles(db, office) == ["Lunch"]
        assert await sources.has_any(db, **whose)
        await block(db, tenant, "another_system")
        assert await _own_titles(db, office) == ["Lunch"]
        await block(db, tenant, KEY)
        assert await _own_titles(db, office) == []
        assert not await sources.has_any(db, **whose)
        assert await sources.not_all_here(db, **whose) == set()
        await block(db, tenant)
        assert await _own_titles(db, office) == ["Lunch"]
        assert await own_login_keys(db, member_id=office.member_id) == [KEY]


@pytest.mark.parametrize("whose", ["organisation", "person", "fixed"])
async def test_an_agent_goes_on_with_the_organisations_login_alone(
    app_session: AppSessionFactory, whose: str
) -> None:
    from oc8.capas.materialise import tool_pack_row
    from oc8.connections.access_write import write_tool_access
    from oc8.connections.integrations import enabled_tool_pack_connection

    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        office = await own_office(db, tenant)
        shared = await login(db, tenant, None)
        team = await seat(db, office, READ_WRITE)
        agent = m.Agent(tenant_id=tenant, department_id=team.id, name="Nora", status="idle")
        db.add(agent)
        template = await enabled_tool_pack_connection(db, KEY)
        assert template is not None
        manifest, pack_conn, _integration = template
        conn = await tool_pack_row(db, tenant_id=tenant, manifest=manifest, conn=pack_conn)
        db.add(conn)
        await db.flush()
        mine = await _own(db, office)
        # A person who asks the agent themselves brings their own login, else there is only
        # the organisation's.
        chat = m.ChatSession(tenant_id=tenant, agent_id=agent.id, member_id=office.member_id)
        db.add(chat)
        await db.flush()
        context = {"door": "web", "chat_session_id": str(uuid.uuid4())}
        if whose == "person":
            context |= dict.fromkeys(("on_behalf_of", "for_member"), str(office.member_id))
            context["chat_session_id"] = str(chat.id)
        if whose == "fixed":
            # The owner of the department gave the agent their own login for good.
            team.kind, team.owner_member_id = "personal", office.member_id
            team.frame = {**team.frame, "closed": True}
            await write_tool_access(
                db,
                agent=agent,
                tool_key=KEY,
                mode="fixed",
                oauth_connection_id=None,
                credential_id=mine.id,
                set_by_member_id=office.member_id,
                set_with_manage=False,
                actor_type="operator",
                actor_id=office.member_id,
            )
        run = m.AgentRun(tenant_id=tenant, agent_id=agent.id, source="chat", context=context)
        db.add(run)
        await db.flush()

        async def used() -> uuid.UUID | None:
            access = await resolve_tool_access(
                db, run=run, agent=agent, conn=conn, tool="search_records"
            )
            return access.credential.id if access.credential else None

        before = await used()
        assert before == (shared.id if whose == "organisation" else mine.id)
        await block(db, tenant, KEY)
        if whose == "fixed":
            with pytest.raises(ConnectionRequired) as refused:
                await used()
            assert refused.value.reason == "blocked"
            await block(db, tenant)
            assert await used() == mine.id
            return
        assert await used() == shared.id


@pytest.mark.parametrize("stored", [None, "zz", 7, {"a": 1}, [None, 3]])
async def test_a_spoiled_setting_blocks_nothing_and_breaks_nothing(
    app_session: AppSessionFactory, stored: Any
) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        await own_office(db, tenant)
        organisation = await db.get_one(m.Organization, tenant)
        organisation.settings = {BLOCKED_SYSTEMS_SETTING: stored}
        await db.flush()
        assert KEY not in await blocked_systems(db, tenant)


async def test_only_who_manages_the_settings_blocks_and_it_is_on_record(
    app_session: AppSessionFactory,
) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        await own_office(db, tenant)
        db.add(m.McpConnection(tenant_id=tenant, name="by hand", server_url="https://a.test"))

    def headers(role: str) -> dict[str, str]:
        token = get_identity_provider().mint(tenant_id=tenant, subject="op", role=role)
        return {"Authorization": f"Bearer {token}"}

    url, app = "/api/v1/settings/copilot", create_app()
    async with (
        LifespanManager(app),
        AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c,
    ):
        body = {"maxActiveFollowups": 5, "blockedSystems": [KEY, f" {KEY} ", "by hand"]}
        assert (await c.put(url, json=body, headers=headers("operator"))).status_code == 403
        assert (await c.get(url, headers=headers("org_admin"))).json()["blockedSystems"] == []
        put = await c.put(url, json=body, headers=headers("org_admin"))
        assert put.status_code == 200 and put.json()["blockedSystems"] == ["by hand", KEY]
        # A write that does not name them leaves them.
        await c.put(url, json={"maxActiveFollowups": 6}, headers=headers("org_admin"))
        got = await c.get(url, headers=headers("org_admin"))
        assert got.json()["blockedSystems"] == ["by hand", KEY]
        # A key of no system blocks nothing: said, and nothing is changed by it.
        wrong = {"maxActiveFollowups": 7, "blockedSystems": [KEY, "zz_unknwon"]}
        refused = await c.put(url, json=wrong, headers=headers("org_admin"))
        assert refused.status_code == 422 and "zz_unknwon" in refused.text
        assert (await c.get(url, headers=headers("org_admin"))).json() == got.json()
        # What is blocked already stays so without its connection.
        async with app_session(tenant) as db:
            await db.execute(delete(m.McpConnection).where(m.McpConnection.name == "by hand"))
        assert (await c.put(url, json=body, headers=headers("org_admin"))).status_code == 200
        opened = {"maxActiveFollowups": 6, "blockedSystems": []}
        await c.put(url, json=opened, headers=headers("org_admin"))
        assert (await c.get(url, headers=headers("org_admin"))).json()["blockedSystems"] == []
        for bad in ("zz", [""], [7]):
            wrong = {"maxActiveFollowups": 6, "blockedSystems": bad}
            assert (await c.put(url, json=wrong, headers=headers("org_admin"))).status_code == 422
    async with app_session(tenant) as db:
        await flush_audit(db)
        said = await db.scalars(
            select(m.AuditEvent.resource)
            .where(m.AuditEvent.action == "organization.settings.updated")
            .order_by(m.AuditEvent.seq)
        )
        changes = [(one["before"], one["after"]) for one in said if "after" in one]
    key = BLOCKED_SYSTEMS_SETTING
    assert changes[-3:] == [
        ({key: []}, {key: ["by hand", KEY]}),
        ({key: ["by hand", KEY]}, {key: []}),
    ]


async def test_an_administrator_blocks_one_system_of_those_connected(
    app_session: AppSessionFactory,
) -> None:
    """Each once and by its label, a server added by hand too. Two administrators at work at once do
    not open what the other has just blocked: a change names one system."""
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        await own_office(db, tenant)
        db.add_all(
            [
                m.McpConnection(
                    tenant_id=tenant,
                    name="By hand",
                    server_url="https://a.test",
                    transport="http",
                    connected=True,
                ),
                # Its other row, under another name: a block of the system closes both.
                m.McpConnection(
                    tenant_id=tenant,
                    name="zz second",
                    server_url="",
                    transport="stdio",
                    config={"_plugin_name": KEY, "_connection_key": "primary"},
                ),
            ]
        )

    def headers(role: str) -> dict[str, str]:
        token = get_identity_provider().mint(tenant_id=tenant, subject="op", role=role)
        return {"Authorization": f"Bearer {token}"}

    url, app = "/api/v1/settings/copilot/systems", create_app()
    admin = headers("org_admin")
    async with (
        LifespanManager(app),
        AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c,
    ):

        async def listed() -> list[tuple[str, str, bool]]:
            got = await c.get(url, headers=admin)
            assert got.status_code == 200, got.text
            return [(one["toolKey"], one["label"], one["blocked"]) for one in got.json()]

        for role in ("operator", "member"):
            assert (await c.get(url, headers=headers(role))).status_code == 403
            refused = await c.put(
                url, json={"toolKey": KEY, "blocked": True}, headers=headers(role)
            )
            assert refused.status_code == 403
        assert await listed() == [
            ("By hand", "By hand", False),
            (KEY, "Zz Unknown", False),
        ]
        # Switched off with a connection left: still there, and still by its label.
        for status in ("disabled", "enabled"):
            async with app_session(tenant) as db:
                await db.execute(update(m.CapaInstallation).values(status=status))
            for blocked in (True, False):
                put = await c.put(url, json={"toolKey": KEY, "blocked": blocked}, headers=admin)
                assert put.status_code == 200, put.text
                assert (KEY, "Zz Unknown", blocked) in await listed()
        for key in (KEY, "By hand"):
            put = await c.put(url, json={"toolKey": key, "blocked": True}, headers=admin)
            assert put.status_code == 200, put.text
        assert [blocked for _key, _label, blocked in await listed()] == [True, True]
        wrong = await c.put(url, json={"toolKey": "zz_unknwon", "blocked": True}, headers=admin)
        assert wrong.status_code == 422
        # What is gone stays listed while it is blocked, or nobody could open it again.
        async with app_session(tenant) as db:
            await db.execute(delete(m.McpConnection).where(m.McpConnection.name == "By hand"))
        assert ("By hand", "By hand", True) in await listed()
        await c.put(url, json={"toolKey": "By hand", "blocked": False}, headers=admin)
        assert [key for key, _label, _blocked in await listed()] == [KEY]
        # A member is told so of a system they may connect, and that is all.
        mine = await c.get("/api/v1/connections/integrations", headers=headers("member"))
        assert {one["toolKey"]: one["blocked"] for one in mine.json()}[KEY] is True
    async with app_session(tenant) as db:
        await flush_audit(db)
        events = await db.scalars(
            select(m.AuditEvent)
            .where(m.AuditEvent.action == "organization.settings.updated")
            .order_by(m.AuditEvent.seq)
        )
        changes = [
            (event.resource["before"][BLOCKED_SYSTEMS_SETTING], event.resource["after"])
            for event in events
        ]
    assert changes[-3:] == [
        ([], {BLOCKED_SYSTEMS_SETTING: [KEY]}),
        ([KEY], {BLOCKED_SYSTEMS_SETTING: ["By hand", KEY]}),
        (["By hand", KEY], {BLOCKED_SYSTEMS_SETTING: [KEY]}),
    ]


async def test_the_block_survives_a_write_of_another_setting(
    app_session: AppSessionFactory,
) -> None:
    """And the other way round: the row is read anew under its lock."""
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        await own_office(db, tenant)
    async with app_session(tenant) as mine:
        known = await mine.get_one(m.Organization, tenant)
        async with app_session(tenant) as theirs:
            organisation = await theirs.get_one(m.Organization, tenant)
            organisation.settings = {**organisation.settings, "zz_other": 1}
        await block(mine, tenant, KEY)
        assert known.settings["zz_other"] == 1
        async with app_session(tenant) as third:
            waits = select(m.Organization.id).where(m.Organization.id == tenant)
            assert (await third.scalars(waits.with_for_update(skip_locked=True))).all() == []
    async with app_session(tenant) as db:
        organisation = await db.get_one(m.Organization, tenant)
        assert organisation.settings == {"zz_other": 1, BLOCKED_SYSTEMS_SETTING: [KEY]}


async def test_a_renamed_connection_is_blocked_by_its_system(
    app_session: AppSessionFactory,
) -> None:
    """The conversation may use the organisation's login through it."""
    from oc8.capas.materialise import tool_pack_row
    from oc8.connections.integrations import enabled_tool_pack_connection

    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        office = await own_office(db, tenant, own=False)
        team = await seat(db, office, READ_WRITE)
        team.frame = {"tools": {"renamed": READ_WRITE}}
        template = await enabled_tool_pack_connection(db, KEY)
        assert template is not None
        manifest, pack_conn, _integration = template
        conn = await tool_pack_row(db, tenant_id=tenant, manifest=manifest, conn=pack_conn)
        conn.name, conn.connected = "renamed", True
        db.add(conn)
        await db.flush()
        await grant(db, office, tool_key="renamed")
        agent, run = await _copilot(db, office), await _turn_of(db, office)
        asked = {"run": run, "agent": agent, "conn": conn, "tool": "search_records"}
        assert (await resolve_tool_access(db, **asked)).kind == "legacy"
        await block(db, tenant, KEY)
        with pytest.raises((ConnectionRequired, PermissionError)):
            await resolve_tool_access(db, **asked)
        await block(db, tenant)
        assert (await resolve_tool_access(db, **asked)).kind == "legacy"

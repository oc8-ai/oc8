"""What was read on a person's own login from a system an administrator then blocks: it stays
stored, is shown and told nowhere while the block lasts, and comes back with its end."""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from asgi_lifespan import LifespanManager
from httpx import ASGITransport, AsyncClient
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m
from oc8.auth import get_identity_provider
from oc8.authz.pdp import Decision, Effect
from oc8.capas.discovery import invalidate_discovery_cache
from oc8.capas.materialise import tool_pack_row
from oc8.chat.told import hidden_by_a_block, hidden_messages, shown_parts, told_in_run
from oc8.config import get_settings
from oc8.connections.blocked import blocked_among
from oc8.connections.integrations import enabled_tool_pack_connection
from oc8.data_rights.asker import Asker
from oc8.data_rights.conversation import origin_mark
from oc8.data_rights.decide import LoginGone, apply_check, check_data, open_login
from oc8.data_rights.releases import ALL_AREAS
from oc8.data_rights.results import content_audience, may_see_content, readable_runs
from oc8.data_rights.touched import (
    AREAS_KEY,
    UNASKED_KEY,
    entries_of,
    inherit_areas,
    member_of,
    of_systems,
    system_in,
    system_key,
)
from oc8.main import create_app
from oc8.memory.router import usable_notes
from oc8.modelrouter import ToolCall
from oc8.records.sources import KIND, part_items
from oc8.world.sight import world_sight
from tests.agent.test_engine_direct_access import _copilot
from tests.agent.test_engine_parallel_reads import _RecordingServer, _turn
from tests.conftest import AppSessionFactory
from tests.connections.own_login import KEY, block, bridges, login, own_office, person, seat, ship
from tests.connections.test_own_login_rule import (
    _READ,
    _cards,
    _change,
    _go,
    _made,
    _own,
    _told,
    _turn_of,
)
from tests.copilot.direct_access_helpers import READ_WRITE, DirectOffice

pytestmark = pytest.mark.asyncio


@pytest.fixture(autouse=True)
def _capa(
    _connection_settings: None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Iterator[None]:
    ship(tmp_path, monkeypatch)
    yield
    get_settings.cache_clear()
    invalidate_discovery_cache()


async def _second_system(db: AsyncSession, tenant: uuid.UUID) -> str:
    """Another system the person has a login to, which stays open: its key."""
    config = {"_plugin_name": "zz_other", "_connection_key": "primary"}
    conn = m.McpConnection(tenant_id=tenant, name="zz_other", server_url="", config=config)
    db.add(conn)
    await db.flush()
    return system_key(conn)


async def _answered(db: AsyncSession, run: m.AgentRun, entries: list[str]) -> m.ChatMessage:
    """What Oscar said and noted after he had read this, with a record he cites for it."""
    run.context = {**run.context, AREAS_KEY: entries}
    cited = {"kind": KIND, "n": 1, "title": "Record 42", AREAS_KEY: entries}
    message = m.ChatMessage(
        tenant_id=run.tenant_id,
        session_id=uuid.UUID(run.context["chat_session_id"]),
        role="assistant",
        content="It is 42",
        run_id=run.id,
        parts=[{"type": "sources", "items": [cited]}],
    )
    store = m.MemoryStore(tenant_id=run.tenant_id, tier="agent", owner_id=uuid.uuid4())
    db.add_all([message, store])
    await db.flush()
    db.add(
        m.MemoryRecord(
            tenant_id=run.tenant_id,
            store_id=store.id,
            content="It is 42",
            record_metadata={AREAS_KEY: entries},
            written_by=run.agent_id,
            source_run_id=run.id,
        )
    )
    await db.flush()
    return message


async def _shown(
    db: AsyncSession, agent: m.Agent, message: m.ChatMessage, reader: uuid.UUID, next_: m.AgentRun
) -> set[str]:
    """Where `reader` still meets it, and Oscar in the chat's next turn."""
    assert message.run_id is not None
    run = await db.get_one(m.AgentRun, message.run_id)
    found: dict[str, Any] = {
        "page": message.id not in await hidden_messages(db, [message], member_id=reader),
        "run": await may_see_content(db, run, member_id=reader),
    }
    parts = await shown_parts(db, [message], member_id=reader)
    found["citation"] = part_items(parts[message.id])
    listed = await readable_runs(db, m.AgentRun.id == run.id, member_id=reader)
    found["list"] = await db.scalar(select(m.AgentRun.id).where(m.AgentRun.id == run.id, listed))
    audience = await content_audience(db, run.id)
    found["live"] = audience is None or reader in audience
    told = await told_in_run(db, next_, [message])
    found["model"] = message.id not in told.hidden
    found["model citation"] = part_items(told.parts[message.id])
    note = (
        await db.scalars(select(m.MemoryRecord).where(m.MemoryRecord.source_run_id == run.id))
    ).one()
    asker = Asker("person", reader)
    usable = await usable_notes(db, note.store_id, agent=agent, asker=asker, run=next_)
    found["note"] = await db.scalar(
        select(m.MemoryRecord.id).where(m.MemoryRecord.id == note.id, usable)
    )
    for name, through in (("map", None), ("map of oscar", agent)):
        sight = await world_sight(
            db, asker=asker, agent=through, own_login=True, through_oscar=through is not None
        )
        found[name] = entries_of(run.context) <= sight.marks
    return {name for name, there in found.items() if there}


#: Whose words the chat's member tells the model is the chat's business, not the reader's.
_OSCARS = {"model", "model citation"}


@pytest.mark.parametrize("what", ["its own", "mixed", "another"])
async def test_what_he_read_and_said_is_hidden_and_comes_back(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch, what: str
) -> None:
    recorder = _RecordingServer(delay_s=0)
    bridges(monkeypatch, recorder, [_turn("", _READ), _turn("It is 42")])
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        office = await own_office(db, tenant)
        agent = await _copilot(db, office)
        run = await _turn_of(db, office)
        await _go(db, office, agent, run)
        await db.refresh(run)
        read = sorted(entries_of(run.context))
        assert len(read) == 1 and system_in(read[0]).startswith(KEY)
        if what == "another":
            run = await _turn_of(db, office)  # what a run read stays with it
        other = f"{await _second_system(db, tenant)}:member:{office.member_id}"
        entries = {"its own": read, "mixed": [*read, other], "another": [other]}[what]
        message = await _answered(db, run, entries)
        ben = await person(db, tenant, "ben")
        next_ = await _turn_of(db, office)
        everywhere = await _shown(db, agent, message, office.member_id, next_)
        assert len(everywhere) == 10
        bens = await _shown(db, agent, message, ben.id, next_)
        assert bens == _OSCARS
        await block(db, tenant, KEY)
        still = everywhere if what == "another" else set()
        assert await _shown(db, agent, message, office.member_id, next_) == still
        assert await _shown(db, agent, message, ben.id, next_) == bens & still
        await block(db, tenant, "zz_none")
        assert await _shown(db, agent, message, office.member_id, next_) == everywhere
        await block(db, tenant)
        assert await _shown(db, agent, message, office.member_id, next_) == everywhere
        assert await _shown(db, agent, message, ben.id, next_) == bens


async def test_why_an_answer_is_hidden_is_told_in_ones_own_chat_alone(
    app_session: AppSessionFactory,
) -> None:
    """Of a block, and only where nothing else hides it. The system is not named."""
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        office = await own_office(db, tenant)
        await _copilot(db, office)
        ben = await person(db, tenant, "ben")
        system = await _second_system(db, tenant)
        mine, bens = (f"{system}:member:{one}" for one in (office.member_id, ben.id))
        blocked = await _answered(db, await _turn_of(db, office), [mine])
        unasked = await _turn_of(db, office)
        unasked.context = {**unasked.context, UNASKED_KEY: True}
        both = await _answered(db, unasked, [mine, bens])
        shown = await _answered(db, await _turn_of(db, office), [])
        messages = [blocked, both, shown]

        async def why(reader: uuid.UUID | None) -> frozenset[uuid.UUID]:
            hidden = await hidden_messages(db, messages, member_id=reader)
            return await hidden_by_a_block(db, messages, hidden, member_id=reader)

        assert await why(office.member_id) == frozenset()
        await block(db, tenant, "zz_other")
        assert await why(office.member_id) == {blocked.id}
        assert await why(ben.id) == await why(None) == frozenset()
        ids = [str(one.id) for one in messages]

    token = get_identity_provider().mint(tenant_id=tenant, subject="anna", role="operator")
    app = create_app()
    async with (
        LifespanManager(app),
        AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c,
    ):
        got = await c.get(
            f"/api/v1/chat/sessions/{office.session_id}/messages",
            headers={"Authorization": f"Bearer {token}"},
        )
    assert got.status_code == 200, got.text
    told = {one["id"]: (one["contentHidden"], one["hiddenBecause"]) for one in got.json()}
    assert [told[one] for one in ids] == [(True, "blocked"), (True, None), (False, None)]


async def test_the_next_answer_does_not_inherit_what_was_not_told(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Else every further answer in the chat would be hidden with the first."""
    recorder = _RecordingServer(delay_s=0)
    bridges(monkeypatch, recorder, [_turn("", _READ), _turn("It is 42")])
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        office = await own_office(db, tenant)
        agent = await _copilot(db, office)
        run = await _turn_of(db, office)
        await _go(db, office, agent, run)
        await db.refresh(run)
        read = entries_of(run.context)
        await _answered(db, run, sorted(read))
        before = await _turn_of(db, office)
        await inherit_areas(db, before)
        await db.refresh(before)
        assert of_systems(entries_of(before.context)) == read
        await block(db, tenant, KEY)
        after = await _turn_of(db, office)
        await inherit_areas(db, after)
        await db.refresh(after)
        assert of_systems(entries_of(after.context)) == frozenset()


async def test_which_systems_a_block_is_about(app_session: AppSessionFactory) -> None:
    """By the key a system is told apart by, whether or not its connection is still there."""
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        await own_office(db, tenant)
        by_hand = m.McpConnection(
            tenant_id=tenant, name="by hand", transport="http", server_url="https://a.test"
        )
        db.add(by_hand)
        await db.flush()
        systems = [f"{KEY}/primary", f"/{by_hand.id}#0123", "oc8/personal", "zz_other/primary"]
        assert await blocked_among(db, tenant, systems) == set()
        await block(db, tenant, KEY)
        assert await blocked_among(db, tenant, systems) == {systems[0]}
        await block(db, tenant, "by hand", "oc8", "personal")
        assert await blocked_among(db, tenant, systems) == {systems[1]}


async def _nora(db: AsyncSession, office: DirectOffice) -> tuple[m.Agent, m.AgentRun]:
    """An ordinary agent of Anna's team, which she asks on the web. The team may see what
    is read there on the organisation's login."""
    team = await seat(db, office, READ_WRITE)
    agent = m.Agent(
        tenant_id=office.tenant,
        department_id=team.id,
        name="Nora",
        status="idle",
        narrowing={"tools": {KEY: READ_WRITE}},
    )
    db.add(agent)
    areas = {"department_id": team.id, "tool_key": KEY, "area": ALL_AREAS}
    db.add(m.DataAreaRelease(tenant_id=office.tenant, **areas))
    template = await enabled_tool_pack_connection(db, KEY)
    assert template is not None
    manifest, pack_conn, _integration = template
    db.add(await tool_pack_row(db, tenant_id=office.tenant, manifest=manifest, conn=pack_conn))
    await db.flush()
    chat = m.ChatSession(tenant_id=office.tenant, agent_id=agent.id, member_id=office.member_id)
    db.add(chat)
    await db.flush()
    return agent, await _asked(db, agent, chat)


async def _asked(db: AsyncSession, agent: m.Agent, chat: m.ChatSession) -> m.AgentRun:
    context = {"task": "find it", "door": "web", "turn_role": "user"}
    context |= dict.fromkeys(("on_behalf_of", "for_member"), str(chat.member_id))
    context["chat_session_id"] = str(chat.id)
    run = m.AgentRun(
        tenant_id=agent.tenant_id,
        agent_id=agent.id,
        source="chat",
        state="running",
        context=context,
    )
    db.add(run)
    await db.flush()
    return run


@pytest.mark.parametrize("next_call", ["read", "change", "two reads"])
@pytest.mark.parametrize("whose", ["person", "organisation"])
async def test_an_agent_at_work_on_a_persons_login_stops_at_the_block(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch, whose: str, next_call: str
) -> None:
    """The session it opened before is of no use then; one of the organisation's is."""
    calls = {
        "read": [ToolCall(id="n1", name="search_records", arguments={"q": "y"})],
        "change": [_change("n1")],
        "two reads": [
            ToolCall(id=f"n{n}", name="search_records", arguments={"q": str(n)}) for n in (1, 2)
        ],
    }[next_call]
    recorder = _RecordingServer(delay_s=0)
    opened, _bus, stream = bridges(
        monkeypatch, recorder, [_turn("", _READ), _turn("", *calls), _turn("done")]
    )
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        office = await own_office(db, tenant, own=whose == "person")
        shared = await login(db, tenant, None)
        agent, run = await _nora(db, office)
        used = await _own(db, office) if whose == "person" else shared
        served = recorder.call

        async def _then_blocked(name: str, arguments: dict[str, Any]) -> str:
            out = await served(name, arguments)
            await block(db, tenant, KEY)
            return out

        monkeypatch.setattr(recorder, "call", _then_blocked)
        result = await _go(db, office, agent, run)
        await db.refresh(run)
        assert [one for _key, one, _right in opened] == [used.id]
        if whose == "organisation":
            if next_call != "change":
                assert _made(recorder) == ["search_records"] * (1 + len(calls))
            assert run.context.get("connection_required") is None
            return
        assert _made(recorder) == ["search_records"]
        assert all("administrator" in _told(result, call.id) for call in calls)
        assert run.context["connection_required"]["reason"] == "blocked"
        # Open again, the next turn goes on with it.
        monkeypatch.setattr(recorder, "call", served)
        await block(db, tenant)
        chat = await db.get_one(m.ChatSession, uuid.UUID(run.context["chat_session_id"]))
        stream.script = [_turn("", _READ), _turn("done")]
        await _go(db, office, agent, await _asked(db, agent, chat))
    assert _made(recorder) == ["search_records"] * 2


@pytest.mark.parametrize("next_call", ["read", "change", "two reads"])
@pytest.mark.parametrize("when", ["before the first call", "between two calls"])
@pytest.mark.parametrize("who", ["an agent", "oscar"])
async def test_a_login_removed_ends_the_open_session(
    app_session: AppSessionFactory,
    monkeypatch: pytest.MonkeyPatch,
    who: str,
    when: str,
    next_call: str,
) -> None:
    """A login that is gone is nobody's: not taken for the organisation's, which the team's
    release would open. The session is there still, and the system would answer."""
    reads = [ToolCall(id=f"n{n}", name="search_records", arguments={"q": str(n)}) for n in (1, 2)]
    calls = {"read": reads[:1], "change": [_change("n1")], "two reads": reads}[next_call]
    recorder = _RecordingServer(delay_s=0)
    turns = [_turn("", *calls), _turn("done")]
    if when == "between two calls":
        turns.insert(0, _turn("", _READ))
    opened, _bus, stream = bridges(monkeypatch, recorder, turns)
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        office = await own_office(db, tenant)
        await login(db, tenant, None)
        agent, run = await _nora(db, office)
        if who == "oscar":
            agent, run = await _copilot(db, office), await _turn_of(db, office)
        mine = await _own(db, office)
        noted: list[frozenset[str]] = []

        async def _remove() -> None:
            await db.execute(delete(m.Credential).where(m.Credential.id == mine.id))
            await db.refresh(run)
            noted.append(of_systems(entries_of(run.context)))

        served, said = recorder.call, stream.__class__.__call__

        async def _then_gone(name: str, arguments: dict[str, Any]) -> str:
            out = await served(name, arguments)
            await _remove()
            return out

        if when == "between two calls":
            monkeypatch.setattr(recorder, "call", _then_gone)
        else:

            def _gone_first(self: Any, *args: Any, **kw: Any) -> Any:
                async def _gen() -> Any:
                    if not noted:
                        await _remove()
                    async for chunk in said(self, *args, **kw):
                        yield chunk

                return _gen()

            monkeypatch.setattr(stream.__class__, "__call__", _gone_first)
        result = await _go(db, office, agent, run)
        await db.refresh(run)
        assert [one for _key, one, _right in opened] == [mine.id]
        assert _made(recorder) == ["search_records"] * (when == "between two calls")
        assert result.status == "done" and await _cards(db) == []
        assert all("connection_required" in _told(result, call.id) for call in calls)
        assert run.context["connection_required"]["reason"] == "not_connected"
        # Nothing of it is the organisation's.
        after = of_systems(entries_of(run.context))
        assert after == noted[0]
        assert {member_of(one) for one in after} <= {office.member_id}


async def test_what_a_removed_login_read_is_not_noted_as_the_organisations(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The check itself, whoever calls it: the login goes before it, or after it."""
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        office = await own_office(db, tenant)
        shared = await login(db, tenant, None)
        agent, run = await _nora(db, office)
        conn = (await db.scalars(select(m.McpConnection))).one()
        mine = await _own(db, office)
        call: dict[str, Any] = {"run": run, "agent": agent, "conn": conn}
        call |= {"tool": "search_records", "arguments": {"q": "x"}}
        own = await open_login(db, conn, mine.id)
        assert own.owner == office.member_id
        before = await check_data(db, **call, session=own)
        assert before.refusal is None and before.login_owner == office.member_id
        await db.execute(delete(m.Credential).where(m.Credential.id == mine.id))
        after = await check_data(db, **call, session=own)
        assert after.refusal is not None
        noted = await apply_check(
            db, run=run, conn=conn, decision=Decision(Effect.ALLOW, ""), check=before
        )
        assert noted.effect is Effect.ALLOW
        assert {member_of(one) for one in entries_of(run.context)} == {office.member_id}
        with pytest.raises(LoginGone):
            await open_login(db, conn, mine.id)
        # The organisation's goes on, and what it reads is the team's.
        its = await open_login(db, conn, shared.id)
        assert its.owner is None
        check = await check_data(db, **call, session=its)
        assert check.refusal is None and check.login_owner is None


async def test_an_agent_goes_on_with_the_organisations_login_when_a_persons_is_removed(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    recorder = _RecordingServer(delay_s=0)
    second = ToolCall(id="n1", name="search_records", arguments={"q": "y"})
    bridges(monkeypatch, recorder, [_turn("", _READ), _turn("", second), _turn("done")])
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        office = await own_office(db, tenant, own=False)
        await login(db, tenant, None)
        bens = await login(db, tenant, (await person(db, tenant, "ben")).id)
        agent, run = await _nora(db, office)
        served = recorder.call

        async def _then_gone(name: str, arguments: dict[str, Any]) -> str:
            out = await served(name, arguments)
            await db.execute(delete(m.Credential).where(m.Credential.id == bens.id))
            return out

        monkeypatch.setattr(recorder, "call", _then_gone)
        await _go(db, office, agent, run)
        await db.refresh(run)
        entries = of_systems(entries_of(run.context))
        assert entries and {member_of(one) for one in entries} == {None}
    assert _made(recorder) == ["search_records"] * 2


async def test_a_message_that_came_in_on_a_removed_login_is_not_the_organisations(
    app_session: AppSessionFactory,
) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        office = await own_office(db, tenant)
        mine, shared = await _own(db, office), await login(db, tenant, None)

        async def _whose(login_id: uuid.UUID) -> set[uuid.UUID | None]:
            origin = {"source": "zz_unknown", "type": "said", "login_id": str(login_id)}
            entries = (await origin_mark(db, origin, None)).entries
            assert entries
            return {member_of(one) for one in entries}

        assert await _whose(mine.id) == {office.member_id}
        assert await _whose(shared.id) == {None}
        await db.execute(delete(m.Credential).where(m.Credential.id == mine.id))
        [nobody] = await _whose(mine.id)
        assert nobody is not None and await db.get(m.OrgMember, nobody) is None
        assert await _whose(shared.id) == {None}


@pytest.mark.parametrize("told_before", [False, True])
@pytest.mark.parametrize("who", ["an agent", "oscar"])
async def test_a_login_removed_and_connected_again_works_from_the_next_message_on(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch, who: str, told_before: bool
) -> None:
    """The open session is of the old one, so the call is refused. Nobody is asked to connect
    what they have just connected, also when they were asked before they did."""
    again = [ToolCall(id=f"n{n}", name="search_records", arguments={"q": str(n)}) for n in (1, 2)]
    recorder = _RecordingServer(delay_s=0)
    turns = [_turn("", _READ), _turn("", again[0]), _turn("", again[1]), _turn("done")]
    _opened, _bus, stream = bridges(monkeypatch, recorder, turns)
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        office = await own_office(db, tenant)
        await login(db, tenant, None)
        agent, run = await _nora(db, office)
        if who == "oscar":
            agent, run = await _copilot(db, office), await _turn_of(db, office)
        mine = await _own(db, office)
        said, legs = stream.__class__.__call__, 0

        def _changes(self: Any, *args: Any, **kw: Any) -> Any:
            async def _gen() -> Any:
                nonlocal legs
                legs += 1
                if legs == 2:
                    await db.execute(delete(m.Credential).where(m.Credential.id == mine.id))
                if legs == (3 if told_before else 2):
                    await login(db, tenant, office.member_id)
                async for chunk in said(self, *args, **kw):
                    yield chunk

            return _gen()

        monkeypatch.setattr(stream.__class__, "__call__", _changes)
        result = await _go(db, office, agent, run)
        await db.refresh(run)
        assert _made(recorder) == ["search_records"]
        first, second = (_told(result, call.id) for call in again)
        assert ("connection_required" in first) == told_before
        for text in [second] if told_before else [first, second]:
            assert "next message" in text and "connection_required" not in text
        assert run.context.get("connection_required") is None


async def test_a_login_removed_before_a_resource_is_read_ends_only_that_call(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The login goes after the call was checked, and the connection names it still."""
    asked = ToolCall(
        id="n1", name="read_resource", arguments={"connection": KEY, "uri": "record/42"}
    )
    recorder = _RecordingServer(delay_s=0)
    bridges(monkeypatch, recorder, [_turn("", asked), _turn("done")])
    launched: list[str] = []

    async def _gone(*_args: Any, conn: m.McpConnection, **_kw: Any) -> Any:
        launched.append(conn.name)
        raise LoginGone("no access")

    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        office = await own_office(db, tenant, own=False)
        await login(db, tenant, None)
        agent, run = await _nora(db, office)
        (await db.scalars(select(m.McpConnection))).one().connected = True
        await db.flush()
        monkeypatch.setattr("oc8.connections.runtime_env.run_mcp_env", _gone)
        result = await _go(db, office, agent, run)
        assert result.status == "done" and launched == [KEY]
        assert "ERROR" in _told(result, "n1")

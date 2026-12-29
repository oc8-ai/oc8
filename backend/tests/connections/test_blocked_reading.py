"""What was read on a person's own login from a system an administrator then blocks: it stays
stored, is shown and told nowhere while the block lasts, and comes back with its end."""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m
from oc8.capas.discovery import invalidate_discovery_cache
from oc8.capas.materialise import tool_pack_row
from oc8.chat.told import hidden_messages, shown_parts, told_in_run
from oc8.config import get_settings
from oc8.connections.blocked import blocked_among
from oc8.connections.integrations import enabled_tool_pack_connection
from oc8.data_rights.asker import Asker
from oc8.data_rights.releases import ALL_AREAS
from oc8.data_rights.results import content_audience, may_see_content, readable_runs
from oc8.data_rights.touched import (
    AREAS_KEY,
    entries_of,
    inherit_areas,
    of_systems,
    system_in,
    system_key,
)
from oc8.memory.router import usable_notes
from oc8.modelrouter import ToolCall
from oc8.records.sources import KIND, part_items
from oc8.world.sight import world_sight
from tests.agent.test_engine_direct_access import _copilot
from tests.agent.test_engine_parallel_reads import _RecordingServer, _turn
from tests.conftest import AppSessionFactory
from tests.connections.own_login import KEY, block, bridges, login, own_office, person, seat, ship
from tests.connections.test_own_login_rule import _READ, _change, _go, _made, _own, _told, _turn_of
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

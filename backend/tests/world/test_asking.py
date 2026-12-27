"""How a run asks the map: on a session of its own, within the budget of whoever it asks
for, and with what it was made from noted on the run."""

from __future__ import annotations

import asyncio
import base64
import gc
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import AsyncExitStack, asynccontextmanager
from functools import partial
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from sqlalchemy import select, text
from sqlalchemy.exc import TimeoutError as NoFreeConnection
from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m
from oc8.audit import append_event
from oc8.config import get_settings
from oc8.data_rights.asker import (
    AUTOMATIC,
    OUTSIDE,
    UNIDENTIFIED,
    Asker,
    asker_stamp,
)
from oc8.data_rights.touched import (
    AREAS_KEY,
    OUTSIDE_WORDS,
    READ_BY_KEY,
    UNASKED_KEY,
    entries_of,
    system_key,
)
from oc8.db.session import NotLendable, tenant_session
from oc8.guardrails.setup_audit import at_once
from oc8.oauth import http as oauth_http
from oc8.oauth.tokens import access_ref, get_access_token, refresh_ref
from oc8.runtime.agent_status import holds_run_slot, take_run_slot
from oc8.runtime.run_context import append_tool_call, holds_run_row
from oc8.secrets.service import store_secret
from oc8.world import asking, read
from oc8.world.asking import (
    QUERIES_PER_WINDOW,
    QUESTIONS_AT_ONCE,
    AsAsked,
    Asked,
    ask_map,
    mark_run,
    question_place,
    take_query,
)
from oc8.world.sight import WorldSight, world_sight
from oc8.world.sources import place_of
from oc8.world.ways import Nothing, QueryResult, run_query
from tests.connections.helpers import api, enable_plugin_row, oauth_row
from tests.data_rights.rights import ALL_ODOO, odoo, turn_in
from tests.world.chart import Chart, ago, ship
from tests.world.test_lent import _asker, _firm, _get, _hanging, _pool_of
from tests.world.test_sight import _agent
from tests.world.test_ways import _counted, _holds, _person

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("redis_url")]

Read = Callable[[AsyncSession, WorldSight, AsAsked], Awaitable[Any]]


def _search(words: str) -> Read:
    return lambda db, sight, _: read.search(db, sight, words)


async def _run_of(
    chart: Chart, agent: m.Agent, who: uuid.UUID | None = None, **fields: Any
) -> uuid.UUID:
    """A chat turn of `who` with the agent, or else what `fields` say."""
    async with chart.acme.app_session(chart.acme.tenant) as db:
        of = {"tenant_id": chart.acme.tenant, "agent_id": agent.id}
        if who is not None:
            chat = m.ChatSession(member_id=who, **of)
            db.add(chat)
            await db.flush()
            fields = {"source": "chat", "context": turn_in(chat), **fields}
        made = {"state": "running", "source": "event", "context": {}, "says_private_words": True}
        run = m.AgentRun(**{**made, **of, **fields})
        db.add(run)
        await db.flush()
        return run.id


def _of(asker: Asker) -> dict[str, Any]:
    return {"context": asker_stamp(asker)}


@asynccontextmanager
async def _engine(
    chart: Chart, run_id: uuid.UUID
) -> AsyncIterator[tuple[AsyncSession, m.AgentRun]]:
    """The run as the in-process engine has it: its row locked, the slot of its agent
    taken, and work of its own that is not stored."""
    async with tenant_session(chart.acme.tenant) as db:
        run = await db.get_one(m.AgentRun, run_id)
        await take_run_slot(db, run.agent_id)
        run = await db.get_one(m.AgentRun, run_id, with_for_update=True, populate_existing=True)
        await append_tool_call(db, run, {"name": "unsaved"})
        await _event(db, run)
        yield db, run


async def _event(db: AsyncSession, run: m.AgentRun) -> None:
    await append_event(
        db,
        tenant_id=run.tenant_id,
        actor_type="agent",
        actor_id=run.agent_id,
        category="tool_action",
        action="test",
    )


async def _ask(chart: Chart, run_id: uuid.UUID, agent: m.Agent, words: Read) -> Asked[Any]:
    async with tenant_session(chart.acme.tenant) as db:
        run = await db.get_one(m.AgentRun, run_id)
        return await ask_map(db, run, agent, words)


def _orders_of(firm: uuid.UUID) -> Read:
    """A tool's query, with who asks as `ask_map` says it."""
    of = {"ref_id": firm, "key": "quotes_and_orders"}
    return lambda _, sight, who: run_query(sight.tenant_id, **who, grant=None, **of)  # type: ignore[arg-type]


async def _context(chart: Chart, run_id: uuid.UUID) -> dict[str, Any]:
    async with chart.acme.app_session(chart.acme.tenant) as db:
        return dict((await db.get_one(m.AgentRun, run_id)).context)


# -------------------------------------------------------------- on a session of its own


async def test_a_run_that_has_written_asks_with_the_persons_own_login(chart: Chart) -> None:
    await _firm(chart)
    anna = await _asker(chart, "anna")
    agent = await _agent(chart)
    run_id = await _run_of(chart, agent, anna)
    async with _engine(chart, run_id) as (db, run):
        sight = await world_sight(db, asker=Asker("person", anna), agent=agent, own_login=True)
        with pytest.raises(NotLendable):
            await read.search(db, sight, "klein")
        found = await asyncio.wait_for(ask_map(db, run, agent, _search("klein")), 20)
        assert found.answer is not None
        assert [hit.record.name for hit in found.answer.hits] == ["Klein Bau"]
        assert found.by_own_login and found.silent == [] and found.busy_for is None
        assert chart.bridge.calls
        # Its transaction is as it was.
        assert holds_run_row(db)
        await db.rollback()
    assert "toolCalls" not in await _context(chart, run_id)


async def test_a_run_uses_no_login_that_was_not_lent(chart: Chart) -> None:
    await _firm(chart)
    anna = await _asker(chart, "anna")
    agent = await _agent(chart)
    # Whoever hands work over does not lend their login with it.
    run_id = await _run_of(chart, agent, source="handoff", **_of(Asker("person", anna)))
    found = await _ask(chart, run_id, agent, _search("klein"))
    assert found.answer is not None and found.answer.hits == []
    assert not found.by_own_login and not chart.bridge.calls


async def test_a_query_and_the_transaction_of_the_engine_do_not_wait_for_each_other(
    chart: Chart,
) -> None:
    """It is counted and noted in the audit on sessions of its own, while the engine has
    the run's row, the agent's slot and an event of the same chain."""
    firm = await chart.ref("Solar21")
    await _holds(chart, firm)
    agent = await _counted(chart, 2)
    run_id = await _run_of(chart, agent, **_of(AUTOMATIC))
    async with _engine(chart, run_id) as (db, run):
        asked = ask_map(db, run, agent, _orders_of(firm), query=True)
        found = await asyncio.wait_for(asked, 20)
        assert isinstance(found.answer, QueryResult) and found.answer.problem is None
        assert found.made_from == found.answer.made_from
    assert "toolCalls" in await _context(chart, run_id)


async def _signed_in(
    chart: Chart, who: uuid.UUID, root: Path, monkeypatch: pytest.MonkeyPatch
) -> uuid.UUID:
    """The person's sign-in at a system "mail" of the map, whose token has run out. The
    provider answers with a new one each time."""
    ship(root, "mail")
    pack, setup = root / "mail_mcp" / "tool_pack.toml", root / "mail_mcp" / "setup"
    setup.mkdir()
    for name, says in (
        ("fields", 'title = "Mail"'),
        ("mcp", 'connection_key = "primary"\nname = "mail"'),
        ("oauth_provision", 'provider = "google"'),
    ):
        (setup / f"{name}.toml").write_text(says)
    pack.write_text(pack.read_text().replace('"odoo/password"', '"oauth:access_token"'))
    paths = [*get_settings().capas_path_list, str(root)]
    monkeypatch.setenv("OC8_CAPAS_PATH", ",".join(paths))
    monkeypatch.setenv("OC8_SECRET_KEK", base64.b64encode(bytes(range(32))).decode())
    monkeypatch.setenv("OC8_GOOGLE_OAUTH_CLIENT_ID", "id")
    monkeypatch.setenv("OC8_GOOGLE_OAUTH_CLIENT_SECRET", "secret")
    get_settings.cache_clear()
    acme = chart.acme
    await enable_plugin_row(acme.app_session, acme.tenant, "mail_mcp")
    conn = odoo(acme.tenant, "mail_mcp")
    conn.name, conn.connected = "mail", True
    await acme.system(conn)
    login = await oauth_row(acme.app_session, acme.tenant, owner=who, provider="google")
    async with acme.app_session(acme.tenant) as db:
        row = await db.get_one(m.OAuthConnection, login)
        row.access_secret_ref, row.refresh_secret_ref = access_ref(login), refresh_ref(login)
        row.expires_at = ago(hours=1)
        for ref in (row.access_secret_ref, row.refresh_secret_ref):
            await store_secret(db, tenant_id=acme.tenant, name=ref, value="old")
        conn = await db.get_one(m.McpConnection, conn.id)
        place = {"system_key": system_key(conn), "target": place_of(conn, row)}
        db.add(m.WorldSource(tenant_id=acme.tenant, connection_id=conn.id, state="live", **place))
    return login


async def test_a_run_that_renewed_a_sign_in_can_ask_the_map_with_it(
    chart: Chart, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The engine keeps its transaction for the whole run, and awaits the answer in it: a
    lock on the login held there would never be given up, and no deadlock be found."""
    renewed: list[httpx.Request] = []

    def answers(request: httpx.Request) -> httpx.Response:
        renewed.append(request)
        body = {"access_token": "new", "refresh_token": "next", "expires_in": 3600}
        return httpx.Response(200, json=body)

    anna = await chart.person("anna")
    login = await _signed_in(chart, anna, tmp_path, monkeypatch)
    await _firm(chart)
    reads = {"enabled": True, "read": True, "modify": False}
    team = await chart.acme.team("Post", frame={"tools": {"mail": reads}})
    agent = await chart.acme.agent(team)
    run_id = await _run_of(chart, agent, anna)
    oauth_http.set_transport_override(httpx.MockTransport(answers))
    try:
        async with _engine(chart, run_id) as (db, run):
            of = {"tenant_id": chart.acme.tenant, "connection_id": login}
            assert await get_access_token(db, **of) == "new"
            found = await asyncio.wait_for(ask_map(db, run, agent, _search("klein")), 5)
            assert found.by_own_login and found.silent == []
            assert chart.bridge.calls and chart.bridge.calls[-1].env["ODOO_PASSWORD"] == "new"
    finally:
        oauth_http.set_transport_override(None)
    assert len(renewed) == 1


async def test_a_sign_in_somebody_else_is_renewing_makes_its_system_silent(
    chart: Chart, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("oc8.oauth.tokens.BUSY_AFTER_S", 0.5)
    anna = await chart.person("anna")
    login = await _signed_in(chart, anna, tmp_path, monkeypatch)
    team = await chart.acme.team("Post", frame={"tools": {"mail": {"enabled": True, "read": True}}})
    agent = await chart.acme.agent(team)
    run_id = await _run_of(chart, agent, anna)
    async with chart.acme.app_session(chart.acme.tenant) as other:
        await other.get_one(m.OAuthConnection, login, with_for_update=True)
        found = await asyncio.wait_for(_ask(chart, run_id, agent, _search("klein")), 10)
    assert found.silent != [] and not chart.bridge.calls


# ------------------------------------------------------------------------- the budget


async def test_a_person_and_their_agent_have_the_same_places(chart: Chart) -> None:
    await _firm(chart)
    anna, ben = await _asker(chart, "anna"), await _asker(chart, "ben")
    agent = await _agent(chart)
    hers, his = await _run_of(chart, agent, anna), await _run_of(chart, agent, ben)
    async with api() as client:
        async with _hanging(chart, client, QUESTIONS_AT_ONCE):
            busy = await _ask(chart, hers, agent, _search("klein"))
            assert busy.answer is None and busy.busy_for is not None and busy.busy_for >= 1
            assert busy.made_from == frozenset() and busy.silent == []
        assert (await _ask(chart, hers, agent, _search("klein"))).busy_for is None
        # And the other way round.
        inside, goes_on = asyncio.Semaphore(0), asyncio.Event()

        async def waits(*_: Any) -> None:
            inside.release()
            await goes_on.wait()

        asked = [
            asyncio.ensure_future(_ask(chart, hers, agent, waits)) for _ in range(QUESTIONS_AT_ONCE)
        ]
        for _ in asked:
            await asyncio.wait_for(inside.acquire(), 10)
        assert (await _get(chart, client, "/search", "anna", q="klein")).status_code == 429
        assert (await _ask(chart, his, agent, _search("klein"))).busy_for is None
        goes_on.set()
        await asyncio.gather(*asked)


async def test_a_person_and_their_agent_have_the_same_queries() -> None:
    anna, agent = Asker("person", uuid.uuid4()), uuid.uuid4()
    for n in range(QUERIES_PER_WINDOW):
        assert await take_query(anna, agent_id=agent if n % 2 else None) is None
    for of in (None, agent, uuid.uuid4()):
        assert (await take_query(anna, agent_id=of) or 0) >= 1
    # Not at the cost of the others the agent works for.
    assert await take_query(Asker("person", uuid.uuid4()), agent_id=agent) is None


@pytest.mark.parametrize("asker", [AUTOMATIC, OUTSIDE, UNIDENTIFIED])
async def test_without_a_person_the_agent_is_limited(asker: Asker) -> None:
    agent, other = uuid.uuid4(), uuid.uuid4()
    for _ in range(QUERIES_PER_WINDOW):
        assert await take_query(asker, agent_id=agent) is None
    assert (await take_query(asker, agent_id=agent) or 0) >= 1
    assert await take_query(asker, agent_id=other) is None
    # Nobody at all asks no system.
    assert await take_query(asker, agent_id=None) is None


async def test_outside_people_do_not_use_up_what_the_agent_has(chart: Chart) -> None:
    agent = await _agent(chart, "contacts")
    outside, own = [await _run_of(chart, agent, **_of(one)) for one in (OUTSIDE, AUTOMATIC)]
    for _ in range(QUERIES_PER_WINDOW):
        assert await take_query(OUTSIDE, agent_id=agent.id) is None
    assert (await take_query(OUTSIDE, agent_id=agent.id) or 0) >= 1
    assert await take_query(AUTOMATIC, agent_id=agent.id) is None
    async with AsyncExitStack() as places:
        for _ in range(QUESTIONS_AT_ONCE):
            place = question_place(WorldSight(chart.acme.tenant), agent_id=agent.id, outside=True)
            assert await places.enter_async_context(place)
        assert (await _ask(chart, outside, agent, _search("x"))).busy_for is not None
        assert (await _ask(chart, own, agent, _search("x"))).busy_for is None


async def test_who_can_use_no_login_of_their_own_takes_no_place(chart: Chart) -> None:
    await chart.ref("Solar21")
    anna = await chart.person("anna", "contacts")
    agent = await _agent(chart, "contacts")
    run_id = await _run_of(chart, agent, anna)
    async with AsyncExitStack() as places:
        for _ in range(QUESTIONS_AT_ONCE):
            key = f"oc8:world_questions:{anna}"
            taken = at_once(key, name="test", most=QUESTIONS_AT_ONCE, lasts_s=60)
            assert await places.enter_async_context(taken)
        assert (await _ask(chart, run_id, agent, _search("solar"))).busy_for is None


async def test_a_query_is_counted_before_it_is_asked(chart: Chart) -> None:
    firm = await chart.ref("Solar21")
    await _holds(chart, firm)
    agent = await _agent(chart, *ALL_ODOO)
    run_id = await _run_of(chart, agent, **_of(AUTOMATIC))
    async with tenant_session(chart.acme.tenant) as db:
        run = await db.get_one(m.AgentRun, run_id)
        # Only what is one is counted.
        await ask_map(db, run, agent, _search("solar"))
        for _ in range(QUERIES_PER_WINDOW - 1):
            assert await take_query(AUTOMATIC, agent_id=agent.id) is None
        found = await ask_map(db, run, agent, _orders_of(firm), query=True)
        assert isinstance(found.answer, QueryResult)
        chart.bridge.calls.clear()
        busy = await ask_map(db, run, agent, _orders_of(firm), query=True)
        assert busy.answer is None and busy.busy_for is not None and busy.busy_for > 2
        assert not chart.bridge.calls


async def test_a_query_that_would_not_be_counted_is_not_sent(chart: Chart) -> None:
    """However the tool puts its answer: nobody sees there that it was a query."""
    firm = await chart.ref("Solar21")
    await _holds(chart, firm)
    agent = await _agent(chart, *ALL_ODOO)
    run_id = await _run_of(chart, agent, **_of(AUTOMATIC))

    async def wrapped(db: AsyncSession, sight: WorldSight, who: AsAsked) -> Any:
        found = await _orders_of(firm)(db, sight, who)
        return SimpleNamespace(made_from=found.made_from)

    for asks in (_orders_of(firm), wrapped):
        with pytest.raises(RuntimeError, match="not counted"):
            await _ask(chart, run_id, agent, asks)
    assert not chart.bridge.calls
    # Nor is it held against the next one.
    async with tenant_session(chart.acme.tenant) as db:
        run = await db.get_one(m.AgentRun, run_id)
        found = await ask_map(db, run, agent, wrapped, query=True)
    assert found.answer is not None and chart.bridge.calls


async def test_no_free_connection_is_a_reason_to_wait(
    chart: Chart, monkeypatch: pytest.MonkeyPatch
) -> None:
    agent = await _agent(chart, "contacts")
    run_id = await _run_of(chart, agent, **_of(AUTOMATIC))
    async with _pool_of(1, monkeypatch), _engine(chart, run_id) as (db, run):
        busy = await ask_map(db, run, agent, _search("solar"))
        assert busy.answer is None and busy.busy_for is not None
        assert AREAS_KEY not in run.context and holds_run_row(db)


async def test_a_request_holds_no_connection_while_a_system_is_asked(
    chart: Chart, monkeypatch: pytest.MonkeyPatch
) -> None:
    firm = await _firm(chart)
    anna = await _asker(chart, "anna")
    agent = await _agent(chart)
    run_id = await _run_of(chart, agent, anna)
    async with _pool_of(1, monkeypatch) as pool:
        held: list[int] = []

        async def look() -> None:
            held.append(pool.checkedout())

        chart.bridge.meanwhile = look
        async with tenant_session(chart.acme.tenant) as db:
            run = await db.get_one(m.AgentRun, run_id)
            found = await ask_map(db, run, agent, _search("klein"))
            assert found.answer is not None and len(found.answer.hits) == 1
            assert held and set(held) == {0}
            # It is bound as before, also after an error.
            with pytest.raises(TypeError):
                await ask_map(
                    db, run, agent, lambda db, sight, _: read.visible_refs(db, sight, [firm])
                )
            assert await db.scalar(select(m.AgentRun.id).where(m.AgentRun.id == run_id))


async def test_nothing_of_the_caller_is_given_up_or_stored_while_the_question_is_asked(
    chart: Chart, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A lock and an event of the audit, of which the transaction shows nothing. Only the
    mark ends the transaction."""
    agent = await _agent(chart)
    run_id = await _run_of(chart, agent, **_of(UNIDENTIFIED))
    held = text(
        "SELECT count(*) FROM pg_locks WHERE locktype = 'advisory' AND pid = pg_backend_pid()"
    )
    async with tenant_session(chart.acme.tenant) as db:
        run = await db.get_one(m.AgentRun, run_id)
        await db.execute(text("SELECT pg_advisory_xact_lock(4711)"))
        await ask_map(db, run, agent, _search("solar"))
        assert await db.scalar(held) == 1
        await db.rollback()
    async with tenant_session(chart.acme.tenant) as db:
        run = await db.get_one(m.AgentRun, run_id)
        await _event(db, run)
        await ask_map(db, run, agent, _search("solar"))
        await db.rollback()
    async with chart.acme.app_session(chart.acme.tenant) as db:
        assert not await db.scalar(select(m.AuditEvent.id).where(m.AuditEvent.action == "test"))

    # A statement on the engine's session could be cut off by a forced stop.
    async def never(_: AsyncSession) -> str:
        raise AssertionError

    monkeypatch.setattr("oc8.world.asking.lendable", never)
    async with tenant_session(chart.acme.tenant) as db:
        run = await db.get_one(m.AgentRun, run_id)
        await take_run_slot(db, agent.id)
        await ask_map(db, run, agent, _search("solar"))


async def test_the_mark_ends_the_transaction_of_a_request(chart: Chart) -> None:
    """What it held is given up only then, and what was staged is stored with the mark."""
    agent = await _agent(chart, "contacts")
    run_id = await _run_of(chart, agent, **_of(AUTOMATIC))
    held = text(
        "SELECT count(*) FROM pg_locks WHERE locktype = 'advisory' AND granted AND objid = 4711"
    )
    during: list[Any] = []

    async def asks(db: AsyncSession, sight: WorldSight, _: AsAsked) -> Any:
        stored = await db.scalar(select(m.AuditEvent.id).where(m.AuditEvent.action == "test"))
        during.extend([await db.scalar(held), stored])
        return await read.search(db, sight, "solar")

    async with tenant_session(chart.acme.tenant) as db:
        run = await db.get_one(m.AgentRun, run_id)
        await db.execute(text("SELECT pg_advisory_xact_lock(4711)"))
        await _event(db, run)
        await ask_map(db, run, agent, asks)
        assert during == [1, None]
        assert await db.scalar(held) == 0
        await db.rollback()
    async with chart.acme.app_session(chart.acme.tenant) as db:
        assert await db.scalar(select(m.AuditEvent.id).where(m.AuditEvent.action == "test"))
    assert AREAS_KEY in await _context(chart, run_id)


@pytest.mark.parametrize("taken_when", ["after the question", "after the mark"])
async def test_a_full_pool_leaves_the_caller_a_session_that_is_bound(
    chart: Chart, taken_when: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Somebody else has the connection the request gave back."""
    agent = await _agent(chart, "contacts")
    run_id = await _run_of(chart, agent, **_of(AUTOMATIC))
    async with _pool_of(1, monkeypatch) as pool, AsyncExitStack() as others:

        async def takes_it() -> None:
            await others.enter_async_context(tenant_session(chart.acme.tenant))
            assert pool.checkedout() == 1

        async def ask(*args: Any) -> Any:
            found = await _ask_of(*args)
            await takes_it()
            return found

        async def store(db: AsyncSession, run: m.AgentRun) -> None:
            await db.commit()
            await takes_it()
            await db.execute(text("SELECT set_config('app.tenant_id', 'x', true)"))

        if taken_when == "after the question":
            _ask_of = asking._ask
            monkeypatch.setattr(asking, "_ask", ask)
        else:
            monkeypatch.setattr(asking, "store_notes", store)
        async with tenant_session(chart.acme.tenant) as db:
            run = await db.get_one(m.AgentRun, run_id)
            busy = await ask_map(db, run, agent, _search("solar"))
            assert busy.answer is None and busy.busy_for is not None
            # It has none, and says so rather than to see nothing.
            with pytest.raises(NoFreeConnection):
                await db.scalar(select(m.AgentRun.id))
            await others.aclose()
            assert await db.scalar(select(m.AgentRun.id)) == run_id


async def test_after_a_cancel_the_session_is_bound(chart: Chart) -> None:
    agent = await _agent(chart, "contacts")
    run_id = await _run_of(chart, agent, **_of(AUTOMATIC))

    async def hangs(*_: Any) -> None:
        await asyncio.sleep(60)

    async with tenant_session(chart.acme.tenant) as db:
        run = await db.get_one(m.AgentRun, run_id)
        with pytest.raises(TimeoutError):
            async with asyncio.timeout(0.5):
                await ask_map(db, run, agent, hangs)
        assert await db.scalar(select(m.AgentRun.id)) == run_id


@pytest.mark.parametrize("asker", [AUTOMATIC, OUTSIDE])
async def test_a_run_without_a_person_takes_a_place_of_its_agent(
    chart: Chart, asker: Asker
) -> None:
    agent = await _agent(chart, "contacts")
    run_id = await _run_of(chart, agent, **_of(asker))
    sight = WorldSight(chart.acme.tenant)
    its = partial(question_place, sight, agent_id=agent.id, outside=asker.outside)
    async with (
        its() as one,
        its() as two,
        its() as three,
        question_place(sight, agent_id=uuid.uuid4()) as of_another,
        question_place(sight, agent_id=None) as nobodys,
    ):
        assert one and two and three and of_another and nobodys
        assert (await _ask(chart, run_id, agent, _search("x"))).busy_for is not None
    assert (await _ask(chart, run_id, agent, _search("x"))).busy_for is None


# --------------------------------------------------------------------------- the mark


async def _marked(chart: Chart, run_id: uuid.UUID, agent: m.Agent, asks: Read) -> Asked[Any]:
    """The answer; it was not handed out before the run was marked."""
    async with tenant_session(chart.acme.tenant) as db:
        run = await db.get_one(m.AgentRun, run_id)
        found = await ask_map(db, run, agent, asks)
        assert found.made_from <= entries_of(run.context)
        assert not entries_of(run.context) or not holds_run_row(db)
    return found


async def test_a_run_is_marked_for_a_hit_and_for_nothing(chart: Chart) -> None:
    await chart.ref("Solar21")
    agent = await _agent(chart, "contacts", "sales")
    contacts, sales = chart.entry("contacts"), chart.entry("sales")
    nowhere = uuid.uuid4()
    asked: list[tuple[Read, bool, set[str]]] = [
        (_search("solar"), True, {contacts}),
        # That there is nothing is an answer from all that may be seen.
        (_search("nobody"), False, {contacts, sales}),
        (lambda db, sight, _: read.view(db, sight, nowhere), False, {contacts, sales}),
        (lambda db, sight, _: read.path(db, sight, nowhere, nowhere), False, {contacts, sales}),
    ]
    for asks, is_hit, entries in asked:
        run_id = await _run_of(chart, agent, **_of(AUTOMATIC))
        found = await _marked(chart, run_id, agent, asks)
        assert bool(getattr(found.answer, "hits", None)) == is_hit
        context = await _context(chart, run_id)
        assert set(context[AREAS_KEY]) == entries
        assert set(context[READ_BY_KEY]) == {f"{agent.id} {entry}" for entry in entries}
        assert context[UNASKED_KEY] is True


async def test_a_run_is_marked_when_a_system_is_silent(chart: Chart) -> None:
    await _firm(chart)
    anna = await _asker(chart, "anna")
    agent = await _agent(chart)
    hers = f"{chart.keys['odoo']}:member:{anna}"
    chart.bridge.fails = TimeoutError()
    for asks in (_search("klein"), lambda db, sight, _: read.view(db, sight, uuid.uuid4())):
        await chart.forget()
        run_id = await _run_of(chart, agent, anna)
        found = await _marked(chart, run_id, agent, asks)
        assert found.silent == ["odoo"] and found.by_own_login
        context = await _context(chart, run_id)
        assert context[AREAS_KEY] == [hers]
        assert READ_BY_KEY not in context and UNASKED_KEY not in context


async def test_a_miss_is_marked_with_all_that_may_be_seen(chart: Chart) -> None:
    """Also beside an own login: that there is nothing says it of the released areas too."""
    await _firm(chart)
    ben = await chart.person("ben", "contacts")
    await chart.acme.credential(owner=ben)
    agent = await _agent(chart, "contacts")
    his = {chart.entry("contacts"), f"{chart.keys['odoo']}:member:{ben}"}
    asked: list[Read] = [
        _search("nobody"),
        lambda db, sight, _: read.changes(db, sight, ago(hours=1)),
        lambda db, sight, _: read.suggestions(db, sight),
        lambda db, sight, _: read.view(db, sight, uuid.uuid4()),
    ]
    for asks in asked:
        run_id = await _run_of(chart, agent, ben)
        await _marked(chart, run_id, agent, asks)
        assert set((await _context(chart, run_id))[AREAS_KEY]) == his


async def test_no_answer_comes_back_without_the_mark(
    chart: Chart, monkeypatch: pytest.MonkeyPatch
) -> None:
    await chart.ref("Solar21")
    agent = await _agent(chart, "contacts")
    run_id = await _run_of(chart, agent, **_of(AUTOMATIC))
    asked = 0

    async def asks(db: AsyncSession, sight: WorldSight, _: AsAsked) -> Any:
        nonlocal asked
        asked += 1
        return await read.search(db, sight, "solar")

    async def fails(*_: Any, **__: Any) -> None:
        raise RuntimeError("not marked")

    monkeypatch.setattr("oc8.world.asking.take_over", fails)
    with pytest.raises(RuntimeError, match="not marked"):
        await _ask(chart, run_id, agent, asks)
    assert asked == 1


async def test_what_only_the_query_knows_is_said(chart: Chart) -> None:
    """It looks for itself, and may use a login that no reader of the map needs."""
    firm = await _firm(chart)
    await _holds(chart, firm)
    anna = await _person(chart, "anna", *ALL_ODOO)
    agent = await _agent(chart, *ALL_ODOO)
    await chart.acme.credential(owner=anna)
    run_id = await _run_of(chart, agent, anna)

    async def asks(db: AsyncSession, sight: WorldSight, who: AsAsked) -> Any:
        assert not sight.by_own_login
        return await _orders_of(firm)(db, sight, who)

    async with tenant_session(chart.acme.tenant) as db:
        run = await db.get_one(m.AgentRun, run_id)
        found = await ask_map(db, run, agent, asks, query=True)
    assert isinstance(found.answer, QueryResult) and found.by_own_login
    # Only their own login shows it to Ben, and the system is away.
    ben = await _asker(chart, "ben")
    run_id = await _run_of(chart, agent, ben)
    chart.bridge.fails = TimeoutError()
    async with tenant_session(chart.acme.tenant) as db:
        run = await db.get_one(m.AgentRun, run_id)
        found = await ask_map(db, run, agent, _orders_of(firm), query=True)
    assert isinstance(found.answer, Nothing) and found.silent == ["odoo"]


async def test_after_the_commit_nothing_is_held(chart: Chart) -> None:
    agent = await _agent(chart)
    run_id = await _run_of(chart, agent, **_of(AUTOMATIC))
    async with _engine(chart, run_id) as (db, _):
        assert holds_run_slot(db) and holds_run_row(db)
        await db.commit()
        gc.collect()
        assert not holds_run_slot(db) and not holds_run_row(db)


async def test_who_may_see_nothing_marks_nothing(chart: Chart) -> None:
    await chart.ref("Solar21")
    agent = await _agent(chart)
    run_id = await _run_of(chart, agent, **_of(UNIDENTIFIED))
    found = await _marked(chart, run_id, agent, _search("solar"))
    assert found.answer is not None and found.answer.hits == [] and found.made_from == frozenset()
    assert AREAS_KEY not in await _context(chart, run_id)


async def test_an_answer_that_does_not_say_what_it_was_made_from_is_none(chart: Chart) -> None:
    firm = await chart.ref("Solar21")
    agent = await _agent(chart, "contacts")
    run_id = await _run_of(chart, agent, **_of(AUTOMATIC))
    with pytest.raises(TypeError):
        await _ask(chart, run_id, agent, lambda db, sight, _: read.visible_refs(db, sight, [firm]))


async def test_the_engine_keeps_its_transaction_and_a_request_ends_it(chart: Chart) -> None:
    """The leg of the engine is one transaction, and with it the run's row and the slot of
    its agent would be given up."""
    agent = await _agent(chart, "contacts")
    run_id = await _run_of(chart, agent, **_of(AUTOMATIC))
    async with _engine(chart, run_id) as (db, run):
        await mark_run(db, run, AUTOMATIC, frozenset({OUTSIDE_WORDS}))
        assert entries_of(run.context) == {OUTSIDE_WORDS} and holds_run_row(db)
        assert AREAS_KEY not in await _context(chart, run_id)
    assert await _context(chart, run_id) == run.context
    async with tenant_session(chart.acme.tenant) as db:
        run = await db.get_one(m.AgentRun, run_id)
        await mark_run(db, run, AUTOMATIC, frozenset({chart.entry("contacts")}))
        assert not holds_run_row(db)
        assert chart.entry("contacts") in (await _context(chart, run_id))[AREAS_KEY]


# --------------------------------------------------------------------------- given up


async def test_a_question_given_up_leaves_no_connection_taken(
    chart: Chart, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Cancelled at each moment, and again and again, as anyio does: a second one cuts off
    how the pool takes back a connection it was about to hand out."""
    agent = await _agent(chart, "contacts")
    run_id = await _run_of(chart, agent, **_of(AUTOMATIC))
    async with _pool_of(1, monkeypatch) as pool:
        # As in the app: a connection is tried before it is handed out.
        monkeypatch.setattr(pool, "_pre_ping", True)
        given_up = 0
        for turn in range(40):
            async with tenant_session(chart.acme.tenant) as db:
                run = await db.get_one(m.AgentRun, run_id)
                asked = asyncio.ensure_future(ask_map(db, run, agent, _search("solar")))
                await asyncio.sleep(turn * 0.002)
                while not asked.done():
                    asked.cancel()
                    await asyncio.sleep(0)
                await db.rollback()  # it may have been cut off in a statement
            given_up += asked.cancelled()
            assert pool.checkedout() == 0, turn
        assert given_up > 5

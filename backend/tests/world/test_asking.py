"""How a run asks the map: on a session of its own, within the budget of whoever it asks
for, and with what it was made from noted on the run."""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from typing import Any

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m
from oc8.audit import append_event
from oc8.data_rights.asker import (
    AUTOMATIC,
    OUTSIDE,
    UNIDENTIFIED,
    Asker,
    asker_stamp,
    resolve_asker,
)
from oc8.data_rights.touched import (
    AREAS_KEY,
    OUTSIDE_WORDS,
    READ_BY_KEY,
    UNASKED_KEY,
    entries_of,
)
from oc8.db.session import NotLendable, tenant_session
from oc8.runtime.agent_status import take_run_slot
from oc8.runtime.run_context import append_tool_call, holds_run_row
from oc8.world import read
from oc8.world.asking import (
    QUERIES_PER_WINDOW,
    QUESTIONS_AT_ONCE,
    Asked,
    ask_map,
    mark_run,
    question_place,
    take_query,
)
from oc8.world.sight import WorldSight, world_sight
from oc8.world.ways import QueryResult, run_query
from tests.connections.helpers import api
from tests.data_rights.rights import turn_in
from tests.world.chart import Chart
from tests.world.test_lent import _asker, _firm, _get, _hanging, _pool_of
from tests.world.test_sight import _agent
from tests.world.test_ways import _counted, _holds

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("redis_url")]

Read = Callable[[AsyncSession, WorldSight], Awaitable[Any]]


def _search(words: str) -> Read:
    return lambda db, sight: read.search(db, sight, words)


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
        run = m.AgentRun(**{"state": "running", "source": "event", "context": {}, **of, **fields})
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
        await append_event(
            db,
            tenant_id=run.tenant_id,
            actor_type="agent",
            actor_id=run.agent_id,
            category="tool_action",
            action="test",
        )
        yield db, run


async def _ask(chart: Chart, run_id: uuid.UUID, agent: m.Agent, words: Read) -> Asked[Any]:
    async with tenant_session(chart.acme.tenant) as db:
        run = await db.get_one(m.AgentRun, run_id)
        return await ask_map(run, agent, words)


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
        found = await asyncio.wait_for(ask_map(run, agent, _search("klein")), 20)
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
    async with _engine(chart, run_id) as (_, run):

        async def asks(db: AsyncSession, sight: WorldSight) -> Any:
            await db.commit()
            return await run_query(
                sight.tenant_id,
                asker=AUTOMATIC,
                agent=agent,
                run=run,
                own_login=False,
                grant=None,
                ref_id=firm,
                key="quotes_and_orders",
            )

        found = await asyncio.wait_for(ask_map(run, agent, asks), 20)
        assert isinstance(found.answer, QueryResult) and found.answer.problem is None
        assert found.made_from == found.answer.made_from
    assert "toolCalls" in await _context(chart, run_id)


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


@pytest.mark.parametrize("asker", [AUTOMATIC, OUTSIDE])
async def test_a_run_without_a_person_takes_a_place_of_its_agent(
    chart: Chart, asker: Asker
) -> None:
    agent = await _agent(chart, "contacts")
    run_id = await _run_of(chart, agent, **_of(asker))
    sight = WorldSight(chart.acme.tenant)
    async with (
        question_place(sight, agent_id=agent.id) as one,
        question_place(sight, agent_id=agent.id) as two,
        question_place(sight, agent_id=agent.id) as three,
        question_place(sight, agent_id=uuid.uuid4()) as of_another,
        question_place(sight, agent_id=None) as nobodys,
    ):
        assert one and two and three and of_another and nobodys
        assert (await _ask(chart, run_id, agent, _search("x"))).busy_for is not None
    assert (await _ask(chart, run_id, agent, _search("x"))).busy_for is None


# --------------------------------------------------------------------------- the mark


async def _marked(chart: Chart, run_id: uuid.UUID, agent: m.Agent, asks: Read) -> Asked[Any]:
    """As a tool does it: ask, mark, and only then hand on the answer."""
    async with tenant_session(chart.acme.tenant) as db:
        run = await db.get_one(m.AgentRun, run_id)
        found = await ask_map(run, agent, asks)
        await mark_run(db, run, await resolve_asker(db, run), found.made_from)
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
        (lambda db, sight: read.view(db, sight, nowhere), False, {contacts, sales}),
        (lambda db, sight: read.path(db, sight, nowhere, nowhere), False, {contacts, sales}),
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
    for asks in (_search("klein"), lambda db, sight: read.view(db, sight, uuid.uuid4())):
        await chart.forget()
        run_id = await _run_of(chart, agent, anna)
        found = await _marked(chart, run_id, agent, asks)
        assert found.silent == ["odoo"] and found.by_own_login
        context = await _context(chart, run_id)
        assert context[AREAS_KEY] == [hers]
        assert READ_BY_KEY not in context and UNASKED_KEY not in context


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
        await _ask(chart, run_id, agent, lambda db, sight: read.visible_refs(db, sight, [firm]))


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
    async with tenant_session(chart.acme.tenant) as db:
        run = await db.get_one(m.AgentRun, run_id)
    async with _pool_of(1, monkeypatch) as pool:
        # As in the app: a connection is tried before it is handed out.
        monkeypatch.setattr(pool, "_pre_ping", True)
        given_up = 0
        for turn in range(40):
            async with tenant_session(chart.acme.tenant) as db:
                await db.execute(text("SELECT 1"))
            asked = asyncio.ensure_future(ask_map(run, agent, _search("solar")))
            await asyncio.sleep(turn * 0.002)
            while not asked.done():
                asked.cancel()
                await asyncio.sleep(0)
            given_up += asked.cancelled()
            assert pool.checkedout() == 0, turn
        assert given_up > 5

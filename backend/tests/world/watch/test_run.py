"""Everything that arrives is matched once: whatever commits late, dies halfway or runs
twice. And the first filling of a map is told nobody."""

from __future__ import annotations

import asyncio
import datetime as dt
import inspect
import logging
import uuid
from collections import Counter
from typing import Any

import pytest
from sqlalchemy import create_engine, delete, func, select, text
from sqlalchemy.exc import DBAPIError

from oc8 import cli
from oc8 import models as m
from oc8.db.session import bind_member
from oc8.world.watch import around, arrivals, match, run
from oc8.world.write import LONG_AGO
from tests.world.chart import Chart, ago
from tests.world.source import Bridge, Company
from tests.world.test_sync import LEAD, Erp, thing
from tests.world.watch.watching import Watching, statements

pytestmark = pytest.mark.asyncio

TICKET = "helpdesk.ticket"
MADE, MOVED = "ticket:created", "ticket:status_changed"


def _event(tenant: uuid.UUID, ref: uuid.UUID, **fields: Any) -> m.WorldEvent:
    given = {"what": "status_changed", "happened_at": ago(hours=1), "origin": uuid.uuid4().hex}
    return m.WorldEvent(id=uuid.uuid4(), tenant_id=tenant, ref_id=ref, **{**given, **fields})


async def test_what_is_there_before_the_first_look_is_not_told(chart: Chart) -> None:
    """After the upgrade everything there is has one time of arrival."""
    watching = Watching(chart)
    watching.anna = await watching.member()
    ticket = await chart.ref("T1", TICKET)
    await watching.on("ticket", MOVED)
    await watching.happens(ticket, "status_changed")
    assert await watching.told() == set()


async def test_a_late_commit_is_not_lost(watching: Watching, chart: Chart) -> None:
    """One transaction began first and wrote first, and commits after another was looked at."""
    ticket, tenant = await chart.ref("T1", TICKET), watching.tenant
    on = await watching.on("ticket", MOVED)
    async with chart.acme.app_session(tenant) as late, chart.acme.app_session(tenant) as idle:
        # Began before all others and writes after them.
        await idle.scalar(select(func.now()))
        first = _event(tenant, ticket)
        late.add(first)
        await late.flush()
        second = await watching.happens(ticket, "status_changed")
        assert await watching.told() == set()
        await late.commit()
        assert await watching.told() == {(on, first.id), (on, second)}
        third = _event(tenant, ticket)
        idle.add(third)
        await idle.flush()
        assert await watching.told() == set()
    assert await watching.told() == {(on, third.id)}


async def test_who_writes_no_events_holds_up_nothing(watching: Watching, chart: Chart) -> None:
    """A run may keep a transaction open for minutes."""
    ticket = await chart.ref("T1", TICKET)
    on = await watching.on("ticket", MOVED)
    async with chart.acme.app_session(watching.tenant) as long:
        long.add(m.OrgMember(tenant_id=watching.tenant, subject="x", subject_uuid=uuid.uuid4()))
        await long.flush()
        moved = await watching.happens(ticket, "status_changed")
        assert await watching.told() == {(on, moved)}


async def test_whose_beginning_is_not_told_is_waited_for(
    watching: Watching,
    chart: Chart,
    pg_url: str,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Another role of the database writes: what it began when only a superuser sees. That is
    logged once it takes long, for all organisations and not with every look."""
    held = arrivals._Held()
    monkeypatch.setattr(arrivals, "_held", held)
    ticket = await chart.ref("T1", TICKET)
    on = await watching.on("ticket", MOVED)
    moved = await watching.happens(ticket, "status_changed")
    engine = create_engine(pg_url)
    with engine.begin() as other:
        other.execute(text("LOCK TABLE world_event IN ROW EXCLUSIVE MODE"))
        assert await watching.told() == set()
        assert held.unseen_since is not None and "watches" not in caplog.text
        held.unseen_since -= 7 * 60
        for _ in range(2):
            assert await watching.told() == set()
    engine.dispose()
    assert [one.getMessage() for one in caplog.records if "writing" in one.getMessage()] == [
        "watches: nothing is matched, as a transaction has been writing events for 7 min"
    ]
    assert await watching.told() == {(on, moved)}
    assert held.unseen_since is None


def test_a_long_wait_is_logged_once_in_a_while(caplog: pytest.LogCaptureFixture) -> None:
    held, now = arrivals._Held(), dt.datetime.now(dt.UTC)
    held.note(now, None)
    held.note(now, now - dt.timedelta(minutes=4))
    assert caplog.records == []
    for _ in range(3):
        held.note(now, now - dt.timedelta(minutes=6))
    assert len(caplog.records) == 1 and "6 min" in caplog.text
    assert held.warned_at is not None
    held.warned_at -= arrivals._AGAIN_S
    held.note(now, now - dt.timedelta(minutes=16))
    assert len(caplog.records) == 2 and "16 min" in caplog.text


async def test_the_clock_may_be_set_back_a_little(
    watching: Watching, chart: Chart, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(arrivals, "GRACE", dt.timedelta(hours=1))
    ticket = await chart.ref("T1", TICKET)
    on = await watching.on("ticket", MOVED)
    moved = await watching.happens(ticket, "status_changed")
    assert await watching.told() == set()
    monkeypatch.setattr(arrivals, "GRACE", dt.timedelta(0))
    assert await watching.told() == {(on, moved)}


async def test_the_first_filling_is_passed_over(watching: Watching, chart: Chart) -> None:
    ticket = await chart.ref("T1", TICKET)
    on = await watching.on("ticket", MADE)
    await watching.happens(ticket, "created", stored_at=LONG_AGO)
    made = await watching.happens(ticket, "created")
    assert await watching.told() == {(on, made)}


@pytest.mark.parametrize("dies", ["before", "after"])
async def test_a_crash_tells_neither_twice_nor_never(
    watching: Watching, chart: Chart, monkeypatch: pytest.MonkeyPatch, dies: str
) -> None:
    ticket = await chart.ref("T1", TICKET)
    on = await watching.on("ticket", MOVED)
    moved = await watching.happens(ticket, "status_changed")
    keep = run._keep

    async def crashes(*args: Any) -> None:
        if dies == "after":
            await keep(*args)
        raise asyncio.CancelledError

    monkeypatch.setattr(run, "_keep", crashes)
    with pytest.raises(asyncio.CancelledError):
        await watching.tick()
    assert await watching.hits() == set()
    monkeypatch.setattr(run, "_keep", keep)
    assert await watching.told() == {(on, moved)}
    assert await watching.told() == set()


async def test_two_processes_match_once(watching: Watching, chart: Chart) -> None:
    ticket = await chart.ref("T1", TICKET)
    on = await watching.on("ticket", MOVED)
    moved = {await watching.happens(ticket, "status_changed") for _ in range(5)}
    await asyncio.gather(*(watching.tick() for _ in range(4)))
    # Who found it held left it: the one that held it did all.
    assert await watching.hits() == {(on, one) for one in moved}
    async with chart.acme.app_session(watching.tenant) as db:
        assert await arrivals.claimed(db, watching.tenant) is not None
        await watching.happens(ticket, "status_changed")
        await asyncio.wait_for(watching.tick(), timeout=5)
        assert len(await watching.hits()) == 5
    await watching.tick()
    assert len(await watching.hits()) == 6


async def test_the_first_look_of_two_processes(chart: Chart) -> None:
    watching = Watching(chart)
    await asyncio.gather(*(watching.tick() for _ in range(4)))
    async with chart.acme.app_session(watching.tenant) as db:
        assert await db.scalar(select(func.count()).select_from(m.WorldWatchCursor)) == 1


@pytest.mark.parametrize(("events", "hits"), [(2, 1000), (500, 1), (3, 4)])
async def test_much_is_done_in_parts(
    watching: Watching, chart: Chart, monkeypatch: pytest.MonkeyPatch, events: int, hits: int
) -> None:
    monkeypatch.setattr(run, "EVENTS_AT_ONCE", events)
    monkeypatch.setattr(run, "MOST_HITS", hits)
    ticket = await chart.ref("T1", TICKET)
    on = [await watching.on("ticket", MOVED) for _ in range(3)]
    moved = [await watching.happens(ticket, "status_changed") for _ in range(7)]
    while await watching.told():
        pass
    assert await watching.hits() == {(watch, one) for watch in on for one in moved}


async def test_a_part_that_makes_many_hits_ends_the_turn(
    watching: Watching, chart: Chart, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Other organisations have theirs then. It goes on where it stopped, and soon: not
    only with the next look at all of them."""
    monkeypatch.setattr(run, "MOST_HITS", 4)
    nudged = list[uuid.UUID]()
    monkeypatch.setattr(run, "nudge", nudged.append)
    ticket = await chart.ref("T1", TICKET)
    on = [await watching.on("ticket", MOVED) for _ in range(2)]
    moved = [await watching.happens(ticket, "status_changed") for _ in range(5)]
    for some in (moved[:2], moved[2:4]):
        assert await watching.told() == {(watch, one) for watch in on for one in some}
        assert nudged.pop() == watching.tenant
    assert await watching.told() == {(watch, moved[4]) for watch in on}
    assert nudged == []


async def test_it_gives_its_place_back(
    watching: Watching, chart: Chart, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(run, "EVENTS_AT_ONCE", 1)
    monkeypatch.setattr(run, "MOST_S", 0)
    ticket = await chart.ref("T1", TICKET)
    await watching.on("ticket", MOVED)
    for _ in range(3):
        await watching.happens(ticket, "status_changed")
    assert [len(await watching.told()) for _ in range(4)] == [1, 1, 1, 0]


async def test_it_stops_between_two_parts(
    watching: Watching, chart: Chart, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(run, "EVENTS_AT_ONCE", 1)
    ticket = await chart.ref("T1", TICKET)
    await watching.on("ticket", MOVED)
    for _ in range(3):
        await watching.happens(ticket, "status_changed")
    stop = asyncio.Event()
    stop.set()
    await run.tick(watching.tenant, stop)
    assert len(await watching.hits()) == 1
    await run.tick(watching.tenant, asyncio.Event())
    assert len(await watching.hits()) == 3


async def test_others_have_their_turn_in_between(
    watching: Watching, chart: Chart, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Everything the scheduler does shares one loop with it."""
    monkeypatch.setattr(match, "_AT_ONCE", 2)
    monkeypatch.setattr(run, "_KEPT_AT_ONCE", 2)
    ticket = await chart.ref("T1", TICKET)
    for _ in range(6):
        await watching.on("ticket", MOVED)
    for _ in range(3):
        await watching.happens(ticket, "status_changed")
    turns = 0

    async def others() -> None:
        nonlocal turns
        while True:
            turns += 1
            await asyncio.sleep(0)

    at: dict[str, list[int]] = {"read": [], "matched": [], "stored": []}

    def noted(what: str, real: Any) -> Any:
        def call(*args: Any, **more: Any) -> Any:
            at[what].append(turns)
            return real(*args, **more)

        return call

    monkeypatch.setattr(match.WatchOn, "parse", noted("read", match.WatchOn.parse))
    monkeypatch.setattr(match.Matching, "hits", noted("matched", match.Matching.hits))
    monkeypatch.setattr(run, "_store", noted("stored", run._store))
    beside = asyncio.create_task(others())
    try:
        assert len(await watching.told()) == 18
    finally:
        beside.cancel()
    # How many of each had the same turn.
    assert {what: max(Counter(some).values()) for what, some in at.items()} == {
        "read": 2,
        "matched": 1,
        "stored": 1,
    }


async def test_others_have_their_turn_while_things_are_joined(
    watching: Watching, chart: Chart, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(around, "_AT_ONCE", 2)
    await chart.on("desk")
    companies = []
    for n in range(6):
        companies.append(await chart.ref(f"Firm {n}"))
        await chart.said(companies[-1], await chart.ref(f"Firm {n}", system="desk"))
        await watching.on(companies[-1], "company:status_changed")
    for one in companies:
        await watching.happens(one, "status_changed")
    turns = 0

    async def others() -> None:
        nonlocal turns
        while True:
            turns += 1
            await asyncio.sleep(0)

    at: dict[str, list[int]] = {"joined": [], "looked up": []}

    def noted(what: str, real: Any) -> Any:
        def call(*args: Any) -> Any:
            at[what].append(turns)
            return real(*args)

        return call

    monkeypatch.setattr(around.Sets, "unite", noted("joined", around.Sets.unite))
    monkeypatch.setattr(around.Things, "of", noted("looked up", around.Things.of))
    beside = asyncio.create_task(others())
    try:
        assert len(await watching.told()) == 6
    finally:
        beside.cancel()
    # Two sets are joined for each pair.
    assert {what: max(Counter(some).values()) for what, some in at.items()} == {
        "joined": 4,
        "looked up": 1,
    }


async def test_others_have_their_turn_when_few_events_are_about_much(
    watching: Watching, chart: Chart, monkeypatch: pytest.MonkeyPatch
) -> None:
    """What counts is not how many events there are, but what each leads to."""
    monkeypatch.setattr(around, "_AT_ONCE", 4)
    companies = [await chart.ref(f"Firm {n}") for n in range(12)]
    on = [await watching.on(one, MOVED) for one in companies]
    tickets = [await chart.ref(f"T{n}", TICKET) for n in range(3)]
    for ticket in tickets:
        for one in companies:
            await chart.link(ticket, one, "concerns")
    events = [await watching.happens(ticket, "status_changed") for ticket in tickets]
    turns, named = 0, list[int]()

    async def others() -> None:
        nonlocal turns
        while True:
            turns += 1
            await asyncio.sleep(0)

    real = around.Things.name

    def name(*args: Any) -> Any:
        named.append(turns)
        return real(*args)

    monkeypatch.setattr(around.Things, "name", name)
    beside = asyncio.create_task(others())
    try:
        assert await watching.told() == {(watch, one) for watch in on for one in events}
    finally:
        beside.cancel()
    assert max(Counter(named).values()) <= 5


async def test_a_watch_that_is_being_ended_is_not_waited_for(
    watching: Watching, chart: Chart
) -> None:
    ticket = await chart.ref("T1", TICKET)
    going, on = [await watching.on("ticket", MOVED) for _ in range(2)]
    moved = await watching.happens(ticket, "status_changed")
    async with chart.acme.app_session(watching.tenant) as db:
        await bind_member(db, watching.anna)
        await db.execute(delete(m.WorldWatch).where(m.WorldWatch.id == going))
        with pytest.raises(DBAPIError, match="lock timeout"):
            await asyncio.wait_for(watching.tick(), timeout=10)
    assert await watching.told() == {(on, moved)}


async def test_the_database_is_told_how_to_look(
    watching: Watching, chart: Chart, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Without what it knows of the tables, as right after a filling, it would read all links
    of the organisation for each record: seconds for some events."""
    ticket = await chart.ref("T1", TICKET)
    await watching.on("ticket", MOVED)
    await watching.happens(ticket, "status_changed")
    real, seen = run.matching, list[str]()

    async def noted(db: Any, *args: Any) -> Any:
        for name in ("enable_bitmapscan", "jit"):
            seen.append(await db.scalar(select(func.current_setting(name))))
        return await real(db, *args)

    monkeypatch.setattr(run, "matching", noted)
    await watching.tick()
    assert seen == ["off", "off"]


async def test_a_record_that_is_being_removed_is_not_waited_for(
    watching: Watching, chart: Chart
) -> None:
    going, staying = await chart.ref("T1", TICKET), await chart.ref("T2", TICKET)
    on = await watching.on("ticket", MOVED)
    await watching.happens(going, "status_changed")
    moved = await watching.happens(staying, "status_changed")
    async with chart.acme.app_session(watching.tenant) as db:
        # What removes it has written no event: only the row is held.
        await db.execute(
            select(m.WorldEvent.id).where(m.WorldEvent.ref_id == going).with_for_update()
        )
        with pytest.raises(DBAPIError, match="could not obtain lock"):
            await asyncio.wait_for(watching.tick(), timeout=5)
        await db.execute(delete(m.WorldRef).where(m.WorldRef.id == going))
    assert await watching.told() == {(on, moved)}


async def test_where_nobody_watches_nothing_is_kept_for_later(
    watching: Watching, chart: Chart
) -> None:
    ticket = await chart.ref("T1", TICKET)
    await watching.happens(ticket, "status_changed")
    assert await watching.told() == set()
    # Whatever the watch says of its beginning: it was not there.
    await watching.on("ticket", MOVED)
    assert await watching.told() == set()


async def test_an_outage_is_told_and_a_filling_is_not(
    acme: Company, bridge: Bridge, monkeypatch: pytest.MonkeyPatch
) -> None:
    """From the system to the hit."""
    monkeypatch.setattr(arrivals, "GRACE", dt.timedelta(0))
    erp = await Erp(acme, bridge).on()
    watching = await Watching(Chart(acme, bridge)).begin()
    on = await watching.on("deal", "deal:created", "deal:status_changed", since=LONG_AGO)
    erp.bridge.records[LEAD] = [thing(n, stage_id=[1, "New"]) for n in range(1, 30)]
    await erp.quiet()
    assert await watching.told() == set()
    # Away for two days, and somebody corrects the login.
    at = erp.clock.isoformat()
    made = thing(50, stage_id=[1, "New"], create_date=at, write_date=at)
    erp.bridge.records[LEAD].append(made)
    erp.change(LEAD, 1, stage_id=[2, "Won"])
    erp.clock += dt.timedelta(days=2)
    async with acme.app_session(acme.tenant) as db:
        (await db.get_one(m.WorldSource, erp.id)).state = "filling"
    await erp.quiet()
    told = await watching.told()
    assert len(told) == 2 and {one for one, _ in told} == {on}
    await erp.quiet()
    assert await watching.told() == set()


# -------------------------------------------------------------------------- the load


async def _crowd(pg_url: str, tenant: uuid.UUID, watched: uuid.UUID, members: int) -> None:
    """Each with five watches: three of things nothing happens to, one on a list of another
    kind, and every hundredth one on `watched`."""
    engine = create_engine(pg_url)
    asked = {"tenant": tenant, "members": members, "watched": watched}
    with engine.begin() as db:
        db.execute(
            text("""
                INSERT INTO org_member (id, tenant_id, subject, subject_uuid)
                SELECT gen_random_uuid(), :tenant, 'crowd' || n, gen_random_uuid()
                FROM generate_series(1, :members) n
            """),
            asked,
        )
        db.execute(
            text("""
                INSERT INTO world_watch (id, tenant_id, member_id, kind, system_key, target,
                    entity, record_id, list_kind, events, since)
                SELECT gen_random_uuid(), :tenant, member.id,
                    CASE WHEN n < 5 THEN 'thing' ELSE 'list' END,
                    CASE WHEN n < 5 THEN source.system_key END,
                    CASE WHEN n < 5 THEN source.target END,
                    CASE WHEN n < 5 THEN ref.entity END,
                    CASE WHEN n = 1 AND substr(subject, 6)::int % 100 = 0 THEN ref.record_id
                        WHEN n < 5 THEN 'x' || n || subject END,
                    CASE WHEN n = 5 THEN 'order' END,
                    CASE WHEN n = 5 THEN ARRAY['order:confirmed']
                        ELSE ARRAY['ticket:created'] END,
                    now() - interval '2 days'
                FROM org_member member CROSS JOIN generate_series(1, 5) n
                JOIN world_ref ref ON ref.id = :watched
                JOIN world_source source ON source.id = ref.source_id
                WHERE member.tenant_id = :tenant AND subject LIKE 'crowd%'
            """),
            asked,
        )
    engine.dispose()


async def test_many_members_and_many_events(watching: Watching, chart: Chart, pg_url: str) -> None:
    """20,000 members with five watches each and 1,000 events: held by the number of
    questions, which does not hang on either."""
    company = await chart.ref("Solar21")
    source = chart.sources["odoo"]
    tickets = [
        m.WorldRef(
            id=uuid.uuid4(),
            tenant_id=watching.tenant,
            source_id=source,
            entity=TICKET,
            record_id=str(10_000 + n),
            kind="ticket",
            entry=chart.entry("support"),
            name="T",
            changed_there=ago(days=1),
        )
        for n in range(1000)
    ]
    await chart.add(*tickets)
    # Every tenth is the watched customer's.
    for ticket in tickets[::10]:
        await chart.link(ticket.id, company, "concerns")

    async def look(count: int) -> int:
        await watching.events([ticket.id for ticket in tickets[:count]], "created")
        with statements() as seen:
            await watching.tick()
        return len(seen)

    await watching.on(company, MADE)
    few = await look(10)
    assert len(await watching.hits()) == 1
    await _crowd(pg_url, watching.tenant, company, 20_000)
    many = await look(1000)
    # Two times the most that is looked at together, and a last look that finds nothing.
    parts = 1000 // run.EVENTS_AT_ONCE
    assert many <= (parts + 1) * few
    assert len(await watching.hits()) == 1 + 100 * 201


# ------------------------------------------------------------------------ the runner


@pytest.fixture
def tenants(monkeypatch: pytest.MonkeyPatch) -> list[uuid.UUID]:
    some = [uuid.uuid4() for _ in range(3)]

    async def runnable() -> list[uuid.UUID]:
        return some

    monkeypatch.setattr("oc8.triggers.scheduler.list_runnable_tenant_ids", runnable)
    return some


async def test_a_big_organisation_holds_up_no_other(
    tenants: list[uuid.UUID], monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(run, "TICK_S", 0.02)
    big, broken, small = tenants
    stop, seen = asyncio.Event(), {id_: 0 for id_ in tenants}

    async def tick(tenant_id: uuid.UUID, _: asyncio.Event) -> None:
        seen[tenant_id] += 1
        if tenant_id == big:
            await stop.wait()
        if tenant_id == broken:
            raise ValueError("GEHEIM")
        if seen[small] >= 3 and seen[broken] >= 3:
            stop.set()

    monkeypatch.setattr(run, "tick", tick)
    with caplog.at_level(logging.DEBUG, "oc8"):
        await asyncio.wait_for(run.run_watch_matcher(stop), timeout=10)
    assert seen[big] == 1
    assert "ValueError" in caplog.text and "GEHEIM" not in caplog.text


async def test_a_page_that_was_stored_wakes_it(
    tenants: list[uuid.UUID], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(run, "GRACE", dt.timedelta(0))
    stop, seen = asyncio.Event(), list[uuid.UUID]()
    # Without a runner it is nothing.
    run.nudge(tenants[0])

    async def tick(tenant_id: uuid.UUID, _: asyncio.Event) -> None:
        seen.append(tenant_id)
        if len(seen) == 3:
            run.nudge(tenants[1])
        if len(seen) == 4:
            stop.set()

    monkeypatch.setattr(run, "tick", tick)
    # Far sooner than the next look at all of them.
    await asyncio.wait_for(run.run_watch_matcher(stop), timeout=run.TICK_S / 3)
    assert set(seen[:3]) == set(tenants) and seen[3:] == [tenants[1]]
    assert run._wakes == []


async def test_a_page_nudges_it(erp_nudges: tuple[Erp, list[uuid.UUID]]) -> None:
    erp, nudged = erp_nudges
    erp.bridge.records[LEAD] = [thing(1)]
    await erp.once(LEAD)
    assert set(nudged) == {erp.acme.tenant}


@pytest.fixture
async def erp_nudges(
    acme: Company, bridge: Bridge, monkeypatch: pytest.MonkeyPatch
) -> tuple[Erp, list[uuid.UUID]]:
    nudged: list[uuid.UUID] = []
    monkeypatch.setattr("oc8.world.sync.nudge", nudged.append)
    return await Erp(acme, bridge).on(), nudged


async def test_the_scheduler_runs_it() -> None:
    assert "asyncio.create_task(run_watch_matcher(stop))" in inspect.getsource(cli)

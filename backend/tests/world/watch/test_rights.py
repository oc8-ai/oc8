"""What has to be asked before a hit is told: everything it rests on. Each member here lacks
one part of it, and whoever has all is told."""

from __future__ import annotations

import datetime as dt
import uuid
from dataclasses import replace
from itertools import pairwise
from typing import Any

import pytest
from sqlalchemy import select

from oc8 import models as m
from oc8.agent import mcp_pool
from oc8.db.session import bind_watch_matcher
from oc8.world.read import history, visible_refs
from oc8.world.sight import SeenRef
from oc8.world.things import judged
from oc8.world.watch import around, rights
from oc8.world.watch.contract import WatchOn
from oc8.world.watch.knows import may_know
from oc8.world.watch.rights import Needed, needed, shown_to
from tests.world.chart import Chart
from tests.world.source import Pace
from tests.world.watch.watching import Watching, statements

pytestmark = pytest.mark.asyncio

TICKET, ORDER = "helpdesk.ticket", "sale.order"
MADE, MOVED = "ticket:created", "ticket:status_changed"
ALL = ("contacts", "support", "sales")


Fits = tuple[Watching, uuid.UUID, uuid.UUID]


async def _watch(fits: Fits) -> tuple[WatchOn, uuid.UUID]:
    watching, on, event = fits
    async with watching.chart.acme.app_session(watching.tenant) as db:
        await bind_watch_matcher(db)
        row = await db.execute(select(m.WorldWatch.__table__).where(m.WorldWatch.id == on))
        return WatchOn.parse(row.mappings().one()), event


async def _needed(fits: Fits) -> Needed:
    watching, hit = fits[0], await _watch(fits)
    # Without the binding: it reads nothing of what is watched.
    async with watching.chart.acme.app_session(watching.tenant) as db:
        [found] = await needed(db, watching.tenant, [hit])
    assert found is not None
    return found


async def _may_know(chart: Chart, who: uuid.UUID, fits: Fits) -> bool:
    """Asked about among all there is, and among what they see: that is the same."""
    hit = await _watch(fits)
    said = []
    for only in (False, True):
        async with chart.asks(who) as (db, sight):
            shown = await shown_to(db, sight, [hit[0]], [hit]) if only else None
            [asked] = await needed(db, sight.tenant_id, [hit], shown=shown)
            assert asked is not None
            seen = await visible_refs(db, sight, asked.refs())
            about = [seen[id_] for id_ in asked.judged() if id_ in seen]
            things = await judged(db, sight, about)
            whole = {one.id: {x.id for x in things.thing(one.id)} for one in about}

            def one_thing(a: uuid.UUID, b: uuid.UUID, of: Any = whole) -> bool:
                return b in of.get(a, ())

            said.append(asked.holds(seen, one_thing))
    assert said[0] is said[1]
    return said[0]


async def _one_hit(watching: Watching, on: uuid.UUID, ref: uuid.UUID, what: str) -> Fits:
    """It is one: the matcher asks nobody's rights."""
    event = await watching.happens(ref, what)
    assert (on, event) in await watching.told()
    return watching, on, event


async def test_a_linked_record_needs_both_and_the_thing(watching: Watching, chart: Chart) -> None:
    company, ticket = await chart.ref("Solar21"), await chart.ref("T1", TICKET)
    await chart.link(ticket, company, "concerns")
    asked = await _one_hit(watching, await watching.on(company, MADE), ticket, "created")
    assert await _may_know(chart, await chart.person("all", *ALL), asked)
    assert not await _may_know(chart, await chart.person("no-ticket", "contacts"), asked)
    assert not await _may_know(chart, await chart.person("no-company", "support"), asked)
    # The link is gone by now, or one of the two.
    async with chart.acme.app_session(watching.tenant) as db:
        await db.delete((await db.scalars(select(m.WorldLink))).one())
    event = (await watching.hits()).pop()
    late = (watching, *event)
    assert not await _may_know(chart, await chart.person("late", *ALL), late)


async def test_a_joined_record_needs_the_join(watching: Watching, chart: Chart) -> None:
    """The two are one thing by a third that not everybody sees: for others they are two, and
    what happens at one says nothing of the other."""
    await chart.on("desk")
    await chart.on("shop")
    here = await chart.ref("Solar21")
    between = await chart.ref("Solar 21", system="shop")
    there = await chart.ref("Solar GmbH", system="desk")
    await chart.said(here, between)
    await chart.said(between, there)
    ticket = await chart.ref("T1", TICKET, system="desk")
    await chart.link(ticket, there, "concerns")
    asked = await _one_hit(watching, await watching.on(here, MADE), ticket, "created")
    without = await chart.person("without", *ALL, desk=True)
    assert not await _may_know(chart, without, asked)
    team = await chart.acme.team("Everything")
    await chart.acme.release(team, "odoo", ALL)
    for system in ("desk", "shop"):
        await chart.acme.release(team, system, {"all"})
    assert await _may_know(chart, await chart.acme.person("every@acme.test", team), asked)


async def test_a_condition_needs_all_on_the_way(watching: Watching, chart: Chart) -> None:
    company, ticket = await chart.ref("Solar21"), await chart.ref("T1", TICKET, is_open=True)
    order = await chart.ref("S1", ORDER, is_open=True)
    await chart.link(ticket, company, "concerns")
    await chart.link(order, company, "concerns")
    on = await watching.on("ticket", MADE, link_kind="order", link_open=True)
    asked = await _one_hit(watching, on, ticket, "created")
    assert (await _needed(asked)).refs() == {company, ticket, order}
    assert await _may_know(chart, await chart.person("all", *ALL), asked)
    lacking = {area: [one for one in ALL if one != area] for area in ALL}
    for area, areas in lacking.items():
        assert not await _may_know(chart, await chart.person(f"no-{area}", *areas), asked), area
    # One way that can be seen is enough: another ticket's hidden orders do not matter.
    beside = await chart.ref("S2", ORDER, is_open=True)
    await chart.link(ticket, beside, "concerns")
    asked = await _one_hit(watching, on, ticket, "created")
    person = await chart.person("no-company", "support", "sales")
    assert await _may_know(chart, person, asked)


async def test_an_open_one_they_do_not_see_is_not_told_of(watching: Watching, chart: Chart) -> None:
    """They see one that is closed. Nothing says that there is an open one."""
    await chart.on("desk")
    company, order = await chart.ref("Solar21"), await chart.ref("S1", ORDER, is_open=False)
    await chart.link(order, company, "concerns")
    twin = await chart.ref("Solar 21", system="desk")
    await chart.join(company, twin)
    hidden = await chart.ref("S2", ORDER, system="desk", is_open=True)
    await chart.link(hidden, twin, "concerns")
    on = await watching.on(company, "company:status_changed", link_kind="order", link_open=True)
    asked = await _one_hit(watching, on, company, "status_changed")
    assert not await _may_know(chart, await chart.person("anna", *ALL), asked)
    assert await _may_know(chart, await chart.person("ben", *ALL, desk=True), asked)


async def test_either_connection_that_reads_it_is_enough(watching: Watching, chart: Chart) -> None:
    await chart.on("shop")
    await chart.on("shop2", of="shop")
    async with chart.acme.app_session(watching.tenant) as db:
        a, b = [await db.get_one(m.WorldSource, chart.sources[s]) for s in ("shop", "shop2")]
        b.system_key, b.target = a.system_key, a.target
    refs = [await chart.ref("T", TICKET, system=s, record_id="7") for s in ("shop", "shop2")]
    fits = await _one_hit(watching, await watching.on(refs[0], MOVED), refs[0], "status_changed")
    asked = await _needed(fits)
    assert set(asked.record) == set(refs)
    seen = {refs[1]: _seen(refs[1])}
    assert asked.holds(seen, lambda a, b: a == b)


def _seen(id_: uuid.UUID, **fields: Any) -> SeenRef:
    given = {"entity": TICKET, "record_id": "7", "kind": "ticket", "name": "T", "mark": "x"}
    at = dt.datetime(2026, 12, 1, tzinfo=dt.UTC)
    return SeenRef(id_, uuid.uuid4(), changed_there=at, **{**given, **fields})


def _same(a: uuid.UUID, b: uuid.UUID) -> bool:
    return a == b


async def test_a_field_their_login_may_not_read(watching: Watching, chart: Chart) -> None:
    """That it changed, whether the record is open and what it names, only the fields tell."""
    company, ticket = await chart.ref("Solar21"), await chart.ref("T1", TICKET, is_open=True)
    await chart.link(ticket, company, "concerns")
    params = {"field": "stage_id", "from": "A", "to": "B"}
    event = await watching.happens(ticket, "status_changed", params=params)
    lists = await watching.on("ticket", MOVED, open_only=True)
    thing = await watching.on(company, MOVED)
    of_list, of_thing = [await _needed((watching, on, event)) for on in (lists, thing)]
    there = _seen(company, entity="res.partner", kind="company")

    def told(asked: Needed, **fields: Any) -> bool:
        return asked.holds({ticket: _seen(ticket, **fields), company: there}, _same)

    assert told(of_thing) and told(of_list, is_open=False) and told(of_list, is_open=True)
    assert not told(of_list)
    for asked in (of_list, of_thing):
        assert not told(asked, is_open=True, lacks=frozenset({"stage_id"}))
        assert not told(asked, is_open=True, bare=True)


async def test_an_event_that_is_gone(watching: Watching, chart: Chart) -> None:
    ticket = await chart.ref("T1", TICKET)
    on = WatchOn.parse({"kind": "list", "list_kind": "ticket", "events": [MADE], "since": NOW})
    event = await watching.happens(ticket, "created")
    async with chart.acme.app_session(watching.tenant) as db:
        found = await needed(db, watching.tenant, [(on, uuid.uuid4()), (on, event)])
        assert found[0] is None and found[1] is not None
        assert await needed(db, watching.tenant, []) == []


NOW = dt.datetime(2026, 12, 1, tzinfo=dt.UTC)


async def test_what_a_bare_record_names_is_not_known(watching: Watching, chart: Chart) -> None:
    """That a customer has an open order says the order, and only if its fields may be read."""
    company, order = await chart.ref("Solar21"), await chart.ref("S1", ORDER, is_open=True)
    await chart.link(order, company, "concerns")
    moved = "company:status_changed"
    on = await watching.on(company, moved, link_kind="order", link_open=False)
    asked = await _needed(await _one_hit(watching, on, company, "status_changed"))
    there = _seen(company, entity="res.partner", kind="company")
    for bare in (False, True):
        seen = {company: there, order: _seen(order, entity=ORDER, kind="order", bare=bare)}
        assert asked.holds(seen, _same) is not bare


# ---------------------------------------------------- as the member's own page shows it


async def _alike(chart: Chart, *systems: str) -> list[uuid.UUID]:
    """One company in each of these systems, all with one VAT number."""
    found = []
    for system in systems:
        if system not in chart.sources:
            await chart.on(system)
        found.append(await chart.ref("Solar21", system=system))
        await chart.key(found[-1], "vat", "DE1")
    await chart.rejoin()
    return found


async def _on_page(chart: Chart, who: uuid.UUID, ref: uuid.UUID) -> set[uuid.UUID]:
    """The records whose events their own page of `ref` shows."""
    async with chart.asks(who) as (db, sight):
        shown = await history(db, sight, ref)
    return {line.record.ref_id for line in shown.lines} if shown is not None else set()


@pytest.mark.parametrize("hidden", [False, True])
async def test_a_hidden_record_silences_nothing(
    watching: Watching, chart: Chart, hidden: bool
) -> None:
    """A third one with the VAT number of two makes them doubtful for whoever sees it. For
    others it is not there, and their watch tells what their page shows."""
    here, there = await _alike(chart, "odoo", "desk")
    if hidden:
        third = await chart.ref("Solar21", system="desk", entry=chart.entry("hidden", "desk"))
        await chart.key(third, "vat", "DE1")
        await chart.rejoin()
    ticket = await chart.ref("T1", TICKET, system="desk")
    await chart.link(ticket, there, "concerns")
    order = await chart.ref("S1", ORDER, is_open=True)
    await chart.link(order, here, "concerns")
    anna = await chart.person("anna", *ALL, desk=True)
    asked = {"link_kind": "order", "link_open": True}
    on = [
        await watching.on(here, MADE),
        await watching.on(here, MADE, **asked),
        await watching.on("ticket", MADE, **asked),
    ]
    made = await watching.happens(ticket, "created")
    told = await watching.told()
    assert ticket in await _on_page(chart, anna, here)
    for one in on:
        assert (one, made) in told
        assert await _may_know(chart, anna, (watching, one, made))


async def _firms(chart: Chart, *systems: str) -> list[uuid.UUID]:
    """One company, called the same in all of these systems by somebody."""
    found = []
    for system in systems:
        if system not in chart.sources:
            await chart.on(system)
        found.append(await chart.ref("Solar21", system=system))
    for a, b in pairwise(found):
        await chart.said(a, b)
    return found


async def _everybody(chart: Chart) -> uuid.UUID:
    team = await chart.acme.team("Everything")
    await chart.acme.release(team, "odoo", ALL)
    for system in chart.sources.keys() - {"odoo"}:
        await chart.acme.release(team, system, {"all"})
    return await chart.acme.person("every@acme.test", team)


async def test_one_that_was_made_is_no_news_of_itself(watching: Watching, chart: Chart) -> None:
    """Two that are linked and one thing for those who see what joins them. For the others
    it is another company, new at the one they watch, as their page of it says."""
    here, _, there = await _firms(chart, "odoo", "shop", "desk")
    await chart.link(there, here)
    asked = await _one_hit(watching, await watching.on(here, "company:created"), there, "created")
    assert not await _may_know(chart, await _everybody(chart), asked)
    anna = await chart.person("anna", *ALL, desk=True)
    assert there in await _on_page(chart, anna, here)
    assert await _may_know(chart, anna, asked)


async def test_the_own_events_of_a_joined_record(watching: Watching, chart: Chart) -> None:
    here, _, there = await _firms(chart, "odoo", "shop", "desk")
    on = await watching.on(here, "company:status_changed")
    asked = await _one_hit(watching, on, there, "status_changed")
    assert await _may_know(chart, await _everybody(chart), asked)
    anna = await chart.person("anna", *ALL, desk=True)
    assert await _on_page(chart, anna, here) == set()
    assert not await _may_know(chart, anna, asked)


async def test_what_is_linked_is_another_record(watching: Watching, chart: Chart) -> None:
    """Of a thing: neither itself nor the record the event is about. Which these are hangs on
    who asks."""
    here, _, there = await _firms(chart, "odoo", "shop", "desk")
    await chart.link(there, here)
    on = await watching.on(here, "company:status_changed", link_kind="company", link_open=False)
    everybody, anna = await _everybody(chart), await chart.person("anna", *ALL, desk=True)
    # Of itself: the other one is itself for whoever sees the third.
    fits = await _one_hit(watching, on, here, "status_changed")
    assert not await _may_know(chart, everybody, fits)
    assert await _may_know(chart, anna, fits)
    ticket = await chart.ref("T1", TICKET)
    await chart.link(ticket, here, "concerns")
    asked = {"link_kind": "company", "link_open": False}
    fits = await _one_hit(watching, await watching.on(here, MADE, **asked), ticket, "created")
    assert not await _may_know(chart, everybody, fits)
    assert await _may_know(chart, anna, fits)
    # Of the other one, which is no witness of its own event.
    event = await watching.happens(there, "status_changed")
    assert (on, event) not in await watching.told()
    assert not await _may_know(chart, anna, (watching, on, event))
    assert not await _may_know(chart, everybody, (watching, on, event))


async def test_a_new_one_while_there_is_another(watching: Watching, chart: Chart) -> None:
    """On a thing as on a list: a new ticket while it has an open one, and by two that are
    one for whoever sees what joins them."""
    [here] = await _firms(chart, "odoo")
    first = await chart.ref("Ina", kind="person")
    await chart.link(first, here, "works_at")
    asked = {"link_kind": "person", "link_open": False}
    on = [
        await watching.on(here, "person:created", **asked),
        await watching.on("person", "person:created", **asked),
    ]
    await watching.happens(first, "created")
    assert await watching.told() == set()
    await chart.on("shop")
    await chart.on("desk")
    between = await chart.ref("Ina", kind="person", system="shop")
    second = await chart.ref("Ina", kind="person", system="desk")
    await chart.said(first, between)
    await chart.said(between, second)
    await chart.link(second, here, "works_at")
    event = await watching.happens(second, "created")
    assert await watching.told() == {(one, event) for one in on}
    everybody, anna = await _everybody(chart), await chart.person("anna", *ALL, desk=True)
    for one in on:
        assert await _may_know(chart, anna, (watching, one, event))
        assert not await _may_know(chart, everybody, (watching, one, event))


async def test_the_joins_on_the_way_of_a_condition(watching: Watching, chart: Chart) -> None:
    """The order hangs on a record that is one with the customer only by a third: with that
    of the thing, with that of the event, and with that on the way of a list."""
    here, _, there = await _firms(chart, "odoo", "shop", "desk")
    order = await chart.ref("S1", ORDER, system="desk", is_open=True)
    await chart.link(order, there, "concerns")
    ticket = await chart.ref("T1", TICKET)
    await chart.link(ticket, here, "concerns")
    asked = {"link_kind": "order", "link_open": True}
    everybody, anna = await _everybody(chart), await chart.person("anna", *ALL, desk=True)
    for what in (here, "ticket"):
        fits = await _one_hit(watching, await watching.on(what, MADE, **asked), ticket, "created")
        assert await _may_know(chart, everybody, fits), what
        assert not await _may_know(chart, anna, fits), what
    # From the record of the event to the one that has the task, or a person who has one.
    task = await chart.ref("P", "project.task", system="desk")
    await chart.link(there, task, "concerns")
    person = await chart.ref("Ina", kind="person", system="desk")
    await chart.link(person, there, "works_at")
    invoice = await chart.ref("A1", "account.move", system="desk")
    await chart.link(invoice, person, "concerns")
    for kind in ("task", "invoice"):
        on = await watching.on("company", "company:status_changed", link_kind=kind, link_open=False)
        fits = await _one_hit(watching, on, here, "status_changed")
        assert await _may_know(chart, everybody, fits), kind
        assert not await _may_know(chart, anna, fits), kind


async def test_a_link_condition_that_only_fields_tell(watching: Watching, chart: Chart) -> None:
    """Whether the linked record is open, and whom the one of the event names."""
    company, ticket = await chart.ref("Solar21"), await chart.ref("T1", TICKET)
    order = await chart.ref("S1", ORDER, is_open=True)
    await chart.link(ticket, company, "concerns")
    await chart.link(company, order, "concerns")
    on = await watching.on("ticket", MADE, link_kind="order", link_open=True)
    asked = await _needed(await _one_hit(watching, on, ticket, "created"))
    there = _seen(company, entity="res.partner", kind="company")

    def told(is_open: bool | None = True, **way: Any) -> bool:
        seen = {company: there, ticket: _seen(ticket)}
        seen[order] = _seen(order, entity=ORDER, kind="order", is_open=is_open)
        return asked.holds(seen | way.get("other", {}), _same)

    assert told()
    assert not told(is_open=None) and not told(is_open=False)
    # Whose it is, a bare company does not tell.
    bare = _seen(company, entity="res.partner", kind="company", bare=True)
    assert not told(other={company: bare})
    # Nor does a bare record the event is about; it is not told of at all.
    [way] = asked.condition or ()
    seen = {company: there, ticket: _seen(ticket, bare=True), order: _seen(order, is_open=True)}
    assert not way.holds(seen, _same)


async def test_a_limit_counts_only_what_they_see(
    watching: Watching, chart: Chart, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The one order they see is told of among any number of hidden ones."""
    monkeypatch.setattr(around, "MOST_WAYS", 1)
    here = await chart.ref("Solar21")
    ticket = await chart.ref("T1", TICKET)
    await chart.link(ticket, here, "concerns")
    for n in range(8):
        entry = {} if n == 5 else {"entry": chart.entry("hidden")}
        order = await chart.ref(f"S{n}", ORDER, is_open=True, **entry)
        await chart.link(order, here, "concerns")
    on = await watching.on(here, MADE, link_kind="order", link_open=True)
    asked = await _one_hit(watching, on, ticket, "created")
    assert await _may_know(chart, await chart.person("anna", *ALL), asked)
    assert not await _may_know(chart, await chart.person("ben", "contacts", "support"), asked)
    async with chart.asks(await chart.person("carl", *ALL)) as (db, sight):
        hit = await _watch(asked)
        shown = await shown_to(db, sight, [hit[0]], [hit])
        [found] = await needed(db, sight.tenant_id, [hit], shown=shown)
    assert found is not None and len(found.condition or ()) == 1


@pytest.mark.usefixtures("redis_url")
async def test_what_only_the_own_login_shows(watching: Watching, chart: Chart) -> None:
    """The systems name it: how much more there is reaches neither them nor the answer."""
    company = await chart.ref("Solar21")
    ticket = await chart.ref("T1", TICKET)
    await chart.link(ticket, company, "concerns")
    order = await chart.ref("S", ORDER, is_open=True)
    await chart.link(order, company, "concerns")
    anna = await chart.person("anna")
    await chart.acme.credential(owner=anna)
    asked: dict[str, Any] = {"link_kind": "order", "link_open": True}
    on = [
        await watching.on(company, MADE, member=anna, **asked),
        await watching.on("ticket", MADE, member=anna, **asked),
    ]
    event = await watching.happens(ticket, "created")
    calls = []
    for more in (0, 40):
        for n in range(more):
            hidden = await chart.ref(f"H{n}", ORDER, is_open=True)
            await chart.link(hidden, company, "concerns")
        await chart.opens(company, ticket, order)
        for one in on:
            await chart.forget()
            hit, before = await _watch((watching, one, event)), len(chart.bridge.calls)
            async with chart.asks(anna) as (db, sight):
                shown = await shown_to(db, sight, [hit[0]], [hit])
                [found] = await needed(db, sight.tenant_id, [hit], shown=shown)
            assert found is not None and found.refs() == {company, ticket, order}
            calls.append(chart.bridge.calls[before:])
            assert await _may_know(chart, anna, (watching, one, event))
    assert [len(some) for some in calls[:2]] == [len(some) for some in calls[2:]]
    await chart.opens(company, ticket)
    await chart.forget()
    assert not await _may_know(chart, anna, (watching, on[0], event))


async def _asks(
    chart: Chart, who: uuid.UUID, on: WatchOn, events: list[uuid.UUID]
) -> tuple[int, int, int, list[Needed | None]]:
    """All that whoever tells of these hits asks: how many statements, and questions to the
    systems; how many of the hits may be told; and what was needed."""
    await chart.forget()
    before = len(chart.bridge.calls)
    hits = [(on, event) for event in events]
    async with chart.asks(who) as (db, sight):
        with statements() as sent:
            shown = await shown_to(db, sight, [on], hits)
            asked = await needed(db, sight.tenant_id, hits, shown=shown)
            seen = await visible_refs(
                db, sight, {id_ for one in asked if one for id_ in one.refs()}
            )
            ids = {id_ for one in asked if one for id_ in one.judged() if id_ in seen}
            things = await judged(db, sight, [seen[id_] for id_ in ids])
            whole = {id_: {one.id for one in things.thing(id_)} for id_ in ids}
        told = [one for one in asked if one and one.holds(seen, lambda a, b: b in whole.get(a, ()))]
    return len(sent), len(chart.bridge.calls) - before, len(told), asked


async def _orders(chart: Chart, company: uuid.UUID, count: int, **fields: Any) -> None:
    row = m.WorldRef
    async with chart.acme.app_session(chart.acme.tenant) as db:
        place = (await db.get_one(row, company)).source_id
        to = await db.get_one(row, company)
        orders = [
            row(
                id=uuid.uuid4(),
                tenant_id=chart.acme.tenant,
                source_id=place,
                record_id=str(uuid.uuid4().int % 10**12),
                name="S",
                changed_there=NOW,
                is_open=True,
                **{"entry": chart.entry("sales"), "entity": ORDER, "kind": "order", **fields},
            )
            for _ in range(count)
        ]
        db.add_all(orders)
        await db.flush()
        db.add_all(
            m.WorldLink(
                tenant_id=chart.acme.tenant,
                from_ref_id=one.id,
                kind="concerns",
                to_entity=to.entity,
                to_record_id=to.record_id,
                to_ref_id=company,
            )
            for one in orders
        )


async def _namesakes(chart: Chart, company: uuid.UUID, count: int) -> None:
    """Hidden ones with its VAT number."""
    async with chart.acme.app_session(chart.acme.tenant) as db:
        place = (await db.get_one(m.WorldRef, company)).source_id
        some = [
            m.WorldRef(
                id=uuid.uuid4(),
                tenant_id=chart.acme.tenant,
                source_id=place,
                entity="res.partner",
                record_id=str(uuid.uuid4().int % 10**12),
                kind="company",
                name="Solar21",
                changed_there=NOW,
                entry=chart.entry("hidden"),
            )
            for _ in range(count)
        ]
        db.add_all(some)
        await db.flush()
        key = {"tenant_id": chart.acme.tenant, "rule": "vat", "value": "DE1"}
        db.add_all(m.WorldKey(ref_id=one.id, **key) for one in some)


@pytest.mark.usefixtures("redis_url")
@pytest.mark.parametrize("own_login", [False, True])
@pytest.mark.parametrize("sees_one", [False, True])
async def test_how_much_is_hidden_changes_no_question(
    watching: Watching, chart: Chart, own_login: bool, sees_one: bool
) -> None:
    """Among what a condition holds by, on the way there and beside the customer: any
    difference in how often is asked would tell of it."""
    company = await chart.ref("Solar21")
    await chart.key(company, "vat", "DE1")
    tickets = [await chart.ref(f"T{n}", TICKET) for n in range(3)]
    for ticket in tickets:
        await chart.link(ticket, company, "concerns")
    hers = [company, *tickets]
    if sees_one:
        # A release shows a whole area: hers is of another one.
        entity = ORDER if own_login else TICKET
        hers.append(await chart.ref("S", entity, kind="order", is_open=True))
        await chart.link(hers[-1], company, "concerns")
    anna = await chart.person("anna", *(() if own_login else ("contacts", "support")))
    if own_login:
        await chart.acme.credential(owner=anna)
    asked: dict[str, Any] = {"link_kind": "order", "link_open": True}
    on = [await watching.on(what, MADE, **asked) for what in (company, "ticket")]
    events = [await watching.happens(ticket, "created") for ticket in tickets]
    await chart.opens(*hers)

    async def counted() -> list[tuple[int, int, int]]:
        found = []
        for one in on:
            watch, _ = await _watch((watching, one, events[0]))
            *counts, needs = await _asks(chart, anna, watch, events)
            assert all(need and len(need.condition or ()) == sees_one for need in needs)
            found.append((counts[0], counts[1], counts[2]))
        return found

    first = await counted()
    for _, questions, told in first:
        assert (questions > 0) is own_login and told == 3 * sees_one
    projects = {"entity": "project.task", "kind": "project"}
    for where in ("witness", "way", "number"):
        there = 0
        for many in (1, 6, 301, 3000):
            if where == "witness":
                await _orders(chart, company, many - there)
            elif where == "way":
                await _orders(chart, tickets[0], many - there, **projects)
                await _orders(chart, company, many - there, **projects)
            else:
                await _namesakes(chart, company, many - there)
            there = many
            assert await counted() == first, (where, many)


@pytest.mark.parametrize("own_login", [False, True])
@pytest.mark.usefixtures("redis_url")
async def test_a_hidden_one_is_looked_for_as_one_that_is_gone(
    watching: Watching, chart: Chart, own_login: bool
) -> None:
    company, ticket = await chart.ref("Solar21"), await chart.ref("T1", TICKET)
    await chart.link(ticket, company, "concerns")
    anna = await chart.person("anna", *(() if own_login else ("support",)))
    if own_login:
        await chart.acme.credential(owner=anna)
    await chart.opens(ticket)
    asked: dict[str, Any] = {"link_kind": "order", "link_open": True}
    watch = await watching.on(company, MADE, **asked)
    event = await watching.happens(ticket, "created")
    on, _ = await _watch((watching, watch, event))
    hidden = (await _asks(chart, anna, on, [event]))[:3]
    async with chart.acme.app_session(watching.tenant) as db:
        await db.delete(await db.get_one(m.WorldRef, company))
    assert (await _asks(chart, anna, on, [event]))[:3] == hidden


@pytest.mark.usefixtures("redis_url")
async def test_what_was_said_of_a_hidden_one_changes_no_question(
    watching: Watching, chart: Chart
) -> None:
    """Somebody called it the same as the customer, which has no key to look for."""
    company, ticket = await chart.ref("Solar21"), await chart.ref("T1", TICKET)
    await chart.link(ticket, company, "concerns")
    on = await watching.on(company, MADE)
    event = await watching.happens(ticket, "created")
    anna = await chart.person("anna", "contacts", "support")
    watch, _ = await _watch((watching, on, event))
    before = (await _asks(chart, anna, watch, [event]))[:3]
    await chart.said(company, await chart.ref("Solar 21", entry=chart.entry("hidden")))
    assert (await _asks(chart, anna, watch, [event]))[:3] == before


async def test_hits_of_one_thing_share_what_is_looked_up(
    watching: Watching, chart: Chart, monkeypatch: pytest.MonkeyPatch
) -> None:
    """3,000 open orders and 200 hits: once and not for each, and no more than are used."""
    company = await chart.ref("Solar21")
    tickets = [await chart.ref(f"T{n}", TICKET) for n in range(200)]
    for ticket in tickets:
        await chart.link(ticket, company, "concerns")
    await _orders(chart, company, 3000)
    asked: dict[str, Any] = {"link_kind": "order", "link_open": True}
    on = [await watching.on(what, MADE, **asked) for what in (company, "ticket")]
    events = [await watching.happens(ticket, "created") for ticket in tickets]
    anna = await chart.person("anna", *ALL)
    loaded, real = list[int](), around._linked

    async def noted(*args: Any) -> Any:
        found = await real(*args)
        loaded.extend(len(some) for some in found.values())
        return found

    monkeypatch.setattr(around, "_linked", noted)
    for one in on:
        watch, _ = await _watch((watching, one, events[0]))
        few = await _asks(chart, anna, watch, events[:1])
        many = await _asks(chart, anna, watch, events)
        assert few[2] == 1 and many[2] == 200
        assert many[0] == few[0]
        assert all(need and len(need.condition or ()) <= around.MOST_WAYS for need in many[3])
        # The customer, 200 tickets and the same orders for all of them.
        assert len({id_ for need in many[3] if need for id_ in need.refs()}) <= 301
    of_thing = await _asks(chart, anna, (await _watch((watching, on[0], events[0])))[0], events)
    assert len({id(need.condition) for need in of_thing[3] if need}) == 1
    # The database hands over no more, and that hangs on nothing hidden.
    assert max(loaded) <= around.MOST_WAYS + 2 * around._MOST_LINKS


@pytest.mark.usefixtures("redis_url")
@pytest.mark.parametrize("own_login", [False, True])
@pytest.mark.parametrize("condition", [False, True])
@pytest.mark.parametrize("what", ["thing", "list"])
async def test_a_hidden_event_asks_no_more_than_none(
    watching: Watching, chart: Chart, own_login: bool, condition: bool, what: str
) -> None:
    """Whoever is told nothing cannot find out by the time that something hidden happened:
    to a record they do not see, or by what the event itself was made from. Nor do hidden
    ones beside one they are told of change anything."""
    company, ticket = await chart.ref("Solar21"), await chart.ref("T1", TICKET)
    order = await chart.ref("S1", ORDER, is_open=True)
    hidden = [await chart.ref(f"H{n}", TICKET, entry=chart.entry("hidden")) for n in range(3)]
    # One of them hangs on a project they see, which leads further.
    project = await chart.ref("P", "project.task", kind="project")
    await chart.link(hidden[0], project, "concerns")
    for one in (ticket, order, *hidden):
        await chart.link(one, company, "concerns")
    areas = () if own_login else (*ALL, "projects")
    anna = await chart.person("anna", *areas)
    if own_login:
        await chart.acme.credential(owner=anna)
    await chart.opens(company, ticket, order, project)
    asked: dict[str, Any] = {"link_kind": "order", "link_open": True} if condition else {}
    on = await watching.on(company if what == "thing" else "ticket", MADE, **asked)
    by_record = [await watching.happens(one, "created") for one in hidden]
    by_rights = [
        await watching.happens(ticket, "created", read=[chart.entry("accounting")])
        for _ in range(2)
    ]
    seen = await watching.happens(ticket, "created")
    watch, _ = await _watch((watching, on, seen))

    async def asks(*events: uuid.UUID) -> tuple[int, int, int]:
        await chart.forget()
        before = len(chart.bridge.calls)
        async with chart.asks(anna) as (db, sight):
            with statements() as sent:
                told = await may_know(db, sight, [watch], [(watch, one) for one in events])
        told_of = sum(isinstance(one, SeenRef) for one in told)
        return len(sent), len(chart.bridge.calls) - before, told_of

    nothing = await asks()
    assert nothing[2] == 0
    for some in (by_record[:1], by_record, by_rights[:1], by_rights, [*by_record, *by_rights]):
        assert await asks(*some) == nothing
    one = await asks(seen)
    assert one[2] == 1
    assert await asks(seen, *by_record, *by_rights) == one


@pytest.mark.parametrize("first", ["watched", "other"])
async def test_one_told_apart_takes_no_place(watching: Watching, chart: Chart, first: str) -> None:
    """Two companies with one VAT number, and somebody said they are not the same. The many
    orders of the other one say nothing of this one, nor do they hide its own."""
    await chart.on("desk")
    low, high = sorted(uuid.uuid4() for _ in range(2))
    mine, theirs = (low, high) if first == "watched" else (high, low)
    here = await chart.ref("Solar21", id=mine)
    other = await chart.ref("Solar21", id=theirs, system="desk")
    for one in (here, other):
        await chart.key(one, "vat", "DE1")
    await chart.said(here, other, "different")
    await _orders(chart, other, 150, entry=chart.entry("all", "desk"))
    order, ticket = await chart.ref("S1", ORDER, is_open=True), await chart.ref("T1", TICKET)
    for one in (order, ticket):
        await chart.link(one, here, "concerns")
    asked: dict[str, Any] = {"link_kind": "order", "link_open": True}
    on = [await watching.on(what, MADE, **asked) for what in (here, "ticket")]
    event = await watching.happens(ticket, "created")
    anna = await chart.person("anna", *ALL, desk=True)
    assert ticket in await _on_page(chart, anna, here)
    for one in on:
        assert await _may_know(chart, anna, (watching, one, event))
    # Without its own they are none of its.
    await watching.change(order, is_open=False)
    for one in on:
        assert not await _may_know(chart, anna, (watching, one, event))


async def test_those_told_apart_leave_room_for_one_that_is_the_same(
    watching: Watching, chart: Chart
) -> None:
    """That two are told apart comes out only when all is judged: before that both may be."""
    for system in ("desk", "shop"):
        await chart.on(system)
    here = await chart.ref("Solar21")
    ids = sorted(uuid.uuid4() for _ in range(2))
    other = await chart.ref("Solar21", id=ids[0], system="desk")
    same = await chart.ref("Solar 21", id=ids[1], system="shop")
    for one in (here, other):
        await chart.key(one, "vat", "DE1")
    await chart.said(here, other, "different")
    await chart.said(here, same)
    await _orders(chart, other, 150, entry=chart.entry("all", "desk"))
    order = await chart.ref("S1", ORDER, is_open=True, system="shop")
    ticket = await chart.ref("T1", TICKET)
    await chart.link(order, same, "concerns")
    await chart.link(ticket, here, "concerns")
    on = [
        await watching.on(what, MADE, link_kind="order", link_open=True)
        for what in (here, "ticket")
    ]
    event = await watching.happens(ticket, "created")
    team = await chart.acme.team("Everything")
    await chart.acme.release(team, "odoo", ALL)
    for system in ("desk", "shop"):
        await chart.acme.release(team, system, {"all"})
    everybody = await chart.acme.person("every@acme.test", team)
    for one in on:
        assert await _may_know(chart, everybody, (watching, one, event))


async def _customers(
    watching: Watching, chart: Chart, count: int, orders: int
) -> tuple[uuid.UUID, WatchOn, list[tuple[WatchOn, uuid.UUID]]]:
    """A seller whose own login shows all: customers with so many open orders each, and a hit
    for a ticket of each on the list of those with one."""
    anna = await chart.person("anna")
    await chart.acme.credential(owner=anna)
    events = []
    for n in range(count):
        company, ticket = await chart.ref(f"Firm {n}"), await chart.ref(f"T{n}", TICKET)
        await chart.link(ticket, company, "concerns")
        await _orders(chart, company, orders)
        events.append(await watching.happens(ticket, "created"))
    async with chart.acme.app_session(watching.tenant) as db:
        await chart.opens(*(await db.scalars(select(m.WorldRef.id))).all())
    on = await watching.on("ticket", MADE, link_kind="order", link_open=True)
    watch, _ = await _watch((watching, on, events[0]))
    return anna, watch, [(watch, one) for one in events]


@pytest.mark.usefixtures("redis_url")
@pytest.mark.parametrize("orders", [1, 3, 10])
async def test_many_customers_take_no_room_from_each_other(
    watching: Watching, chart: Chart, orders: int
) -> None:
    anna, watch, hits = await _customers(watching, chart, 60, orders)
    await chart.forget()
    async with chart.asks(anna) as (db, sight):
        told = await may_know(db, sight, [watch], hits)
        assert not sight.silent
    assert sum(isinstance(one, SeenRef) for one in told) == 60


@pytest.mark.usefixtures("redis_url")
async def test_what_was_not_read_to_the_end_is_said(
    watching: Watching, chart: Chart, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Then nobody knows whether a hit that does not hold would, if there had been more."""
    anna, watch, hits = await _customers(watching, chart, 3, 50)
    for most, is_cut in ((100, True), (200, False)):
        monkeypatch.setattr(rights, "_MOST_NAMING", most)
        await chart.forget()
        async with chart.asks(anna) as (db, sight):
            assert (await shown_to(db, sight, [watch], hits)).is_cut is is_cut


@pytest.mark.usefixtures("redis_url")
async def test_a_slow_system_can_answer(watching: Watching, chart: Chart) -> None:
    """Read by two connections, half a second for a call."""
    await chart.on("second", of="odoo")
    anna, watch, hits = await _customers(watching, chart, 1, 1)
    chart.bridge.pace = Pace(call_s=0.5)
    await chart.forget()
    async with chart.asks(anna) as (db, sight):
        [told] = await may_know(db, sight, [watch], hits)
        assert len(sight.own) == 2
        assert not sight.silent
    assert isinstance(told, SeenRef)


@pytest.mark.usefixtures("redis_url")
@pytest.mark.parametrize("hides", [False, True])
@pytest.mark.parametrize("what", ["thing", "list"])
async def test_an_unrelated_system_that_is_dead_leaves_no_doubt(
    watching: Watching, chart: Chart, monkeypatch: pytest.MonkeyPatch, what: str, hides: bool
) -> None:
    """It has nothing the watch is about, so it is not even asked, whatever there is that
    they do not see. One that has is asked, and its silence leaves the answer open."""
    await chart.on("desk")
    company, ticket = await chart.ref("Solar21"), await chart.ref("T1", TICKET)
    await chart.link(ticket, company, "concerns")
    anna = await chart.person("anna")
    await chart.acme.credential(owner=anna)
    login = await chart.acme.credential(owner=anna)
    await chart.acme.change(m.Credential, login, credential_type="desk_login")
    order = await chart.ref("S1", ORDER, is_open=True)
    await chart.link(order, company, "concerns")
    if hides:
        there = await chart.ref("Solar21", system="desk")
        await chart.said(company, there)
        await chart.opens(company, ticket)
    else:
        await chart.opens(company, ticket, order)
    on = await watching.on(
        company if what == "thing" else "ticket", MADE, link_kind="order", link_open=True
    )
    watch, event = await _watch((watching, on, await watching.happens(ticket, "created")))
    dead, real, tried = chart.connections["desk"], mcp_pool.call, list[uuid.UUID]()

    async def call(connection_id: uuid.UUID, **asked: Any) -> str:
        if connection_id == dead:
            tried.append(connection_id)
            raise ConnectionError
        return await real(connection_id, **asked)

    monkeypatch.setattr(mcp_pool, "call", call)
    desk = chart.sources["desk"]
    for kinds, is_related in ((("account.move",), False), (("sale.order",), True)):
        await chart.forget()
        tried.clear()
        async with chart.asks(anna) as (db, sight):
            own = {**sight.own, desk: replace(sight.own[desk], kinds=kinds)}
            shown = await shown_to(db, replace(sight, own=own), [watch], [(watch, event)])
            [asked] = await needed(db, sight.tenant_id, [(watch, event)], shown=shown)
            assert asked is not None
            seen = await visible_refs(db, shown.sight, asked.refs())
            things = await judged(db, shown.sight, [seen[id_] for id_ in seen])
            whole = {id_: {one.id for one in things.thing(id_)} for id_ in seen}
            assert asked.holds(seen, lambda a, b, of=whole: b in of.get(a, ())) is not hides
            assert shown.is_unsure_of(watch) is is_related
            assert (sight.silent != frozenset(), bool(tried)) == (is_related, is_related)
        # Another watch in the same question that has nothing to do with it.
        assert not shown.is_unsure_of(
            WatchOn("list", (("ticket", "created"),), watch.since, list_kind="ticket")
        )


@pytest.mark.usefixtures("redis_url")
@pytest.mark.parametrize("is_dead", [False, True])
async def test_a_system_that_only_joins_is_asked(
    watching: Watching, chart: Chart, monkeypatch: pytest.MonkeyPatch, is_dead: bool
) -> None:
    """The order they watch is seen by a release, and is one with that of the ticket only
    by one in a system that has nothing but orders and that their own login reads."""
    for system in ("desk", "shop"):
        await chart.on(system)
    here = await chart.ref("S1", ORDER)
    between = await chart.ref("S 1", ORDER, system="shop")
    there = await chart.ref("S-1", ORDER, system="desk")
    ticket = await chart.ref("T1", TICKET, system="desk")
    await chart.said(here, between)
    await chart.said(between, there)
    await chart.link(ticket, there, "concerns")
    anna = await chart.person("anna", "sales", desk=True)
    login = await chart.acme.credential(owner=anna)
    await chart.acme.change(m.Credential, login, credential_type="shop_login")
    await chart.opens(between)
    on = await watching.on(here, MADE)
    watch, event = await _watch((watching, on, await watching.happens(ticket, "created")))
    if is_dead:

        async def dead(*_: Any, **__: Any) -> str:
            raise ConnectionError

        monkeypatch.setattr(mcp_pool, "call", dead)
    await chart.forget()
    async with chart.asks(anna) as (db, sight):
        shop = chart.sources["shop"]
        assert sight.own.keys() == {shop}
        own = {shop: replace(sight.own[shop], kinds=(ORDER,))}
        shown = await shown_to(db, replace(sight, own=own), [watch], [(watch, event)])
        [asked] = await needed(db, sight.tenant_id, [(watch, event)], shown=shown)
        assert asked is not None
        seen = await visible_refs(db, shown.sight, asked.refs())
        things = await judged(db, shown.sight, [*seen.values()])
        whole = {id_: {one.id for one in things.thing(id_)} for id_ in seen}
        told = asked.holds(seen, lambda a, b: b in whole.get(a, ()))
        assert (told, shown.is_unsure_of(watch)) == (not is_dead, is_dead)

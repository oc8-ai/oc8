"""What has to be asked before a hit is told: everything it rests on. Each member here lacks
one part of it, and whoever has all is told."""

from __future__ import annotations

import datetime as dt
import uuid
from typing import Any

import pytest
from sqlalchemy import select

from oc8 import models as m
from oc8.db.session import bind_watch_matcher
from oc8.world.read import visible_refs
from oc8.world.sight import SeenRef
from oc8.world.things import judged
from oc8.world.watch.contract import WatchOn
from oc8.world.watch.rights import Needed, needed
from tests.world.chart import Chart
from tests.world.watch.watching import Watching

pytestmark = pytest.mark.asyncio

TICKET, ORDER = "helpdesk.ticket", "sale.order"
MADE, MOVED = "ticket:created", "ticket:status_changed"
ALL = ("contacts", "support", "sales")


async def _needed(watching: Watching, on: uuid.UUID, event: uuid.UUID) -> Needed:
    async with watching.chart.acme.app_session(watching.tenant) as db:
        await bind_watch_matcher(db)
        row = await db.execute(select(m.WorldWatch.__table__).where(m.WorldWatch.id == on))
        watch = WatchOn.parse(row.mappings().one())
    # Without the binding: it reads nothing of what is watched.
    async with watching.chart.acme.app_session(watching.tenant) as db:
        [found] = await needed(db, watching.tenant, [(watch, event)])
    assert found is not None
    return found


async def _may_know(chart: Chart, who: uuid.UUID, asked: Needed) -> bool:
    async with chart.asks(who) as (db, sight):
        seen = await visible_refs(db, sight, asked.refs())
        around = await judged(db, sight, list(seen.values()), by_domain=False)
        return asked.holds(seen, lambda a, b: b in {one.id for one in around.thing(a)})


async def _one_hit(watching: Watching, on: uuid.UUID, ref: uuid.UUID, what: str) -> Needed:
    """It is one: the matcher asks nobody's rights."""
    event = await watching.happens(ref, what)
    assert (on, event) in await watching.told()
    return await _needed(watching, on, event)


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
    late = await _needed(watching, *event)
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
    assert asked.refs() == {company, ticket, order}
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
    asked = await _one_hit(watching, await watching.on(refs[0], MOVED), refs[0], "status_changed")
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
    of_list, of_thing = [await _needed(watching, on, event) for on in (lists, thing)]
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
    asked = await _one_hit(watching, on, company, "status_changed")
    there = _seen(company, entity="res.partner", kind="company")
    for bare in (False, True):
        seen = {company: there, order: _seen(order, entity=ORDER, kind="order", bare=bare)}
        assert asked.holds(seen, _same) is not bare

"""Which watches something that happened fits."""

from __future__ import annotations

import datetime as dt
import logging
from typing import Any, get_args

import pytest
from sqlalchemy import delete

from oc8 import models as m
from oc8.db.session import bind_member
from oc8.world.contract import LinkKind
from tests.world.chart import Chart, ago
from tests.world.watch.watching import Watching

pytestmark = pytest.mark.asyncio

TICKET, ORDER, INVOICE = "helpdesk.ticket", "sale.order", "account.move"
MADE, MOVED = "ticket:created", "ticket:status_changed"


async def test_a_watch_on_a_record(watching: Watching, chart: Chart) -> None:
    ticket, other = await chart.ref("T1", TICKET), await chart.ref("T2", TICKET)
    on = await watching.on(ticket, MOVED)
    await watching.on(ticket, "ticket:closed", MADE)
    moved = await watching.happens(ticket, "status_changed")
    await watching.happens(other, "status_changed")
    # That it was made is none of its own events, whatever the watch says.
    await watching.happens(ticket, "created")
    assert await watching.told() == {(on, moved)}
    assert await watching.told() == set()


async def test_a_watch_on_a_customer_hears_of_what_is_linked(
    watching: Watching, chart: Chart
) -> None:
    company, other = await chart.ref("Solar21"), await chart.ref("Huber")
    mine, theirs = await chart.ref("T1", TICKET), await chart.ref("T2", TICKET)
    named = await chart.ref("P", "project.task")
    further = await chart.ref("A1", INVOICE)
    await chart.link(mine, company, "concerns")
    await chart.link(theirs, other, "concerns")
    await chart.link(company, named, "concerns")
    # Two links away: not on its page either.
    await chart.link(further, mine, "concerns")
    on = await watching.on(company, MADE, MOVED, "task:done", "invoice:paid", "company:created")
    made = await watching.happens(mine, "created")
    done = await watching.happens(named, "done")
    await watching.happens(theirs, "created")
    await watching.happens(further, "paid")
    # Its own, and the one linked: a kind and what happens to it belong together.
    await watching.happens(company, "created")
    await watching.happens(named, "created")
    assert await watching.told() == {(on, made), (on, done)}


async def test_a_part_of_a_thing_is_linked_to_it(watching: Watching, chart: Chart) -> None:
    """A subtask is another record than its task: that it was made is news of that one."""
    task, below = [await chart.ref(name, "project.task") for name in ("P1", "P1.1")]
    await chart.link(below, task, "belongs_to")
    on = await watching.on(task, "task:created")
    made = await watching.happens(below, "created")
    await watching.happens(task, "created")
    assert await watching.told() == {(on, made)}


async def test_a_joined_entry_is_one_thing(watching: Watching, chart: Chart) -> None:
    """Looked up as they are joined when it happens, not when the watch was made."""
    await chart.on("desk")
    here = await chart.ref("Solar21")
    there = await chart.ref("Solar 21 GmbH", system="desk")
    on = await watching.on(here, "company:status_changed", "company:created", MADE)
    ticket = await chart.ref("T1", TICKET, system="desk")
    await chart.link(ticket, there, "concerns")
    await watching.happens(ticket, "created")
    assert await watching.told() == set()
    await chart.join(here, there)
    moved = await watching.happens(there, "status_changed")
    second = await chart.ref("T2", TICKET, system="desk")
    await chart.link(second, there, "concerns")
    made = await watching.happens(second, "created")
    await watching.happens(there, "created")
    assert await watching.told() == {(on, moved), (on, made)}
    # Linked too, it may be another one for whoever does not see what joins them.
    await chart.link(there, here)
    created = await watching.happens(there, "created")
    assert await watching.told() == {(on, created)}


async def test_a_record_read_by_two_connections_is_told_once(
    watching: Watching, chart: Chart
) -> None:
    """At one time or minutes apart. If the first hit was dropped, as the member does not
    see the record by that connection, the other one gets its chance."""
    await chart.on("shop")
    await chart.on("shop2", of="shop")
    async with chart.acme.app_session(chart.acme.tenant) as db:
        a, b = [await db.get_one(m.WorldSource, chart.sources[s]) for s in ("shop", "shop2")]
        b.system_key, b.target = a.system_key, a.target
    refs = [await chart.ref("T", TICKET, system=s, record_id="7") for s in ("shop", "shop2")]
    lists, thing = await watching.on("ticket", MOVED), await watching.on(refs[1], MOVED)
    both = [await watching.happens(ref, "status_changed", origin="same") for ref in refs]
    first = await watching.told()
    assert first in ({(lists, one), (thing, one)} for one in both)
    early = await watching.happens(refs[0], "status_changed", origin="later")
    assert await watching.told() == {(lists, early), (thing, early)}
    async with chart.acme.app_session(chart.acme.tenant) as db:
        await bind_member(db, watching.anna)
        await db.execute(delete(m.WorldWatchHit).where(m.WorldWatchHit.watch_id == thing))
    late = await watching.happens(refs[1], "status_changed", origin="later")
    assert await watching.told() == {(thing, late)}


async def test_a_list(watching: Watching, chart: Chart) -> None:
    ticket, order = await chart.ref("T1", TICKET), await chart.ref("S1", ORDER)
    on = await watching.on("ticket", MADE, MOVED)
    await watching.on("ticket", MADE, ended_at=ago(days=1))
    made = await watching.happens(ticket, "created")
    await watching.happens(ticket, "closed")
    await watching.happens(order, "created")
    # What an agent did is told as the system tells of it.
    await watching.happens(ticket, "agent_changed")
    assert await watching.told() == {(on, made)}


async def test_only_open_ones(watching: Watching, chart: Chart) -> None:
    """Open now, or as it happened: what closes a record is told too, and what happened
    before it was closed."""
    states: list[tuple[bool | None, dict[str, Any]]] = [
        (True, {}),
        (False, {"was_open": True}),
        (False, {}),
        (None, {}),
    ]
    only = await watching.on("invoice", "invoice:paid", open_only=True)
    every = await watching.on("invoice", "invoice:paid")
    paid = []
    for is_open, params in states:
        ref = await chart.ref("A", INVOICE, is_open=is_open)
        paid.append(await watching.happens(ref, "paid", params=params))
    assert await watching.told() == {
        *((every, one) for one in paid),
        *((only, one) for one in paid[:2]),
    }


async def test_nothing_from_before_the_watch(watching: Watching, chart: Chart) -> None:
    """`created` goes by when it was made there: an old record may arrive today. Anything
    else by when it arrived: a system tells of it late after an outage."""
    ticket = await chart.ref("T1", TICKET)
    early = await watching.happens(ticket, "status_changed", at=ago(days=3))
    # In the same look, but it was there before.
    on = await watching.on("ticket", MADE, MOVED, since=ago(days=-1))
    since = await watching.on("ticket", MADE, MOVED, since=ago(days=1))
    await watching.happens(ticket, "created", at=ago(days=2))
    assert await watching.told() == {(since, early)}
    assert not {one for one in await watching.hits() if one[0] == on}


# ------------------------------------------------------------------ the link condition


async def test_a_thing_with_something_open_linked(watching: Watching, chart: Chart) -> None:
    await chart.on("desk")
    company = await chart.ref("Solar21")
    twin = await chart.ref("Solar 21", system="desk")
    await chart.join(company, twin)
    ticket = await chart.ref("T1", TICKET)
    await chart.link(ticket, company, "concerns")
    some = await watching.on(company, MOVED, link_kind="order", link_open=False)
    opened = await watching.on(company, MOVED, link_kind="order", link_open=True)
    await watching.happens(ticket, "status_changed")
    assert await watching.told() == set()
    order = await chart.ref("S1", ORDER, system="desk", is_open=False)
    await chart.link(order, twin, "concerns")
    moved = await watching.happens(ticket, "status_changed")
    assert await watching.told() == {(some, moved)}
    await watching.change(order, is_open=True)
    moved = await watching.happens(ticket, "status_changed")
    assert await watching.told() == {(some, moved), (opened, moved)}


async def test_a_list_looks_one_step_further(watching: Watching, chart: Chart) -> None:
    """A customer with an open order complains: the order hangs on the customer, in the
    system of theirs or another."""
    await chart.on("desk")
    company = await chart.ref("Solar21")
    twin = await chart.ref("Solar 21", system="desk")
    await chart.join(company, twin)
    mine, theirs, bare = [await chart.ref(f"T{n}", TICKET, is_open=True) for n in range(3)]
    other = await chart.ref("Huber")
    await chart.link(mine, company, "concerns")
    await chart.link(theirs, other, "concerns")
    order = await chart.ref("S1", ORDER, system="desk", is_open=True)
    await chart.link(order, twin, "concerns")
    direct = await chart.ref("S2", ORDER, is_open=True)
    await chart.link(direct, bare, "concerns")
    # By way of an order nothing is looked for.
    task = await chart.ref("P1", "project.task", is_open=True)
    await chart.link(task, direct, "concerns")
    on = await watching.on("ticket", MADE, link_kind="order", link_open=True)
    await watching.on("ticket", MADE, link_kind="task", link_open=True)
    made = [await watching.happens(ref, "created") for ref in (mine, theirs, bare)]
    assert await watching.told() == {(on, made[0]), (on, made[2])}


@pytest.mark.parametrize("kind", ["person", "project"])
async def test_the_step_between_may_be(watching: Watching, chart: Chart, kind: str) -> None:
    between, ticket = await chart.ref("B", kind=kind), await chart.ref("T1", TICKET)
    order = await chart.ref("S1", ORDER, is_open=True)
    for one in (ticket, order):
        await chart.link(one, between, "concerns")
    on = await watching.on("ticket", MADE, link_kind="order", link_open=True)
    made = await watching.happens(ticket, "created")
    assert await watching.told() == {(on, made)}


async def test_its_own_links_take_no_place_from_others(watching: Watching, chart: Chart) -> None:
    """It hangs on the customer in every way there is, and one other ticket in one."""
    company, mine = await chart.ref("Solar21"), await chart.ref("T1", TICKET)
    for kind in get_args(LinkKind):
        await chart.link(mine, company, kind)
        await chart.link(company, mine, kind)
    other = await chart.ref("T2", TICKET)
    await chart.link(other, company, "concerns")
    on = [
        await watching.on(what, MADE, link_kind="ticket", link_open=False)
        for what in ("ticket", company)
    ]
    made = await watching.happens(mine, "created")
    assert await watching.told() == {(one, made) for one in on}


async def test_a_record_is_not_linked_to_itself(watching: Watching, chart: Chart) -> None:
    """A second open ticket of the customer, not the one that was just made; and of a
    customer another company, not itself."""
    company = await chart.ref("Solar21")
    first = await chart.ref("T1", TICKET, is_open=True)
    await chart.link(first, company, "concerns")
    # By more than one link.
    await chart.link(first, company, "belongs_to")
    on = await watching.on("ticket", MADE, link_kind="ticket", link_open=True)
    # On the customer it is no other than on the list.
    of_thing = await watching.on(company, MADE, link_kind="ticket", link_open=True)
    itself = await watching.on("ticket", MADE, link_kind="company", link_open=False)
    alone = await watching.happens(first, "created")
    assert await watching.told() == {(itself, alone)}
    second = await chart.ref("T2", TICKET, is_open=True)
    await chart.link(second, company, "concerns")
    made = await watching.happens(second, "created")
    assert await watching.told() == {(itself, made), (on, made), (of_thing, made)}
    # One that is linked itself, not only by way of another.
    third = await chart.ref("T3", TICKET, is_open=True)
    person = await chart.ref("Ina", kind="person")
    await chart.link(third, person, "concerns")
    people = await watching.on("ticket", MADE, link_kind="person", link_open=False)
    made = await watching.happens(third, "created")
    assert await watching.told() == {(people, made)}


# ------------------------------------------------------------------- what starts agents


async def test_a_watch_that_starts_an_agent(watching: Watching, chart: Chart) -> None:
    company, ticket = await chart.ref("Solar21"), await chart.ref("T1", TICKET, is_open=True)
    await chart.link(ticket, company, "concerns")
    order = await chart.ref("S1", ORDER, is_open=True)
    await chart.link(order, company, "concerns")
    asked: dict[str, Any] = {"link_kind": "order", "link_open": True}
    on = [
        await watching.on(company, MADE, by_agent=True, **asked),
        await watching.on("ticket", MADE, by_agent=True, open_only=True, **asked),
        await watching.on("ticket", MADE),
    ]
    await watching.on("ticket", MADE, by_agent=True, enabled=False)
    await watching.on("ticket", MADE, by_agent=True, ends_at=ago(hours=1))
    # By the clock of the database, which `ago` is behind when many tests ran before.
    later = dt.datetime.now(dt.UTC) + dt.timedelta(hours=1)
    on.append(await watching.on("ticket", MADE, by_agent=True, ends_at=later))
    await watching.on("ticket", MOVED, by_agent=True)
    await watching.on(company, MADE, by_agent=True, link_kind="task", link_open=True)
    made = await watching.happens(ticket, "created")
    assert await watching.told() == {(one, made) for one in on}


async def test_one_that_cannot_be_read_holds_up_no_other(
    watching: Watching, chart: Chart, caplog: pytest.LogCaptureFixture
) -> None:
    ticket = await chart.ref("T1", TICKET)
    await watching.on("ticket", MADE, "GEHEIM:gone")
    await watching.on("ticket", MADE, "GEHEIM:gone", by_agent=True)
    on = await watching.on("ticket", MADE)
    with caplog.at_level(logging.DEBUG, "oc8"):
        for _ in range(2):
            made = await watching.happens(ticket, "created")
            assert await watching.told() == {(on, made)}
    assert "GEHEIM" not in caplog.text and str(on) not in caplog.text
    # Each once, not with every look.
    assert caplog.text.count("cannot be read") == 2


async def test_one_whose_creator_is_gone_starts_nothing(watching: Watching, chart: Chart) -> None:
    ticket = await chart.ref("T1", TICKET)
    await watching.on("ticket", MADE, by_agent=True, nobodys=True)
    await watching.on(ticket, MOVED, by_agent=True, nobodys=True)
    on = await watching.on(ticket, MOVED, by_agent=True)
    await watching.happens(ticket, "created")
    moved = await watching.happens(ticket, "status_changed")
    assert await watching.told() == {(on, moved)}


async def test_everybody_has_their_own(watching: Watching, chart: Chart) -> None:
    ben = await watching.member()
    ticket = await chart.ref("T1", TICKET)
    on = [await watching.on(ticket, MOVED), await watching.on(ticket, MOVED, member=ben)]
    moved = await watching.happens(ticket, "status_changed")
    assert await watching.told() == {(one, moved) for one in on}

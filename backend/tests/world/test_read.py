"""What the map answers, and what it never tells of the rest."""

from __future__ import annotations

import ast
import asyncio
import datetime as dt
import re
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import replace
from difflib import unified_diff
from itertools import pairwise
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import delete, select, update
from sqlalchemy import event as sa_event
from sqlalchemy.engine import Engine

import oc8
from oc8 import models as m
from oc8.data_rights.asker import AUTOMATIC, OUTSIDE
from oc8.data_rights.touched import COLLEAGUES, OUTSIDE_WORDS, entries_of, note_areas, system_key
from oc8.world import joins, read
from oc8.world import sight as sight_module
from oc8.world import things as things_module
from oc8.world.read import Line, Thing, changes, path, search, suggestions, view, visible_refs
from oc8.world.sync import INTERVAL
from oc8.world.things import maybe_alike
from tests.connections.helpers import api, headers
from tests.data_rights.rights import ALL_ODOO
from tests.world.chart import ENTITIES, NOW, Chart, ago
from tests.world.hard_cases import VAT
from tests.world.source import ADMIN
from tests.world.source import _found as _found_there

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("redis_url")]

URL = "/api/v1/world"


async def _thing(chart: Chart, who: uuid.UUID, ref: uuid.UUID) -> Thing:
    async with chart.asks(who) as (db, sight):
        thing = await view(db, sight, ref)
    assert thing is not None
    return thing


async def _found(chart: Chart, who: Any, text: str, **asked: Any) -> list[str]:
    async with chart.asks(who) as (db, sight):
        return [hit.record.name for hit in (await search(db, sight, text, **asked)).hits]


async def _way(chart: Chart, who: uuid.UUID, a: uuid.UUID, b: uuid.UUID) -> list[str] | None:
    async with chart.asks(who) as (db, sight):
        found = await path(db, sight, a, b)
    return None if found is None else [step.record.name for step in found.steps]


async def _history(chart: Chart, who: Any, **asked: Any) -> list[Line]:
    async with chart.asks(who, asked.pop("agent", None)) as (db, sight):
        return (await changes(db, sight, ago(days=30), **asked)).lines


def _links(thing: Thing) -> set[str]:
    return {link.record.name for link in thing.links}


# ------------------------------------------------------------------------- a thing


async def test_two_people_see_two_things_of_one_customer(chart: Chart) -> None:
    await chart.on("desk")
    here = await chart.ref("Solar21")
    there = await chart.ref("Solar 21 GmbH", system="desk", facts={"city": "Bonn"})
    await chart.join(here, there)
    invoice = await chart.ref("INV1", "account.move", roles=["customer"])
    await chart.link(invoice, here)
    anna = await chart.person("anna", "contacts", "accounting")
    ben = await chart.person("ben", "contacts", desk=True)
    hers, his = await _thing(chart, anna, here), await _thing(chart, ben, here)
    assert ([r.name for r in hers.records], _links(hers), hers.roles) == (
        ["Solar21"],
        {"INV1"},
        ["customer"],
    )
    assert ([r.name for r in his.records], _links(his), his.roles) == (
        ["Solar21", "Solar 21 GmbH"],
        set(),
        [],
    )
    assert [fact.value for fact in his.records[1].facts] == ["Bonn"]
    # Seen from the other record it is the same thing under another address.
    other = await _thing(chart, ben, there)
    assert (other.ref_id, other.name) == (there, "Solar 21 GmbH")
    assert {r.ref_id for r in other.records} == {here, there}
    async with chart.asks(anna) as (db, sight):
        assert await view(db, sight, there) is None


async def test_what_only_a_hidden_record_connects_is_not_connected(chart: Chart) -> None:
    """Two visible records, each the same as a third one that is hidden."""
    await chart.on("desk")
    await chart.on("shop")
    a = await chart.ref("Solar21")
    b = await chart.ref("Solar21 Shop", system="shop")
    hidden = await chart.ref("Secret", system="desk")
    await chart.join(a, hidden)
    await chart.join(hidden, b)
    group = min(a, b, hidden)
    for ref in (a, b, hidden):
        await chart.acme.change(m.WorldRef, ref, group_id=group)
    team = await chart.acme.team("Sales")
    await chart.acme.release(team, "odoo", {"contacts"})
    await chart.acme.release(team, "shop", {"all"})
    anna = await chart.acme.person("anna@acme.test", team)
    before = await _thing(chart, anna, a)
    assert [r.name for r in before.records] == ["Solar21"]
    assert str(hidden) not in repr(before)
    assert await _found(chart, anna, "solar21") == ["Solar21", "Solar21 Shop"]
    assert await _way(chart, anna, a, b) is None
    # With the third one visible it is one thing.
    await chart.acme.release(team, "desk", {"all"})
    assert len((await _thing(chart, anna, a)).records) == 3
    assert await _found(chart, anna, "solar21") == ["Solar21"]


async def test_what_the_login_does_not_show_is_in_no_part_of_a_thing(chart: Chart) -> None:
    await chart.on("desk")
    firm = await chart.ref("Solar21", system="desk")
    same = await chart.ref("Solar21 there")
    order = await chart.ref("S1", "sale.order", roles=["customer"])
    apart = await chart.ref("Solar Nord")
    await chart.join(firm, same)
    await chart.link(order, same)
    await chart.event(order, "confirmed")
    async with chart.acme.app_session(chart.acme.tenant) as db:
        actor = (await chart.acme.actor(chart.acme.admin)).principal
        await joins.correct(db, actor=actor, a=firm, b=apart, verdict="different")
        # What the correction worked out anew is not what is asked here.
        await db.execute(delete(m.WorldJoin))
    await chart.join(firm, same)
    anna = await chart.person("anna", desk=True)
    login = await chart.acme.credential(owner=anna)
    await chart.opens()
    nothing = await _thing(chart, anna, firm)
    assert [r.name for r in nothing.records] == ["Solar21"]
    assert nothing.links == nothing.roles == nothing.history == nothing.corrections == []
    await chart.opens(same, order, apart)
    await chart.acme.change(m.Credential, login, name="Again")
    thing = await _thing(chart, anna, firm)
    assert [r.name for r in thing.records] == ["Solar21", "Solar21 there"]
    assert (_links(thing), thing.roles) == ({"S1"}, ["customer"])
    assert [line.what for line in thing.history] == ["confirmed"]
    assert [one.other.name for one in thing.corrections] == ["Solar Nord"]


async def test_a_record_two_connections_read_is_one_thing(chart: Chart) -> None:
    acme = chart.acme
    await chart.on("desk")
    # A second connection of the same system, which leads to the same place.
    await chart.on("desk2", of="desk")
    one = await chart.ref("Solar21", system="desk", record_id="7")
    two = await chart.ref("Solar21", system="desk2", record_id="7")
    await chart.ref("Solar21 other", system="desk2", record_id="8")
    for ref in (one, two):
        await chart.event(ref, "created", ago(days=2), origin="res.partner:7:created")
    order = await chart.ref("S1", system="desk")
    await chart.link(order, one)
    await chart.link(order, two, "concerns")
    anna = await chart.person("anna", desk=True)
    assert await _found(chart, anna, "solar21") == ["Solar21", "Solar21 other"]
    thing = await _thing(chart, anna, one)
    assert len(thing.records) == 2 and _links(thing) == {"S1"}
    assert [line.what for line in thing.history] == ["created"]
    assert await _linked_to(chart, anna, order) == ["Solar21"]
    # Each is judged on its own: here the second is of an area she does not have.
    await acme.change(m.WorldRef, two, entry=f"{chart.keys['desk']}:other")
    assert [r.ref_id for r in (await _thing(chart, anna, one)).records] == [one]


@contextmanager
def statements() -> Iterator[list[str]]:
    """Every statement that is sent meanwhile."""
    made: list[str] = []

    def sent(_conn: Any, _cursor: Any, statement: str, *_: Any) -> None:
        made.append(statement)

    sa_event.listen(Engine, "before_cursor_execute", sent)
    try:
        yield made
    finally:
        sa_event.remove(Engine, "before_cursor_execute", sent)


async def _linked_to(chart: Chart, who: uuid.UUID, ref: uuid.UUID) -> list[str]:
    return [link.record.name for link in (await _thing(chart, who, ref)).links]


async def test_a_hidden_record_changes_nothing_at_all(chart: Chart) -> None:
    """Counts, order, "more", links, history, ways: the answers before and after are
    equal, whatever the hidden record is called and joined to."""
    firm = await chart.ref("Solar21")
    other = await chart.ref("Solar Nord")
    for n in range(read.MOST_LINKED):
        order = await chart.ref(f"S{n:02}", "sale.order", is_open=n % 2 == 0)
        await chart.link(order, firm)
        await chart.event(order, "created", ago(days=n + 1))
    anna = await chart.person("anna", "contacts", "sales")

    async def everything() -> Any:
        async with chart.asks(anna) as (db, sight):
            return (
                await search(db, sight, "solar", limit=2),
                await search(db, sight, "s", limit=5),
                await view(db, sight, firm),
                await path(db, sight, firm, other),
                await changes(db, sight, ago(days=60), limit=read.MOST_LINKED),
                (await suggestions(db, sight)).pairs,
            )

    before = await everything()
    assert before[3] is None and not before[2].more_of and not before[4].more
    await chart.on("desk")
    for system, entity in (("desk", "res.partner"), ("odoo", "account.move")):
        hidden = await chart.ref("Solar", entity, system=system, roles=["supplier"], is_open=True)
        await chart.link(hidden, firm)
        await chart.link(hidden, other)
        await chart.link(firm, hidden)
        await chart.join(hidden, firm, "likely" if system == "odoo" else "sure")
        await chart.event(hidden, "paid", ago(minutes=1))
    assert await everything() == before


async def test_a_thing_says_when_there_is_more_of_what_is_visible(chart: Chart) -> None:
    firm = await chart.ref("Solar21")
    for n in range(read.MOST_LINKED + 1):
        await chart.link(await chart.ref(f"S{n:02}", "sale.order", is_open=n == 0), firm)
    for n in range(3):
        await chart.link(await chart.ref(f"INV{n}", "account.move"), firm)
    anna = await chart.person("anna", *ALL_ODOO)
    thing = await _thing(chart, anna, firm)
    assert thing.more_of == ["order"]
    assert len(thing.links) == read.MOST_LINKED + 3
    assert "S00" in _links(thing)  # the open one is not among those left out


async def test_a_link_to_something_hidden_leaves_no_trace(chart: Chart) -> None:
    firm = await chart.ref("Solar21")
    invoice = await chart.ref("INV1", "account.move")
    await chart.link(invoice, firm)
    anna = await chart.person("anna", "accounting")
    alone = await _thing(chart, anna, invoice)
    async with chart.acme.app_session(chart.acme.tenant) as db:
        await db.execute(delete(m.WorldLink))
    assert await _thing(chart, anna, invoice) == alone


async def test_a_thing_carries_no_id_of_the_inside(chart: Chart) -> None:
    firm = await chart.ref("Solar21", group_id=uuid.uuid4())
    anna = await chart.person("anna", "contacts")
    agent, task = str(uuid.uuid4()), str(uuid.uuid4())
    await chart.event(firm, "task_done", params={"agent_id": agent, "task_id": task})
    # `made_from` is for the mark of a run and sent to nobody.
    thing = repr(replace(await _thing(chart, anna, firm), made_from=frozenset()))
    async with chart.acme.app_session(chart.acme.tenant) as db:
        ref = await db.get_one(m.WorldRef, firm)
    for inside in (str(ref.group_id), agent, task, ref.entry, str(ref.source_id)):
        assert inside not in thing


# ------------------------------------------------------------------------ searching


async def test_it_finds_by_name_part_and_key(chart: Chart) -> None:
    firm = await chart.ref("Solar21 GmbH")
    anna_m = await chart.ref("Anna Meier", kind="person")
    await chart.ref("100% Öko_Strom")
    await chart.key(firm, "vat", VAT)
    await chart.key(firm, "domain", "solar21.de")
    await chart.key(anna_m, "mail", "a.meier@solar21.de")
    who = await chart.person("anna", "contacts")
    for text in ("solar21", "SOLAR", "lar21", "gmbh solar", VAT.lower(), "www.solar21.de"):
        assert await _found(chart, who, text) == ["Solar21 GmbH"], text
    assert await _found(chart, who, " A.Meier@Solar21.de ") == ["Anna Meier"]
    assert await _found(chart, who, "öko") == ["100% Öko_Strom"]
    # What a pattern means elsewhere is only a character here.
    assert await _found(chart, who, "%") == await _found(chart, who, "_") == ["100% Öko_Strom"]
    assert await _found(chart, who, "  ") == await _found(chart, who, "nobody") == []
    assert await _found(chart, who, "e", kinds=["person"]) == ["Anna Meier"]


async def test_a_key_finds_nothing_of_a_hidden_record(chart: Chart) -> None:
    firm = await chart.ref("Solar21")
    await chart.key(firm, "vat", VAT)
    assert await _found(chart, await chart.person("ben", "sales"), VAT) == []


async def test_the_best_comes_first_and_more_is_said(chart: Chart) -> None:
    for name in ("Big Solar", "Solar Nord", "Ultrasolar", "Solar"):
        await chart.ref(name)
    anna = await chart.person("anna", "contacts")
    order = ["Solar", "Solar Nord", "Big Solar", "Ultrasolar"]
    assert await _found(chart, anna, "solar") == order
    async with chart.asks(anna) as (db, sight):
        found = await search(db, sight, "solar", limit=3)
        assert ([hit.record.name for hit in found.hits], found.more) == (order[:3], True)
        assert not (await search(db, sight, "solar", limit=4)).more


async def test_hidden_records_take_no_place_from_visible_ones(
    chart: Chart, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(read, "MOST_ASKED", 3)
    for n in range(5):
        await chart.ref("Solar", "account.move", record_id=str(n + 1))
    await chart.ref("The Solar21")
    assert await _found(chart, await chart.person("anna", "contacts"), "solar") == ["The Solar21"]


async def test_a_search_with_an_own_login_counts_only_what_was_confirmed(
    chart: Chart, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(read, "MOST_ASKED", 4)
    mine = await chart.ref("Solar 7")
    for n in (0, 1, 2, 3, 4, 5, 6, 8):
        await chart.ref(f"Solar {n}")
    anna = await chart.person("anna")
    await chart.acme.credential(owner=anna)
    await chart.opens(mine)
    async with chart.asks(anna) as (db, sight):
        found = await search(db, sight, "solar", limit=1)
    # Nine fit, and the system hears of none that it does not show itself.
    assert ([hit.record.name for hit in found.hits], found.more) == (["Solar 7"], False)
    assert not any(chart.bridge.asked("res.partner"))


# ------------------------------------------------------------------ how two connect


async def test_a_path_leads_over_links_and_joins(chart: Chart) -> None:
    await chart.on("desk")
    order = await chart.ref("S1", "sale.order")
    firm, same = await chart.ref("Solar21"), await chart.ref("Solar21", system="desk")
    ticket = await chart.ref("T1", "helpdesk.ticket", system="desk")
    await chart.link(order, firm)
    await chart.join(firm, same)
    await chart.link(ticket, same)
    anna = await chart.person("anna", "contacts", "sales", desk=True)
    async with chart.asks(anna) as (db, sight):
        found = await path(db, sight, order, ticket)
        assert found is not None
        assert [(s.record.name, s.link, s.outward) for s in found.steps] == [
            ("S1", None, None),
            ("Solar21", "belongs_to", True),
            ("T1", "belongs_to", False),
        ]
        assert await path(db, sight, order, ticket, steps=1) is None
    assert await _way(chart, anna, firm, same) == ["Solar21"]
    assert await _way(chart, anna, ticket, order) == ["T1", "Solar21", "S1"]


async def test_a_path_has_at_most_three_steps(chart: Chart) -> None:
    refs = [await chart.ref(f"R{n}") for n in range(5)]
    for a, b in pairwise(refs):
        await chart.link(a, b)
    anna = await chart.person("anna", "contacts")
    assert await _way(chart, anna, refs[0], refs[3]) == ["R0", "R1", "R2", "R3"]
    assert await _way(chart, anna, refs[3], refs[0]) == ["R3", "R2", "R1", "R0"]
    assert await _way(chart, anna, refs[0], refs[4]) is None


async def test_a_path_through_a_hidden_record_is_no_path(chart: Chart) -> None:
    a, b = await chart.ref("A"), await chart.ref("B")
    hidden = await chart.ref("INV1", "account.move")
    await chart.link(hidden, a)
    await chart.link(hidden, b)
    anna = await chart.person("anna", "contacts")
    assert await _way(chart, anna, a, b) is None
    # Another way, over what she sees, is found.
    m1, m2 = await chart.ref("M1"), await chart.ref("M2")
    for one, other in ((m1, a), (m2, b), (m2, m1)):
        await chart.link(one, other)
    assert await _way(chart, anna, a, b) == ["A", "M1", "M2", "B"]


@pytest.mark.parametrize("own_login", [False, True])
async def test_many_hidden_ways_do_not_cover_a_visible_one(chart: Chart, own_login: bool) -> None:
    a, b = await chart.ref("A"), await chart.ref("B")
    ways = [await chart.ref(f"INV{n}", "account.move") for n in range(6)]
    m1, m2 = await chart.ref("M1"), await chart.ref("M2")
    for way in ways:
        await chart.link(way, a)
        await chart.link(way, b)
    for one, other in ((m1, a), (m2, b), (m2, m1)):
        await chart.link(one, other)
    anna = await chart.person("anna", "contacts")
    if own_login:
        await chart.acme.credential(owner=anna)
        await chart.opens()
    assert await _way(chart, anna, a, b) == ["A", "M1", "M2", "B"]


# ------------------------------------------------------- where an own login decides


async def test_every_answer_an_own_login_decides_says_so(chart: Chart) -> None:
    """Whether or not anything is missing: so it tells nothing."""
    firm, order = await chart.ref("Solar21"), await chart.ref("S1", "sale.order")
    await chart.link(order, firm)
    anna = await chart.person("anna", *ALL_ODOO)
    ben = await chart.person("ben", "contacts")
    await chart.acme.credential(owner=ben)
    await chart.opens(firm, order)
    for who, marked in ((anna, False), (ben, True)):
        async with chart.asks(who) as (db, sight):
            answers = [
                await search(db, sight, "solar"),
                await search(db, sight, "nothing at all"),
                await view(db, sight, firm),
                await path(db, sight, firm, order),
                await changes(db, sight, ago(days=1)),
                await suggestions(db, sight),
            ]
        assert [one.by_own_login for one in answers if one] == [marked] * 6


async def _noted(chart: Chart, **asked: Any) -> frozenset[str]:
    """How a run is marked that reads the same in the system itself."""
    async with chart.acme.app_session(chart.acme.tenant) as db:
        agent = await chart.acme.agent(await chart.acme.team("Notes"))
        run = m.AgentRun(tenant_id=chart.acme.tenant, agent_id=agent.id, source="chat", context={})
        db.add(run)
        await db.flush()
        for key, areas in asked.pop("read").items():
            conn = await db.get_one(m.McpConnection, chart.connections[key])
            await note_areas(db, run, tool_key=system_key(conn), areas=frozenset(areas), **asked)
        await db.refresh(run)
        return entries_of(run.context)


async def test_an_answer_carries_what_it_was_made_from(
    chart: Chart, monkeypatch: pytest.MonkeyPatch
) -> None:
    """In the form of a run's mark, for a run that puts it into words."""
    await chart.on("desk")
    firm, there = await chart.ref("Solar21"), await chart.ref("Solar21 GmbH", system="desk")
    await chart.join(firm, there)
    order = await chart.ref("S1", "sale.order", roles=["customer"])
    ticket = await chart.ref("T1", "helpdesk.ticket")
    for one in (order, ticket):
        await chart.link(one, firm)
    nord, north = await chart.ref("Nord"), await chart.ref("North", system="desk")
    await chart.join(nord, north, "likely")
    await chart.event(ticket, "created", ago(hours=1))
    await chart.event(firm, "agent_changed", ago(hours=5), read={chart.entry("accounting")})
    boss = await chart.person("boss", *ALL_ODOO, desk=True)
    contacts, sales, support = map(chart.entry, ("contacts", "sales", "support"))
    accounting, desk = chart.entry("accounting"), chart.entry("all", "desk")
    async with chart.asks(boss) as (db, sight):
        made = [
            (await search(db, sight, "s1")).made_from,
            # Of the systems a hit is in it says something too.
            (await search(db, sight, "solar")).made_from,
            (await search(db, sight, "nothing at all")).made_from,
            (await changes(db, sight, ago(hours=2))).made_from,
            (await changes(db, sight, ago(hours=9))).made_from,
            (await suggestions(db, sight)).made_from,
        ]
        assert (thing := await view(db, sight, firm)) and (
            way := await path(db, sight, order, there)
        )
        monkeypatch.setattr(read, "MOST_LINKED", 0)
        assert (less := await view(db, sight, firm)) and (less.links, less.roles) == (
            [],
            ["customer"],
        )
    assert made == [
        {sales},
        {contacts, desk},
        # From all that may be seen.
        {*map(chart.entry, ALL_ODOO), desk},
        {support},
        {support, contacts, accounting},
        {contacts, desk},
    ]
    assert thing.made_from == {contacts, sales, support, accounting, desk}
    assert way.made_from == {sales, contacts, desk}
    # That it is a customer, and has more, is told by what is not in the list.
    assert less.made_from == thing.made_from
    read_there = {"odoo": ALL_ODOO, "desk": {"all"}}
    assert thing.made_from == await _noted(chart, read=read_there, own_account=False) - {
        chart.entry("projects")
    }


async def test_a_role_carries_the_area_that_told_it(
    chart: Chart, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Also where newer ones of its kind take every place in the list."""
    monkeypatch.setattr(read, "MOST_LINKED", 0)
    firm = await chart.ref("Solar21")
    for n in range(4):
        await chart.link(await chart.ref(f"S{n}", "sale.order", changed_there=ago()), firm)
    old = await chart.ref("Old", "project.task", kind="order", roles=["supplier"])
    await chart.link(old, firm)
    thing = await _thing(chart, await chart.person("anna", *ALL_ODOO), firm)
    assert (thing.links, thing.more_of, thing.roles) == ([], ["order"], ["supplier"])
    assert thing.made_from == {chart.entry(area) for area in ("contacts", "sales", "projects")}


async def test_what_an_own_login_decided_is_marked_as_its_persons(chart: Chart) -> None:
    """All of an answer to them, also that there is nothing."""
    await chart.on("desk")
    firm, order = await chart.ref("Solar21"), await chart.ref("S1", "sale.order")
    await chart.link(order, firm)
    anna = await chart.person("anna", "contacts")
    await chart.acme.credential(owner=anna)
    await chart.opens(order)
    hers = await _noted(chart, read={"odoo": ()}, own_account=True, owner=anna)
    async with chart.asks(anna) as (db, sight):
        found = [
            await search(db, sight, "s1"),
            await search(db, sight, "nothing at all"),
            await changes(db, sight, ago(hours=2)),
            await suggestions(db, sight),
        ]
        thing, way = await view(db, sight, firm), await path(db, sight, firm, order)
        shown = await visible_refs(db, sight, [firm, order])
    contacts = {chart.entry("contacts")}
    # Where nothing was found, also of what is released.
    assert len(hers) == 1 and [one.made_from for one in found] == [hers, *[hers | contacts] * 3]
    assert thing and way and thing.made_from == way.made_from == hers | contacts
    assert ({shown[order].mark}, {shown[firm].mark}) == (hers, contacts)


async def test_what_names_a_thing_is_asked_of_the_system_itself(
    chart: Chart, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The map has thousands of invoices of the customer, and hers is an old one: only
    the system can say which. What the map does not know is not shown."""
    monkeypatch.setattr(read, "MOST_ASKED", 5)
    firm = await chart.ref("Solar21")
    for n in range(12):
        await chart.link(await chart.ref(f"INV{n}", "account.move", changed_there=ago()), firm)
    hers = await chart.ref("Hers", "account.move", changed_there=ago(days=900))
    await chart.link(hers, firm)
    other = await chart.ref("Of another", "account.move")
    anna = await chart.person("anna")
    await chart.acme.credential(owner=anna)
    await chart.opens(firm, hers, other)
    chart.bridge.records["account.move"].append(
        {**chart.bridge.records["account.move"][0], "id": 999999, "display_name": "Not on the map"}
    )
    thing = await _thing(chart, anna, firm)
    assert [one.record.name for one in thing.links] == ["Hers"]
    assert "Not on the map" not in repr(thing)
    # One page of each kind that may name it, however many there are.
    asked = [c.arguments for c in chart.bridge.calls if "partner_id" in repr(c.arguments["domain"])]
    assert asked and all(one["offset"] == 0 for one in asked)


async def test_hidden_addresses_make_no_question_longer(
    chart: Chart, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Of a private person whom more records of the same kind name than one step is told
    of."""
    monkeypatch.setattr(sight_module, "_MOST_TOLD", 100)
    # It asks about calls, not about time.
    monkeypatch.setattr(sight_module, "WITHIN_S", 60)
    tenant = chart.acme.tenant
    eva = await chart.ref("Eva", kind="person", only_when_named=True)
    async with chart.acme.app_session(tenant) as db:
        number = (await db.get_one(m.WorldRef, eva)).record_id
    there = {"tenant_id": tenant, "to_entity": "res.partner", "to_record_id": number}
    firms = await _many(chart, [f"S{n}" for n in range(450)], "res.partner")
    named = {**there, "to_ref_id": eva, "kind": "belongs_to"}
    await chart.add(*(m.WorldLink(from_ref_id=id_, **named) for id_ in firms))
    anna = await chart.person("anna")
    await chart.acme.credential(owner=anna)
    await chart.opens(eva, *firms)
    calls = []
    for hidden in (0, 250):
        part = {**named, "kind": "part_of"}
        for id_ in await _many(chart, ["Hidden"] * hidden, "res.partner"):
            await chart.add(m.WorldLink(from_ref_id=id_, **part))
        await chart.forget()
        chart.bridge.calls.clear()
        thing = await _thing(chart, anna, eva)
        assert thing and not thing.silent
        calls.append(len(chart.bridge.calls))
    assert calls[0] == calls[1]


async def test_an_order_for_an_address_names_the_person_to_an_own_login(chart: Chart) -> None:
    """Only as far as the login shows the address too."""
    eva = await chart.ref("Eva", kind="person", only_when_named=True)
    address, order = await chart.ref("Home", kind="address"), await chart.ref("S1", "sale.order")
    await chart.link(address, eva, "part_of")
    await chart.link(order, address)
    anna = await chart.person("anna")
    await chart.acme.credential(owner=anna)
    for opened, shown in (((eva, order), False), ((eva, address), False), (None, True)):
        await chart.opens(*(opened or (eva, address, order)))
        await chart.forget()
        async with chart.asks(anna) as (db, sight):
            assert (eva in await visible_refs(db, sight, [eva])) == shown


async def test_no_list_of_ids_asks_for_records_that_name_nobody(chart: Chart) -> None:
    """The lists are filled up, and a system may take 0 for "none", as this one does:
    newer orders of nobody would take the page."""
    assert _found_there({"id": 1, "partner_id": False}, [["partner_id", "in", [7, 0]]])
    firm, hers = await chart.ref("Solar21"), await chart.ref("Hers", "sale.order")
    await chart.link(hers, firm)
    async with chart.acme.app_session(chart.acme.tenant) as db:
        await db.execute(update(m.WorldRef).values(changed_there=ago(days=900)))
    of_nobody = await _many(chart, [f"S{n}" for n in range(120)], "sale.order")
    anna = await chart.person("anna")
    await chart.acme.credential(owner=anna)
    await chart.opens(firm, hers, *of_nobody)
    assert _links(await _thing(chart, anna, firm)) == {"Hers"}
    for call in chart.bridge.calls:
        for test in call.arguments["domain"]:
            assert test[1:2] != ["in"] or all(test[2]), test


async def _many(chart: Chart, names: list[str], entity: str) -> list[uuid.UUID]:
    """At once, as there are hundreds."""
    kind, area = ENTITIES[entity]
    chart._last += len(names)
    rows = [
        m.WorldRef(
            id=uuid.uuid4(),
            tenant_id=chart.acme.tenant,
            source_id=chart.sources["odoo"],
            entity=entity,
            record_id=str(chart._last - n),
            kind=kind,
            entry=chart.entry(area),
            name=name,
            changed_there=ago(days=1),
        )
        for n, name in enumerate(names)
    ]
    ids = [row.id for row in rows]
    await chart.add(*rows)
    return ids


async def _hide(chart: Chart, first: int, many: int) -> None:
    """Orders of a customer and pairs of companies that may be one, each before what the
    tests show by name, by time and by key."""
    orders = await _many(chart, [f"Solar a{first + n}" for n in range(many)], "sale.order")
    names = [f"Solar a{first + n}" for n in range(min(many, 800)) for _ in "ab"]
    firms = await _many(chart, names, "res.partner")
    tenant, rows = chart.acme.tenant, list[Any]()
    for id_ in orders:
        origin = f"source:{chart.sources['odoo']}:{id_}"
        event = {"what": "created", "happened_at": ago(minutes=5), "origin": origin}
        rows.append(m.WorldEvent(tenant_id=tenant, ref_id=id_, params={}, **event))
    for a, b in zip(firms[::2], firms[1::2], strict=True):
        key = {"rule": "domain", "value": f"a{a}.de"}
        rows += [m.WorldKey(tenant_id=tenant, ref_id=id_, **key) for id_ in (a, b)]
        pair = {"ref_a_id": min(a, b), "ref_b_id": max(a, b)}
        rows.append(m.WorldJoin(tenant_id=tenant, rule="domain", certainty="likely", **pair))
    await chart.add(*rows)


async def test_nothing_in_an_answer_tells_how_many_are_hidden(chart: Chart) -> None:
    """She knows her own from the system itself: those missing here would count the
    others."""
    hers = []
    for n in range(30):
        hers.append(await chart.ref(f"Solar z{n:02}", "sale.order", changed_there=ago(hours=2)))
        await chart.event(hers[-1], "created", ago(hours=2))
    for n in range(4):
        pair = await chart.ref(f"Nord {n}"), await chart.ref(f"Nord {n} GmbH")
        await chart.join(*pair, "likely")
        hers += pair
    anna = await chart.person("anna")
    await chart.acme.credential(owner=anna)
    await chart.opens(*hers)
    asks: dict[str, Any] = {
        "search": lambda db, sight: search(db, sight, "solar"),
        "search 5": lambda db, sight: search(db, sight, "solar", limit=5),
        "search 30": lambda db, sight: search(db, sight, "solar", kinds=["order"], limit=30),
        "search nothing": lambda db, sight: search(db, sight, "nothing at all"),
        "changes": lambda db, sight: changes(db, sight, ago(days=2)),
        "changes 7": lambda db, sight: changes(db, sight, ago(days=2), limit=7),
        "suggestions": suggestions,
    }
    first: dict[str, Any] = {}
    there = 0
    for many in (0, 299, 575, 600, 3000):
        await _hide(chart, there, many - there)
        there = many
        for name, ask in asks.items():
            await chart.forget()
            chart.bridge.calls.clear()
            async with chart.asks(anna) as (db, sight):
                told = await ask(db, sight), chart.bridge.sent()
                silent = sorted(sight.silent)
            # A step has 5 s. A machine that stands still for longer tells nothing of a leak.
            assert silent == [], f"the test ran out of time in {name!r} with {many} hidden"
            assert told == first.setdefault(name, told), (name, many)
    sizes = {name: (len(first[name][0].hits), first[name][0].more) for name in [*asks][:4]}
    assert sizes == {
        "search": (30, False),
        "search 5": (5, True),
        "search 30": (30, False),
        "search nothing": (0, False),
    }
    lines = [(len(first[name][0].lines), first[name][0].more) for name in ("changes", "changes 7")]
    assert lines == [(30, False), (7, True)]
    assert len(first["suggestions"][0].pairs) == 4


def _difference(before: list[Any], after: list[Any]) -> str:
    """All of it: pytest cuts it off, and it may not happen again."""
    lines = ([repr(one) for one in told] for told in (before, after))
    return "\n".join(unified_diff(*lines, "before", "after", lineterm=""))


async def test_no_list_is_shared_with_what_is_hidden(
    chart: Chart, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With every limit lower than what is hidden: around a thing, on a way, and who
    names a private person."""
    for of, name in (
        (read, "MOST_ASKED"),
        (things_module, "MOST_ASKED"),
        (sight_module, "MOST_ASKED"),
        (joins, "MOST_HELD"),
        (read, "_MOST_NEXT_ASKED"),
    ):
        monkeypatch.setattr(of, name, 5)
    # It asks about calls, not about time: a look that misses its deadline changes them.
    for name in ("WITHIN_S", "OPENS_WITHIN_S", "_STEP_S", "_REDIS_WITHIN_S"):
        monkeypatch.setattr(sight_module, name, 60)
    monkeypatch.setattr(read, "PATH_WITHIN_S", 120)
    await chart.on("desk")
    firm, order = await chart.ref("Solar21"), await chart.ref("S1", "sale.order")
    twin, daughter = await chart.ref("Nord GmbH", system="desk"), await chart.ref("Solar Nord")
    nord = await chart.ref("Nord")
    eva = await chart.ref("Eva", kind="person", only_when_named=True)
    of_eva = await chart.ref("S2", "sale.order", changed_there=ago(days=300))
    for a, b in ((order, firm), (daughter, firm), (of_eva, eva)):
        await chart.link(a, b)
    for ref in (nord, twin):
        await chart.key(ref, "vat", VAT)
    said = await chart.ref("Not this one")
    await chart.said(firm, said, "different")
    anna = await chart.person("anna", desk=True)
    await chart.acme.credential(owner=anna)
    await chart.opens(firm, order, daughter, eva, of_eva, said, nord)

    async def told() -> list[Any]:
        await chart.forget()
        answers: list[Any] = []
        for ask in (
            lambda db, sight: view(db, sight, firm),
            lambda db, sight: view(db, sight, eva),
            lambda db, sight: path(db, sight, daughter, order),
            lambda db, sight: search(db, sight, "eva"),
            lambda db, sight: view(db, sight, nord),
        ):
            chart.bridge.calls.clear()
            async with chart.asks(anna) as (db, sight):
                answers.append((await ask(db, sight), chart.bridge.sent()))
        return answers

    first = await told()
    assert {one.record.name for one in first[0][0].links} == {"S1", "Solar Nord"}
    assert len(first[4][0].records) == 2 and len(first[0][0].corrections) == 1
    assert [len(first[2][0].steps), len(first[3][0].hits)] == [3, 1]
    # More than go on a page, too: that would be a longer call.
    tenant, rows = chart.acme.tenant, list[Any]()
    async with chart.acme.app_session(tenant) as db:
        numbers = {to: (await db.get_one(m.WorldRef, to)).record_id for to in (firm, eva)}
    for to, entity in ((firm, "sale.order"), (eva, "sale.order"), (firm, "res.partner")):
        there = {"kind": "belongs_to", "to_entity": "res.partner", "to_record_id": numbers[to]}
        for id_ in await _many(chart, ["A hidden one"] * 101, entity):
            rows.append(m.WorldLink(tenant_id=tenant, from_ref_id=id_, to_ref_id=to, **there))
            if entity == "res.partner":
                rows.append(m.WorldKey(tenant_id=tenant, ref_id=id_, rule="vat", value=VAT))
    await chart.add(*rows)
    for _ in range(12):
        await chart.said(firm, await chart.ref("Told apart"), "different")
    now = await told()
    for before, after in zip(first, now, strict=True):
        assert after[1] == before[1], _difference(before[1], after[1])
        assert repr(after[0]) == repr(before[0]), _difference([before[0]], [after[0]])


async def test_the_system_searches_as_the_map_does(chart: Chart) -> None:
    """The words in any order, and by a number or an address, but only where the map
    says so too."""
    firm = await chart.ref("Solar Werke Bonn")
    office = await chart.ref("Solar Werke Bonn, Lager", kind="address")
    invoice = await chart.ref("INV/2026/7 (PO-4711)", "account.move")
    for rule, value in (("vat", VAT), ("mail", "anna@solar21.de"), ("domain", "solar21.de")):
        await chart.key(firm, rule, value)
    anna = await chart.person("anna")
    await chart.acme.credential(owner=anna)
    await chart.opens(firm, office, invoice)
    [row] = chart.bridge.records["account.move"]
    # What the map calls these the system puts together, and cannot look for.
    row |= {"name": "INV/2026/7", "ref": "PO-4711", "display_name": False}
    chart.bridge.records["res.partner"][1]["name"] = "Lager"
    for text, fits in {
        "bonn solar": ["Solar Werke Bonn"],
        "lager": ["Solar Werke Bonn, Lager"],
        "4711 inv": ["INV/2026/7 (PO-4711)"],
        VAT: ["Solar Werke Bonn"],
        "Anna@Solar21.de": ["Solar Werke Bonn"],
        "solar21.de": ["Solar Werke Bonn"],
        "solar köln": [],
        "": [],
    }.items():
        assert sorted(await _found(chart, anna, text)) == fits, text
    # The system has another name by now: the map's is what is shown and what counts.
    chart.bridge.records["res.partner"][0]["name"] = "Solar Neu"
    assert await _found(chart, anna, "neu") == []
    # A number the login may not read finds nothing, and takes no name with it.
    chart.bridge.records["res.partner"][0]["name"] = "Solar Werke Bonn"
    await chart.forget()
    chart.bridge.unknown_fields = {"vat"}
    assert await _found(chart, anna, VAT) == []
    assert "Solar Werke Bonn" in await _found(chart, anna, "werke")


async def test_more_of_her_own_than_a_page_is_said(chart: Chart) -> None:
    hers = await _many(chart, [f"Solar {n}" for n in range(101)], "sale.order")
    anna = await chart.person("anna")
    await chart.acme.credential(owner=anna)
    for shown, more in ((49, False), (51, True), (101, True)):
        await chart.forget()
        await chart.opens(*hers[:shown])
        async with chart.asks(anna) as (db, sight):
            found = await search(db, sight, "solar")
        assert (len(found.hits), found.more) == (min(shown, 50), more)


async def test_more_there_is_said_also_where_the_map_has_none_of_it(chart: Chart) -> None:
    """She has them, so it tells her nothing. What the map does not know is not shown."""
    order = await chart.ref("Solar", "sale.order")
    await chart.event(order, "created")
    anna = await chart.person("anna")
    await chart.acme.credential(owner=anna)
    for others, more in ((99, False), (100, True)):
        await chart.forget()
        await chart.opens(order)
        [row] = chart.bridge.records["sale.order"]
        chart.bridge.records["sale.order"] += [{**row, "id": 90000 + n} for n in range(others)]
        chart.bridge.records["sale.order"][0]["write_date"] = NOW.isoformat()
        async with chart.asks(anna) as (db, sight):
            found = await search(db, sight, "solar")
            news = await changes(db, sight, ago(days=9))
        assert (len(found.hits), found.more, len(news.lines), news.more) == (1, more, 1, more)


async def test_an_order_shown_by_its_name_names_no_private_person(chart: Chart) -> None:
    """The system answers with it, but not whom it names."""
    eva = await chart.ref("Eva Solar", kind="person", only_when_named=True)
    order = await chart.ref("S1", "sale.order")
    await chart.link(order, eva)
    await chart.event(eva, "created")
    anna = await chart.person("anna", "contacts")
    await chart.acme.credential(owner=anna)
    await chart.opens(order)
    for closed, found in ((set(), ["Eva Solar"]), ({"amount_total"}, [])):
        await chart.forget()
        chart.bridge.unknown_fields = closed
        assert await _found(chart, anna, "eva") == found
        assert [line.record.name for line in await _history(chart, anna)] == found


async def test_the_calls_for_suggestions_do_not_grow_with_the_pairs(
    chart: Chart, monkeypatch: pytest.MonkeyPatch
) -> None:
    """How many are stored as such, hidden holders of a key decide too."""
    monkeypatch.setattr(read, "MOST_ASKED", 4)
    anna = await chart.person("anna", "contacts")
    await chart.acme.credential(owner=anna)
    await chart.opens()
    calls = []
    for n in range(5):
        a, b = await chart.ref(f"Solar {n}"), await chart.ref(f"Solar {n} GmbH")
        await chart.join(a, b, "likely")
        await chart.forget()
        chart.bridge.calls.clear()
        async with chart.asks(anna) as (db, sight):
            assert (await suggestions(db, sight)).pairs
        calls.append(len(chart.bridge.calls))
    assert len(set(calls)) == 1, calls


async def _same(chart: Chart, name: str, *hidden: str, spoken_of: bool = False) -> uuid.UUID:
    """Two that are sure to be the same, but for a third nobody here sees."""
    refs = [await chart.ref(name), await chart.ref(name, system="desk")]
    refs += [await chart.ref(one, entry=chart.entry("elsewhere")) for one in hidden]
    for ref in refs:
        await chart.key(ref, "vat", f"VAT of {name}")
    if spoken_of:
        await chart.said(refs[0], await chart.ref("Another"), "different")
    await chart.rejoin(*refs)
    return refs[0]


@pytest.mark.parametrize("own_login", [False, True])
async def test_no_suggestion_goes_missing_for_one_only_hidden_records_make(
    chart: Chart, monkeypatch: pytest.MonkeyPatch, own_login: bool
) -> None:
    """Such a pair is stored like the others and comes before them by its name: those that
    go missing would count the hidden records."""
    monkeypatch.setattr(read, "MOST_ASKED", 8)
    await chart.on("desk")
    for n in range(3):
        await chart.join(await chart.ref(f"Z {n}"), await chart.ref(f"Z {n} GmbH"), "likely")
    anna = await chart.person("anna", "contacts", desk=True)
    await chart.opens()
    if own_login:
        await chart.acme.credential(owner=anna)
    told = []
    for hidden in (0, 1, 3, 4, 9):
        for n in range(hidden):
            # One that somebody spoke of is not sorted out before it was judged.
            await _same(chart, f"A {hidden} {n}", "Hidden", spoken_of=bool(n % 2) or hidden == 9)
        await chart.forget()
        chart.bridge.calls.clear()
        async with chart.asks(anna) as (db, sight):
            told.append((await suggestions(db, sight), chart.bridge.sent()))
    assert len(told[0][0].pairs) == 3
    assert told == [told[0]] * 5


async def test_two_that_an_own_record_splits_are_a_suggestion(chart: Chart) -> None:
    """Releases alone show two that are sure to be the same. All pairs are told."""
    await chart.on("desk")
    await chart.on("shop")
    a, b = [await chart.ref("Solar21", system=system) for system in ("desk", "shop")]
    third = await chart.ref("Solar21 Nord")
    above = await chart.ref("Solar21 Holding")
    for ref in (a, b, third, above):
        await chart.key(ref, "vat", VAT)
    await chart.rejoin()
    team = await chart.acme.team("Team")
    for system in ("desk", "shop"):
        await chart.acme.release(team, system, {"all"})
    anna = await chart.acme.person("anna@acme.test", team)
    await chart.acme.credential(owner=anna)
    for opened, pairs in (((), 0), ((third, above), 6)):
        await chart.opens(*opened)
        await chart.forget()
        async with chart.asks(anna) as (db, sight):
            assert len((await suggestions(db, sight)).pairs) == pairs


async def test_a_hidden_daughter_leaves_no_more_to_judge(chart: Chart) -> None:
    """How long that takes would tell of her. A parent makes the two a suggestion, hidden
    or not."""
    await chart.on("desk")
    firms = {}
    for name in ("Alone", "Hidden daughter", "Daughter", "Hidden parent"):
        firms[name] = await _same(chart, name, "Hidden")
    hidden = {"entry": chart.entry("elsewhere")}
    await chart.link(await chart.ref("Below", **hidden), firms["Hidden daughter"])
    await chart.link(await chart.ref("Below"), firms["Daughter"])
    await chart.link(firms["Hidden parent"], await chart.ref("Above", **hidden))
    await chart.rejoin()
    anna = await chart.person("anna", "contacts", desk=True)
    async with chart.asks(anna) as (db, sight):
        left = {name for _, name, _ in await maybe_alike(db, sight)}
        assert left == {"Daughter", "Hidden parent"}


async def test_which_suggestions_are_shown_hangs_on_nothing_hidden(
    chart: Chart, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With more of them than are shown: the first by name, wherever each is found."""
    monkeypatch.setattr(read, "MOST_ASKED", 4)
    monkeypatch.setattr(read, "MOST_SUGGESTED", 3)
    for n in range(8):
        await chart.join(await chart.ref(f"S {n}"), await chart.ref(f"S {n} GmbH"), "likely")
    anna = await chart.person("anna", "contacts")

    async def told() -> list[str]:
        async with chart.asks(anna) as (db, sight):
            pairs = (await suggestions(db, sight)).pairs
        return [one.a.name[:3] for one in pairs]

    assert await told() == ["S 0", "S 1", "S 2"]
    # The web address of the last ones is now on too many to be stored as a pair.
    keys = select(m.WorldKey.value).join(m.WorldRef).where(m.WorldRef.name.in_(["S 1", "S 7"]))
    async with chart.acme.app_session(chart.acme.tenant) as db:
        crowded = list(await db.scalars(keys))
    for value in crowded:
        for _ in range(12):
            hidden = await chart.ref("Hidden", entry=chart.entry("elsewhere"))
            await chart.key(hidden, "domain", value)
    await chart.rejoin()
    assert await told() == ["S 0", "S 1", "S 2"]
    # And what somebody joined to hidden ones is looked at before all others.
    for n in range(4):
        one = await chart.ref(f"T {n}")
        await chart.join(one, await chart.ref(f"T {n} GmbH"), "likely")
        await chart.said(one, await chart.ref("Hidden", entry=chart.entry("elsewhere")))
    await chart.rejoin()
    assert await told() == ["S 0", "S 1", "S 2"]


async def test_every_question_for_suggestions_takes_as_many_calls(chart: Chart) -> None:
    await chart.on("desk")
    anna = await chart.person("anna", "contacts", desk=True)
    await chart.acme.credential(owner=anna)
    await chart.opens()
    calls: dict[str, int] = {}

    async def ask(when: str, pairs: int) -> None:
        await chart.forget()
        chart.bridge.calls.clear()
        async with chart.asks(anna) as (db, sight):
            assert len((await suggestions(db, sight)).pairs) == pairs
        calls[when] = len(chart.bridge.calls)

    await ask("nothing", 0)
    await _same(chart, "Solar")
    await ask("two that are the same", 0)
    await _same(chart, "Nord", "Hidden")
    await ask("two that a hidden one splits", 0)
    # A family with one web address, which is on too many for a pair.
    above, below = await chart.ref("Klein"), await chart.ref("Klein Bau")
    await chart.link(below, above)
    for n in range(12):
        ref = await chart.ref(f"Hidden {n}", entry=chart.entry("elsewhere"))
        await chart.key(ref, "domain", "klein.de")
    for ref in (above, below):
        await chart.key(ref, "domain", "klein.de")
    await chart.rejoin()
    await ask("a family among hidden ones", 0)
    await chart.join(await chart.ref("Bau"), await chart.ref("Bau GmbH"), "likely")
    await ask("a suggestion", 1)
    assert len(set(calls.values())) == 1, calls


async def test_who_is_only_named_names_nobody(chart: Chart) -> None:
    """Else one private person would bring in another."""
    eva = await chart.ref("Eva Solar", kind="person", only_when_named=True)
    order = await chart.ref("S1", "sale.order", only_when_named=True)
    await chart.link(order, eva)
    anna = await chart.person("anna", "contacts")
    await chart.acme.credential(owner=anna)
    await chart.opens(order)
    assert await _found(chart, anna, "eva") == []


async def test_a_system_that_cannot_look_for_a_text_is_not_searched(
    chart: Chart, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The map does not take its place: what it lacks, the mark of the own login covers."""
    order = await chart.ref("Solar S1", "sale.order")
    await chart.event(order, "created")
    anna = await chart.person("anna")
    await chart.acme.credential(owner=anna)
    await chart.opens(order)
    async with chart.asks(anna) as (db, sight):
        for own in sight.own.values():
            monkeypatch.setattr(own.world.page, "contains", "")
        found = await search(db, sight, "solar")
        assert (found.hits, found.more, found.by_own_login) == ([], False, True)
        assert (await changes(db, sight, ago(days=9))).lines


async def test_released_private_persons_are_found_by_what_the_login_shows(chart: Chart) -> None:
    """Contacts are released, orders are not: which persons an own order names, the
    system says."""
    eva = await chart.ref("Eva Solar", kind="person", only_when_named=True)
    tom = await chart.ref("Tom Solar", kind="person", only_when_named=True)
    hers = await chart.ref("S1", "sale.order", changed_there=ago(days=300))
    await chart.link(hers, eva)
    await chart.link(await chart.ref("S2", "sale.order"), tom)
    for who in (eva, tom):
        await chart.event(who, "created")
    anna = await chart.person("anna", "contacts")
    await chart.acme.credential(owner=anna)
    await chart.opens(hers)
    assert await _found(chart, anna, "solar") == ["Eva Solar"]
    assert [line.record.name for line in await _history(chart, anna)] == ["Eva Solar"]
    thing = await _thing(chart, anna, eva)
    assert _links(thing) == {"S1"}


async def test_an_own_record_names_nobody_through_a_hidden_address(chart: Chart) -> None:
    """That the address is of that person, only the address tells."""
    contacts, other = chart.entry("contacts"), chart.entry("support")
    hers = await chart.ref("S1", "sale.order")
    for name, entry in (("Eva Solar", contacts), ("Tom Solar", other)):
        person = await chart.ref(name, kind="person", only_when_named=True)
        address = await chart.ref(f"Home of {name}", kind="address", entry=entry)
        await chart.link(address, person, "part_of")
        await chart.link(hers, address)
    anna = await chart.person("anna", "contacts")
    await chart.acme.credential(owner=anna)
    await chart.opens(hers)
    assert await _found(chart, anna, "solar") == ["Eva Solar", "Home of Eva Solar"]


async def test_running_out_of_time_is_said_the_same_way_to_everybody(
    chart: Chart, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Also in a later step: whatever there is, each question takes as many."""
    firm = await chart.ref("Solar21")
    anna = await chart.person("anna")
    await chart.acme.credential(owner=anna)
    await chart.opens(firm)
    monkeypatch.setattr(sight_module, "WITHIN_S", 0.75)

    async def slow() -> None:
        await asyncio.sleep(0.3)

    chart.bridge.meanwhile = slow
    answers = []
    for hidden in (0, 12):
        for n in range(hidden):
            await chart.link(await chart.ref(f"Solar {n}", "sale.order"), firm)
        await chart.forget()
        async with chart.asks(anna) as (db, sight):
            answers.append((await search(db, sight, "solar"), await view(db, sight, firm)))
    assert answers[0] == answers[1]
    assert answers[0][0].silent == ["odoo"]
    assert [hit.record.name for hit in answers[0][0].hits] == ["Solar21"]


async def test_a_path_goes_around_what_the_login_does_not_show(chart: Chart) -> None:
    a, b = await chart.ref("A"), await chart.ref("B")
    hidden, shown = await chart.ref("S1", "sale.order"), await chart.ref("S2", "sale.order")
    for order in (hidden, shown):
        await chart.link(order, a)
        await chart.link(order, b)
    anna = await chart.person("anna", "contacts")
    await chart.acme.credential(owner=anna)
    for opened, way in (((shown,), ["A", "S2", "B"]), ((hidden,), ["A", "S1", "B"]), ((), None)):
        async with chart.acme.app_session(chart.acme.tenant) as db:
            [login] = await db.scalars(
                select(m.Credential).where(m.Credential.owner_member_id == anna)
            )
            login.name = f"Mine {len(opened)} {opened}"  # nothing kept from before
        await chart.opens(*opened)
        assert await _way(chart, anna, a, b) == way


# ---------------------------------------------------------------------- what happened


async def test_an_event_needs_every_area_its_run_had_read(chart: Chart) -> None:
    firm = await chart.ref("Solar21")
    contacts, accounting = chart.entry("contacts"), chart.entry("accounting")
    await chart.event(firm, "agent_changed", ago(hours=1), read={contacts})
    await chart.event(firm, "approved", ago(hours=2), read={contacts, accounting})
    await chart.event(firm, "rejected", ago(hours=3), read={chart.entry("?")})
    await chart.event(firm, "task_done", ago(hours=4), read={OUTSIDE_WORDS})
    anna = await chart.person("anna", "contacts")
    ben = await chart.person("ben", "contacts", "accounting")
    await chart.event(
        firm, "task_failed", ago(hours=5), read={f"{chart.keys['odoo']}:member:{ben}"}
    )
    hers = ["agent_changed", "task_done"]
    assert [line.what for line in await _history(chart, anna)] == hers
    assert [line.what for line in (await _thing(chart, anna, firm)).history] == hers
    his = ["agent_changed", "approved", "task_done", "task_failed"]
    assert [line.what for line in await _history(chart, ben)] == his


async def test_what_happened_to_a_hidden_record_is_not_told(chart: Chart) -> None:
    firm = await chart.ref("Solar21")
    invoice = await chart.ref("INV1", "account.move")
    await chart.link(invoice, firm)
    await chart.event(invoice, "paid")
    await chart.event(firm, "created", ago(days=2))
    anna = await chart.person("anna", "contacts")
    assert [line.what for line in await _history(chart, anna)] == ["created"]
    assert [line.what for line in (await _thing(chart, anna, firm)).history] == ["created"]
    # Who sees the invoice finds it with the customer too.
    ben = await chart.person("ben", *ALL_ODOO)
    assert [line.what for line in (await _thing(chart, ben, firm)).history] == ["paid", "created"]
    assert [line.what for line in await _history(chart, ben, kinds=["company"])] == ["created"]


async def test_changes_are_the_newest_since_a_time(chart: Chart) -> None:
    firm = await chart.ref("Solar21")
    for n in range(5):
        await chart.event(firm, "status_changed", ago(days=n), params={"to": n})
    anna = await chart.person("anna", "contacts")
    async with chart.asks(anna) as (db, sight):
        found = await changes(db, sight, ago(days=3), limit=2)
        assert ([line.new for line in found.lines], found.more) == ([0, 1], True)
        found = await changes(db, sight, ago(days=3), limit=3)
        assert ([line.new for line in found.lines], found.more) == ([0, 1, 2], False)


async def test_one_change_is_one_line(chart: Chart) -> None:
    """The agent's own event, if the asker may see it, else the source's."""
    order = await chart.ref("S1", "sale.order")
    at = ago(hours=5)
    status = {"field": "state", "from": "draft", "to": "sale"}
    await chart.event(order, "status_changed", at, params=status)
    await chart.event(order, "confirmed", at, params=status)
    accounting = chart.entry("accounting")
    await chart.event(order, "agent_changed", at + dt.timedelta(minutes=1), read={accounting})
    # Another change, by somebody else, soon after: it is not the agent's.
    await chart.event(order, "cancelled", at + dt.timedelta(minutes=3), params=status)
    # And one of an agent long before.
    await chart.event(order, "agent_changed", at - 3 * INTERVAL)
    anna = await chart.person("anna", "sales")
    ben = await chart.person("ben", "sales", "accounting")
    his = [line.what for line in await _history(chart, ben)]
    # That it was confirmed an agent's change does not say.
    assert his == ["cancelled", "agent_changed", "confirmed", "agent_changed"]
    hers = [line.what for line in await _history(chart, anna)]
    assert sorted(hers) == ["agent_changed", "cancelled", "confirmed", "status_changed"]
    assert [line.what for line in (await _thing(chart, ben, order)).history] == his


async def test_one_change_read_by_two_connections_is_one_line(chart: Chart) -> None:
    """Both read the same place. Also when an agent made it through one of them."""
    await chart.on("desk")
    await chart.on("twin", of="desk")
    ids = [await chart.ref("S1", "sale.order", system=s, record_id="7") for s in ("desk", "twin")]
    for hours, by_agent in ((3, False), (6, True)):
        for ref in ids:
            await chart.event(ref, "status_changed", ago(hours=hours), origin=f"at {hours}")
        if by_agent:
            await chart.event(ids[0], "agent_changed", ago(hours=hours))
    team = await chart.acme.team("Both")
    for name in ("desk", "twin"):
        await chart.acme.release(team, name, {"all"})
    anna = await chart.acme.person("anna@acme.test", team)
    assert [one.what for one in await _history(chart, anna)] == ["status_changed", "agent_changed"]
    thing = await _thing(chart, anna, ids[1])
    assert [line.what for line in thing.history] == ["status_changed", "agent_changed"]


async def test_an_agents_line_beyond_the_time_asked_for_hides_no_change(chart: Chart) -> None:
    order = await chart.ref("S1", "sale.order")
    await chart.event(order, "agent_changed", ago(hours=1, minutes=1))
    await chart.event(order, "confirmed", ago(hours=1))
    anna = await chart.person("anna", "sales")
    async with chart.asks(anna) as (db, sight):
        found = await changes(db, sight, ago(hours=1, seconds=30))
    assert [line.what for line in found.lines] == ["confirmed"]


async def test_pages_of_doubled_lines_are_filled_up(chart: Chart) -> None:
    order = await chart.ref("S1", "sale.order")
    for n in range(8):
        # One change, told of three fields.
        for _ in range(3):
            await chart.event(order, "status_changed", ago(hours=n + 1))
        await chart.event(order, "agent_changed", ago(hours=n + 1))
    anna = await chart.person("anna", "sales")
    async with chart.asks(anna) as (db, sight):
        found = await changes(db, sight, ago(days=1), limit=7)
        assert ([line.what for line in found.lines], found.more) == (["agent_changed"] * 7, True)
        assert not (await changes(db, sight, ago(days=1), limit=8)).more


async def test_a_line_names_only_whom_the_asker_may_know(chart: Chart) -> None:
    firm = await chart.ref("Solar21")
    ben = await chart.person("ben", "contacts")
    anna = await chart.person("anna", "contacts")
    async with chart.acme.app_session(chart.acme.tenant) as db:
        seats = m.OrgMemberDepartment
        [team] = await db.scalars(select(seats.department_id).where(seats.member_id == anna))
    near, far = await chart.acme.agent(team), await chart.acme.agent(await chart.acme.team("Far"))
    said = {"reason": "too dear", "outcome": "done"}
    for n, agent in enumerate((near, far)):
        params = {"agent_id": str(agent.id), "handoff_id": str(uuid.uuid4()), **said}
        await chart.event(firm, "approved", ago(hours=n + 1), params=params, member_id=ben)
    lines = await _history(chart, anna)
    assert [(line.agent, line.person) for line in lines] == [
        ("Nora", "ben@acme.test"),
        (None, "ben@acme.test"),
    ]
    assert {(line.reason, line.outcome) for line in lines} == {("too dear", "done")}
    await chart.acme.change(
        m.Department, team, frame={"tools": {"odoo": {"enabled": True, "read": True}}}
    )
    # An agent on its own knows the agents of its department.
    assert [line.agent for line in await _history(chart, AUTOMATIC, agent=near)] == ["Nora", None]
    # Nobody outside is told who works here, or what they wrote.
    await chart.acme.release_agent(near, "odoo", {"contacts"}, None)
    outside = await _history(chart, OUTSIDE, agent=near)
    assert [(line.agent, line.person, line.reason) for line in outside] == [(None, None, None)] * 2
    # Somebody who has left is not named any more.
    await chart.acme.change(m.OrgMember, ben, deleted_at=NOW)
    assert {line.person for line in await _history(chart, anna)} == {None}


async def test_who_decided_and_why_is_marked_as_of_colleagues(chart: Chart) -> None:
    """Wherever a line is told, and only where it says one of them."""
    ben, anna = await chart.person("ben", "contacts"), await chart.person("anna", "contacts")
    gone = await chart.person("gone", "contacts")
    await chart.acme.change(m.OrgMember, gone, deleted_at=NOW)
    frame = {"tools": {"odoo": {"enabled": True, "read": True}}}
    agent = await chart.acme.agent(await chart.acme.team(frame=frame))
    await chart.acme.release_agent(agent, "odoo", {"contacts"}, None)

    async def made_from(what: str, who: Any, **said: Any) -> set[frozenset[str]]:
        firm = await chart.ref(f"Firm {uuid.uuid4()}")
        at = dt.datetime.now(dt.UTC)
        await chart.event(firm, what, at, **{"params": {}, **said})
        async with chart.asks(who, agent if who is OUTSIDE else None) as (db, sight):
            thing, past = await view(db, sight, firm), await read.history(db, sight, firm)
            new = await changes(db, sight, at - dt.timedelta(microseconds=1))
            assert thing and past and len(thing.history) == len(past.lines) == len(new.lines) == 1
            return {thing.made_from, past.made_from, new.made_from}

    contacts = frozenset({chart.entry("contacts")})
    why = {"params": {"reason": "too dear"}}
    for said in (why, {"member_id": ben}, {**why, "member_id": ben}, {**why, "member_id": gone}):
        assert await made_from("rejected", anna, **said) == {contacts | {COLLEAGUES}}, said
        # Nobody outside is told of either.
        assert await made_from("rejected", OUTSIDE, **said) == {contacts}, said
    assert await made_from("rejected", anna, member_id=gone) == {contacts}
    assert await made_from("approved", anna, params={"outcome": "done"}) == {contacts}
    assert await made_from("created", anna) == {contacts}


async def test_nobody_outside_hears_of_what_others_outside_wrote(chart: Chart) -> None:
    firm = await chart.ref("Solar21")
    await chart.event(firm, "task_done", ago(hours=1), read={OUTSIDE_WORDS})
    await chart.event(firm, "created", ago(hours=2))
    frame = {"tools": {"odoo": {"enabled": True, "read": True}}}
    agent = await chart.acme.agent(await chart.acme.team(frame=frame))
    await chart.acme.release_agent(agent, "odoo", {"contacts"}, None)
    assert [line.what for line in await _history(chart, OUTSIDE, agent=agent)] == ["created"]


async def test_a_decision_without_an_outcome_says_nothing_of_one(chart: Chart) -> None:
    firm = await chart.ref("Solar21")
    await chart.event(firm, "approved", params={"agent_id": str(uuid.uuid4())})
    [line] = await _history(chart, await chart.person("anna", "contacts"))
    assert line.outcome is None and line.reason is None


async def test_changes_with_an_own_login_are_of_confirmed_records(chart: Chart) -> None:
    mine, other = await chart.ref("S1", "sale.order"), await chart.ref("S2", "sale.order")
    for order in (mine, other):
        await chart.event(order, "confirmed")
    anna = await chart.person("anna")
    await chart.acme.credential(owner=anna)
    await chart.opens(mine)
    assert [line.record.name for line in await _history(chart, anna)] == ["S1"]


# ------------------------------------------------------- suggestions and corrections


async def test_a_suggestion_needs_both_sides_visible(chart: Chart) -> None:
    await chart.on("desk")
    a, b = await chart.ref("Solar21"), await chart.ref("Solar 21", system="desk")
    await chart.key(a, "mail", "secret@solar21.de")
    await chart.key(b, "mail", "secret@solar21.de")
    # Two of one system with it: nobody can tell which of them is meant.
    nord = await chart.ref("Solar21 Nord", system="desk")
    await chart.key(nord, "mail", "secret@solar21.de")
    await chart.rejoin()
    anna = await chart.person("anna", "contacts")
    ben = await chart.person("ben", "contacts", desk=True)
    async with chart.asks(anna) as (db, sight):
        assert (await suggestions(db, sight)).pairs == []
    async with chart.asks(ben) as (db, sight):
        found = (await suggestions(db, sight)).pairs
    assert {one.reason for one in found} == {"mail"}
    pairs = [{one.a.ref_id, one.b.ref_id} for one in found]
    assert {a, b} in pairs and {a, nord} in pairs
    # By what they are alike, never the address itself.
    assert "secret" not in repr(found)
    # A suggestion joins nothing.
    assert len((await _thing(chart, ben, a)).records) == 1


async def test_a_key_the_login_may_not_read_joins_and_suggests_nothing(chart: Chart) -> None:
    """With the name alone it would tell that the other one has the same VAT id."""
    await chart.on("desk")
    here = await chart.ref("Solar21", facts={"city": "Bonn"})
    sure = await chart.ref("Solar21 GmbH", system="desk")
    maybe = await chart.ref("Solar21 Nord", system="desk")
    order = await chart.ref("S1", "sale.order")
    await chart.link(order, here)
    ticket = await chart.ref("T1", "helpdesk.ticket", system="desk")
    await chart.link(ticket, sure)
    await chart.join(here, sure)
    await chart.join(here, maybe, "likely")
    anna = await chart.person("anna", "sales", desk=True)
    await chart.acme.credential(owner=anna)
    await chart.opens(here)

    async def told() -> tuple[set[str], int, list[str] | None]:
        await chart.forget()
        thing = await _thing(chart, anna, here)
        async with chart.asks(anna) as (db, sight):
            pairs = (await suggestions(db, sight)).pairs
        way = await _way(chart, anna, order, ticket)
        return {one.name for one in thing.records}, len(pairs), way

    assert await told() == ({"Solar21", "Solar21 GmbH"}, 1, ["S1", "Solar21", "T1"])
    chart.bridge.unknown_fields = {"vat"}
    assert await told() == ({"Solar21"}, 0, None)
    # What a person said of the two is no field of either.
    await chart.said(here, sure)
    assert await told() == ({"Solar21", "Solar21 GmbH"}, 0, ["S1", "Solar21", "T1"])


async def test_a_search_does_not_tell_of_a_key_the_login_may_not_read(chart: Chart) -> None:
    a = await chart.ref("Solar21", archived=True)
    b = await chart.ref("Solar21 GmbH")
    await chart.key(b, "domain", "solar21.de")
    anna = await chart.person("anna")
    await chart.acme.credential(owner=anna)
    await chart.opens(a, b)
    assert await _found(chart, anna, "solar21.de") == ["Solar21 GmbH"]
    assert await _found(chart, anna, "solar21") == ["Solar21", "Solar21 GmbH"]
    await chart.forget()
    chart.bridge.unknown_fields = {"website"}
    assert await _found(chart, anna, "solar21.de") == []


# ----------------------------------------------------- only what is visible decides


MAIL = "e.klein@solar21.de"


@pytest.mark.parametrize("own_login", [False, True])
async def test_a_hidden_holder_of_a_key_splits_nothing(chart: Chart, own_login: bool) -> None:
    await chart.on("desk")
    eva = await chart.ref("Eva Klein", kind="person")
    desk = await chart.ref("Eva Klein", kind="person", system="desk")
    for ref in (eva, desk):
        await chart.key(ref, "mail", MAIL)
    private = await chart.ref("Klein, Eva", kind="person", only_when_named=True)
    await chart.key(private, "mail", MAIL)
    await chart.link(await chart.ref("INV1", "account.move"), private)
    await chart.rejoin()
    anna = await chart.person("anna", "contacts", desk=True)
    ben = await chart.person("ben", "contacts", "accounting", desk=True)
    if own_login:
        # Her login is asked about the private person, and does not show them.
        await chart.acme.credential(owner=anna)
        await chart.opens()
    assert {r.ref_id for r in (await _thing(chart, anna, eva)).records} == {eva, desk}
    assert len((await _thing(chart, ben, eva)).records) == 1
    async with chart.asks(anna) as (db, sight):
        assert (await suggestions(db, sight)).pairs == []
    async with chart.asks(ben) as (db, sight):
        assert {one.reason for one in (await suggestions(db, sight)).pairs} == {"mail"}


@pytest.mark.parametrize("own_login", [False, True])
@pytest.mark.parametrize("held", [joins.MOST_HELD, 25])
async def test_hidden_holders_of_a_key_take_no_suggestion_away(
    chart: Chart, monkeypatch: pytest.MonkeyPatch, own_login: bool, held: int
) -> None:
    """Of too many with one web address none is told: only the visible ones count."""
    monkeypatch.setattr(joins, "MOST_HELD", held)
    a, b = await chart.ref("Solar21"), await chart.ref("Solar Nord")
    for ref in (a, b):
        await chart.key(ref, "domain", "solar21.de")
    anna = await chart.person("anna", *(() if own_login else ("contacts",)))
    if own_login:
        await chart.acme.credential(owner=anna)
        await chart.opens(a, b)
    told = []
    for more in (0, 8, 1, 31):
        for _ in range(more):
            hidden = await chart.ref("Solar", entry=f"{chart.keys['odoo']}:elsewhere")
            await chart.key(hidden, "domain", "solar21.de")
        await chart.rejoin()
        await chart.forget()
        async with chart.asks(anna) as (db, sight):
            pairs = (await suggestions(db, sight)).pairs
        told.append([{one.a.ref_id, one.b.ref_id} for one in pairs])
    assert told == [[{a, b}]] * 4
    # Also when theirs are the last the database comes to.
    async with chart.acme.app_session(chart.acme.tenant) as db:
        await db.execute(delete(m.WorldKey).where(m.WorldKey.ref_id.in_([a, b])))
    for ref in (a, b):
        await chart.key(ref, "domain", "solar21.de")
    await chart.rejoin()
    async with chart.asks(anna) as (db, sight):
        pairs = (await suggestions(db, sight)).pairs
    assert [{one.a.ref_id, one.b.ref_id} for one in pairs] == [{a, b}]
    if not own_login:
        # Eleven visible ones are too many.
        for n in range(9):
            await chart.key(await chart.ref(f"Solar {n}"), "domain", "solar21.de")
        await chart.rejoin()
        async with chart.asks(anna) as (db, sight):
            assert (await suggestions(db, sight)).pairs == []


async def test_what_a_hidden_record_holds_together_is_suggested(chart: Chart) -> None:
    """A and B have one VAT id, and B is A2. Without the hidden one, which is said to be
    both A and A2, nobody could tell which of these B is."""
    await chart.on("desk")
    a, a2 = await chart.ref("Solar21"), await chart.ref("Solar21 GmbH")
    b = await chart.ref("Solar21", system="desk")
    hidden = await chart.ref("Secret", system="desk", entry=f"{chart.keys['desk']}:other")
    for ref in (a, b):
        await chart.key(ref, "vat", VAT)
    await chart.said(b, a2)
    anna = await chart.person("anna", "contacts", desk=True)

    async def told() -> list[set[uuid.UUID]]:
        async with chart.asks(anna) as (db, sight):
            pairs = (await suggestions(db, sight)).pairs
        return [{one.a.ref_id, one.b.ref_id} for one in pairs]

    assert await told() == [{a, b}]
    await chart.said(a, hidden)
    await chart.said(a2, hidden)
    assert await told() == [{a, b}]


async def test_a_company_below_somebody_hidden_is_a_suggestion(chart: Chart) -> None:
    """Joined for certain, as the hidden one is no company; who does not see them can only
    tell that there is one above."""
    await chart.on("desk")
    a, b = await chart.ref("Solar21"), await chart.ref("Solar21", system="desk")
    above = await chart.ref("Eva", kind="person", entry=f"{chart.keys['odoo']}:elsewhere")
    await chart.link(a, above)
    await chart.join(a, b)
    async with chart.acme.app_session(chart.acme.tenant) as db:
        assert list(await db.scalars(select(m.WorldJoin.certainty))) == ["sure"]
    anna = await chart.person("anna", "contacts", desk=True)
    assert len((await _thing(chart, anna, a)).records) == 1
    async with chart.asks(anna) as (db, sight):
        pairs = (await suggestions(db, sight)).pairs
    assert [{one.a.ref_id, one.b.ref_id} for one in pairs] == [{a, b}]


@pytest.mark.parametrize("most", [1, read.MOST_LINKED])
async def test_of_two_links_the_same_one_is_shown_every_time(
    chart: Chart, monkeypatch: pytest.MonkeyPatch, most: int
) -> None:
    """However the database has them, and also when it takes only some of them."""
    monkeypatch.setattr(read, "MOST_LINKED", most)
    told = []
    kinds = ("works_at", "part_of", "concerns", "belongs_to")
    ways = [(outward, kind) for outward in (True, False) for kind in kinds]
    anna = await chart.person("anna", "contacts")
    for order in (ways, ways[::-1]):
        a, b = await chart.ref("A"), await chart.ref("B")
        for outward, kind in order:
            await chart.link(*((a, b) if outward else (b, a)), kind)
        told.append([(one.kind, one.outward) for one in (await _thing(chart, anna, a)).links])
    assert told == [[("belongs_to", False)]] * 2


async def test_a_record_shown_by_its_name_names_nobody(chart: Chart) -> None:
    """Whose order it is stands in a field: whether the login may read that one, nobody
    can tell once it may not read some."""
    firm, order = await chart.ref("Solar21"), await chart.ref("S1", "sale.order")
    await chart.link(order, firm)
    anna = await chart.person("anna", "contacts")
    await chart.acme.credential(owner=anna)
    await chart.opens(order)

    async def told() -> list[Any]:
        await chart.forget()
        links = [await _linked_to(chart, anna, one) for one in (firm, order)]
        ways = [await _way(chart, anna, *pair) for pair in ((firm, order), (order, firm))]
        return [*links, *ways, await _found(chart, anna, "s1")]

    assert await told() == [["S1"], ["Solar21"], ["Solar21", "S1"], ["S1", "Solar21"], ["S1"]]
    chart.bridge.unknown_fields = {"amount_total"}
    assert await told() == [[], [], None, None, ["S1"]]


async def test_what_was_said_of_a_hidden_record_changes_nothing(chart: Chart) -> None:
    """ "A is not H" and "B is H" would keep A and B apart."""
    await chart.on("desk")
    a, b = await chart.ref("A"), await chart.ref("B", system="desk")
    h = await chart.ref("H", system="desk", entry=f"{chart.keys['desk']}:other")
    await chart.said(a, h, "different")
    await chart.said(a, b)
    await chart.said(b, h)
    anna = await chart.person("anna", "contacts", desk=True)
    thing = await _thing(chart, anna, a)
    assert {r.ref_id for r in thing.records} == {a, b}
    assert [(c.verdict, c.other.name) for c in thing.corrections] == [("same", "A")]
    async with chart.asks(anna) as (db, sight):
        assert (await suggestions(db, sight)).pairs == []


async def test_a_pair_somebody_decided_is_no_suggestion(chart: Chart) -> None:
    """Also where it rests, as another decision stands against it."""
    await chart.on("desk")
    a, b = await chart.ref("A"), await chart.ref("B", system="desk")
    c = await chart.ref("C", system="desk")
    await chart.said(a, c, "different")
    await chart.said(b, c)
    await chart.said(a, b)
    await chart.key(a, "domain", "a.example")
    await chart.key(b, "domain", "a.example")
    await chart.rejoin()
    async with chart.acme.app_session(chart.acme.tenant) as db:
        assert "person" in set(
            await db.scalars(select(m.WorldJoin.rule).where(m.WorldJoin.certainty == "likely"))
        )
    anna = await chart.person("anna", "contacts", desk=True)
    async with chart.asks(anna) as (db, sight):
        assert (await suggestions(db, sight)).pairs == []


def test_every_reason_has_a_text_in_the_answer() -> None:
    from typing import get_args

    from oc8.schemas.dto import WorldSuggestionDTO
    from oc8.world.keys import RULES

    allowed = get_args(WorldSuggestionDTO.model_fields["reason"].annotation)
    assert set(allowed) == {*RULES, joins.BY_PERSON}


async def test_a_suggestion_with_an_own_login_needs_both_confirmed(chart: Chart) -> None:
    await chart.on("desk")
    a, b = await chart.ref("Solar21"), await chart.ref("Solar 21", system="desk")
    await chart.join(a, b, "likely")
    anna = await chart.person("anna", desk=True)
    login = await chart.acme.credential(owner=anna)
    await chart.opens()
    async with chart.asks(anna) as (db, sight):
        assert (await suggestions(db, sight)).pairs == []
    await chart.opens(a)
    await chart.acme.change(m.Credential, login, name="Again")
    async with chart.asks(anna) as (db, sight):
        assert len((await suggestions(db, sight)).pairs) == 1


async def _call(
    chart: Chart, method: str, path: str, who: str = ADMIN, role: str = "org_admin", **asked: Any
) -> Any:
    async with api() as client:
        return await client.request(
            method, f"{URL}{path}", headers=headers(chart.acme.tenant, who, role), **asked
        )


async def _pair(chart: Chart) -> tuple[uuid.UUID, uuid.UUID]:
    await chart.on("desk")
    a, b = await chart.ref("Solar21"), await chart.ref("Solar 21", system="desk")
    return a, b


async def test_a_correction_needs_both_sides_visible(chart: Chart) -> None:
    a, b = await _pair(chart)
    await chart.person("anna", "contacts")
    pair = {"a": str(a), "b": str(b)}
    said = {**pair, "verdict": "same"}
    unknown = {**said, "b": str(uuid.uuid4())}
    # As administrator by role, and with one side only.
    for who in (ADMIN, "anna@acme.test"):
        answers = [await _call(chart, "POST", "/corrections", who, json=j) for j in (said, unknown)]
        answers += [await _call(chart, "DELETE", "/corrections", who, params=pair)]
        assert {r.status_code for r in answers} == {404}
        assert len({r.text for r in answers}) == 1
    async with chart.acme.app_session(chart.acme.tenant) as db:
        assert not (await db.scalars(select(m.WorldCorrection))).all()


async def test_a_correction_is_shown_with_the_thing_and_taken_back(chart: Chart) -> None:
    a, b = await _pair(chart)
    ben = await chart.person("ben", "contacts", desk=True)
    anna = await chart.person("anna", "contacts")
    pair = {"a": str(a), "b": str(b)}
    who = "ben@acme.test"
    r = await _call(chart, "POST", "/corrections", who, json={**pair, "verdict": "same"})
    assert r.status_code == 204, r.text
    thing = await _thing(chart, ben, a)
    assert len(thing.records) == 2
    [said] = thing.corrections
    assert (said.verdict, {said.ref_id, said.other.ref_id}) == ("same", {a, b})
    # Nothing of it for who sees one side only.
    hers = await _thing(chart, anna, a)
    assert hers.corrections == [] and len(hers.records) == 1
    r = await _call(chart, "POST", "/corrections", who, json={**pair, "verdict": "different"})
    assert r.status_code == 204
    [said] = (await _thing(chart, ben, b)).corrections
    assert (said.ref_id, said.other.ref_id, said.verdict) == (b, a, "different")
    # Without its other side on the map it cannot be taken back, and is not offered.
    async with chart.acme.app_session(chart.acme.tenant) as db:
        gone = await db.get_one(m.WorldRef, a)
        record_id = gone.record_id
        await db.delete(gone)
    assert (await _thing(chart, ben, b)).corrections == []
    again = await chart.ref("Solar21", record_id=record_id)
    pair["a"] = str(again)
    assert len((await _thing(chart, ben, b)).corrections) == 1
    assert (await _call(chart, "DELETE", "/corrections", who, params=pair)).status_code == 204
    assert (await _thing(chart, ben, b)).corrections == []
    assert (await _call(chart, "DELETE", "/corrections", who, params=pair)).status_code == 404


async def test_the_head_of_a_department_may_correct(chart: Chart) -> None:
    """Also one by seat: who may decide there. A look at it is not enough, nor one's
    own personal department."""
    a, b = await _pair(chart)
    ben = await chart.person("ben", "contacts", desk=True)
    said = {"a": str(a), "b": str(b), "verdict": "same"}
    seat, team = m.OrgMemberDepartment, m.Department

    async def asks(role: str = "operator") -> int:
        r = await _call(chart, "POST", "/corrections", "ben@acme.test", role, json=said)
        return int(r.status_code)

    async def change(table: Any, **values: Any) -> None:
        async with chart.acme.app_session(chart.acme.tenant) as db:
            his = select(seat.department_id).where(seat.member_id == ben)
            mine = seat.member_id == ben if table is seat else team.id.in_(his)
            await db.execute(update(table).where(mine).values(**values))

    await change(seat, seat_role="dept_viewer")
    assert (await asks(), await asks("dept_manager")) == (403, 204)
    await change(seat, seat_role="dept_approver")
    assert await asks() == 204
    r = await _call(
        chart, "DELETE", "/corrections", "ben@acme.test", "operator", params={**said, "verdict": ""}
    )
    assert r.status_code == 204
    # Only what he sees, all the same.
    hidden = await chart.ref("INV1", "account.move")
    r = await _call(
        chart, "POST", "/corrections", "ben@acme.test", "operator", json={**said, "b": str(hidden)}
    )
    assert r.status_code == 404
    await change(team, kind="personal", owner_member_id=ben, frame={"closed": True})
    assert await asks() == 403
    await change(team, kind="standard", owner_member_id=None, frame={})
    await change(seat, revoked_at=ago())
    assert await asks() == 403


@pytest.mark.parametrize("own_login", [False, True])
async def test_a_refused_correction_takes_the_same_work_whatever_is_hidden(
    chart: Chart, own_login: bool
) -> None:
    a, _ = await _pair(chart)
    hidden = await chart.ref("Secret", "account.move")
    private = await chart.ref("Eva", kind="person", only_when_named=True)
    ben = await chart.person("ben", "contacts")
    if own_login:
        await chart.acme.credential(owner=ben)
        await chart.opens(a)
    asked: list[tuple[int, int, str]] = []
    for method in ("POST", "DELETE"):
        for b in (uuid.uuid4(), hidden, private):
            await chart.forget()
            chart.bridge.calls.clear()
            pair = {"a": str(a), "b": str(b)}
            with statements() as made:
                r = await _call(
                    chart,
                    method,
                    "/corrections",
                    "ben@acme.test",
                    **(
                        {"json": {**pair, "verdict": "same"}}
                        if method == "POST"
                        else {"params": pair}
                    ),
                )
            assert r.status_code == 404
            asked.append((len(made), len(chart.bridge.calls), r.text))
    assert len(set(asked)) == 1, asked


async def test_a_correction_with_something_hidden_costs_no_other_statement(chart: Chart) -> None:
    """How long a view takes would tell of it."""
    a, b = await chart.ref("A"), await chart.ref("B")
    hidden = await chart.ref("INV1", "account.move")
    anna = await chart.person("anna", "contacts")
    await chart.said(b, hidden)
    made = []
    for ref in (a, b):
        with statements() as some:
            assert (await _thing(chart, anna, ref)).corrections == []
        made.append(len(some))
    assert made[0] == made[1]


@pytest.mark.parametrize(
    ("path_", "params"),
    [
        ("/search", {"q": "so\0lar"}),
        ("/search", {"q": "solar", "kinds": "com\0pany"}),
        ("/changes", {"since": "2026-01-01T00:00:00Z", "kinds": "\0"}),
        ("/changes", {"since": "0001-01-01T00:00:00+14:00"}),
        ("/changes", {"since": "9999-12-31T23:59:59-14:00"}),
    ],
)
async def test_what_the_database_cannot_take_is_refused(
    chart: Chart, path_: str, params: dict[str, str]
) -> None:
    await chart.ref("Solar21")
    await chart.person("anna", "contacts")
    r = await _call(chart, "GET", path_, "anna@acme.test", params=params)
    assert r.status_code == 422, r.text


async def test_any_time_the_database_knows_may_be_asked_for(chart: Chart) -> None:
    firm = await chart.ref("Solar21")
    await chart.event(firm, "created")
    await chart.person("anna", "contacts")
    for since, lines in (("0001-01-01T00:00:00Z", 1), ("9999-12-31T23:59:59Z", 0)):
        r = await _call(chart, "GET", "/changes", "anna@acme.test", params={"since": since})
        assert (r.status_code, len(r.json()["lines"])) == (200, lines)


async def test_what_cannot_be_one_thing_and_a_busy_map(
    chart: Chart, monkeypatch: pytest.MonkeyPatch
) -> None:
    a, b = await _pair(chart)
    person = await chart.ref("Eva", kind="person", system="desk")
    await chart.person("ben", "contacts", desk=True)
    said = {"a": str(a), "verdict": "same"}
    for other in (a, person):
        r = await _call(
            chart, "POST", "/corrections", "ben@acme.test", json={**said, "b": str(other)}
        )
        assert (r.status_code, r.json()["detail"]) == (422, {"code": "not_comparable"}), r.text

    async def busy(*_: Any, **__: Any) -> None:
        raise joins.MapBusy

    monkeypatch.setattr("oc8.api.v1.world.correct", busy)
    r = await _call(chart, "POST", "/corrections", "ben@acme.test", json={**said, "b": str(b)})
    assert (r.status_code, r.json()["detail"]) == (409, {"code": "try_again"})


# --------------------------------------------------------------------------- the routes


async def test_hidden_and_unknown_are_one_answer(chart: Chart) -> None:
    seen = await chart.ref("Solar21")
    hidden = await chart.ref("INV1", "account.move")
    await chart.person("anna", "contacts")
    unknown = uuid.uuid4()
    who = "anna@acme.test"
    answers = [
        *[await _call(chart, "GET", f"/things/{ref}", who) for ref in (hidden, unknown)],
        *[
            await _call(chart, "GET", "/path", who, params={"a": str(seen), "b": str(ref)})
            for ref in (hidden, unknown)
        ],
    ]
    assert {(r.status_code, r.text) for r in answers} == {(404, answers[0].text)}
    assert "INV1" not in answers[0].text


async def test_hidden_and_unknown_take_the_same_queries(chart: Chart) -> None:
    from sqlalchemy import event

    hidden = await chart.ref("INV1", "account.move")
    anna = await chart.person("anna", "contacts")
    ran: list[list[str]] = []
    for ref_id in (hidden, uuid.uuid4()):
        async with chart.asks(anna) as (db, sight):
            said: list[str] = []
            engine = (await db.connection()).sync_engine
            event.listen(engine, "before_cursor_execute", lambda *a, said=said: said.append(a[2]))
            assert await view(db, sight, ref_id) is None
        ran.append(said)
    assert ran[0] == ran[1] and ran[0]


async def test_the_routes_answer_by_the_persons_own_rights(chart: Chart) -> None:
    firm = await chart.ref("Solar21", facts={"city": "Bonn"})
    order = await chart.ref("S1", "sale.order")
    await chart.link(order, firm)
    await chart.event(firm, "created")
    await chart.person("anna", "contacts", "sales")
    asked = {
        "/search": {"q": "solar"},
        f"/things/{firm}": {},
        "/path": {"a": str(firm), "b": str(order)},
        "/changes": {"since": ago(days=1).isoformat()},
        "/suggestions": {},
    }
    answers = {}
    for path_, params in asked.items():
        r = await _call(chart, "GET", path_, "anna@acme.test", params=params)
        assert r.status_code == 200, r.text
        answers[path_] = r.json()
        # An administrator without a release.
        r = await _call(chart, "GET", path_, params=params)
        assert "Solar21" not in r.text and "S1" not in r.text
    # What an answer was made from is for runs, not for a browser.
    assert "made" not in repr(answers).lower() and chart.keys["odoo"] not in repr(answers)
    assert answers["/search"]["hits"][0]["record"]["name"] == "Solar21"
    thing = answers[f"/things/{firm}"]
    assert [fact["value"] for fact in thing["records"][0]["facts"]] == ["Bonn"]
    assert thing["links"][0]["record"]["name"] == "S1"
    assert [step["record"]["name"] for step in answers["/path"]["steps"]] == ["Solar21", "S1"]
    assert answers["/changes"]["lines"][0]["what"] == "created"


async def test_the_right_alone_shows_nothing(chart: Chart) -> None:
    """`world:view`, which every member holds, without a release and without a login of
    one's own: at every reading endpoint, of what is there and of what is not."""
    from oc8.api.v1.world import _VIEW, router

    firm, order = await chart.ref("Solar21"), await chart.ref("S1", "sale.order")
    await chart.link(order, firm)
    await chart.event(firm, "created")
    await chart.on("desk")
    await chart.join(firm, await chart.ref("Solar 21", system="desk"), "likely")
    # The organisation has a login, and somebody else their own.
    ben = await chart.person("ben", *ALL_ODOO)
    await chart.acme.credential(owner=ben)
    await chart.acme.person("anna@acme.test", await chart.acme.team("Without a release"))
    unknown = str(uuid.uuid4())
    asked: dict[str, tuple[dict[str, str], Any]] = {
        "/search": ({"q": "solar"}, "hits"),
        "/changes": ({"since": ago(days=9).isoformat()}, "lines"),
        "/suggestions": ({}, "pairs"),
        "/systems": ({}, "systems"),
        "/state": ({}, "kinds"),
        "/path": ({"a": str(firm), "b": str(order)}, None),
        "/things": ({"kind": "company"}, "hits"),
        "/notes/mine": ({}, "notes"),
        "/things/{ref_id}": ({}, None),
        "/things/{ref_id}/links": ({"kind": "order"}, None),
        "/things/{ref_id}/history": ({}, None),
        "/things/{ref_id}/queries": ({}, None),
    }
    # Two are open to all, as they also tell of what is their own.
    routes: list[Any] = [
        r
        for r in router.routes
        if r.dependencies == _VIEW or r.path in ("/world/state", "/world/notes/mine")  # type: ignore[attr-defined]
    ]
    reading = {r.path.removeprefix("/world") for r in routes if "GET" in r.methods}
    assert reading == asked.keys()
    # Neither whom a department has, nor whom nobody has seen before.
    for who in ("anna@acme.test", "new@acme.test"):
        for path_, (params, holds) in asked.items():
            told = []
            for one in (str(firm), unknown):
                of = {**params, "a": one} if "a" in params else params
                r = await _call(chart, "GET", path_.format(ref_id=one), who, "member", params=of)
                told.append((r.status_code, r.json()))
            assert told[0] == told[1], path_
            if holds is None:
                assert told[0] == (404, {"detail": {"code": "nothing_to_see"}}), path_
            else:
                assert told[0][0] == 200, path_
                # Not even that there is something they do not see.
                assert not any(told[0][1].values()), path_
        for one in (str(firm), unknown):
            r = await _call(chart, "POST", f"/things/{one}/queries/open_invoices", who, "member")
            assert (r.status_code, r.json()) == (404, {"detail": {"code": "nothing_to_see"}})
    assert chart.bridge.calls == []


# ------------------------------------------------------------------------ the only door

#: What may name the map's tables, and why. Whatever else reads them passes over the
#: asker's rights: what it wants to know it asks `world.read`.
NAMES_THE_TABLES = {
    # The door, and who is behind it.
    "world/sight.py",
    "world/read.py",
    "world/things.py",
    "world/ways.py",
    # What a source's records are called, and the link to them.
    "world/looks.py",
    # Which visible records a member's own mails have to do with.
    "world/own/read.py",
    # Fill the map, and answer nobody.
    "world/fetch.py",
    "world/joins.py",
    "world/retention.py",
    "world/sources.py",
    "world/sync.py",
    "world/touches.py",
    "world/write.py",
    # Leave ids of what fits a watch, and say what has to be asked before it is told.
    "world/watch/arrivals.py",
    "world/watch/around.py",
    "world/watch/match.py",
    "world/watch/rights.py",
    "world/watch/run.py",
    # Which entry an agent is started at, once `knows.py` said that both may know of it.
    "world/watch/starting.py",
    # Whether a source holds anything, and its state, for whoever set it up.
    "world/preview.py",
    "api/v1/world.py",
    # Which sources are read just now: of others nobody would hear.
    "world/watch/choices.py",
    # Whether a system is read anew: what is watched there may come back.
    "world/watch/store.py",
    # Told of a source that stopped.
    "notifications/events.py",
    # The tables themselves, and what of them goes into a backup.
    "models/__init__.py",
    "models/world.py",
    # Its hits go with the event.
    "models/world_watch.py",
    "backup/oscar.py",
    "backup/tables.py",
}
OF_SOURCES_ONLY = {
    "api/v1/world.py",
    "notifications/events.py",
    "world/watch/choices.py",
    "world/watch/store.py",
}


_OF_RECORDS = ("Ref", "Key", "Link", "Join", "Correction", "Event", "Touch")
_TABLES = (*_OF_RECORDS, "Source", "Cursor")


def _names(source: str, tables: tuple[str, ...]) -> bool:
    """Whether the code names one of the tables: a model, or as text, in a query or put
    together. A star import may bring any."""
    models = {f"World{table}" for table in tables}
    either = "|".join(tables)
    spelled = re.compile(rf"\b(?:world_(?:{either})|World(?:{either}))\b|world_$", re.IGNORECASE)
    tree = ast.parse(source)
    comments = {id(node.value) for node in ast.walk(tree) if isinstance(node, ast.Expr)}
    return any(
        (isinstance(node, ast.Attribute) and node.attr in models)
        or (isinstance(node, ast.Name) and node.id in models)
        or (isinstance(node, ast.alias) and node.name in models)
        or (
            isinstance(node, ast.ImportFrom)
            and (node.module or "").startswith(("oc8.models", "oc8.world"))
            and node.names[0].name == "*"
        )
        or (
            isinstance(node, ast.Constant)
            and isinstance(node.value, str)
            and id(node) not in comments
            and spelled.search(node.value) is not None
        )
        for node in ast.walk(tree)
    )


#: What gives references out, before or after asking who may see them: for the door.
OF_THE_DOOR = {"askable", "confirmed", "naming", "released", "visible", "visible_refs"}
USES_THE_DOOR = {
    "world/read.py",
    "world/things.py",
    "world/ways.py",
    "world/own/read.py",
    # The one place that says whether a member may know of a hit of their watch.
    "world/watch/knows.py",
    # What it asks about: looked up among what the member sees alone, so that neither a limit
    # nor the time tells how much is hidden.
    "world/watch/around.py",
    "world/watch/rights.py",
    "api/v1/world.py",
}


def _uses_the_door(source: str) -> bool:
    tree = ast.parse(source)
    mods = ("sight", "read")
    return any(
        (
            isinstance(node, ast.ImportFrom)
            and (node.module or "").startswith("oc8.world")
            and not OF_THE_DOOR.isdisjoint(alias.name for alias in node.names)
        )
        or (isinstance(node, ast.Attribute) and node.attr == "visible_refs")
        or (
            isinstance(node, ast.Attribute)
            and node.attr in OF_THE_DOOR
            and isinstance(node.value, ast.Name | ast.Attribute)
            and getattr(node.value, "id", getattr(node.value, "attr", "")) in mods
        )
        or (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "getattr"
            and any(isinstance(arg, ast.Constant) and arg.value in OF_THE_DOOR for arg in node.args)
        )
        for node in ast.walk(tree)
    )


def _all_code() -> dict[str, str]:
    root = Path(oc8.__file__).parent
    capas = root.parents[2] / "capas"
    found = {str(p.relative_to(root)): p.read_text() for p in root.rglob("*.py")}
    of_capas = {
        f"capas/{p.relative_to(capas)}": p.read_text()
        for p in capas.rglob("*.py")
        if not {"tests", "node_modules", ".venv"} & set(p.parts)
    }
    assert found and of_capas
    return found | of_capas


async def test_only_these_ask_for_references() -> None:
    assert {name for name, source in _all_code().items() if _uses_the_door(source)} == (
        USES_THE_DOOR
    )
    for uses in (
        "from oc8.world.sight import visible",
        "from oc8.world.read import visible_refs as v",
        "from oc8.world import read\nread.visible_refs(1)",
        "from oc8.world import sight\nsight.askable(1)",
        "import oc8\noc8.world.sight.askable(1)",
        "getattr(read, 'visible_refs')",
    ):
        assert _uses_the_door(uses), uses


async def test_only_these_read_the_tables_of_the_map() -> None:
    sources = _all_code()
    assert {name for name, source in sources.items() if _names(source, _TABLES)} == (
        NAMES_THE_TABLES
    )
    assert not [name for name in OF_SOURCES_ONLY if _names(sources[name], _OF_RECORDS)]
    # Not blind to either way of naming one.
    for reads in (
        "m.WorldRef.name",
        "text('SELECT * FROM world_event')",
        "text('select * from WORLD_REF')",
        "from x import WorldKey",
        "from oc8.models import *",
        "from oc8.models.world import *",
        "getattr(m, 'WorldRef')",
        "f'SELECT * FROM world_{name}'",
        "'world_' + name",
    ):
        assert _names(reads, _OF_RECORDS), reads

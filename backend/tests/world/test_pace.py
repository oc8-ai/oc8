"""Questions with an own login to a system over the internet: 2 s to open its session, then
0.2 s a call and four at once. And how many calls each of them makes."""

from __future__ import annotations

import asyncio
import time
import uuid
from collections.abc import Awaitable, Callable
from typing import Any

import pytest
from sqlalchemy import delete, select

from oc8 import models as m
from oc8.agent import mcp_pool
from oc8.agent.mcp_client import McpToolError
from oc8.world import read
from oc8.world import sight as sight_module
from oc8.world.read import (
    MOST_LINKED,
    changes,
    history,
    links,
    path,
    search,
    suggestions,
    things,
    view,
)
from oc8.world.sight import confirmed
from tests.world.chart import ENTITIES, Chart, ago
from tests.world.source import Pace
from tests.world.test_read import _call

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("redis_url")]

MAIL = "eva@klein.de"


async def _map(chart: Chart, *released: str) -> tuple[uuid.UUID, dict[str, uuid.UUID]]:
    """Somebody whose own login opens all seven kinds, and what is there for them: a
    private customer who has two entries, and a firm."""
    there = {
        "firm": await chart.ref("Klein Bau"),
        "order": await chart.ref("S1", "sale.order"),
        "second": await chart.ref("S2", "sale.order"),
        "eva": await chart.ref("Eva Klein", kind="person", only_when_named=True),
        "hers": await chart.ref("S3", "sale.order"),
        "again": await chart.ref("Eva Klein", kind="person"),
    }
    for order, of in (("order", "firm"), ("second", "firm"), ("hers", "eva")):
        await chart.link(there[order], there[of])
    for one in ("eva", "again"):
        await chart.key(there[one], "mail", MAIL)
    await chart.event(there["order"], "created", ago(hours=1))
    await chart.rejoin()
    anna = await chart.person("anna", *released)
    await chart.acme.credential(owner=anna)
    await chart.opens(*there.values())
    for kind in (*ENTITIES, "crm.lead", "project.project"):
        chart.bridge.records.setdefault(kind, [])
    return anna, there


Ask = Callable[..., Awaitable[Any]]

#: What is asked, how much of the answer there has to be, the most calls, and the seconds
#: it may wait for the system with the session open.
QUESTIONS: dict[str, tuple[Callable[[dict[str, uuid.UUID]], Ask], Callable[[Any], int], int, float]]
QUESTIONS = {
    "search": (
        lambda there: lambda db, sight: search(db, sight, "klein"),
        lambda found: len(found.hits),
        20,
        3,
    ),
    "changes": (
        lambda there: lambda db, sight: changes(db, sight, ago(days=1)),
        lambda found: len(found.lines),
        14,
        3,
    ),
    "view": (
        lambda there: lambda db, sight: view(db, sight, there["firm"]),
        lambda thing: len(thing.links),
        24,
        4,
    ),
    "things": (
        lambda there: lambda db, sight: things(db, sight, "order"),
        lambda found: len(found.hits),
        20,
        3,
    ),
    "links": (
        lambda there: (
            lambda db, sight: links(db, sight, there["firm"], ["order"], most=MOST_LINKED)
        ),
        lambda found: len(found.links),
        24,
        4,
    ),
    "history": (
        lambda there: lambda db, sight: history(db, sight, there["firm"]),
        lambda found: len(found.lines),
        24,
        4,
    ),
    "suggestions": (
        lambda there: suggestions,
        lambda found: len(found.pairs),
        24,
        4,
    ),
    "path": (
        lambda there: lambda db, sight: path(db, sight, there["order"], there["second"]),
        lambda way: len(way.steps),
        48,
        6,
    ),
}
THERE = {
    "search": 3,
    "changes": 1,
    "view": 2,
    "things": 3,
    "links": 2,
    "history": 1,
    "suggestions": 1,
    "path": 3,
}


@pytest.mark.parametrize("name", QUESTIONS)
async def test_a_slow_system_answers_in_time(chart: Chart, name: str) -> None:
    anna, there = await _map(chart)
    question, count, _, within_s = QUESTIONS[name]
    ask = question(there)
    pace = chart.bridge.pace = Pace()
    for opened in (False, True):
        await chart.forget()
        waited_s = pace.waited_s
        async with chart.asks(anna) as (db, sight):
            answer = await ask(db, sight)
            assert (sight.silent, answer and count(answer)) == (set(), THERE[name])
        assert 0 < pace.waited_s - waited_s < within_s + (0 if opened else 2.5)


@pytest.mark.parametrize(("nth", "takes_s"), [(0, 2.5), (10, 3.5)])
async def test_one_slow_call_cuts_nothing_off(chart: Chart, nth: int, takes_s: float) -> None:
    """In the first step, or in a later one."""
    anna, _ = await _map(chart)
    chart.bridge.pace = Pace(is_open=True, outliers={nth: takes_s})
    async with chart.asks(anna) as (db, sight):
        found = await search(db, sight, "klein")
    assert (len(found.hits), found.silent) == (THERE["search"], [])
    assert chart.bridge.pace.is_open


async def test_only_a_path_has_more_time(chart: Chart, monkeypatch: pytest.MonkeyPatch) -> None:
    anna, there = await _map(chart)
    assert read.PATH_WITHIN_S == 2 * sight_module.WITHIN_S
    monkeypatch.setattr(sight_module, "WITHIN_S", 0.3)
    monkeypatch.setattr(read, "PATH_WITHIN_S", 10)
    silent = {}
    for name in ("view", "path"):
        chart.bridge.pace = Pace(is_open=True)
        await chart.forget()
        async with chart.asks(anna) as (db, sight):
            answer = await QUESTIONS[name][0](there)(db, sight)
        silent[name] = (answer is not None, sight.silent)
    assert silent == {"view": (False, {"odoo"}), "path": (True, set())}


@pytest.mark.parametrize("released", [(), ("contacts",)])
async def test_no_question_makes_more_calls_than_a_system_can_take(
    chart: Chart, released: tuple[str, ...]
) -> None:
    anna, there = await _map(chart, *released)
    made = {}
    for name, (question, *_) in QUESTIONS.items():
        await chart.forget()
        chart.bridge.calls.clear()
        async with chart.asks(anna) as (db, sight):
            assert await question(there)(db, sight)
        made[name] = len(chart.bridge.calls)
    most = {name: calls for name, (_, _, calls, _) in QUESTIONS.items()}
    assert all(made[name] <= most[name] for name in made), (made, most)


async def test_what_may_be_the_same_as_a_thing_costs_it_no_call(chart: Chart) -> None:
    """Nor does what is open there."""
    anna, there = await _map(chart)
    made = []
    for more in (False, True):
        if more:
            other = await chart.ref("Klein GmbH")
            for one in (there["firm"], other):
                await chart.key(one, "domain", "klein.de")
            await chart.acme.change(m.WorldRef, there["order"], is_open=True)
            await chart.opens(*there.values(), other)
            for kind in ("crm.lead", "project.project"):
                chart.bridge.records[kind] = []
        await chart.forget()
        chart.bridge.calls.clear()
        async with chart.asks(anna) as (db, sight):
            thing = await view(db, sight, there["firm"])
        assert thing
        assert (len(thing.suggestions), len(thing.open)) == ((1, 1) if more else (0, 0))
        made.append(len(chart.bridge.calls))
    # As many as it took without either of them.
    assert made == [23, 23]


async def test_opening_a_session_takes_nothing_from_the_time_to_answer(
    chart: Chart, monkeypatch: pytest.MonkeyPatch
) -> None:
    anna, _ = await _map(chart)
    monkeypatch.setattr(sight_module, "WITHIN_S", 1.5)
    chart.bridge.pace = Pace(opens_s=2, call_s=0.01)
    async with chart.asks(anna) as (db, sight):
        found = await search(db, sight, "klein")
    assert (len(found.hits), found.silent) == (3, [])


async def test_a_session_that_does_not_open_is_waited_for_once(
    chart: Chart, monkeypatch: pytest.MonkeyPatch
) -> None:
    anna, there = await _map(chart, "contacts")
    monkeypatch.setattr(sight_module, "OPENS_WITHIN_S", 0.3)
    chart.bridge.pace = Pace(opens_s=60)
    began = time.monotonic()
    async with chart.asks(anna) as (db, sight):
        thing = await view(db, sight, there["firm"])
    assert time.monotonic() - began < 20
    # What a release shows is there without the system.
    assert thing and thing.silent == ["odoo"] and not thing.links
    assert not chart.bridge.calls


async def test_the_sessions_of_all_systems_open_at_the_same_time(
    chart: Chart, monkeypatch: pytest.MonkeyPatch
) -> None:
    await chart.on("odoo2", of="odoo")
    anna, _ = await _map(chart)
    opening = most = opened = 0

    async def warm(*_: Any, **__: Any) -> bool:
        nonlocal opening, most, opened
        opening, opened = opening + 1, opened + 1
        most = max(most, opening)
        await asyncio.sleep(0.1)
        opening -= 1
        return True

    monkeypatch.setattr(mcp_pool, "warm", warm)
    async with chart.asks(anna) as (db, sight):
        assert len(sight.own) == 2
        await search(db, sight, "klein")
    assert (most, opened) == (2, 2)


async def test_a_kind_that_hangs_leaves_time_for_the_steps_after_it(
    chart: Chart, monkeypatch: pytest.MonkeyPatch
) -> None:
    anna, _ = await _map(chart)
    monkeypatch.setattr(sight_module, "WITHIN_S", 5)
    monkeypatch.setattr(sight_module, "_STEP_S", 0.1)
    answer = chart.bridge.call

    async def call(connection_id: uuid.UUID, **asked: Any) -> str:
        if asked["arguments"]["model"] == "account.move":
            await asyncio.sleep(60)
        return await answer(connection_id, **asked)

    monkeypatch.setattr(mcp_pool, "call", call)
    began = time.monotonic()
    async with chart.asks(anna) as (db, sight):
        found = await search(db, sight, "klein")
    assert (len(found.hits), found.silent) == (3, ["odoo"])
    assert time.monotonic() - began < 2.5


async def test_what_only_names_somebody_is_not_kept(chart: Chart) -> None:
    """The order names a person the login does not show. That an answer brought it must not
    make a later question another one: that would tell of the link."""
    anna, there = await _map(chart)
    refs = m.WorldRef.id == there["eva"], m.WorldRef.id == there["hers"]
    asked = []
    for linked in (True, False):
        if not linked:
            async with chart.acme.app_session(chart.acme.tenant) as db:
                link = m.WorldLink
                for row in await db.scalars(select(link).where(link.from_ref_id == there["hers"])):
                    await db.delete(row)
        await chart.opens(there["order"], there["hers"])
        await chart.forget()
        chart.bridge.calls.clear()
        for one, seen in zip(refs, (0, 1), strict=True):
            async with chart.asks(anna) as (db, sight):
                rows = list(await db.scalars(select(m.WorldRef).where(one)))
                assert len(await confirmed(db, sight, rows)) == seen
        asked.append((chart.bridge.asked("sale.order"), chart.bridge.sent()))
    assert asked[0] == asked[1]
    assert [int(rows[0].record_id)] in asked[0][0]


async def test_a_private_person_nobody_names_costs_no_call(chart: Chart) -> None:
    """The login shows them, the map does not."""
    anna, there = await _map(chart)
    told = []
    for more in (False, True):
        if more:
            alone = await chart.ref("Eva Klein", kind="person", only_when_named=True)
            await chart.key(alone, "mail", MAIL)
            await chart.opens(*there.values(), alone)
            for kind in ("crm.lead", "project.project"):
                chart.bridge.records[kind] = []
        for name, (question, *_) in QUESTIONS.items():
            await chart.forget()
            chart.bridge.calls.clear()
            async with chart.asks(anna) as (db, sight):
                answer = await question(there)(db, sight)
            told.append((name, answer, len(chart.bridge.calls)))
    assert told[: len(QUESTIONS)] == told[len(QUESTIONS) :]


@pytest.mark.parametrize("private", [True, False])
async def test_private_persons_nobody_names_take_no_place_among_the_keys(
    chart: Chart, private: bool
) -> None:
    """Two records of the system have the address, so that neither is sure to be the one
    of the desk. More persons are found whom only the login shows than keys are asked for."""
    await chart.on("desk")
    eva = await chart.ref("Eva Klein", kind="person", only_when_named=private)
    second = await chart.ref("Eva", kind="person")
    desk = await chart.ref("Eva", system="desk", kind="person")
    for one in (eva, second, desk):
        await chart.key(one, "mail", "z.eva@klein.de")
    order = await chart.ref("S1", "sale.order")
    await chart.link(order, eva)
    others = []
    for n in range(sight_module._MOST_KEYS + 2):
        others.append(await chart.ref(f"Klein {n}", kind="person", only_when_named=True))
        await chart.key(others[-1], "mail", f"a{n}@klein.de")
    anna = await chart.person("anna", desk=True)
    await chart.acme.credential(owner=anna)
    for there, more in (([], []), ([second], []), ([second], others)):
        await chart.opens(eva, order, *there, *more)
        await chart.forget()
        async with chart.asks(anna) as (db, sight):
            [hit] = (await search(db, sight, "klein")).hits
        assert (hit.record.ref_id, hit.systems) == (eva, ["odoo"] if there else ["desk", "odoo"])


async def test_how_many_private_persons_the_map_has_costs_no_step(chart: Chart) -> None:
    """The login shows 25 of them. That one is on the map tells that something names them,
    and it is nothing visible."""
    await chart.on("desk")
    eva = await chart.ref("Eva Klein", kind="person", only_when_named=True)
    desk = await chart.ref("Eva", system="desk", kind="person")
    for one in (eva, desk):
        await chart.key(one, "mail", "z.eva@klein.de")
    order = await chart.ref("S1", "sale.order")
    await chart.link(order, eva)
    anna = await chart.person("anna", desk=True)
    await chart.acme.credential(owner=anna)
    await chart.opens(eva, order)
    shown = chart.bridge.records["res.partner"]
    many = sight_module._MOST_KEYS + 5
    shown += [
        {**shown[0], "id": 9000 + n, "name": f"Klein {n}", "email": f"a{n}@klein.de"}
        for n in range(many)
    ]
    for kind in (*ENTITIES, "crm.lead", "project.project"):
        chart.bridge.records.setdefault(kind, [])
    told, there = [], 0
    for on_the_map in (0, many - 6, many):
        for n in range(there, on_the_map):
            one = await chart.ref(
                f"Klein {n}", kind="person", only_when_named=True, record_id=str(9000 + n)
            )
            await chart.key(one, "mail", f"a{n}@klein.de")
            await chart.link(await chart.ref(f"H{n}", "sale.order"), one)
        there = on_the_map
        await chart.forget()
        chart.bridge.calls.clear()
        async with chart.asks(anna) as (db, sight):
            found = await search(db, sight, "klein")
        told.append((found, chart.bridge.sent()))
    assert told[0] == told[1] == told[2]
    assert [hit.record.ref_id for hit in told[0][0].hits] == [eva]


@pytest.mark.parametrize(
    "fault",
    [
        TimeoutError(),
        mcp_pool.McpThrottled("odoo", 1),
        RuntimeError("broken"),
        # The bridge does not say that it was refused.
        McpToolError("Odoo is not reachable."),
        "cut",
    ],
    ids=["late", "busy", "broken", "no refusal", "cut"],
)
@pytest.mark.parametrize("level", ["whole", "required"])
async def test_a_kind_that_does_not_answer_is_silent_and_not_closed(
    chart: Chart, fault: Any, level: str
) -> None:
    """Also when it was refused before with more fields."""
    firm, order = await chart.ref("Klein Bau"), await chart.ref("S1", "sale.order")
    await chart.link(order, firm)
    anna = await chart.person("anna")
    await chart.acme.credential(owner=anna)
    await chart.opens(firm, order)
    chart.bridge.unknown_fields = {"vat"} if level == "required" else set()

    def fails(call: Any, page: list[Any]) -> None:
        if call.arguments["model"] == "res.partner":
            if isinstance(fault, BaseException):
                raise fault
            page.clear()

    async def told() -> list[tuple[Any, list[str]]]:
        said: list[tuple[Any, list[str]]] = []
        for ask in (
            lambda db, sight: view(db, sight, firm),
            lambda db, sight: view(db, sight, order),
            lambda db, sight: search(db, sight, "klein"),
        ):
            async with chart.asks(anna) as (db, sight):
                said.append((await ask(db, sight), sorted(sight.silent)))
        return said

    await chart.forget()
    chart.bridge.race = fails
    away = await told()
    assert [silent for _, silent in away] == [["odoo"]] * 3
    assert away[0][0] is None and away[2][0].hits == []
    chart.bridge.race = None
    # Nothing of it was kept.
    again = await told()
    await chart.forget()
    assert again == await told()
    assert again[0][0] is not None and again[1][0].links and again[2][0].hits


@pytest.mark.parametrize("fails", ["first", "both", "then refused"])
async def test_what_fails_unclearly_is_asked_once_more_with_fewer_fields(
    chart: Chart, fails: str
) -> None:
    """The fault of one field looks like that of a system."""
    firm = await chart.ref("Klein Bau")
    task = await chart.ref("Klein plan", "project.task")
    anna = await chart.person("anna")
    await chart.acme.credential(owner=anna)
    calls: list[list[str]] = []

    def broken(call: Any, _: list[Any]) -> None:
        if call.arguments["model"] != "project.task":
            return
        fields = call.arguments["fields"]
        calls.append(fields)
        if "state" in fields or fails != "first":
            raise McpToolError("Odoo error", refused="state" not in fields and fails != "both")

    chart.bridge.race = broken
    told = []
    # Whether there is something hidden costs no call.
    for shown in ((firm, task), (firm,)):
        await chart.opens(*shown)
        for kind in (*ENTITIES, "crm.lead", "project.project"):
            chart.bridge.records.setdefault(kind, [])
        await chart.forget()
        calls.clear()
        chart.bridge.calls.clear()
        async with chart.asks(anna) as (db, sight):
            seen = await view(db, sight, task)
            told.append((seen is not None, sorted(sight.silent), chart.bridge.sent()))
        assert ["state" in fields for fields in calls[:2]] == [True, False]
        assert len(calls) == 2 or fails == "first"
    silent = [] if fails == "first" else ["odoo"]
    assert [one[:2] for one in told] == [(fails == "first", silent), (False, silent)]
    if fails != "first":
        assert told[0] == told[1]


@pytest.mark.parametrize("by", ["said", "part"])
async def test_what_hangs_on_a_private_person_nobody_names_is_not_kept(
    chart: Chart, by: str
) -> None:
    """An answer that is older than another would tell that it does."""
    eva = await chart.ref("Eva Klein", kind="person", only_when_named=True)
    kind = "address" if by == "part" else "company"
    firms = [await chart.ref(f"Nord {n}", kind=kind) for n in range(2)]
    anna = await chart.person("anna")
    await chart.acme.credential(owner=anna)
    for kind in ("crm.lead", "project.project"):
        chart.bridge.records.setdefault(kind, [])
    told = []
    for hangs in (False, True):
        if hangs:
            for firm in firms:
                await (chart.said(eva, firm) if by == "said" else chart.link(firm, eva, "part_of"))
        await chart.forget()
        # Of the firms one is taken from her afterwards, and one given.
        await chart.opens(eva, firms[0])
        for one in chart.bridge.records["res.partner"]:
            one["parent_id"] = False
        async with chart.asks(anna) as (db, sight):
            assert (await search(db, sight, "klein")).hits == []
        await chart.opens(eva, firms[1])
        for one in chart.bridge.records["res.partner"]:
            one["parent_id"] = False
        seen = []
        for firm in firms:
            chart.bridge.calls.clear()
            async with chart.asks(anna) as (db, sight):
                seen.append((await view(db, sight, firm) is not None, chart.bridge.sent()))
        told.append(seen)
    assert told[0] == told[1]
    assert [shown for shown, _ in told[0]] == [False, True]


async def test_a_login_that_may_not_read_a_key_still_finds_the_name(chart: Chart) -> None:
    firm = await chart.ref("DE811907980 Holding")
    await chart.key(firm, "vat", "DE811907980")
    anna = await chart.person("anna")
    await chart.acme.credential(owner=anna)
    await chart.opens(firm)
    chart.bridge.unknown_fields = {"vat"}
    async with chart.asks(anna) as (db, sight):
        found = await search(db, sight, "DE811907980")
    assert ([hit.record.ref_id for hit in found.hits], found.silent) == ([firm], [])


@pytest.mark.parametrize("where", ["above", "said"])
async def test_a_step_more_is_not_for_what_is_hidden(chart: Chart, where: str) -> None:
    """What is found last leads further, and that takes as many calls whether something
    hidden hangs on it, something that is not on the map, or nothing."""
    await chart.on("desk")
    start = await chart.ref("Eva Klein", system="desk", kind="person")
    anna = await chart.person("anna", desk=True)
    await chart.acme.credential(owner=anna)
    hidden = await chart.ref("Hidden", system="desk", entry=chart.entry("elsewhere", "desk"))
    if where == "above":
        # Only the last step tells that a private person is hers, and so whose firm counts.
        other = await chart.ref("Eva Klein", kind="person", only_when_named=True)
        order = await chart.ref("S1", "sale.order")
        await chart.link(order, other)
        await chart.key(start, "mail", MAIL)
        await chart.key(other, "mail", MAIL)
        await chart.link(start, hidden, "works_at")
        shown = [other, order]
    else:
        other = await chart.ref("Eva Klein", kind="person")
        last = await chart.ref("Eva Klein", system="desk", kind="person")
        for one in (start, other):
            await chart.key(one, "mail", MAIL)
        for one in (other, last):
            await chart.key(one, "vat", "DE811907980")
        shown = [other]
    told = []
    for there in ("hidden", "not on the map", "nothing"):
        async with chart.acme.app_session(chart.acme.tenant) as db:
            for link in await db.scalars(select(m.WorldLink).where(m.WorldLink.kind == "works_at")):
                link.to_ref_id = hidden if there == "hidden" else None
                if there == "nothing":
                    await db.delete(link)
            if where == "said":
                await db.execute(delete(m.WorldCorrection))
        if there == "hidden" and where == "said":
            await chart.said(last, hidden)
        await chart.opens(*shown)
        for kind in ("crm.lead", "project.project"):
            chart.bridge.records[kind] = []
        await chart.forget()
        chart.bridge.calls.clear()
        async with chart.asks(anna) as (db, sight):
            thing = await view(db, sight, start)
        assert thing
        told.append((thing, chart.bridge.sent()))
    assert told[0] == told[1] == told[2]
    assert len(told[0][0].records) == 2
    # There was one.
    assert len(told[0][1]) > QUESTIONS["view"][2]


@pytest.mark.parametrize("silent", [False, True])
async def test_nothing_found_says_that_a_system_did_not_answer(chart: Chart, silent: bool) -> None:
    """And nothing of why there is nothing: hidden or not there is one answer, after the
    same calls."""
    a, b = await chart.ref("Klein Bau"), await chart.ref("Nord Bau")
    hidden = await chart.ref("S1", "sale.order")
    await chart.link(hidden, a)
    who = await chart.person("anna")
    await chart.acme.credential(owner=who)
    await chart.opens(a, b)
    for kind in (*ENTITIES, "crm.lead", "project.project"):
        chart.bridge.records.setdefault(kind, [])

    def no_invoices(call: Any, _: Any) -> None:
        if silent and call.arguments["model"] == "account.move":
            raise RuntimeError("away")

    chart.bridge.race = no_invoices

    async def told(method: str, path: str, **asked: Any) -> tuple[Any, ...]:
        await chart.forget()
        chart.bridge.calls.clear()
        got = await _call(chart, method, path, "anna@acme.test", **asked)
        return got.status_code, got.json(), chart.bridge.sent()

    detail = {"code": "nothing_to_see", **({"silent": ["odoo"]} if silent else {})}
    unconnected = await told("GET", "/path", params={"a": str(a), "b": str(b)})
    assert unconnected[:2] == (404, {"detail": detail})
    no_end = []
    for one in (hidden, uuid.uuid4()):
        ends = {"a": str(a), "b": str(one)}
        no_end.append(
            [
                await told("GET", "/path", params=ends),
                await told("GET", f"/things/{one}"),
                await told("GET", f"/things/{one}/queries"),
                await told("POST", f"/things/{one}/queries/open_invoices"),
                await told("POST", "/corrections", json={**ends, "verdict": "same"}),
                await told("DELETE", "/corrections", params=ends),
            ]
        )
    # An id that is not there is asked about as one that is hidden.
    assert no_end[0] == no_end[1]
    assert all(got[:2] == (404, {"detail": detail}) for got in no_end[0])
    assert all(got[2] for got in no_end[0])


async def test_nothing_is_said_of_a_silent_system_to_who_has_no_login_to_it(chart: Chart) -> None:
    await chart.person("ben", "contacts")
    chart.bridge.fails = RuntimeError("away")
    got = await _call(chart, "GET", f"/things/{uuid.uuid4()}", "ben@acme.test")
    assert got.json() == {"detail": {"code": "nothing_to_see"}}

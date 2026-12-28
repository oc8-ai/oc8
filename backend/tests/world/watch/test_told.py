"""What was told of a watch is shown again only as far as the member may know of it now
(`knows.may_know`). Here nothing is matched: the tests write what fits."""

from __future__ import annotations

import datetime as dt
import uuid
from typing import Any

import pytest
from sqlalchemy import delete, func, select, update

from oc8 import models as m
from oc8.data_rights.asker import Asker
from oc8.db.session import bind_member
from oc8.world import read
from oc8.world.sight import SeenRef, WorldSight
from oc8.world.watch import knows, store
from oc8.world.watch.contract import WatchOn
from oc8.world.watch.knows import may_know, sight_while_away
from tests.world.chart import NOW, Chart, ago
from tests.world.test_page_api import ANNA
from tests.world.test_read import _call
from tests.world.test_shared_notes import _loses_the_right
from tests.world.watch.test_store import BEN, NOTHING, _asked, _made

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("redis_url")]

TICKET, ORDER = "helpdesk.ticket", "sale.order"
ALL = ("contacts", "support", "sales")
EMPTY = {"lines": [], "cursor": None, "silent": [], "byOwnLogin": False}


async def _event(chart: Chart, ref: uuid.UUID, what: str = "created", **more: Any) -> uuid.UUID:
    origin = uuid.uuid4().hex
    await chart.event(ref, what, origin=origin, **more)
    async with chart.acme.app_session(chart.acme.tenant) as db:
        event = m.WorldEvent
        found = await db.scalars(select(event.id).where(event.origin.endswith(origin)))
        return found.one()


async def _tell(
    chart: Chart, member: uuid.UUID, watch: str, *events: uuid.UUID, **fields: Any
) -> None:
    told = {"told_at": dt.datetime.now(dt.UTC), **fields}
    async with chart.acme.app_session(chart.acme.tenant) as db:
        await bind_member(db, member)
        for event in events:
            of = {"member_id": member, "watch_id": uuid.UUID(watch), "event_id": event}
            db.add(m.WorldWatchHit(tenant_id=chart.acme.tenant, **of, **told))


async def _news(chart: Chart, watch: str, who: str = ANNA, **params: Any) -> dict[str, Any]:
    status, news = await _asked(chart, "GET", f"/{watch}/news", who, params=params)
    assert status == 200, news
    answer: dict[str, Any] = news
    return answer


def _names(news: dict[str, Any]) -> list[str]:
    return [one["record"]["name"] for one in news["lines"]]


async def _on(chart: Chart, ref: uuid.UUID | None = None, **fields: Any) -> WatchOn:
    given: dict[str, Any] = {"events": ["ticket:created"], "since": ago(days=9), **fields}
    if ref is None:
        return WatchOn.parse({"kind": "list", "list_kind": "ticket", **given})
    async with chart.acme.app_session(chart.acme.tenant) as db:
        row = await db.get_one(m.WorldRef, ref)
        of = await db.get_one(m.WorldSource, row.source_id)
    record = {"entity": row.entity, "record_id": row.record_id}
    place = {"system_key": of.system_key, "target": of.target}
    return WatchOn.parse({"kind": "thing", **place, **record, **given})


async def _knows(
    chart: Chart, who: uuid.UUID, on: WatchOn, event: uuid.UUID, *, own_login: bool = True
) -> knows.Answer:
    async with chart.asks(who, own_login=own_login) as (db, sight):
        [answer] = await may_know(db, sight, [(on, event)])
    return answer


# --------------------------------------------------------------------------- on the page


async def test_the_news_are_told_as_a_history(chart: Chart) -> None:
    firm = await chart.ref("Solar21")
    first, second, third = [await chart.ref(f"T{n}", TICKET) for n in range(3)]
    anna = await chart.person("anna", *ALL)
    for ticket in (first, second, third):
        await chart.link(ticket, firm, "concerns")
    watch = (await _made(chart, refId=str(firm)))["id"]
    old = await _event(chart, first, at=ago(days=3))
    new = await _event(chart, second, at=ago(hours=3))
    # Fits, but is not told yet.
    waits = await _event(chart, third)
    assert await _news(chart, watch) == EMPTY
    await _tell(chart, anna, watch, old, new)
    await _tell(chart, anna, watch, waits, told_at=None)
    news = await _news(chart, watch)
    assert _names(news) == ["T1", "T0"]
    history = (await _call(chart, "GET", f"/things/{firm}/history", ANNA)).json()
    assert news == history | {"lines": history["lines"][1:]}


async def test_only_what_was_told_lately(chart: Chart, monkeypatch: pytest.MonkeyPatch) -> None:
    """The newest told, not the newest that happened."""
    monkeypatch.setattr(store, "MOST_TOLD", 2)
    anna = await chart.person("anna", "support")
    watch = (await _made(chart, listKind="ticket"))["id"]
    told = {"long ago": 31, "T1": 3, "T2": 2, "T3": 29}
    for n, (name, days) in enumerate(told.items()):
        event = await _event(chart, await chart.ref(name, TICKET), at=ago(hours=n))
        await _tell(chart, anna, watch, event, told_at=ago(days=days))
    assert _names(await _news(chart, watch)) == ["T1", "T2"]
    monkeypatch.setattr(store, "MOST_TOLD", 9)
    assert _names(await _news(chart, watch)) == ["T1", "T2", "T3"]


async def test_the_news_go_on_page_by_page(chart: Chart, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(read, "MOST_EVENTS", 2)
    anna, _ = [await chart.person(name, "support") for name in ("anna", "ben")]
    watch, other = [(await _made(chart, listKind="ticket"))["id"] for _ in range(2)]
    for n in range(5):
        event = await _event(chart, await chart.ref(f"T{n}", TICKET), at=ago(hours=1))
        await _tell(chart, anna, watch, event)
    names, cursor, pages = list[str](), None, 0
    while pages == 0 or cursor is not None:
        news = await _news(chart, watch, **({"cursor": cursor} if cursor else {}))
        names += _names(news)
        cursor, pages = news["cursor"], pages + 1
    assert (sorted(names), pages) == ([f"T{n}" for n in range(5)], 3)
    first = {"cursor": (await _news(chart, watch))["cursor"]}
    refused = (422, {"detail": {"code": "bad_cursor"}})
    for path, who in ((other, ANNA), (watch, BEN)):
        assert await _asked(chart, "GET", f"/{path}/news", who, params=first) == refused


async def test_nobody_else_reads_the_news(chart: Chart) -> None:
    anna = await chart.person("anna", "support")
    ben = await chart.person("ben", "support")
    watch = (await _made(chart, listKind="ticket"))["id"]
    await _tell(chart, anna, watch, await _event(chart, await chart.ref("T1", TICKET)))
    for one in (watch, str(uuid.uuid4())):
        assert await _asked(chart, "GET", f"/{one}/news", BEN) == NOTHING
    # Without the right to the map there is nothing to read, one's own neither.
    await _loses_the_right(chart, anna)
    assert (await _asked(chart, "GET", f"/{watch}/news"))[0] == 403
    await chart.acme.change(m.OrgMember, ben, deleted_at=NOW)
    assert await _asked(chart, "GET", f"/{watch}/news", BEN) == NOTHING


async def test_a_right_that_is_lost_takes_the_news_along(chart: Chart) -> None:
    """As a record that is gone: both leave nothing."""
    firm, ticket, other = (
        await chart.ref("Solar21"),
        await chart.ref("T1", TICKET),
        await chart.ref("T2", TICKET),
    )
    anna = await chart.person("anna", *ALL)
    for one in (ticket, other):
        await chart.link(one, firm, "concerns")
    watch = (await _made(chart, refId=str(firm)))["id"]
    of_list = (await _made(chart, listKind="ticket"))["id"]
    for one in (watch, of_list):
        await _tell(chart, anna, one, await _event(chart, ticket), await _event(chart, other))
    assert [len(_names(await _news(chart, one))) for one in (watch, of_list)] == [2, 2]
    async with chart.acme.app_session(chart.acme.tenant) as db:
        await db.execute(delete(m.WorldRef).where(m.WorldRef.id == other))
    assert [_names(await _news(chart, one)) for one in (watch, of_list)] == [["T1"], ["T1"]]
    team = await chart.acme.team("Support only")
    await chart.acme.release(team, "odoo", ("support",))
    seat = m.OrgMemberDepartment
    async with chart.acme.app_session(chart.acme.tenant) as db:
        await db.execute(update(seat).where(seat.member_id == anna).values(department_id=team))
    # The ticket she sees, but no longer whose it is.
    assert await _news(chart, watch) == EMPTY
    assert _names(await _news(chart, of_list)) == ["T1"]


async def test_a_silent_system_is_named(chart: Chart) -> None:
    ticket = await chart.ref("T1", TICKET)
    anna = await chart.person("anna", "contacts")
    await chart.acme.credential(owner=anna)
    await chart.opens(ticket)
    watch = (await _made(chart, listKind="ticket"))["id"]
    await _tell(chart, anna, watch, await _event(chart, ticket))
    news = await _news(chart, watch)
    assert (_names(news), news["silent"], news["byOwnLogin"]) == (["T1"], [], True)
    await chart.forget()
    chart.bridge.fails = RuntimeError("away")
    assert await _news(chart, watch) == EMPTY | {"silent": ["odoo"], "byOwnLogin": True}


# ------------------------------------------------------------------ whether they may know


async def test_the_record_the_thing_and_the_link(chart: Chart) -> None:
    firm, ticket = await chart.ref("Solar21"), await chart.ref("T1", TICKET)
    await chart.link(ticket, firm, "concerns")
    on, event = await _on(chart, firm), await _event(chart, ticket)
    told = await _knows(chart, await chart.person("all", *ALL), on, event)
    assert isinstance(told, SeenRef) and told.id == ticket
    for name, areas in (("no-ticket", ("contacts",)), ("no-firm", ("support",))):
        assert await _knows(chart, await chart.person(name, *areas), on, event) == "no"
    async with chart.acme.app_session(chart.acme.tenant) as db:
        await db.execute(delete(m.WorldLink))
    assert await _knows(chart, await chart.person("late", *ALL), on, event) == "no"
    assert await _knows(chart, await chart.person("gone", *ALL), on, uuid.uuid4()) == "no"


async def test_joined_records_are_one_thing_for_them(chart: Chart) -> None:
    """Two are one by a third that not everybody sees."""
    for system in ("desk", "shop"):
        await chart.on(system)
    here = await chart.ref("Solar21")
    between = await chart.ref("Solar 21", system="shop")
    there = await chart.ref("Solar GmbH", system="desk")
    await chart.said(here, between)
    await chart.said(between, there)
    ticket = await chart.ref("T1", TICKET, system="desk")
    await chart.link(ticket, there, "concerns")
    on, event = await _on(chart, here), await _event(chart, ticket)
    assert await _knows(chart, await chart.person("without", *ALL, desk=True), on, event) == "no"
    team = await chart.acme.team("Everything")
    await chart.acme.release(team, "odoo", ALL)
    for system in ("desk", "shop"):
        await chart.acme.release(team, system, {"all"})
    everybody = await chart.acme.person("every@acme.test", team)
    assert isinstance(await _knows(chart, everybody, on, event), SeenRef)


async def test_all_a_link_condition_rests_on(chart: Chart) -> None:
    firm, ticket = await chart.ref("Solar21"), await chart.ref("T1", TICKET)
    order = await chart.ref("S1", ORDER, is_open=True)
    await chart.link(ticket, firm, "concerns")
    await chart.link(order, firm, "concerns")
    on, event = await _on(chart, link_kind="order", link_open=True), await _event(chart, ticket)
    assert isinstance(await _knows(chart, await chart.person("all", *ALL), on, event), SeenRef)
    for area in ALL:
        who = await chart.person(f"no-{area}", *(one for one in ALL if one != area))
        assert await _knows(chart, who, on, event) == "no", area


async def test_what_the_event_itself_holds(chart: Chart) -> None:
    """What was read for it hides it, though the record is to be seen."""
    ticket = await chart.ref("T1", TICKET)
    event = await _event(chart, ticket, read=[chart.entry("accounting")])
    on = await _on(chart)
    assert await _knows(chart, await chart.person("anna", *ALL), on, event) == "no"
    ben = await chart.person("ben", *ALL, "accounting")
    assert isinstance(await _knows(chart, ben, on, event), SeenRef)


async def test_whoever_left_knows_of_nothing(chart: Chart) -> None:
    on, event = await _on(chart), await _event(chart, await chart.ref("T1", TICKET))
    anna = await chart.person("anna", *ALL)
    assert isinstance(await _knows(chart, anna, on, event), SeenRef)
    await chart.acme.change(m.OrgMember, anna, deleted_at=NOW)
    assert await _knows(chart, anna, on, event) == "no"
    async with chart.acme.app_session(chart.acme.tenant) as db:
        assert await sight_while_away(db, anna, own_login=True) is None
        # Nobody at all.
        assert await may_know(db, WorldSight(chart.acme.tenant), [(on, event)]) == ["no"]


async def test_who_may_not_look_at_the_map_is_told_nothing_while_away(chart: Chart) -> None:
    async def may_look(who: uuid.UUID) -> bool:
        async with chart.acme.app_session(chart.acme.tenant) as db:
            return await sight_while_away(db, who, own_login=False) is not None

    anna = await chart.person("anna", *ALL)
    await chart.acme.change(m.OrgMember, anna, last_token_role="member")
    assert await may_look(anna)
    await _loses_the_right(chart, anna)
    assert not await may_look(anna)


async def test_the_own_login_is_asked_only_if_they_said_so(chart: Chart) -> None:
    ticket = await chart.ref("T1", TICKET)
    anna = await chart.person("anna", "contacts")
    await chart.acme.change(m.OrgMember, anna, last_token_role="member")
    await chart.acme.credential(owner=anna)
    await chart.opens(ticket)
    on, event = await _on(chart), await _event(chart, ticket)

    async def away(own_login: bool) -> knows.Answer:
        async with chart.acme.app_session(chart.acme.tenant) as db:
            sight = await sight_while_away(db, anna, own_login=own_login)
            assert sight is not None
            [answer] = await may_know(db, sight, [(on, event)])
        return answer

    assert await away(False) == "no" and chart.bridge.calls == []
    assert isinstance(await away(True), SeenRef) and chart.bridge.calls != []
    # Away for a while is not gone.
    await chart.forget()
    chart.bridge.fails = RuntimeError("away")
    assert (await away(True), await away(False)) == ("unknown", "no")
    # The login is gone, and with it all that showed the ticket.
    async with chart.acme.app_session(chart.acme.tenant) as db:
        await db.execute(delete(m.Credential).where(m.Credential.owner_member_id == anna))
    assert await away(True) == "no"


async def _many_orders(chart: Chart, count: int, **last: Any) -> tuple[WatchOn, uuid.UUID]:
    """Of a customer who has many, those of `desk` hidden from most; `last` is seen."""
    await chart.on("desk")
    firm, twin = await chart.ref("Solar21"), await chart.ref("Solar 21", system="desk")
    await chart.join(firm, twin)
    ids = sorted(uuid.uuid4() for _ in range(count))
    for n, id_ in enumerate(ids):
        fields = {"system": "desk"} if n < count - 1 else last
        order = await chart.ref(f"S{n}", ORDER, id=id_, is_open=True, **fields)
        await chart.link(order, twin if n < count - 1 else firm, "concerns")
    on = await _on(chart, firm, link_kind="order", link_open=True)
    ticket = await chart.ref("T1", TICKET)
    await chart.link(ticket, firm, "concerns")
    return on, await _event(chart, ticket)


async def test_a_condition_with_many_ways_is_asked_in_parts(
    chart: Chart, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(knows, "_PART", 2)
    monkeypatch.setattr(knows, "MOST_ASKED_WAYS", 3)
    on, event = await _many_orders(chart, 9)
    anna = await chart.person("anna", *ALL)
    assert isinstance(await _knows(chart, anna, on, event), SeenRef)
    # All of them are hidden from him: that is settled.
    ben = await chart.person("ben", "contacts", "support")
    assert await _knows(chart, ben, on, event) == "no"
    # Beyond the limit nobody looked, so it is not: he is not told, and asked about again.
    monkeypatch.setattr(knows, "MOST_WAYS", 4)
    assert await _knows(chart, ben, on, event) == "unknown"


async def test_it_stops_as_soon_as_enough_are_seen(
    chart: Chart, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(knows, "_PART", 2)
    monkeypatch.setattr(knows, "_ENOUGH", 2)
    on, event = await _many_orders(chart, 9)
    everybody = await chart.person("every", *ALL, desk=True)
    parts = list[int]()
    real = read.seen_without_asking

    async def counted(db: Any, sight: Any, ref_ids: Any) -> set[uuid.UUID]:
        parts.append(len(ref_ids))
        return await real(db, sight, ref_ids)

    monkeypatch.setattr(read, "seen_without_asking", counted)
    assert isinstance(await _knows(chart, everybody, on, event), SeenRef)
    assert len(parts) <= 2


async def test_many_hits_are_one_question(chart: Chart) -> None:
    """However many, the system is asked as often; and nothing at all takes as long."""
    anna = await chart.person("anna", "contacts")
    await chart.acme.credential(owner=anna)
    tickets = [await chart.ref(f"T{n}", TICKET) for n in range(12)]
    events = [await _event(chart, one) for one in tickets]
    await chart.opens(*tickets)
    on, calls = await _on(chart), list[int]()
    for some in (events[:1], events, []):
        await chart.forget()
        before = len(chart.bridge.calls)
        async with chart.asks(Asker("person", anna)) as (db, sight):
            answers = await may_know(db, sight, [(on, one) for one in some])
        assert [one.id for one in answers if isinstance(one, SeenRef)] == tickets[: len(some)]
        calls.append(len(chart.bridge.calls) - before)
    assert calls[0] == calls[1] == calls[2] > 0


async def test_what_is_told_changes_nothing_that_is_stored(chart: Chart) -> None:
    """To look is no telling: the hits stay as they are."""
    ticket = await chart.ref("T1", TICKET)
    anna = await chart.person("anna", "support")
    watch = (await _made(chart, listKind="ticket"))["id"]
    await _tell(chart, anna, watch, await _event(chart, ticket), told_at=ago(days=1))
    await _news(chart, watch)
    async with chart.acme.app_session(chart.acme.tenant) as db:
        await bind_member(db, anna)
        hit = m.WorldWatchHit
        assert (await db.execute(select(hit.told_at, hit.tried_at))).all() == [(ago(days=1), None)]
        assert await db.scalar(select(func.count()).select_from(hit)) == 1

"""Members are told that something is new at what they watch: only of what they may know at
this moment, once, and in words that say nothing of what it is."""

from __future__ import annotations

import asyncio
import datetime as dt
import inspect
import json
import logging
import time
import uuid
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from typing import Any

import pytest
from sqlalchemy import delete, func, literal, select, update

from oc8 import cli
from oc8 import models as m
from oc8.copilot.profile import offboard_member
from oc8.db.session import bind_member, bind_watch_matcher
from oc8.notifications import delivery, service
from oc8.notifications.events import on_watch_news
from oc8.world.asking import QUESTIONS_AT_ONCE, question_place
from oc8.world.watch import store, telling
from oc8.world.watch.knows import may_know
from tests.world.chart import NOW, Chart, ago
from tests.world.test_shared_notes import _loses_the_right
from tests.world.watch.test_store import _asked, _notices
from tests.world.watch.test_told import _event, _names, _news, _tell
from tests.world.watch.watching import Watching

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("redis_url", "delivered")]

TICKET = "helpdesk.ticket"
MADE = "ticket:created"


@pytest.fixture
async def delivered(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[list[dict[str, Any]]]:
    calls: list[dict[str, Any]] = []

    async def deliver(**kwargs: Any) -> None:
        calls.append(kwargs)

    monkeypatch.setattr(delivery, "deliver", deliver)
    yield calls
    await _delivered()


async def _delivered() -> None:
    while service._background_tasks:
        await asyncio.gather(*list(service._background_tasks), return_exceptions=True)


async def _member(chart: Chart, name: str, *areas: str) -> uuid.UUID:
    """Somebody who was signed in once."""
    who = await chart.person(name, *areas)
    await chart.acme.change(m.OrgMember, who, last_token_role="member")
    return who


async def _watch(
    chart: Chart, who: uuid.UUID, what: uuid.UUID | str = "ticket", **more: Any
) -> str:
    return str(await Watching(chart).on(what, MADE, member=who, **more))


async def _waits(chart: Chart, who: uuid.UUID, watch: str, *names: str, **more: Any) -> None:
    """A new ticket for each name, which fits the watch and is not told yet."""
    for name in names:
        event = await _event(chart, await chart.ref(name, TICKET))
        await _tell(chart, who, watch, event, **{"told_at": None, **more})


async def _hits(chart: Chart) -> list[m.WorldWatchHit]:
    async with chart.acme.app_session(chart.acme.tenant) as db:
        await bind_watch_matcher(db)
        return list(await db.scalars(select(m.WorldWatchHit).order_by(m.WorldWatchHit.id)))


async def _subjects(chart: Chart, who: uuid.UUID | None = None) -> list[str]:
    return sorted(
        str(one.subject_id) for one in await _notices(chart) if who in (None, one.member_id)
    )


async def _read_all(chart: Chart) -> None:
    async with chart.acme.app_session(chart.acme.tenant) as db:
        await db.execute(update(m.MemberNotification).values(read_at=func.now()))


async def _later(chart: Chart, who: uuid.UUID, **time: float) -> None:
    """All that waits was tried, and arrived, so much earlier. After 11 minutes it had come a
    minute before the last of anybody's times, whoever they are."""
    hit, by = m.WorldWatchHit, dt.timedelta(**time)
    async with chart.acme.app_session(chart.acme.tenant) as db:
        await bind_member(db, who)
        await db.execute(
            update(hit).values(tried_at=hit.tried_at - by, created_at=hit.created_at - by)
        )


async def _turn_of(chart: Chart, who: uuid.UUID, now: dt.datetime | None = None) -> dt.datetime:
    """When their own login was last to be used."""
    at = telling._time(now or dt.datetime.now(dt.UTC))
    async with chart.acme.app_session(chart.acme.tenant) as db:
        turn = await db.scalar(select(telling._turn(at, literal(who))))
    assert isinstance(turn, dt.datetime)
    return turn


async def _tick(chart: Chart) -> None:
    await telling.tick(chart.acme.tenant)


# ---------------------------------------------------------------------------- what is told


async def test_a_notice_names_nothing(
    chart: Chart, delivered: list[dict[str, Any]], caplog: pytest.LogCaptureFixture
) -> None:
    firm = await chart.ref("Solar21")
    anna = await _member(chart, "anna", "contacts", "support")
    watch = await _watch(chart, anna, firm, name="The secret deal")
    ticket = await chart.ref("Roof leaks", TICKET)
    await chart.link(ticket, firm, "concerns")
    await _tell(chart, anna, watch, await _event(chart, ticket), told_at=None)
    with caplog.at_level(logging.DEBUG, "oc8"):
        await _tick(chart)
        await _delivered()
    [notice] = await _notices(chart)
    assert (notice.member_id, notice.kind, str(notice.subject_id)) == (anna, "world.watch", watch)
    assert (notice.link, notice.read_at) == (f"/overview?watch={watch}", None)
    assert notice.title["en"] == "Something is new at one of your watches."
    [sent] = delivered
    assert (sent["member_ids"], sent["link"], sent["quiet_push"]) == ([anna], notice.link, True)
    # To each service the same neutral words.
    assert sent["messenger_text"] == sent["neutral_text"] == sent["title"][1]
    said = json.dumps([notice.title, notice.body, notice.link, sent], default=str) + caplog.text
    for name in ("Solar21", "Roof leaks", "secret deal", ticket.hex, str(ticket), "helpdesk"):
        assert name not in said
    [hit] = await _hits(chart)
    assert hit.told_at is not None
    # The page says what it was.
    assert _names(await _news(chart, watch)) == ["Roof leaks"]
    [mine] = (await _asked(chart, "GET"))[1]
    assert mine["newSince"] is not None


async def test_only_who_may_know_is_told(chart: Chart) -> None:
    anna, ben = [await _member(chart, name, "support") for name in ("anna", "ben")]
    await _loses_the_right(chart, anna)
    carl = await _member(chart, "carl", "contacts")
    dora = await _member(chart, "dora", "support")
    watches = {who: await _watch(chart, who) for who in (anna, ben, carl, dora)}
    event = await _event(chart, await chart.ref("T1", TICKET))
    for who, watch in watches.items():
        await _tell(chart, who, watch, event, told_at=None)
    await chart.acme.change(m.OrgMember, dora, deleted_at=NOW)
    await _tick(chart)
    assert await _subjects(chart) == [watches[ben]]
    # Of the others nothing is left, whatever the reason was.
    assert [one.member_id for one in await _hits(chart)] == [ben]


async def test_who_leaves_meanwhile_is_told_nothing(
    chart: Chart, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Between the answer and the notice."""
    tenant = chart.acme.tenant
    anna, ben = [await _member(chart, name, "support") for name in ("anna", "ben")]
    gone, ended = await _watch(chart, anna), await _watch(chart, ben)
    stays = await _watch(chart, ben)
    await _waits(chart, anna, gone, "T1")
    await _waits(chart, ben, ended, "T2")
    await _waits(chart, ben, stays, "T3")

    async def then_gone(*asked: Any) -> Any:
        answers = await may_know(*asked)
        async with chart.acme.app_session(tenant) as db:
            await offboard_member(db, tenant_id=tenant, member_id=anna)
            await store.end(db, uuid.UUID(ended), tenant_id=tenant, member_id=ben)
        return answers

    monkeypatch.setattr(telling, "may_know", then_gone)
    await _tick(chart)
    assert await _subjects(chart) == [stays]


async def test_whoever_ends_a_watch_waits_for_its_notice(chart: Chart) -> None:
    """Else the notice would be left behind."""
    tenant, anna = chart.acme.tenant, await _member(chart, "anna", "support")
    watch = await _watch(chart, anna)
    await _waits(chart, anna, watch, "T1")
    written = asyncio.Event()

    async def end() -> bool:
        await written.wait()
        async with chart.acme.app_session(tenant) as db:
            return await store.end(db, uuid.UUID(watch), tenant_id=tenant, member_id=anna)

    ending = asyncio.create_task(end())

    async def slowly(*args: Any, **kwargs: Any) -> None:
        await on_watch_news(*args, **kwargs)
        written.set()
        await asyncio.wait({ending}, timeout=0.5)
        assert not ending.done()

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(telling, "on_watch_news", slowly)
        await _tick(chart)
    assert await ending
    assert await _notices(chart) == [] and await _hits(chart) == []


async def test_a_watch_that_is_being_ended_is_waited_for(chart: Chart) -> None:
    tenant, anna = chart.acme.tenant, await _member(chart, "anna", "support")
    watch = await _watch(chart, anna)
    await _waits(chart, anna, watch, "T1")
    async with chart.acme.app_session(tenant) as db:
        assert await store.end(db, uuid.UUID(watch), tenant_id=tenant, member_id=anna)
        looks = asyncio.create_task(_tick(chart))
        await asyncio.wait({looks}, timeout=1)
        assert not looks.done()
    await looks
    assert await _notices(chart) == []


async def test_a_watch_that_ends_meanwhile_is_not_told_of(
    chart: Chart, monkeypatch: pytest.MonkeyPatch
) -> None:
    anna = await _member(chart, "anna", "support")
    watch = await _watch(chart, anna)
    await _waits(chart, anna, watch, "T1")

    async def then_ended(*asked: Any) -> Any:
        answers = await may_know(*asked)
        async with chart.acme.app_session(chart.acme.tenant) as db:
            await bind_member(db, anna)
            await db.execute(update(m.WorldWatch).values(ended_at=func.now()))
        return answers

    monkeypatch.setattr(telling, "may_know", then_ended)
    await _tick(chart)
    assert (await _notices(chart), await _hits(chart)) == ([], [])


async def test_a_watch_that_ended_is_not_told_of(chart: Chart) -> None:
    anna = await _member(chart, "anna", "support")
    ended, on = await _watch(chart, anna, ended_at=ago(hours=1)), await _watch(chart, anna)
    for watch in (ended, on):
        await _waits(chart, anna, watch, f"T{watch}")
    await _tick(chart)
    assert await _subjects(chart) == [on]
    assert [str(one.watch_id) for one in await _hits(chart)] == [on]


# --------------------------------------------------------------------- a system that is away


async def _own_ticket(chart: Chart, name: str = "anna") -> tuple[uuid.UUID, uuid.UUID]:
    """A ticket that only their own login shows them, and that login."""
    who = await _member(chart, name, "contacts")
    await chart.acme.credential(owner=who)
    ticket = await chart.ref(f"T of {name}", TICKET)
    await chart.opens(ticket)
    return who, ticket


async def test_what_a_silent_system_held_back_is_told_once_it_is_back(chart: Chart) -> None:
    anna, ticket = await _own_ticket(chart)
    watch = await _watch(chart, anna, own_login=True)
    await _tell(chart, anna, watch, await _event(chart, ticket), told_at=None)
    await _later(chart, anna, minutes=11)
    chart.bridge.fails = RuntimeError("away")
    await _tick(chart)
    [hit] = await _hits(chart)
    assert hit.tried_at is not None and hit.told_at is None
    assert await _notices(chart) == []
    # It is not asked again with each look.
    await chart.forget()
    chart.bridge.fails = None
    calls = len(chart.bridge.calls)
    await _tick(chart)
    assert len(chart.bridge.calls) == calls and await _notices(chart) == []
    await _later(chart, anna, hours=1)
    for _ in range(2):
        await _tick(chart)
    assert await _subjects(chart) == [watch]
    [hit] = await _hits(chart)
    assert hit.told_at is not None


async def _tries(chart: Chart, who: uuid.UUID, hours: float) -> list[float]:
    """After how many minutes a system is asked, with a look at each time."""
    tried = []
    for n in range(int(hours * 6)):
        await chart.forget()
        before = len(chart.bridge.calls)
        await _tick(chart)
        if len(chart.bridge.calls) > before:
            tried.append(n * 10)
        await _later(chart, who, minutes=10)
    return tried


async def test_a_system_that_stays_silent_is_asked_less_and_less(chart: Chart) -> None:
    anna, ticket = await _own_ticket(chart)
    watch = await _watch(chart, anna, own_login=True)
    event, since = await _event(chart, ticket), await _turn_of(chart, anna)
    since -= dt.timedelta(minutes=3)
    await _tell(chart, anna, watch, event, told_at=None, created_at=since)
    chart.bridge.fails = RuntimeError("away")
    assert await _tries(chart, anna, 4.5) == [0, 10, 30, 70, 130, 190, 250]
    # What is new is asked about at the next time all the same, and alone: that something
    # waits must not hold it back, as it may be hidden.
    await _tell(chart, anna, watch, await _event(chart, ticket), told_at=None)
    chart.bridge.fails = None
    await _later(chart, anna, minutes=11)
    await chart.forget()
    await _tick(chart)
    assert await _subjects(chart) == [watch]
    assert sorted(one.told_at is None for one in await _hits(chart)) == [False, True]


async def test_the_own_login_is_used_once_within_some_minutes(chart: Chart) -> None:
    """However often something happens; without it nobody waits."""
    anna, ticket = await _own_ticket(chart)
    company = await chart.ref("New one")
    own = await _watch(chart, anna, own_login=True)
    plain = str(await Watching(chart).on("company", "company:created", member=anna))
    await _tell(chart, anna, own, await _event(chart, ticket), told_at=None)
    await _later(chart, anna, minutes=11)
    await _tick(chart)
    assert await _subjects(chart) == [own]
    await _read_all(chart)
    before = len(chart.bridge.calls)
    await _tell(chart, anna, own, waits := await _event(chart, ticket), told_at=None)
    await _tell(chart, anna, plain, await _event(chart, company), told_at=None)
    await _tick(chart)
    assert len(chart.bridge.calls) == before
    assert await _subjects(chart) == sorted([own, plain])
    [left] = [one for one in await _hits(chart) if one.told_at is None]
    assert (left.event_id, left.tried_at) == (waits, None)
    # As after these minutes.
    await chart.forget()
    await _later(chart, anna, minutes=11)
    await _tick(chart)
    assert len(chart.bridge.calls) > before and (await _subjects(chart)).count(own) == 2


async def test_a_system_that_hangs_holds_up_nobody_who_does_not_need_it(
    chart: Chart, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Nor does it take their place."""
    monkeypatch.setattr(telling, "MEMBERS_AT_ONCE", 1)
    anna, ticket = await _own_ticket(chart)
    slow = await _watch(chart, anna, own_login=True)
    event = await _event(chart, ticket)
    await _tell(chart, anna, slow, event, told_at=None, created_at=ago(hours=1))
    ben = await _member(chart, "ben", "support")
    await _waits(chart, ben, bens := await _watch(chart, ben), "T1")
    told: list[list[str]] = []

    async def slowly(db: Any, sight: Any, ons: Any, hits: Sequence[Any]) -> Any:
        if sight.member_id == anna:
            told.append(await _subjects(chart))
        return await may_know(db, sight, ons, hits)

    monkeypatch.setattr(telling, "may_know", slowly)
    await _tick(chart)
    assert told == [[bens]]
    assert await _subjects(chart) == sorted([slow, bens])


async def test_an_organisation_asks_so_often_within_an_hour(
    chart: Chart, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(telling, "OWN_QUESTIONS_AN_HOUR", 2)
    people = [await _own_ticket(chart, f"p{n}") for n in range(4)]
    await chart.opens(*(ticket for _, ticket in people))
    watches = []
    for n, (who, ticket) in enumerate(people):
        watches.append(await _watch(chart, who, own_login=True))
        event = await _event(chart, ticket)
        await _tell(chart, who, watches[-1], event, told_at=None, created_at=ago(hours=9 - n))
    ben = await _member(chart, "ben", "support")
    await _waits(chart, ben, plain := await _watch(chart, ben), "T1")
    for _ in range(2):
        await _tick(chart)
    # Those that waited longest, and whoever needs no login.
    assert await _subjects(chart) == sorted([*watches[:2], plain])
    await chart.forget()
    await _tick(chart)
    assert await _subjects(chart) == sorted([*watches, plain])


async def test_after_a_day_it_is_dropped_without_a_word(
    chart: Chart, caplog: pytest.LogCaptureFixture
) -> None:
    anna, ticket = await _own_ticket(chart)
    watch = await _watch(chart, anna, own_login=True)
    chart.bridge.fails = RuntimeError("away")
    event = await _event(chart, ticket)
    # Nobody told for two days: it is tried all the same.
    await _tell(chart, anna, watch, event, told_at=None, created_at=ago(days=2))
    with caplog.at_level(logging.DEBUG, "oc8"):
        await _tick(chart)
        assert len(await _hits(chart)) == 1
        await chart.forget()
        await _later(chart, anna, hours=1)
        await _tick(chart)
    assert (await _hits(chart), await _notices(chart)) == ([], [])
    assert not [one for one in caplog.records if one.name.startswith("oc8.world.watch")]


async def test_a_silent_system_takes_nobodys_place(
    chart: Chart, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Whoever waits for one comes after those who were not asked about yet."""
    monkeypatch.setattr(telling, "OWN_QUESTIONS_AN_HOUR", 1)
    (anna, first), (ben, second) = [await _own_ticket(chart, name) for name in ("anna", "ben")]
    await chart.opens(first, second)
    chart.bridge.fails = RuntimeError("away")
    watches = [await _watch(chart, who, own_login=True) for who in (anna, ben)]
    waits = {"told_at": None, "created_at": ago(hours=5)}
    await _tell(chart, anna, watches[0], await _event(chart, first), **waits)
    await _tick(chart)
    await _tell(chart, ben, watches[1], await _event(chart, second), told_at=None)
    chart.bridge.fails = None
    await chart.forget()
    await _later(chart, anna, hours=1)
    await _later(chart, ben, minutes=11)
    await _tick(chart)
    assert await _subjects(chart) == [watches[1]]
    await chart.forget()
    await _tick(chart)
    assert await _subjects(chart) == sorted(watches)


# ----------------------------------------------------------------------------- the own login


async def test_the_own_login_only_for_the_watches_they_said_it_of(chart: Chart) -> None:
    anna, ticket = await _own_ticket(chart)
    yes, no = [await _watch(chart, anna, own_login=own_login) for own_login in (True, False)]
    event = await _event(chart, ticket)
    await _tell(chart, anna, no, event, told_at=None)
    await _tick(chart)
    assert (chart.bridge.calls, await _notices(chart)) == ([], [])
    for watch in (yes, no):
        await _tell(chart, anna, watch, event, told_at=None)
    await _later(chart, anna, minutes=11)
    await _tick(chart)
    assert chart.bridge.calls != []
    assert await _subjects(chart) == [yes]


async def test_the_yes_is_taken_back_while_it_is_asked(
    chart: Chart, monkeypatch: pytest.MonkeyPatch
) -> None:
    anna, ticket = await _own_ticket(chart)
    watch = await _watch(chart, anna, own_login=True)
    await _tell(chart, anna, watch, await _event(chart, ticket), told_at=None)
    await _later(chart, anna, minutes=11)

    async def then_no(*asked: Any) -> Any:
        answers = await may_know(*asked)
        async with chart.acme.app_session(chart.acme.tenant) as db:
            whose = {"tenant_id": chart.acme.tenant, "member_id": anna}
            assert await store.no_own_login(db, uuid.UUID(watch), **whose)
        return answers

    monkeypatch.setattr(telling, "may_know", then_no)
    await _tick(chart)
    assert chart.bridge.calls != [] and await _notices(chart) == []


async def test_the_own_login_is_gone(chart: Chart) -> None:
    anna, ticket = await _own_ticket(chart)
    watch = await _watch(chart, anna, own_login=True)
    await _tell(chart, anna, watch, await _event(chart, ticket), told_at=None)
    async with chart.acme.app_session(chart.acme.tenant) as db:
        await db.execute(delete(m.Credential).where(m.Credential.owner_member_id == anna))
    await _later(chart, anna, minutes=11)
    await _tick(chart)
    assert (await _notices(chart), await _hits(chart)) == ([], [])


# ------------------------------------------------------------------------------ not too much


async def test_one_notice_while_it_is_unread(chart: Chart, delivered: list[dict[str, Any]]) -> None:
    anna = await _member(chart, "anna", "support")
    watch, other = await _watch(chart, anna), await _watch(chart, anna)
    await _waits(chart, anna, watch, "T1", "T2")
    await _tick(chart)
    [first] = await _notices(chart)
    await _waits(chart, anna, watch, "T3")
    await _tick(chart)
    [second] = await _notices(chart)
    # It is since then that something is new there.
    assert (second.id, second.created_at) == (first.id, first.created_at)
    await _delivered()
    assert len(delivered) == 1
    assert _names(await _news(chart, watch)) == ["T3", "T2", "T1"]
    await _waits(chart, anna, other, "T4")
    await _tick(chart)
    assert await _subjects(chart) == sorted([watch, other])
    await _read_all(chart)
    await _waits(chart, anna, watch, "T5")
    await _tick(chart)
    assert await _subjects(chart) == sorted([watch, watch, other])


async def _import(chart: Chart, who: uuid.UUID, watch: str, seen: int, hidden: int) -> None:
    """`seen` tickets that arrived first, then `hidden` orders. The ids end in their number."""
    first = uuid.uuid4().int >> 16 << 16
    ids = [await chart.ref(name, of) for name, of in (("T", TICKET), ("S", "sale.order"))]
    tenant, event, hit = chart.acme.tenant, m.WorldEvent, m.WorldWatchHit
    wanted = [ids[0]] * seen + [ids[1]] * hidden
    async with chart.acme.app_session(tenant) as db:
        given = {"tenant_id": tenant, "what": "created", "happened_at": ago(hours=1)}
        events = [
            event(id=uuid.uuid4(), ref_id=ref, origin=f"source:x:{uuid.uuid4()}", **given)
            for ref in wanted
        ]
        db.add_all(events)
        await db.flush()
        await bind_member(db, who)
        of = {"tenant_id": tenant, "member_id": who, "watch_id": uuid.UUID(watch)}
        db.add_all(
            hit(id=uuid.UUID(int=first + n), event_id=one.id, **of) for n, one in enumerate(events)
        )


@pytest.fixture
def parts(monkeypatch: pytest.MonkeyPatch) -> list[list[uuid.UUID]]:
    """The events that were asked about, question by question."""
    asked: list[list[uuid.UUID]] = []

    async def noted(db: Any, sight: Any, ons: Any, hits: Sequence[Any]) -> Any:
        asked.append([event_id for _, event_id in hits])
        return await may_know(db, sight, ons, hits)

    monkeypatch.setattr(telling, "may_know", noted)
    return asked


async def test_an_import_is_one_notice(
    chart: Chart, delivered: list[dict[str, Any]], parts: list[list[uuid.UUID]]
) -> None:
    anna = await _member(chart, "anna", "support")
    watch = await _watch(chart, anna)
    await _import(chart, anna, watch, 5000, 0)
    for _ in range(2):
        await _tick(chart)
        await _read_all(chart)
    await _delivered()
    assert await _subjects(chart) == [watch] and len(delivered) == 1
    left = await _hits(chart)
    # The newest of them, and of the others nothing waits.
    assert all(one.told_at is not None for one in left)
    assert store.MOST_TOLD <= len(left) <= telling.HITS_AT_ONCE
    assert max(one.id.int & 0xFFFF for one in left) == 4999
    # Nor was more of them asked about than the page can show.
    assert [len(part) for part in parts] == [telling.HITS_AT_ONCE]


async def test_a_watch_with_much_leaves_room_for_the_others(
    chart: Chart, monkeypatch: pytest.MonkeyPatch, parts: list[list[uuid.UUID]]
) -> None:
    monkeypatch.setattr(telling, "HITS_AT_ONCE", 3)
    anna = await _member(chart, "anna", "support")
    much, little = await _watch(chart, anna), await _watch(chart, anna)
    first = await _event(chart, await chart.ref("first", TICKET))
    await _tell(chart, anna, little, first, told_at=None, id=uuid.UUID(int=uuid.uuid4().int >> 8))
    await _waits(chart, anna, much, *(f"T{n}" for n in range(5)))
    await _tick(chart)
    assert first in parts[0] and len(parts[0]) == 3
    assert await _subjects(chart) == sorted([much, little])


async def test_what_is_hidden_does_not_hide_what_is_seen(
    chart: Chart, monkeypatch: pytest.MonkeyPatch
) -> None:
    """However many there are: that somebody is not told would tell of them."""
    monkeypatch.setattr(telling, "HITS_AT_ONCE", 20)
    anna = await _member(chart, "anna", "support")
    watch = await _watch(chart, anna)
    await _import(chart, anna, watch, 1, 210)
    await _tick(chart)
    assert await _subjects(chart) == [watch]
    assert len(await _hits(chart)) == 1


async def test_twenty_a_day_and_then_that_there_is_more(
    chart: Chart, monkeypatch: pytest.MonkeyPatch, delivered: list[dict[str, Any]]
) -> None:
    monkeypatch.setattr(telling, "MOST_A_DAY", 3)
    anna, ben = [await _member(chart, name, "support") for name in ("anna", "ben")]
    many = [await _watch(chart, anna) for _ in range(5)]
    event = await _event(chart, await chart.ref("T1", TICKET))
    for watch in many:
        await _tell(chart, anna, watch, event, told_at=None)
    await _tell(chart, ben, bens := await _watch(chart, ben), event, told_at=None)
    await _tick(chart)
    told = await _subjects(chart, anna)
    assert len(told) == 4 and str(anna) in told and set(told) < {*many, str(anna)}
    assert await _subjects(chart, ben) == [bens]
    [more] = [one for one in await _notices(chart) if one.subject_id == anna]
    assert (more.kind, more.link) == ("world.watch", "/overview")
    assert more.title["en"] == "There is more news at your watches."
    # And that once.
    await _read_all(chart)
    await _waits(chart, anna, many[0], "T2")
    await _tick(chart)
    assert await _subjects(chart, anna) == told
    assert all(one.told_at is not None for one in await _hits(chart))
    await _delivered()
    assert len(delivered) == 5
    async with chart.acme.app_session(chart.acme.tenant) as db:
        await db.execute(update(m.MemberNotification).values(created_at=ago(hours=25)))
    await _waits(chart, anna, many[0], "T3")
    await _tick(chart)
    assert await _subjects(chart, anna) == sorted([*told, many[0]])


# ------------------------------------------------------------------- beside all that goes on


async def test_two_schedulers_tell_once(
    chart: Chart, monkeypatch: pytest.MonkeyPatch, delivered: list[dict[str, Any]]
) -> None:
    @asynccontextmanager
    async def without_redis(_: uuid.UUID) -> AsyncIterator[bool]:
        yield True

    monkeypatch.setattr(telling, "_place", without_redis)
    both = asyncio.Barrier(2)

    async def at_the_same_time(*asked: Any) -> Any:
        answers = await may_know(*asked)
        await both.wait()
        return answers

    monkeypatch.setattr(telling, "may_know", at_the_same_time)
    anna = await _member(chart, "anna", "support")
    await _waits(chart, anna, await _watch(chart, anna), "T1")
    async with asyncio.timeout(30):
        await asyncio.gather(_tick(chart), _tick(chart))
    await _delivered()
    assert (len(await _notices(chart)), len(delivered)) == (1, 1)


async def test_what_another_scheduler_told_meanwhile_is_not_told_again(
    chart: Chart, monkeypatch: pytest.MonkeyPatch, delivered: list[dict[str, Any]]
) -> None:
    """Not even if the notice was read by then."""

    @asynccontextmanager
    async def without_redis(_: uuid.UUID) -> AsyncIterator[bool]:
        yield True

    async def first_the_other(*asked: Any) -> Any:
        answers = await may_know(*asked)
        monkeypatch.setattr(telling, "may_know", may_know)
        await _tick(chart)
        await _read_all(chart)
        return answers

    monkeypatch.setattr(telling, "_place", without_redis)
    monkeypatch.setattr(telling, "may_know", first_the_other)
    anna = await _member(chart, "anna", "support")
    await _waits(chart, anna, await _watch(chart, anna), "T1")
    await _tick(chart)
    await _delivered()
    assert (len(await _notices(chart)), len(delivered)) == (1, 1)


async def test_what_cannot_be_stored_holds_up_nobody(
    chart: Chart, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    anna, ben = [await _member(chart, name, "support") for name in ("anna", "ben")]
    watches = [await _watch(chart, who) for who in (anna, ben)]
    for who, watch, hours in zip((anna, ben), watches, (2, 1), strict=True):
        await _waits(chart, who, watch, f"T{who}", created_at=ago(hours=hours))

    async def fails(db: Any, tenant: uuid.UUID, member: uuid.UUID, watch: Any) -> None:
        if member == anna:
            raise ValueError("SECRET")
        await on_watch_news(db, tenant, member, watch)

    monkeypatch.setattr(telling, "on_watch_news", fails)
    with caplog.at_level(logging.DEBUG, "oc8"):
        await _tick(chart)
    assert await _subjects(chart) == [watches[1]]
    assert "ValueError" in caplog.text and "SECRET" not in caplog.text
    # Nothing of it is taken for told.
    monkeypatch.setattr(telling, "on_watch_news", on_watch_news)
    await _tick(chart)
    assert await _subjects(chart) == sorted(watches)


async def test_one_at_a_time_asks_for_a_member(chart: Chart) -> None:
    anna, ben = [await _member(chart, name, "support") for name in ("anna", "ben")]
    watches = [await _watch(chart, who) for who in (anna, ben)]
    for who, watch in zip((anna, ben), watches, strict=True):
        await _waits(chart, who, watch, f"T{who}")
    async with telling._place(anna) as taken:
        assert taken
        await _tick(chart)
        assert await _subjects(chart) == [watches[1]]
    await _tick(chart)
    assert await _subjects(chart) == sorted(watches)


async def test_it_takes_no_place_of_a_page(chart: Chart, monkeypatch: pytest.MonkeyPatch) -> None:
    anna, ticket = await _own_ticket(chart)
    watch = await _watch(chart, anna, own_login=True)
    await _tell(chart, anna, watch, await _event(chart, ticket), told_at=None)
    await _later(chart, anna, minutes=11)
    async with chart.asks(anna) as (_, sight):
        places = [question_place(sight, agent_id=None) for _ in range(QUESTIONS_AT_ONCE)]
        assert [await place.__aenter__() for place in places] == [True] * QUESTIONS_AT_ONCE
        await _tick(chart)
        for place in places:
            await place.__aexit__(None, None, None)
    assert await _subjects(chart) == [watch]


async def test_so_many_members_with_each_look(
    chart: Chart, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(telling, "MEMBERS_AT_ONCE", 2)
    watches = []
    for n in range(3):
        who = await _member(chart, f"p{n}", "support")
        watches.append(await _watch(chart, who))
        await _waits(chart, who, watches[-1], f"T{n}", created_at=ago(minutes=9 - n))
    await _tick(chart)
    assert await _subjects(chart) == sorted(watches[:2])
    await _tick(chart)
    assert await _subjects(chart) == sorted(watches)


async def test_a_question_that_fails_holds_up_nobody(
    chart: Chart, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(telling, "MEMBERS_AT_ONCE", 1)
    anna, ben = [await _member(chart, name, "support") for name in ("anna", "ben")]
    broken, watch = await _watch(chart, anna), await _watch(chart, ben)
    await _waits(chart, anna, broken, "T1", created_at=ago(hours=1))
    await _waits(chart, ben, watch, "T2")

    asked: list[uuid.UUID] = []

    async def fails(db: Any, sight: Any, ons: Any, hits: Sequence[Any]) -> Any:
        asked.append(sight.member_id)
        if sight.member_id == anna:
            raise ValueError("SECRET")
        return await may_know(db, sight, ons, hits)

    monkeypatch.setattr(telling, "may_know", fails)
    with caplog.at_level(logging.DEBUG, "oc8"):
        for _ in range(4):
            await _tick(chart)
    assert await _subjects(chart) == [watch]
    assert sorted(asked) == sorted([anna, ben])
    assert "ValueError" in caplog.text
    assert "SECRET" not in caplog.text and str(anna) not in caplog.text
    # Nor when it is asked again: what is new comes first.
    await _read_all(chart)
    await _later(chart, anna, hours=1)
    await _waits(chart, ben, watch, "T3")
    await _tick(chart)
    assert await _subjects(chart) == [watch] * 2


async def test_a_question_with_the_own_login_that_fails_holds_up_no_other_watch(
    chart: Chart, monkeypatch: pytest.MonkeyPatch
) -> None:
    anna = await _member(chart, "anna", "support")
    plain, own = [await _watch(chart, anna, own_login=own_login) for own_login in (False, True)]
    for watch in (plain, own):
        await _waits(chart, anna, watch, f"T{watch}")

    async def fails(db: Any, sight: Any, ons: Any, hits: Sequence[Any]) -> Any:
        if sight.themselves:
            raise ValueError
        return await may_know(db, sight, ons, hits)

    monkeypatch.setattr(telling, "may_know", fails)
    await _later(chart, anna, minutes=11)
    await _tick(chart)
    assert await _subjects(chart) == [plain]
    [left] = [one for one in await _hits(chart) if one.told_at is None]
    assert left.tried_at is not None


def _an_hour_later(chart: Chart) -> None:
    telling._cleaned[chart.acme.tenant] = time.monotonic() - 3601


async def test_what_nobody_could_be_asked_about_for_a_day_goes_in_parts(
    chart: Chart, monkeypatch: pytest.MonkeyPatch
) -> None:
    """As with a number that thousands of records share: none is kept for ever."""
    monkeypatch.setattr(telling, "DROPPED_AT_ONCE", 3)
    monkeypatch.setattr(telling, "_with_logins", _nobody)
    anna, ticket = await _own_ticket(chart)
    watch = await _watch(chart, anna, own_login=True)
    old = [await _event(chart, ticket) for _ in range(8)]
    await _tell(chart, anna, watch, *old, told_at=None, created_at=ago(hours=25))
    new = await _event(chart, ticket)
    await _tell(chart, anna, watch, new, told_at=None)
    # Right after a standstill they have their chance first.
    await _tick(chart)
    assert len(await _hits(chart)) == 9
    _an_hour_later(chart)
    async with chart.acme.app_session(chart.acme.tenant) as db:
        # Somebody holds one: that waits for nobody and goes the next time.
        await bind_member(db, anna)
        hit = m.WorldWatchHit
        await db.scalars(select(hit.id).where(hit.event_id == old[0]).with_for_update())
        async with asyncio.timeout(10):
            await _tick(chart)
    assert {one.event_id for one in await _hits(chart)} == {old[0], new}
    _an_hour_later(chart)
    await _tick(chart)
    assert {one.event_id for one in await _hits(chart)} == {new}
    assert await _notices(chart) == []


async def _nobody(*_: Any) -> None:
    """No time was left."""


async def test_what_was_told_long_ago_goes(chart: Chart, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(store, "MOST_TOLD", 2)
    anna, ben = [await _member(chart, name, "support") for name in ("anna", "ben")]
    many, few = await _watch(chart, anna), await _watch(chart, ben)
    days = {f"T{n}": n for n in range(1, 5)}
    for name, ago_ in days.items():
        await _waits(chart, anna, many, name, told_at=ago(days=ago_))
    await _waits(chart, ben, few, "old", told_at=ago(days=31))
    await _waits(chart, ben, few, "kept", told_at=ago(days=29))
    _an_hour_later(chart)
    await _tick(chart)
    assert sorted((NOW - one.told_at).days for one in await _hits(chart) if one.told_at) in (
        [1, 2, 29],
        [0, 1, 28],
    )


# ------------------------------------------------------------------------------- the runner


async def test_a_slow_organisation_holds_up_no_other(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    slow, broken, quick = tenants = [uuid.uuid4() for _ in range(3)]

    async def runnable() -> list[uuid.UUID]:
        return tenants

    monkeypatch.setattr("oc8.triggers.scheduler.list_runnable_tenant_ids", runnable)
    monkeypatch.setattr(telling, "TICK_S", 0.02)
    stop, seen = asyncio.Event(), dict.fromkeys(tenants, 0)

    async def tick(tenant_id: uuid.UUID, _: asyncio.Event) -> None:
        seen[tenant_id] += 1
        if tenant_id == slow:
            await stop.wait()
        if tenant_id == broken:
            raise ValueError("SECRET")
        if seen[quick] >= 3 and seen[broken] >= 3:
            stop.set()

    monkeypatch.setattr(telling, "tick", tick)
    with caplog.at_level(logging.DEBUG, "oc8"):
        await asyncio.wait_for(telling.run_watch_teller(stop), timeout=10)
    assert seen[slow] == 1
    assert "ValueError" in caplog.text and "SECRET" not in caplog.text


async def test_the_scheduler_runs_it() -> None:
    assert "asyncio.create_task(run_watch_teller(stop))" in inspect.getsource(cli)

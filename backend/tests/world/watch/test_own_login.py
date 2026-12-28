"""What only the own login of a member shows: asked for at fixed times, of the systems a
watch is about, and never again with a login that was refused until it is changed."""

from __future__ import annotations

import asyncio
import datetime as dt
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import pytest
from sqlalchemy import func, select, update

from oc8 import models as m
from oc8.agent import mcp_pool
from oc8.credentials.service import test_credential as check_login
from oc8.credentials.service import update_credential
from oc8.db.session import bind_member
from oc8.world import sight as sight_module
from oc8.world.fetch import LoginCheck
from oc8.world.own.refused import note_refused
from oc8.world.watch import store, telling
from tests.world.chart import Chart, ago
from tests.world.watch.test_store import _made, _make, _mine, _notices
from tests.world.watch.test_telling import (
    TICKET,
    _hits,
    _later,
    _member,
    _own_ticket,
    _read_all,
    _subjects,
    _tick,
    _turn_of,
    _watch,
    delivered,
)
from tests.world.watch.test_told import _event, _names, _news, _tell

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("redis_url", "delivered")]
__all__ = ["delivered"]


async def _login(chart: Chart, who: uuid.UUID) -> m.Credential:
    async with chart.acme.app_session(chart.acme.tenant) as db:
        of = m.Credential.owner_member_id == who
        return (await db.scalars(select(m.Credential).where(of))).one()


async def _new(chart: Chart, who: uuid.UUID, watch: str, *refs: uuid.UUID, **at: float) -> None:
    """Something at each, so long ago."""
    since = dt.datetime.now(dt.UTC) - dt.timedelta(**(at or {"minutes": 11}))
    for ref in refs:
        event = await _event(chart, ref)
        await _tell(chart, who, watch, event, told_at=None, created_at=since)


async def _next_time(chart: Chart, who: uuid.UUID) -> None:
    await chart.forget()
    await _later(chart, who, minutes=11)
    await _tick(chart)


async def _with_new_password(chart: Chart, login: uuid.UUID) -> None:
    async with chart.acme.app_session(chart.acme.tenant) as db:
        await update_credential(
            db,
            tenant_id=chart.acme.tenant,
            credential_id=login,
            field_values={"password": "another"},
        )


# ------------------------------------------------------------------------------- refused


@pytest.mark.parametrize("is_open", [False, True])
async def test_a_refused_login_is_not_tried_again_until_it_is_changed(
    chart: Chart, monkeypatch: pytest.MonkeyPatch, is_open: bool
) -> None:
    async def warm(*_: Any, **__: Any) -> bool:
        return not is_open

    monkeypatch.setattr(mcp_pool, "warm", warm)
    anna, ticket = await _own_ticket(chart)
    watch = await _watch(chart, anna, own_login=True)
    await _new(chart, anna, watch, ticket)
    chart.bridge.login_problem = "auth"
    await _tick(chart)
    # One call, or in a session that was open one for each kind, and the check that says why.
    calls = len(chart.bridge.calls)
    assert (calls > 1) == is_open and chart.bridge.checks == 1
    for _ in range(4):
        await _new(chart, anna, watch, ticket)
        await _next_time(chart, anna)
        assert _names(await _news(chart, watch)) == []
        assert [one["ownLoginRefused"] for one in await _mine(chart)] == [True]
    assert (len(chart.bridge.calls), chart.bridge.checks) == (calls, 1)
    # The page of the watch says it, and nothing else.
    assert await _notices(chart) == []
    chart.bridge.login_problem = None
    await _with_new_password(chart, (await _login(chart, anna)).id)
    assert [one["ownLoginRefused"] for one in await _mine(chart)] == [False]
    await _next_time(chart, anna)
    assert await _subjects(chart) == [watch]


async def test_the_page_of_a_watch_does_not_try_it_either(chart: Chart) -> None:
    anna, ticket = await _own_ticket(chart)
    thing = await _made(chart, refId=str(ticket), events=[MOVED], ownLogin=True)
    plain = await _made(chart, refId=str(ticket), events=[MOVED])
    await _tell(chart, anna, thing["id"], await _event(chart, ticket, "status_changed"))
    assert (thing["ownLoginRefused"], plain["ownLoginRefused"]) == (False, False)
    await chart.forget()
    chart.bridge.login_problem = "auth"
    # Whoever opens it first finds out.
    news = await _news(chart, thing["id"])
    assert (news["lines"], news["silent"]) == ([], ["odoo"])
    before = len(chart.bridge.calls), chart.bridge.checks
    for _ in range(3):
        await chart.forget()
        refused = {one["id"]: one["ownLoginRefused"] for one in await _mine(chart)}
        # Only where they said that it may be used while they are away.
        assert refused == {thing["id"]: True, plain["id"]: False}
        await _news(chart, thing["id"])
        assert (await _make(chart, refId=str(ticket), events=[MOVED]))[0] == 404
    assert (len(chart.bridge.calls), chart.bridge.checks) == before


@pytest.mark.parametrize("is_open", [False, True])
async def test_a_system_that_is_away_refused_nobody(
    chart: Chart, monkeypatch: pytest.MonkeyPatch, is_open: bool
) -> None:
    """Neither while its session opens nor when it is open."""

    async def warm(*_: Any, **__: Any) -> bool:
        return not is_open

    monkeypatch.setattr(mcp_pool, "warm", warm)
    anna, ticket = await _own_ticket(chart)
    watch = await _watch(chart, anna, own_login=True)
    await _new(chart, anna, watch, ticket)
    chart.bridge.fails = RuntimeError("away")
    await _tick(chart)
    assert (await _login(chart, anna)).refused_at is None
    chart.bridge.fails, chart.bridge.login_problem = None, "unreachable"
    await _next_time(chart, anna)
    assert (await _login(chart, anna)).refused_at is None
    assert [one["ownLoginRefused"] for one in await _mine(chart)] == [False]


async def test_a_check_that_goes_well_lifts_it(chart: Chart) -> None:
    """As after a lock that ended by itself."""
    anna, _ = await _own_ticket(chart)
    login = await _login(chart, anna)
    await note_refused(login, login.updated_at)
    assert (await _login(chart, anna)).refused_at is not None
    async with chart.acme.app_session(chart.acme.tenant) as db:
        await check_login(db, tenant_id=chart.acme.tenant, credential_id=login.id)
    assert (await _login(chart, anna)).refused_at is None


@pytest.mark.parametrize("is_open", [False, True])
async def test_a_login_changed_meanwhile_was_not_refused(
    chart: Chart, monkeypatch: pytest.MonkeyPatch, is_open: bool
) -> None:
    """While the old one is checked, their new password is saved."""

    async def warm(*_: Any, **__: Any) -> bool:
        return not is_open

    anna, ticket = await _own_ticket(chart)
    login = (await _login(chart, anna)).id
    check = LoginCheck.require

    async def slowly(*asked: Any, **more: Any) -> None:
        await _with_new_password(chart, login)
        await check(*asked, **more)

    monkeypatch.setattr(mcp_pool, "warm", warm)
    monkeypatch.setattr(LoginCheck, "require", slowly)
    watch = await _watch(chart, anna, own_login=True)
    await _new(chart, anna, watch, ticket)
    chart.bridge.login_problem = "auth"
    await _tick(chart)
    assert chart.bridge.checks == 1
    assert (await _login(chart, anna)).refused_at is None


async def test_what_is_stored_just_after_the_time_waits_for_the_next(chart: Chart) -> None:
    """It came just before it: whether there was a question by then tells of other hits."""
    anna, ticket = await _own_ticket(chart)
    watch = await _watch(chart, anna, own_login=True)
    event, just_before = await _event(chart, ticket), await _turn_of(chart, anna)
    just_before -= dt.timedelta(seconds=30)
    await _tell(chart, anna, watch, event, told_at=None, created_at=just_before)
    await _tick(chart)
    assert (chart.bridge.calls, await _notices(chart)) == ([], [])
    await _next_time(chart, anna)
    assert await _subjects(chart) == [watch]


# --------------------------------------------------------------------------- at fixed times


async def test_something_hidden_moves_nothing_visible(chart: Chart) -> None:
    """With and without it, the visible one is told with the same look."""
    told = []
    for name in ("anna", "ben"):
        who, ticket = await _own_ticket(chart, name)
        watch = await _watch(chart, who, own_login=True)
        if name == "ben":
            await _new(chart, who, watch, await chart.ref("hidden", TICKET))
        await chart.opens(ticket)
        await _tick(chart)
        await _new(chart, who, watch, ticket, seconds=0)
        looks = 0
        await _tick(chart)
        while not await _subjects(chart, who):
            await _next_time(chart, who)
            looks += 1
            assert looks < 5
        told.append(looks)
    assert told[0] == told[1]


async def test_what_comes_after_the_time_waits_for_the_next(chart: Chart) -> None:
    anna, ticket = await _own_ticket(chart)
    watch = await _watch(chart, anna, own_login=True)
    await _new(chart, anna, watch, ticket, seconds=0)
    await _tick(chart)
    assert (chart.bridge.calls, await _notices(chart)) == ([], [])
    await _next_time(chart, anna)
    assert await _subjects(chart) == [watch]


async def _many(chart: Chart, who: uuid.UUID, watch: str, ref: uuid.UUID, count: int) -> None:
    """So much at one record, stored in few statements."""
    tenant, since = chart.acme.tenant, ago(minutes=11)
    async with chart.acme.app_session(tenant) as db:
        source = (await db.get_one(m.WorldRef, ref)).source_id
        ids = [uuid.uuid4() for _ in range(count)]
        of = {"tenant_id": tenant, "ref_id": ref, "what": "created", "happened_at": since}
        db.add_all(m.WorldEvent(id=id_, origin=f"source:{source}:{id_}", **of) for id_ in ids)
        await db.flush()
        await bind_member(db, who)
        hit = {"tenant_id": tenant, "member_id": who, "watch_id": uuid.UUID(watch)}
        db.add_all(m.WorldWatchHit(event_id=id_, created_at=since, **hit) for id_ in ids)


@pytest.mark.parametrize("own_login", [True, False])
@pytest.mark.parametrize("is_oldest", [True, False])
@pytest.mark.parametrize("hidden", [0, 1, 501, 1001])
async def test_however_much_is_hidden_the_visible_one_is_told_at_its_time(
    chart: Chart, hidden: int, is_oldest: bool, own_login: bool
) -> None:
    if own_login:
        who, ticket = await _own_ticket(chart)
    else:
        who, ticket = await _member(chart, "anna", "support"), await chart.ref("T1", TICKET)
    watch = await _watch(chart, who, own_login=own_login)
    # Of this kind nothing is open to them.
    other = await chart.ref("hidden", "sale.order")
    if is_oldest:
        await _many(chart, who, watch, ticket, 1)
    if hidden:
        await _many(chart, who, watch, other, hidden)
    if not is_oldest:
        await _many(chart, who, watch, ticket, 1)
    await _tick(chart)
    assert await _subjects(chart) == [watch]
    [left] = await _hits(chart)
    assert left.told_at is not None


async def test_whoever_much_waits_for_goes_on_after_the_others(
    chart: Chart, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With this look, or with the next one, which comes within the same time. Each question
    counts for the organisation."""
    monkeypatch.setattr(telling, "HITS_AT_ONCE", 2)
    monkeypatch.setattr(telling, "OWN_AT_ONCE", 1)
    members = [await _own_ticket(chart, name) for name in ("anna", "ben", "carl")]
    await chart.opens(*(ticket for _, ticket in members))
    for n, (who, ticket) in enumerate(members):
        await _many(
            chart, who, await _watch(chart, who, own_login=True), ticket, 5 if n == 0 else 1
        )
    asked: list[uuid.UUID] = []
    real = telling._asked

    async def one(look: Any, who: uuid.UUID, *more: Any) -> Any:
        asked.append(who)
        return await real(look, who, *more)

    monkeypatch.setattr(telling, "_asked", one)
    (anna, _), (ben, _), (carl, _) = members
    monkeypatch.setattr(telling, "OWN_QUESTIONS_AN_HOUR", 4)
    await _tick(chart)
    assert sorted(asked[:3]) == sorted([anna, ben, carl]) and asked[3:] == [anna]
    await _tick(chart)
    assert len(asked) == 4
    monkeypatch.setattr(telling, "OWN_QUESTIONS_AN_HOUR", 600)
    await _tick(chart)
    assert asked[4:] == [anna]
    # Whom nothing waits for any more is not asked about.
    await _tick(chart)
    assert len(asked) == 5
    assert all(one.told_at is not None for one in await _hits(chart))


async def test_whoever_goes_on_later_is_not_taken_for_somebody_at_work(
    chart: Chart, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Their place is given back before another can come to them."""
    monkeypatch.setattr(telling, "HITS_AT_ONCE", 2)
    members = [await _own_ticket(chart, name) for name in ("anna", "ben")]
    await chart.opens(*(ticket for _, ticket in members))
    for (who, ticket), count in zip(members, (5, 1), strict=True):
        await _many(chart, who, await _watch(chart, who, own_login=True), ticket, count)
    anna, real = members[0][0], telling._place

    @asynccontextmanager
    async def slowly(member_id: uuid.UUID) -> AsyncIterator[bool]:
        async with real(member_id) as taken:
            yield taken
            await asyncio.sleep(1 if member_id == anna else 0.5)

    monkeypatch.setattr(telling, "_place", slowly)
    await _tick(chart)
    assert all(one.told_at is not None for one in await _hits(chart))


async def test_what_cannot_be_stored_is_not_asked_about_with_each_look(
    chart: Chart, monkeypatch: pytest.MonkeyPatch
) -> None:
    anna, ticket = await _own_ticket(chart)
    watch = await _watch(chart, anna, own_login=True)
    await _new(chart, anna, watch, ticket)

    async def fails(*_: Any) -> None:
        raise RuntimeError

    with monkeypatch.context() as patched:
        patched.setattr(telling, "_store", fails)
        await _tick(chart)
        calls = len(chart.bridge.calls)
        await _tick(chart)
        assert len(chart.bridge.calls) == calls > 0
    await _next_time(chart, anna)
    assert await _subjects(chart) == [watch]


async def test_the_times_of_members_are_spread(chart: Chart) -> None:
    now = dt.datetime.now(dt.UTC)
    turns = [await _turn_of(chart, uuid.uuid4(), now) for _ in range(40)]
    assert all(now - telling.AGAIN_AFTER < turn <= now for turn in turns)
    assert len(set(turns)) > 30


# ------------------------------------------------------------------------ the other systems


@pytest.fixture
async def desk(chart: Chart, monkeypatch: pytest.MonkeyPatch) -> list[uuid.UUID]:
    """A second system Anna has a login to. It has orders alone, and is away."""
    source = await chart.on("desk")
    own = sight_module.Own

    def without_tickets(of: Any, login: Any, world: Any, kinds: Any) -> Any:
        return own(of, login, world, ("sale.order",) if of.id == source else kinds)

    monkeypatch.setattr(sight_module, "Own", without_tickets)
    asked: list[uuid.UUID] = []

    async def call(connection_id: uuid.UUID, **more: Any) -> str:
        if connection_id == chart.connections["desk"]:
            asked.append(connection_id)
            raise RuntimeError("away")
        return await chart.bridge.call(connection_id, **more)

    monkeypatch.setattr(mcp_pool, "call", call)
    return asked


async def _at_the_desk(chart: Chart, who: uuid.UUID) -> None:
    login = await chart.acme.credential(owner=who)
    await chart.acme.change(m.Credential, login, credential_type="desk_login")


async def test_only_the_systems_a_watch_is_about_count(chart: Chart, desk: list[uuid.UUID]) -> None:
    anna, _ = await _own_ticket(chart)
    await _at_the_desk(chart, anna)
    hidden = await chart.ref("hidden", TICKET)
    watch = await _watch(chart, anna, own_login=True)
    await _new(chart, anna, watch, hidden)
    await _tick(chart)
    # It may be dropped, though the desk is away: that has no tickets.
    assert (desk, await _hits(chart)) == ([], [])
    of_orders = await _watch(chart, anna, own_login=True, link_kind="order", link_open=False)
    for one in (watch, of_orders):
        await _new(chart, anna, one, hidden)
    await _next_time(chart, anna)
    # Asked in one question, and in doubt is only the watch the desk may know of.
    assert desk != [] and [str(one.watch_id) for one in await _hits(chart)] == [of_orders]


async def test_a_list_of_watches_asks_no_other_system(chart: Chart, desk: list[uuid.UUID]) -> None:
    anna, ticket = await _own_ticket(chart)
    await _at_the_desk(chart, anna)
    await _watch(chart, anna, ticket, own_login=True)
    [one] = await _mine(chart)
    assert (one["state"], desk) == ("on", [])


async def test_the_page_too_asks_no_other_system(chart: Chart, desk: list[uuid.UUID]) -> None:
    anna, ticket = await _own_ticket(chart)
    await _at_the_desk(chart, anna)
    watch = await _watch(chart, anna, own_login=True)
    await _tell(chart, anna, watch, await _event(chart, ticket))
    news = await _news(chart, watch)
    assert (_names(news), news["silent"], desk) == (["T of anna"], [], [])


async def test_a_visible_one_below_many_hidden_ones_is_told(
    chart: Chart, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Also when the organisation has had its questions before it is reached."""
    monkeypatch.setattr(telling, "HITS_AT_ONCE", 4)
    monkeypatch.setattr(telling, "OWN_QUESTIONS_AN_HOUR", 1)
    anna, ticket = await _own_ticket(chart)
    watch = await _watch(chart, anna, own_login=True)
    await _new(chart, anna, watch, ticket)
    await _new(chart, anna, watch, *[await chart.ref(f"H{n}", TICKET) for n in range(6)])
    # Nothing can be dropped meanwhile.
    real = telling.may_know

    async def silent(*asked: Any) -> Any:
        return ["unknown" if one == "no" else one for one in await real(*asked)]

    monkeypatch.setattr(telling, "may_know", silent)
    await _tick(chart)
    assert await _subjects(chart) == []
    # Then those that were tried may be asked about again too.
    await _later(chart, anna, hours=2)
    monkeypatch.setattr(telling, "OWN_QUESTIONS_AN_HOUR", 2)
    await _next_time(chart, anna)
    assert await _subjects(chart) == [watch]


# ------------------------------------------------------------------------------- how much


async def test_some_members_are_asked_for_side_by_side(chart: Chart) -> None:
    """Never two questions at once with one login."""
    members = [await _own_ticket(chart, f"m{n}") for n in range(telling.OWN_AT_ONCE + 1)]
    await chart.opens(*(ticket for _, ticket in members))
    for who, ticket in members:
        await _new(chart, who, await _watch(chart, who, own_login=True), ticket)
    under_way: list[uuid.UUID] = []
    most = 0
    real = telling._guarded

    async def one(look: Any, who: uuid.UUID, turn: Any = None) -> bool:
        nonlocal most
        if turn is None:
            return await real(look, who, turn)
        assert who not in under_way
        under_way.append(who)
        most = max(most, len(under_way))
        await asyncio.sleep(0.2)
        try:
            return await real(look, who, turn)
        finally:
            under_way.remove(who)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(telling, "_guarded", one)
        await asyncio.gather(_tick(chart), _tick(chart))
    assert 5 <= most <= 2 * telling.OWN_AT_ONCE
    assert len(await _subjects(chart)) == len(members)


async def test_what_needs_no_login_leaves_time_for_the_others(
    chart: Chart, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(telling, "MOST_S", 1.0)
    anna, ticket = await _own_ticket(chart)
    own = await _watch(chart, anna, own_login=True)
    await _new(chart, anna, own, ticket)
    ben = await _member(chart, "ben", "support")
    plain = await _watch(chart, ben)
    await _new(chart, ben, plain, ticket)
    real = telling._guarded

    async def always_more(look: Any, who: uuid.UUID, turn: Any = None) -> bool:
        if turn is not None:
            return await real(look, who, turn)
        await asyncio.sleep(0.05)
        return True

    monkeypatch.setattr(telling, "_guarded", always_more)
    # And no look takes much longer than it may.
    async with asyncio.timeout(10):
        await _tick(chart)
    assert await _subjects(chart) == [own]


async def test_a_look_takes_no_longer_than_it_may(
    chart: Chart, monkeypatch: pytest.MonkeyPatch
) -> None:
    """What is left is told with the next."""
    monkeypatch.setattr(telling, "MOST_S", 0.0)
    ben = await _member(chart, "ben", "support")
    plain = await _watch(chart, ben)
    await _new(chart, ben, plain, await chart.ref("T1", TICKET))
    anna, ticket = await _own_ticket(chart)
    own = await _watch(chart, anna, own_login=True)
    await _new(chart, anna, own, ticket)
    await _tick(chart)
    assert (await _notices(chart), chart.bridge.calls) == ([], [])
    monkeypatch.setattr(telling, "MOST_S", 20.0)
    await _tick(chart)
    assert await _subjects(chart) == sorted([plain, own])


async def test_a_look_ends_when_it_is_told_to(chart: Chart) -> None:
    ben = await _member(chart, "ben", "support")
    ticket = await chart.ref("T1", TICKET)
    await _new(chart, ben, await _watch(chart, ben), ticket)
    anna, own = await _own_ticket(chart)
    await _new(chart, anna, await _watch(chart, anna, own_login=True), own)
    stop = asyncio.Event()
    stop.set()
    await telling.tick(chart.acme.tenant, stop)
    assert (await _notices(chart), chart.bridge.calls) == ([], [])


async def test_no_turn_is_lost_when_the_organisation_has_had_its_questions(
    chart: Chart, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(telling, "OWN_QUESTIONS_AN_HOUR", 0)
    anna, ticket = await _own_ticket(chart)
    watch = await _watch(chart, anna, own_login=True)
    await _new(chart, anna, watch, ticket)
    for _ in range(3):
        await _tick(chart)
    assert chart.bridge.calls == []
    monkeypatch.setattr(telling, "OWN_QUESTIONS_AN_HOUR", 600)
    await _tick(chart)
    assert await _subjects(chart) == [watch]


async def test_an_answer_of_the_last_minutes_drops_nothing(chart: Chart) -> None:
    """A page asked for it before it became theirs."""
    anna, ticket = await _own_ticket(chart)
    await chart.opens()
    watch = await _watch(chart, anna, own_login=True)
    await _tell(chart, anna, watch, await _event(chart, ticket))
    assert _names(await _news(chart, watch)) == []
    await _new(chart, anna, watch, ticket)
    await chart.opens(ticket)
    await _tick(chart)
    assert await _subjects(chart) == [watch]


async def test_a_question_that_fails_drops_nothing(
    chart: Chart, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def fails(*_: Any) -> Any:
        raise ValueError

    monkeypatch.setattr(telling, "may_know", fails)
    anna = await _member(chart, "anna", "support")
    ticket = await chart.ref("T1", TICKET)
    await _new(chart, anna, await _watch(chart, anna), ticket)
    await _tick(chart)
    [hit] = await _hits(chart)
    assert hit.tried_at is not None


async def test_that_there_is_more_is_none_of_the_twenty(
    chart: Chart, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(telling, "MOST_A_DAY", 2)
    anna = await _member(chart, "anna", "support")
    watches = [await _watch(chart, anna) for _ in range(3)]
    ticket = await chart.ref("T1", TICKET)
    for watch in watches:
        await _new(chart, anna, watch, ticket)
    await _tick(chart)
    assert str(anna) in await _subjects(chart)
    # The notices of the watches are of yesterday, only this one is of today.
    await _read_all(chart)
    notice = m.MemberNotification
    async with chart.acme.app_session(chart.acme.tenant) as db:
        of = notice.subject_id != anna
        await db.execute(update(notice).where(of).values(created_at=ago(hours=25)))
    for watch in watches[:2]:
        await _new(chart, anna, watch, ticket)
    await _tick(chart)
    for watch in watches[:2]:
        assert (await _subjects(chart)).count(watch) >= 1
    async with chart.acme.app_session(chart.acme.tenant) as db:
        today = select(func.count(notice.id)).where(
            notice.subject_id != anna, notice.created_at > ago(hours=1)
        )
        assert await db.scalar(today) == 2


async def test_what_came_during_the_question_is_not_dropped(
    chart: Chart, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(store, "MOST_TOLD", 1)
    anna = await _member(chart, "anna", "support")
    watch = await _watch(chart, anna)
    ticket = await chart.ref("T1", TICKET)
    await _new(chart, anna, watch, ticket)
    real = telling.may_know

    async def meanwhile(*asked: Any) -> Any:
        answers = await real(*asked)
        await _new(chart, anna, watch, ticket)
        return answers

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(telling, "may_know", meanwhile)
        await _tick(chart)
    assert sorted(one.told_at is None for one in await _hits(chart)) == [False, True]


# ----------------------------------------------------------------------------- tidying up


async def test_it_is_tidied_up_soon_after_a_start(chart: Chart) -> None:
    anna = await _member(chart, "anna", "support")
    watch, tenant = await _watch(chart, anna), chart.acme.tenant
    event = await _event(chart, await chart.ref("T1", TICKET))
    await _tell(chart, anna, watch, event, told_at=ago(days=31))
    await _tick(chart)
    assert len(await _hits(chart)) == 1
    telling._cleaned[tenant] -= 601
    await _tick(chart)
    assert await _hits(chart) == []


async def test_tidying_up_that_fails_keeps_no_news_back(
    chart: Chart, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    async def fails(_: uuid.UUID) -> None:
        raise ValueError("SECRET")

    monkeypatch.setattr(telling, "_forget_old", fails)
    anna = await _member(chart, "anna", "support")
    watch = await _watch(chart, anna)
    await _new(chart, anna, watch, await chart.ref("T1", TICKET))
    await _tick(chart)
    assert await _subjects(chart) == [watch]
    assert "ValueError" in caplog.text and "SECRET" not in caplog.text


async def test_that_there_is_more_goes_with_the_last_watch(chart: Chart) -> None:
    anna, tenant = await _member(chart, "anna", "support"), chart.acme.tenant
    watches = [await _watch(chart, anna) for _ in range(2)]
    async with chart.acme.app_session(tenant) as db:
        await telling.on_watch_news(db, tenant, anna, None)
    left = []
    for watch in watches:
        async with chart.acme.app_session(tenant) as db:
            assert await store.end(db, uuid.UUID(watch), tenant_id=tenant, member_id=anna)
            await bind_member(db, None)
        left.append(len(await _notices(chart)))
    assert left == [1, 0]


MOVED = {"kind": "ticket", "what": "status_changed"}

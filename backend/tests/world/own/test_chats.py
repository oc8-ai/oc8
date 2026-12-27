"""Chats of a member: a feed that is read once a night and when its member looks, and
that a login need not open."""

from __future__ import annotations

import asyncio
import datetime as dt
import uuid
from collections.abc import Callable, Iterator
from dataclasses import replace
from itertools import pairwise
from typing import Any
from zoneinfo import ZoneInfo

import httpx
import pytest
from sqlalchemy import func, select

from oc8 import models as m
from oc8.agent.harness.prompts import resolve_timezone
from oc8.capas import contributions
from oc8.capas.contributions import PluginContributions
from oc8.capas.discovery import find_plugin
from oc8.capas.loader import import_entry_point, load_plugin
from oc8.db.session import bind_member
from oc8.oauth import http as oauth_http
from oc8.oauth import tokens
from oc8.world.own import sources, sync
from oc8.world.own.contract import (
    Busy,
    LoginRefused,
    NoSuchService,
    OwnChange,
    Participant,
    ScopeMissing,
)
from oc8.world.own.gone import account_changed, login_edited
from tests.connections.helpers import enable_plugin_row
from tests.world.own.feed import MAX, Feed, mail
from tests.world.own.rows import NOW, login, source
from tests.world.own.test_sync import CAPA, DAY, Own, feed  # noqa: F401
from tests.world.source import Company

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("bridge", "redis_url")]

HOUR = dt.timedelta(hours=1)
SCOPE = "Chat.ReadBasic"


def chat(there: str, **fields: Any) -> OwnChange:
    who = (Participant(MAX, "Max", "with"),)
    return mail(there, **{"kind": "chat", "title": "", "people": who, **fields})


@pytest.fixture
def teams(feed: Feed) -> Feed:  # noqa: F811
    """Beside "mail" of the same capa."""
    made = Feed()
    contrib = PluginContributions(CAPA)
    contrib.add_own_feed("mail", feed, provider="microsoft", needs_scopes=("Mail.Read",))
    contrib.add_own_feed(
        "teams",
        made,
        provider="microsoft",
        needs_scopes=(SCOPE, "Chat.Read"),
        when_looked_at=True,
        optional=True,
    )
    contributions.record(contrib)
    return made


@pytest.fixture
async def own(acme: Company, teams: Feed) -> Own:
    await enable_plugin_row(acme.app_session, acme.tenant, CAPA)
    anna = await acme.person("anna")
    async with acme.app_session(acme.tenant) as db:
        signed_in = await login(db, acme.tenant, anna, "anna@acme.test")
        signed_in.scopes = [SCOPE]
        of = await source(db, signed_in, feed="teams", state="filling")
        # Hours from any night, whenever this is run.
        noon = NOW.replace(hour=12, minute=0)
        return Own(acme, teams, anna, signed_in.id, of.id, clock=noon)


async def _run_for(own: Own, how_long: dt.timedelta, step: dt.timedelta = HOUR / 4) -> int:
    """What the runner does in this time. How often the feed was asked."""
    before, until = len(own.feed.began), own.clock + how_long
    while own.clock < until:
        if await sync.due_sources(own.acme.tenant, own.clock):
            await sync.sync_own(
                own.id, tenant_id=own.acme.tenant, member_id=own.anna, now=own.clock
            )
        own.clock += step
    return len(own.feed.began) - before


async def _look(own: Own, member: uuid.UUID | None = None) -> bool:
    async with own.acme.app_session(own.acme.tenant) as db:
        return await sources.look(
            db, tenant_id=own.acme.tenant, member_id=member or own.anna, now=own.clock
        )


async def _switch(own: Own, on: bool) -> sources.OwnSource:
    async with own.acme.app_session(own.acme.tenant) as db:
        told = await sources.switch(
            db, own.id, tenant_id=own.acme.tenant, member_id=own.anna, on=on, now=own.clock
        )
        assert told is not None
        return told


async def _filled(own: Own) -> None:
    """Read once, and then once more in the night, at a time that is no night's."""
    assert await _run_for(own, 2 * DAY) >= 2
    last = await _next(own) - DAY
    own.clock = last + 6 * HOUR
    own.feed.began.clear()


async def _night(own: Own) -> dt.datetime:
    """The next one of this source, by its organisation's time."""
    async with own.acme.app_session(own.acme.tenant) as db:
        org = await db.get(m.Organization, own.acme.tenant)
        zone = org.timezone if org is not None else None
    return sync.next_night(own.id, own.clock, resolve_timezone(zone or "")[1])


async def _next(own: Own) -> dt.datetime:
    at = (await own.source()).next_at
    assert at is not None
    return at


def _raise() -> None:
    raise RuntimeError("x")


def _always(exc: Callable[[], BaseException]) -> Any:
    def before(_: int) -> None:
        raise exc()

    return before


# ------------------------------------------------------------------- how often it is read


async def test_the_runner_reads_it_once_a_night(own: Own) -> None:
    own.feed.put(*(chat(f"c{n}") for n in range(3)))
    asked: list[dt.datetime] = []
    own.feed.before = lambda page: asked.append(own.clock) if page == 0 else None
    # The first when it was connected, then one a night, each of them whole.
    assert await _run_for(own, 5 * DAY) == 5
    assert own.feed.began == [None] * len(asked)
    assert all(at.astimezone(dt.UTC).hour in range(0, 7) for at in asked[1:])
    assert min(b - a for a, b in pairwise(asked)) >= DAY - HOUR / 2
    row = await own.source()
    assert (row.state, row.problem) == ("live", None) and row.read_at is not None


@pytest.mark.parametrize("is_again", [False, True])
async def test_connected_shortly_before_its_night_it_is_not_read_twice(
    own: Own, is_again: bool
) -> None:
    if is_again:
        await _filled(own)
        async with own.acme.app_session(own.acme.tenant) as db:
            await db.delete(await db.get_one(m.OAuthConnection, own.login))
        own.login = await _new(own, "again", SCOPE)
        async with own.acme.app_session(own.acme.tenant) as db:
            await bind_member(db, own.anna)
            row = m.WorldOwnSource
            own.id = (await db.scalars(select(row.id).where(row.feed == "teams"))).one()
    own.clock = await _night(own) - HOUR / 12
    asked: list[dt.datetime] = []
    own.feed.before = lambda _: asked.append(own.clock)
    began = own.clock
    await _run_for(own, 3 * DAY, HOUR / 12)
    # At once, and then no sooner than a day later.
    assert asked[0] == began and len(asked) == 3
    assert min(b - a for a, b in pairwise(asked)) >= 20 * HOUR


async def test_what_is_gone_from_a_reading_is_gone(own: Own) -> None:
    own.feed.put(*(chat(f"c{n}") for n in range(4)))
    await _filled(own)
    own.feed.drop("c2", quietly=True)
    await _run_for(own, DAY)
    assert set(await own.entries()) == {"c0", "c1", "c3"}


async def test_after_an_outage_of_oc8_there_are_not_two_in_a_day(own: Own) -> None:
    await _filled(own)
    asked: list[dt.datetime] = []
    own.feed.before = lambda _: asked.append(own.clock)
    # Nobody read in the night, and the next one is but a few hours away.
    own.clock = await _next(own) + 14 * HOUR
    await _run_for(own, 3 * DAY)
    between = [b - a for a, b in pairwise(asked)]
    assert len(asked) >= 2 and min(between) >= 20 * HOUR


async def test_a_reading_goes_on_within_itself_only(
    own: Own, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sync, "PASS_PAGES", 1)
    own.feed.put(*(chat(f"c{n}") for n in range(5)))
    for _ in range(3):
        await own.once()
        # Part of a list is no list yet.
        assert (await own.source()).read_at is None
    await own.once()
    began = [{key: one[key] for key in one if key != "log"} for one in own.feed.began if one]
    assert began == [{"after": "c1"}, {"after": "c3"}, {}] and own.feed.began[0] is None
    # Only now is it read, and it is not read again.
    assert (await own.source()).read_at is not None and await _next(own) > own.clock
    # A night that breaks off goes on where it was; the next one begins anew.
    own.clock = await _next(own)
    own.feed.began.clear()
    await own.once()
    own.feed.before = _always(lambda: RuntimeError("x"))
    await _run_for(own, 6 * HOUR)
    assert [one and one.get("after") for one in own.feed.began] == [None, *["c1"] * 4]
    own.feed.before = None
    own.clock = await _next(own)
    await own.once()
    assert own.feed.began[-1] is None


@pytest.mark.parametrize("is_first", [True, False])
async def test_a_failed_reading_is_tried_again_three_times_that_day(
    own: Own, is_first: bool
) -> None:
    if not is_first:
        await _filled(own)
    own.clock = own.clock if is_first else await _next(own)
    own.feed.before = _always(lambda: RuntimeError("x"))
    assert await _run_for(own, 12 * HOUR) == 4
    row = await own.source()
    assert (row.state, row.problem) == ("filling" if is_first else "live", "unreachable")
    # No more until the next night.
    assert row.next_at is not None and row.next_at > own.clock
    own.clock, own.feed.before = row.next_at, None
    assert await _run_for(own, 12 * HOUR) == 1
    assert (await own.source()).problem is None


async def test_a_look_does_not_give_more_tries(own: Own) -> None:
    await _filled(own)
    own.feed.before = _always(lambda: RuntimeError("x"))
    own.clock = await _next(own)
    assert await _run_for(own, 2 * HOUR) == 4
    await _look(own)
    assert await _run_for(own, 2 * HOUR) == 1


async def test_each_night_has_all_its_tries(own: Own, monkeypatch: pytest.MonkeyPatch) -> None:
    await _filled(own)
    own.feed.before = _always(lambda: RuntimeError("x"))
    # Else a day of failures pauses it.
    monkeypatch.setattr(sync, "STUCK_FOR", 9 * DAY)
    for _ in range(2):
        own.clock = await _next(own)
        assert await _run_for(own, 12 * HOUR) == 4


async def test_after_a_night_without_tries_left_a_look_reads_a_long_list_to_its_end(
    own: Own, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _filled(own)
    own.feed.before = _always(lambda: RuntimeError("x"))
    own.clock = await _next(own)
    assert await _run_for(own, 5 * HOUR) == 4
    monkeypatch.setattr(sync, "PASS_PAGES", 1)
    own.feed.put(*(chat(f"c{n}") for n in range(5)))
    # One that breaks off on the way has one more try, not all of them.
    own.feed.began.clear()
    own.feed.before = lambda page: _raise() if len(own.feed.began) > 1 else None
    await _look(own)
    assert await _run_for(own, 5 * HOUR) == 2
    assert (await own.source()).problem == "unreachable"
    own.feed.before = None
    own.feed.began.clear()
    looked = own.clock
    await _look(own)
    assert await _run_for(own, HOUR) == 4
    row = await own.source()
    assert set(await own.entries()) == {f"c{n}" for n in range(5)}
    assert row.problem is None and row.read_at is not None and row.next_at is not None
    assert row.next_at > looked + HOUR


async def test_a_login_that_gives_no_token_is_not_tried_for_ever(
    own: Own, monkeypatch: pytest.MonkeyPatch
) -> None:
    from oc8.oauth.errors import OAuthExchangeFailed

    tried: list[int] = []

    async def none(*_: Any, **__: Any) -> str:
        tried.append(1)
        raise OAuthExchangeFailed("x")

    monkeypatch.setattr(tokens, "get_access_token", none)
    await _run_for(own, 5 * HOUR)
    assert len(tried) == 4 and own.feed.began == []


async def test_a_token_that_is_refused_is_a_failed_reading(own: Own) -> None:
    own.feed.expired = 99
    assert await _run_for(own, 5 * HOUR) == 4
    assert own.feed.began == [None] * 4


async def test_one_refused_on_the_way_is_not_begun_anew_at_once(
    own: Own, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sync, "PASS_PAGES", 1)
    own.feed.put(*(chat(f"c{n}") for n in range(5)))
    await own.once()
    own.feed.expired = 99
    assert (await own.once()).problem == "no_answer"
    assert len(own.feed.began) == 2
    own.feed.expired = 0
    await own.once()
    assert own.feed.began[2:] == [None]


async def test_a_short_outage_does_not_take_all_tries(own: Own) -> None:
    await _filled(own)
    own.clock = began = await _next(own)
    own.feed.before = _always(lambda: RuntimeError("x"))
    assert await _run_for(own, HOUR / 3, HOUR / 60) <= 2
    own.feed.before = None
    await _run_for(own, 2 * HOUR)
    assert (await own.source()).problem is None and await _next(own) > began + 20 * HOUR


async def test_a_process_that_dies_does_not_ask_again_and_again(own: Own) -> None:
    await _filled(own)
    own.clock = await _next(own)
    own.feed.before = _always(asyncio.CancelledError)
    for _ in range(20):
        if await sync.due_sources(own.acme.tenant, own.clock):
            try:
                await own.once()
            except asyncio.CancelledError:
                own.clock += HOUR / 4
        else:
            own.clock += HOUR / 4
    assert len(own.feed.began) == 4


async def test_nor_after_the_reading_was_stored(own: Own, monkeypatch: pytest.MonkeyPatch) -> None:
    async def dies(_: Any) -> None:
        raise asyncio.CancelledError

    with monkeypatch.context() as patched:
        patched.setattr(sync._Pass, "_release", dies)
        with pytest.raises(asyncio.CancelledError):
            await own.once()
    assert len(own.feed.began) == 1
    # What is stored is said to be from now.
    row = await own.source()
    assert (row.state, row.problem) == ("live", None) and row.read_at is not None
    assert await _run_for(own, 5 * HOUR) == 0


async def test_a_problem_ends_with_the_reading_that_was_stored(
    own: Own, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def dies(_: Any) -> None:
        raise asyncio.CancelledError

    own.feed.before = _always(lambda: RuntimeError("x"))
    assert (await own.once()).problem == "unreachable"
    own.feed.before, own.clock = None, own.clock + 2 * HOUR
    with monkeypatch.context() as patched:
        patched.setattr(sync._Pass, "_release", dies)
        with pytest.raises(asyncio.CancelledError):
            await own.once()
    assert (await own.source()).problem is None


async def test_a_system_that_is_busy_is_left_alone(own: Own) -> None:
    await _filled(own)
    own.feed.before = _always(lambda: Busy(4 * 3600))
    own.clock = began = await _next(own)
    await own.once()
    # Not when its member looks or switches it, either.
    own.clock = began + HOUR
    await _look(own)
    await _switch(own, False)
    await _switch(own, True)
    own.feed.before = None
    own.clock = began + HOUR
    assert await _run_for(own, 2.5 * HOUR) == 0
    assert await _run_for(own, 2 * HOUR) == 1


@pytest.mark.parametrize(("asked_h", "left_h"), [(10, 10), (24, 24), (1000, 24)])
async def test_a_long_pause_is_kept_to_up_to_a_day(own: Own, asked_h: int, left_h: int) -> None:
    await _filled(own)
    own.feed.before = _always(lambda: Busy(asked_h * 3600))
    own.clock = await _next(own)
    await own.once()
    own.feed.before = None
    assert await _run_for(own, (left_h - 0.25) * HOUR) == 0
    assert await _run_for(own, DAY) == 1


async def test_a_pause_that_ends_shortly_before_the_night_is_no_second_reading(own: Own) -> None:
    await _filled(own)
    own.feed.before = _always(lambda: Busy(23 * 3600))
    own.clock = await _next(own)
    await own.once()
    asked: list[dt.datetime] = []
    own.feed.before = lambda _: asked.append(own.clock)
    await _run_for(own, 3 * DAY)
    assert len(asked) >= 2 and min(b - a for a, b in pairwise(asked)) >= 20 * HOUR


async def test_who_is_paused_while_it_is_busy_does_not_ask_at_once(
    own: Own, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _filled(own)
    monkeypatch.setattr(sync, "STUCK_FOR", dt.timedelta(0))
    own.feed.before = _always(lambda: Busy(4 * 3600))
    await _look(own)
    await own.once()
    assert (await own.source()).state == "paused"
    own.feed.before = None
    await _switch(own, True)
    assert await _run_for(own, 3 * HOUR) == 0
    assert await _run_for(own, 2 * HOUR) == 1


async def test_a_capa_switched_off_and_on_gives_no_second_reading(own: Own) -> None:
    await _filled(own)

    async def switched(status: str) -> None:
        async with own.acme.app_session(own.acme.tenant) as db:
            for row in await db.scalars(select(m.CapaInstallation)):
                row.status = status

    await switched("disabled")
    own.clock = await _next(own)
    assert await _run_for(own, HOUR) == 0
    assert (await own.source()).problem == "not_enabled"
    await switched("enabled")
    # The night's, late.
    assert await _run_for(own, 5 * HOUR) == 1
    # Off in between.
    await switched("disabled")
    async with own.acme.app_session(own.acme.tenant) as db:
        await login_edited(db, await db.get_one(m.OAuthConnection, own.login))
    await _run_for(own, HOUR)
    assert (await own.source()).problem == "not_enabled"
    await switched("enabled")
    assert await _run_for(own, 5 * HOUR) == 0
    assert (await own.source()).problem is None


async def test_switching_off_and_on_reads_once_and_leaves_the_night_as_it_was(own: Own) -> None:
    own.feed.put(chat("c1"))
    await _filled(own)
    night = await _next(own)
    await _switch(own, False)
    assert await own.entries() == {}
    assert await _run_for(own, HOUR) == 0
    await _switch(own, True)
    assert await _run_for(own, 2 * HOUR) == 1
    assert set(await own.entries()) == {"c1"} and await _next(own) == night


async def test_switching_off_and_on_does_not_go_round_the_wait_of_a_look(own: Own) -> None:
    own.feed.put(chat("c1"))
    # Never read: at once.
    await _switch(own, False)
    told = await _switch(own, True)
    assert (told.state, told.is_due) == ("filling", True)
    began = own.clock
    await own.once()
    for minute in range(1, 11):
        own.clock = began + minute * HOUR / 60
        await _switch(own, False)
        told = await _switch(own, True)
        assert (told.state, told.is_due, await _look(own)) == ("filling", False, False)
        assert await sync.due_sources(own.acme.tenant, own.clock) == []
        await own.once()
    assert len(own.feed.began) == 1 and await own.entries() == {}
    own.clock = began + HOUR / 6
    # It was asked for, and comes without another word once it may.
    assert await _run_for(own, HOUR / 2, HOUR / 60) == 1
    assert set(await own.entries()) == {"c1"}
    own.clock += HOUR / 4
    await _switch(own, False)
    assert (await _switch(own, True)).is_due is True


async def test_signing_in_again_reads_only_what_had_stopped(own: Own) -> None:
    await _filled(own)
    night = await _next(own)
    await own.sign_in_again()
    assert await _run_for(own, 2 * HOUR) == 0 and await _next(own) == night
    own.feed.before = _always(LoginRefused)
    await _look(own)
    assert await _run_for(own, 2 * HOUR) == 1
    assert (await own.source()).state == "paused"
    own.feed.before = None
    await own.sign_in_again()
    assert await _run_for(own, 2 * HOUR) == 1
    assert (await own.source()).state == "live" and await _next(own) == night


async def test_another_account_is_read_at_once(own: Own) -> None:
    own.feed.put(chat("c1"))
    await _filled(own)
    async with own.acme.app_session(own.acme.tenant) as db:
        await account_changed(db, await db.get_one(m.OAuthConnection, own.login))
    assert await _run_for(own, 2 * HOUR) == 1
    assert set(await own.entries()) == {"c1"}


async def test_other_feeds_are_read_as_before(own: Own, feed: Feed) -> None:  # noqa: F811
    async with own.acme.app_session(own.acme.tenant) as db:
        signed_in = await db.get_one(m.OAuthConnection, own.login)
        signed_in.scopes = [SCOPE, "Mail.Read"]
        of = await source(db, signed_in, feed="mail", state="filling")
        own.id, own.feed = of.id, feed
    assert await _run_for(own, 2 * HOUR) >= 7
    await _look(own)
    row = await own.source()
    assert row.next_at is not None and "daily" not in {
        name for name, value in (row.token or {}).items() if value
    }


async def test_the_wait_of_a_look_and_a_long_pause_are_for_no_other_feed(
    own: Own,
    feed: Feed,  # noqa: F811
) -> None:
    own.feed = feed
    async with own.acme.app_session(own.acme.tenant) as db:
        signed_in = await db.get_one(m.OAuthConnection, own.login)
        signed_in.scopes = [SCOPE, "Mail.Read"]
        own.id = (await source(db, signed_in, feed="mail", state="filling")).id
    await own.once()
    began = own.clock
    left = await own.source()
    # Neither read sooner nor marked by a look.
    await _look(own)
    now = await own.source()
    assert left.next_at is not None and (now.next_at, now.token) == (left.next_at, left.token)
    own.clock = began + HOUR / 60
    await _switch(own, False)
    assert (await _switch(own, True)).is_due is True
    feed.before = _always(lambda: Busy(24 * 3600))
    asked = own.clock
    await own.once()
    assert await _next(own) == asked + 6 * HOUR


async def test_when_the_next_night_begins() -> None:
    zone = ZoneInfo("Europe/Berlin")
    for minute in (0, 90, 239):
        id_ = uuid.UUID(int=minute)
        # Over the change of the clocks too.
        at = dt.datetime(2027, 3, 26, 12, tzinfo=dt.UTC)
        for day in (27, 28, 29, 30):
            at = sync.next_night(id_, at, zone)
            local = at.astimezone(zone)
            assert local.day == day and 2 <= local.hour <= 6
            assert sync.night_of(id_, at, zone) == f"2027-03-{day}"


# --------------------------------------------------------------------- its member looks


async def test_it_is_read_when_its_member_looks(own: Own) -> None:
    own.feed.put(chat("c1"))
    await _filled(own)
    night = await _next(own)
    own.feed.put(chat("c2"))
    await _look(own)
    assert await _run_for(own, HOUR / 4) == 1
    assert set(await own.entries()) == {"c1", "c2"}
    # Not again within 15 minutes, and the night's comes as it would have.
    own.clock -= HOUR / 12
    await _look(own)
    assert await _next(own) == night
    own.clock += HOUR / 6
    await _look(own)
    assert await _run_for(own, 2 * HOUR) == 1
    assert await _next(own) == night


async def test_a_look_says_whether_it_is_read_now(own: Own) -> None:
    # Never read yet: due anyway.
    assert await _look(own) is True
    await _filled(own)
    assert await _look(own) is True
    # Before the runner got to it, and once it has.
    assert await _look(own) is True
    await own.once()
    own.clock -= HOUR / 12
    assert await _look(own) is False
    own.clock += HOUR / 6
    assert await _look(own) is True


async def test_a_look_says_that_a_failure_holds_it_back(own: Own) -> None:
    await _filled(own)
    own.feed.before = _always(lambda: RuntimeError("x"))
    own.clock = began = await _next(own)
    await own.once()
    own.clock = began + HOUR / 60
    assert await _look(own) is False
    # All tries of the day are gone: only a look gives another one, 15 minutes later.
    own.clock = began + HOUR / 4
    await _run_for(own, 2 * HOUR)
    last = dt.datetime.fromisoformat((await own.source()).token["daily"]["last"])  # type: ignore[index]
    own.clock = last + HOUR / 60
    assert await _look(own) is False
    own.clock = last + HOUR / 3
    assert await _look(own) is True


async def test_a_look_says_that_the_system_wants_a_pause(own: Own) -> None:
    await _filled(own)
    own.feed.before = _always(lambda: Busy(4 * 3600))
    own.clock = began = await _next(own)
    await own.once()
    own.clock = began + HOUR
    assert await _look(own) is False
    own.clock = began + 4 * HOUR
    assert await _look(own) is True


async def test_a_look_says_that_it_is_being_read(own: Own) -> None:
    await _filled(own)
    said: list[bool] = []

    async def looks() -> None:
        said.append(await _look(own))

    own.feed.before = lambda _: looks()
    await _look(own)
    await own.once()
    assert said == [True]


@pytest.mark.parametrize("state", ["offered", "paused", "off"])
async def test_a_look_at_nothing_that_is_read(own: Own, state: str) -> None:
    ben = await own.acme.person("ben")
    async with own.acme.app_session(own.acme.tenant) as db:
        await bind_member(db, own.anna)
        (await db.get_one(m.WorldOwnSource, own.id)).state = state
    assert await _look(own) is False
    # Nothing of it is touched.
    row = await own.source()
    assert (row.state, row.token) == (state, None)
    # Nor is somebody else's his.
    async with own.acme.app_session(own.acme.tenant) as db:
        await bind_member(db, own.anna)
        (await db.get_one(m.WorldOwnSource, own.id)).state = "live"
    assert await _look(own, ben) is False and await _look(own) is True


async def test_nor_after_one_that_failed(own: Own) -> None:
    await _filled(own)
    own.feed.before = _always(lambda: Busy(None))
    await _look(own)
    await own.once()
    own.clock -= HOUR / 6
    before = await _next(own)
    await _look(own)
    assert await _next(own) == before


async def test_a_look_is_for_ones_own_that_are_on(own: Own) -> None:
    await _filled(own)
    ben = await own.acme.person("ben")
    night = await _next(own)
    async with own.acme.app_session(own.acme.tenant) as db:
        theirs = await login(db, own.acme.tenant, ben, "ben@acme.test")
        his = (await source(db, theirs, feed="teams", next_at=night)).id
    await _look(own, ben)
    assert await _next(own) == night
    async with own.acme.app_session(own.acme.tenant) as db:
        await bind_member(db, ben)
        assert (await db.get_one(m.WorldOwnSource, his)).next_at is None
        (await db.get_one(m.WorldOwnSource, his)).next_at = night
    await _look(own)
    async with own.acme.app_session(own.acme.tenant) as db:
        await bind_member(db, ben)
        assert (await db.get_one(m.WorldOwnSource, his)).next_at == night
    await _switch(own, False)
    await _look(own)
    assert await _run_for(own, 2 * DAY) == 0


async def test_a_look_leaves_a_pass_that_is_at_it_alone(own: Own) -> None:
    await _filled(own)
    until = own.clock + HOUR / 12
    async with own.acme.app_session(own.acme.tenant) as db:
        await bind_member(db, own.anna)
        (await db.get_one(m.WorldOwnSource, own.id)).claimed_until = until
    night = await _next(own)
    await _look(own)
    assert ((await own.source()).claimed_until, await _next(own)) == (until, night)


# -------------------------------------------------------------- a login without its scope


async def _all(own: Own) -> dict[str, tuple[str, str | None]]:
    async with own.acme.app_session(own.acme.tenant) as db:
        await bind_member(db, own.anna)
        rows = await db.scalars(select(m.WorldOwnSource))
        return {
            f"{row.account.partition('@')[0]} {row.feed}": (row.state, row.problem) for row in rows
        }


async def _new(own: Own, name: str, *scopes: str, is_new: bool = True) -> uuid.UUID:
    async with own.acme.app_session(own.acme.tenant) as db:
        row = await login(db, own.acme.tenant, own.anna, f"{name}@acme.test")
        row.scopes = list(scopes)
        if is_new:
            await sources.connected(db, row)
        else:
            await sources.offer(db, own.acme.tenant)
        return row.id


async def test_without_its_scope_it_is_offered_and_nobody_is_warned(own: Own) -> None:
    await _switch(own, False)
    await _new(own, "new", "Mail.Read")
    await _new(own, "with", "Mail.Read", SCOPE)
    await _new(own, "old", "Mail.Read", is_new=False)
    await _new(own, "ready", "Mail.Read", SCOPE, is_new=False)
    there = await _all(own)
    assert there["new teams"] == there["old teams"] == ("offered", "scope_missing")
    assert there["with teams"] == ("filling", None) and there["ready teams"] == ("offered", None)
    assert there["new mail"] == ("filling", None)
    async with own.acme.app_session(own.acme.tenant) as db:
        whose = {"tenant_id": own.acme.tenant, "member_id": own.anna}
        assert "paused" not in await sources.not_all_here(db, **whose)
    assert await own.notices() == []


async def _offered(own: Own) -> None:
    """Anna's login has no scope for it."""
    async with own.acme.app_session(own.acme.tenant) as db:
        (await db.get_one(m.OAuthConnection, own.login)).scopes = ["Mail.Read"]
        await bind_member(db, own.anna)
        row = await db.get_one(m.WorldOwnSource, own.id)
        row.state, row.problem = "offered", "scope_missing"


async def test_switching_it_on_says_what_is_missing(own: Own) -> None:
    await _offered(own)
    told = await _switch(own, True)
    assert (told.state, told.problem) == ("offered", "scope_missing")
    row = await own.source()
    assert (row.state, row.problem) == ("offered", "scope_missing")
    # Also of one that is off, which stays so.
    await _switch(own, False)
    told = await _switch(own, True)
    assert (told.state, told.problem) == ("off", "scope_missing")
    row = await own.source()
    assert (row.state, row.problem) == ("off", None)
    async with own.acme.app_session(own.acme.tenant) as db:
        (await db.get_one(m.OAuthConnection, own.login)).scopes = [SCOPE]
    assert (await _switch(own, True)).state == "filling"


@pytest.mark.parametrize("label", ["anna@acme.test", "eva@acme.test"])
async def test_signing_in_with_the_scope_fills_it(own: Own, label: str) -> None:
    await _offered(own)
    await own.sign_in_again(scopes=["Mail.Read"], account_label=label)
    row = await own.source()
    assert (row.state, row.problem) == ("offered", "scope_missing")
    await own.sign_in_again(scopes=["Mail.Read", SCOPE])
    row = await own.source()
    assert (row.state, row.problem) == ("filling", None)
    assert await _run_for(own, HOUR) == 1


async def test_unless_its_member_switched_it_off_or_was_only_offered_it(own: Own) -> None:
    await _switch(own, False)
    await own.sign_in_again(scopes=["Mail.Read"])
    await own.sign_in_again(scopes=[SCOPE])
    assert (await own.source()).state == "off"
    async with own.acme.app_session(own.acme.tenant) as db:
        await bind_member(db, own.anna)
        (await db.get_one(m.WorldOwnSource, own.id)).state = "offered"
    await own.sign_in_again(scopes=[SCOPE])
    row = await own.source()
    assert (row.state, row.problem) == ("offered", None)


async def _again(own: Own) -> str | None:
    """Its member looks, once they may."""
    own.clock += HOUR
    await _look(own)
    return (await own.once()).problem


async def test_a_reading_that_brings_nothing_empties_no_list(own: Own) -> None:
    own.feed.put(*(chat(f"c{n}") for n in range(3)))
    await _filled(own)
    before = await own.source()
    own.feed.drop("c0", "c1", "c2", quietly=True)
    assert await _again(own) == "no_answer"
    row = await own.source()
    assert (row.state, row.problem, row.read_at) == ("live", "no_answer", before.read_at)
    assert set(await own.entries()) == {"c0", "c1", "c2"}
    # It is tried as often as any that failed, each time from the start, and then paused.
    own.feed.began.clear()
    assert await _run_for(own, 6 * HOUR) == 3 and own.feed.began == [None] * 3
    await _run_for(own, 2 * DAY)
    assert (await own.source()).state == "paused" and len(await own.notices()) == 1
    assert set(await own.entries()) == {"c0", "c1", "c2"}
    # One that brings something is believed.
    own.feed.put(chat("c1"))
    await _switch(own, True)
    await _run_for(own, 2 * HOUR)
    row = await own.source()
    assert (row.state, row.problem) == ("live", None)
    assert set(await own.entries()) == {"c1"}


async def test_nor_one_that_is_read_in_several_passes(
    own: Own, monkeypatch: pytest.MonkeyPatch
) -> None:
    """It gets further each time, but never to a list."""
    own.feed.put(*(chat(f"c{n}") for n in range(5)))
    await _filled(own)
    # Too old to be kept, so none of them is brought.
    for n in range(5):
        own.feed.change(f"c{n}", starts_at=NOW - 200 * DAY)
    own.feed.there = {
        f"d{name}": replace(one, there=f"d{name}") for name, one in own.feed.there.items()
    }
    monkeypatch.setattr(sync, "PASS_PAGES", 1)
    await _run_for(own, 3 * DAY)
    assert (await own.source()).state == "paused" and len(await own.notices()) == 1
    assert set(await own.entries()) == {f"c{n}" for n in range(5)}


async def test_what_the_window_has_left_behind_holds_nothing_up(own: Own) -> None:
    own.feed.put(chat("c1"))
    await _filled(own)
    async with own.acme.app_session(own.acme.tenant) as db:
        await bind_member(db, own.anna)
        (await db.scalars(select(m.WorldOwnEntry))).one().starts_at = NOW - 200 * DAY
    own.feed.drop("c1", quietly=True)
    assert await _again(own) is None
    assert await own.entries() == {} and (await own.source()).problem is None


async def test_nothing_is_a_good_reading_where_nothing_was(own: Own) -> None:
    await own.once()
    row = await own.source()
    assert (row.state, row.problem) == ("live", None) and row.read_at is not None


async def test_mails_may_all_be_gone(own: Own, feed: Feed) -> None:  # noqa: F811
    async with own.acme.app_session(own.acme.tenant) as db:
        signed_in = await db.get_one(m.OAuthConnection, own.login)
        signed_in.scopes = [SCOPE, "Mail.Read"]
        own.id = (await source(db, signed_in, feed="mail", state="filling")).id
    own.feed = feed
    feed.put(mail("m1"))
    await own.once()
    assert set(await own.entries()) == {"m1"}
    feed.drop("m1", quietly=True)
    own.clock += DAY
    await own.once()
    assert await own.entries() == {}


@pytest.mark.parametrize("scopes", [[SCOPE], []])
async def test_a_feed_that_misses_its_scope_takes_nothing_that_is_there(
    own: Own, scopes: list[str]
) -> None:
    """The login has the scope, or nobody knows: it read by it before."""
    async with own.acme.app_session(own.acme.tenant) as db:
        (await db.get_one(m.OAuthConnection, own.login)).scopes = scopes
    own.feed.put(chat("c1"))
    await _filled(own)
    own.feed.before = _always(ScopeMissing)
    assert await _again(own) == "no_answer"
    row = await own.source()
    assert (row.state, row.problem) == ("live", "no_answer")
    assert set(await own.entries()) == {"c1"}
    await _run_for(own, 2 * DAY)
    assert (await own.source()).state == "paused" and len(await own.notices()) == 1


async def test_after_a_scope_that_was_missed_midway_it_begins_from_the_start(own: Own) -> None:
    own.feed.put(*(chat(f"c{n}") for n in range(5)))
    await _filled(own)

    def before(page: int) -> None:
        if page == 1:
            raise ScopeMissing

    own.feed.before = before
    assert await _again(own) == "no_answer"
    own.feed.before = None
    assert await _run_for(own, 6 * HOUR) == 1
    assert own.feed.began == [None, None] and len(await own.entries()) == 5


async def test_a_login_that_is_refused_stays_the_members_to_mend(own: Own) -> None:
    own.feed.put(chat("c1"))
    await _filled(own)
    own.feed.before = _always(LoginRefused)
    assert await _again(own) == "login_refused"
    assert (await own.source()).state == "paused" and set(await own.entries()) == {"c1"}


@pytest.mark.parametrize("scopes", [[SCOPE], []])
async def test_without_any_it_is_an_offer_again(own: Own, scopes: list[str]) -> None:
    async with own.acme.app_session(own.acme.tenant) as db:
        (await db.get_one(m.OAuthConnection, own.login)).scopes = scopes
    own.feed.before = _always(ScopeMissing)
    assert (await own.once()).problem == "scope_missing"
    row = await own.source()
    assert (row.state, row.problem, row.claimed_until) == ("offered", "scope_missing", None)
    assert await own.notices() == []


@pytest.mark.parametrize("how", ["signed in with less", "a pass sees it"])
async def test_a_scope_that_is_gone_makes_it_an_offer_again(own: Own, how: str) -> None:
    own.feed.put(chat("c1"))
    await _filled(own)
    if how == "signed in with less":
        await own.sign_in_again(scopes=["Mail.Read"])
    else:
        async with own.acme.app_session(own.acme.tenant) as db:
            (await db.get_one(m.OAuthConnection, own.login)).scopes = ["Mail.Read"]
        await _look(own)
        assert (await own.once()).problem == "scope_missing"
    row = await own.source()
    assert (row.state, row.problem, row.claimed_until) == ("offered", "scope_missing", None)
    assert await own.notices() == [] and await own.entries() == {}
    own.feed.before = None
    await own.sign_in_again(scopes=[SCOPE])
    await own.once()
    assert set(await own.entries()) == {"c1"}


async def test_an_account_without_the_service(own: Own) -> None:
    own.feed.before = _always(NoSuchService)
    assert (await own.once()).problem == "no_service"
    row = await own.source()
    assert (row.state, row.problem, row.next_at) == ("paused", "no_service", None)
    assert await _run_for(own, 2 * DAY) == 0 and await own.notices() == []
    async with own.acme.app_session(own.acme.tenant) as db:
        whose = {"tenant_id": own.acme.tenant, "member_id": own.anna}
        # Nothing is missing.
        assert await sources.not_all_here(db, **whose) == set()
    own.feed.before = None
    await _switch(own, True)
    assert await _run_for(own, HOUR) == 1


async def test_a_chat_is_stored_with_its_people(own: Own) -> None:
    own.feed.put(chat("c1", title="Fair", url="https://teams.example/1"), chat("c2"))
    await own.once()
    there = await own.entries()
    assert {(one.kind, one.title) for one in there.values()} == {("chat", "Fair"), ("chat", "")}
    async with own.acme.app_session(own.acme.tenant) as db:
        await bind_member(db, own.anna)
        roles = await db.execute(select(m.WorldOwnPerson.role, func.count()).group_by("role"))
        assert roles.tuples().all() == [("with", 2)]


async def test_a_feed_knows_what_its_login_was_granted(own: Own) -> None:
    await own.once()
    assert own.feed.logins[0].scopes == (SCOPE,)


async def test_the_largest_chat_there_is_has_all_its_people(own: Own) -> None:
    """Teams lets 250 into one."""
    many = [Participant(f"p{n}@kunde.example", f"P{n}", "with") for n in range(251)]
    own.feed.put(chat("full", people=many[:250]), chat("more", people=many))
    await own.once()
    there = {one.id: one.there for one in (await own.entries()).values()}
    async with own.acme.app_session(own.acme.tenant) as db:
        await bind_member(db, own.anna)
        who = m.WorldOwnPerson
        rows = await db.execute(select(who.entry_id, func.count()).group_by(who.entry_id))
        assert {there[id_]: n for id_, n in rows.tuples()} == {"full": 250, "more": 250}


def _said(there: str, *who: str, **fields: Any) -> dict[str, Any]:
    """A chat as Graph lists it."""
    return {
        "id": there,
        "chatType": "group" if len(who) > 1 else "oneOnOne",
        "webUrl": f"https://teams.microsoft.com/l/chat/{there}",
        "members": [
            {"userId": one, "displayName": one, "email": f"{one}@kunde.example"}
            for one in ("me", *who)
        ],
        "lastMessagePreview": {"createdDateTime": NOW.isoformat()},
        **fields,
    }


class Teams:
    """Graph as the shipped feed asks it: a chat of two, and two groups so large that it
    has to be asked for their members."""

    crowd = [f"p{n}" for n in range(15)]

    def __init__(self) -> None:
        self.talks = [_said("a", "eva"), _said("b", *self.crowd), _said("c", *self.crowd)]
        self.fault = ""

    def __call__(self, request: httpx.Request) -> httpx.Response:
        path, fault = request.url.path, self.fault
        if path.endswith("/me/chats"):
            if fault == "list 403":
                return httpx.Response(403, json={"error": {"code": "Forbidden"}})
            some: list[Any] = self.talks[1:] if fault == "only groups, 404" else self.talks
            if fault == "no preview":
                some = [{**one, "lastMessagePreview": None} for one in some]
            return httpx.Response(200, json={"value": [None] if fault == "no objects" else some})
        if path.endswith("/members"):
            if fault.endswith(("404", "403")):
                return httpx.Response(int(fault[-3:]), json={"error": {"code": "X"}})
            return httpx.Response(200, json={"value": self.talks[1]["members"]})
        return httpx.Response(200, json={"id": "me"})


@pytest.fixture
def graph(own: Own, shipped_capas: None, monkeypatch: pytest.MonkeyPatch) -> Iterator[Teams]:
    """The feed of the shipped capa, with a Graph that answers at once."""
    found = find_plugin(CAPA)
    assert found is not None
    shipped = PluginContributions(CAPA)
    import_entry_point(str(found.path), "own:register")(shipped)  # type: ignore[operator]
    # `feed` puts back what was there. `monkeypatch` would do it after that, with its fake.
    contributions.record(shipped)
    changes: Any = type(shipped.own_feeds["teams"].feed).changes
    monkeypatch.setitem(changes.__globals__, "APART_S", 0.0)
    made = Teams()
    oauth_http.set_transport_override(httpx.MockTransport(made))
    yield made
    oauth_http.set_transport_override(None)


@pytest.mark.parametrize(
    ("fault", "scopes", "left", "problem"),
    [
        ("no preview", [SCOPE], {"a", "b", "c"}, "no_answer"),
        ("no preview", ["Chat.Read"], {"a", "b", "c"}, "no_answer"),
        ("no objects", [SCOPE], {"a", "b", "c"}, "no_answer"),
        ("list 403", [], {"a", "b", "c"}, "no_answer"),
        ("only groups, 404", [SCOPE], {"a", "b", "c"}, "no_answer"),
        ("groups 404", [SCOPE], {"a"}, None),
        ("groups 403", [SCOPE], {"a", "b", "c"}, "no_answer"),
    ],
)
async def test_a_strange_answer_of_teams_empties_no_list(
    own: Own, graph: Teams, fault: str, scopes: list[str], left: set[str], problem: str | None
) -> None:
    async with own.acme.app_session(own.acme.tenant) as db:
        (await db.get_one(m.OAuthConnection, own.login)).scopes = scopes
    # As `_filled`, which counts the calls of a stand-in feed.
    await _run_for(own, 2 * DAY)
    own.clock = await _next(own) - DAY + 6 * HOUR
    assert set(await own.entries()) == {"a", "b", "c"}
    graph.fault = fault
    assert await _again(own) == problem
    assert own.results[-1].finished is (problem is None)
    row = await own.source()
    assert (row.state, row.problem) == ("live", problem)
    assert set(await own.entries()) == left


async def test_a_group_that_is_refused_keeps_no_other_chat_away(own: Own, graph: Teams) -> None:
    graph.fault = "groups 403"
    assert (await own.once()).problem == "no_answer"
    assert set(await own.entries()) == {"a"}
    # It is still no good reading, however often it is tried.
    await _run_for(own, 2 * DAY)
    assert (await own.source()).state == "paused" and len(await own.notices()) == 1
    assert set(await own.entries()) == {"a"}


async def test_no_word_of_a_teams_message_is_stored(
    acme: Company,
    shipped_capas: None,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The feed of the shipped capa, up to the tables."""
    found = find_plugin(CAPA)
    # Loaded now, so that all it offers is what is put back.
    assert found is not None and load_plugin(found)
    shipped = PluginContributions(CAPA)
    import_entry_point(str(found.path), "own:register")(shipped)  # type: ignore[operator]
    monkeypatch.setitem(contributions._catalogue, CAPA, shipped)

    async def token(*_: Any, **__: Any) -> str:
        return "access"

    talk = {
        "id": "19:1",
        "chatType": "group",
        "topic": "Fair",
        "webUrl": "https://teams.microsoft.com/l/chat/1",
        "viewpoint": {"isHidden": False},
        "members": [
            {"userId": "me", "displayName": "Anna", "email": "alias@acme.test"},
            {"userId": "eva", "displayName": "Eva", "email": "eva@kunde.example"},
        ],
        "lastMessagePreview": {
            "createdDateTime": NOW.isoformat(),
            "body": {"content": "GEHEIM-4711"},
            "from": {"user": {"displayName": "GEHEIM-4711"}},
        },
    }

    def graph(request: httpx.Request) -> httpx.Response:
        said = {"value": [talk]} if request.url.path.endswith("/me/chats") else {"id": "ME"}
        return httpx.Response(200, json=said)

    monkeypatch.setattr(tokens, "get_access_token", token)
    caplog.set_level("DEBUG")
    await enable_plugin_row(acme.app_session, acme.tenant, CAPA)
    anna = await acme.person("anna")
    async with acme.app_session(acme.tenant) as db:
        signed_in = await login(db, acme.tenant, anna, "anna@acme.test")
        signed_in.scopes = [SCOPE]
        await sources.connected(db, signed_in)
        await bind_member(db, anna)
        of = (
            await db.scalars(select(m.WorldOwnSource).where(m.WorldOwnSource.feed == "teams"))
        ).one()
    oauth_http.set_transport_override(httpx.MockTransport(graph))
    try:
        done = await sync.sync_own(of.id, tenant_id=acme.tenant, member_id=anna, now=NOW)
    finally:
        oauth_http.set_transport_override(None)
    assert (done.finished, done.problem) == (True, None)
    async with acme.app_session(acme.tenant) as db:
        await bind_member(db, anna)
        stored = ""
        for table in (m.WorldOwnSource, m.WorldOwnEntry, m.WorldOwnPerson):
            for row in await db.scalars(select(table)):
                stored += repr({name.key: getattr(row, name.key) for name in table.__table__.c})
    assert "Fair" in stored and "eva@kunde.example" in stored and "alias@" not in stored
    assert "GEHEIM" not in stored + caplog.text

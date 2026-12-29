"""Reads the feeds of members' own logins, each for its member alone."""

from __future__ import annotations

import asyncio
import datetime as dt
import gc
import logging
import uuid
from collections.abc import Iterator
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import func, select, text

from oc8 import models as m
from oc8.capas import contributions
from oc8.capas.contributions import PluginContributions
from oc8.capas.discovery import find_plugin
from oc8.capas.loader import load_plugin
from oc8.config import get_settings
from oc8.connections.revoke import revoke_oauth_connection
from oc8.credentials.service import create_credential, update_credential
from oc8.db.session import bind_member
from oc8.oauth import tokens
from oc8.oauth.errors import OAuthExchangeFailed, OAuthReauthRequired
from oc8.world.own import sources, store, sync
from oc8.world.own.contract import (
    Busy,
    LoginRefused,
    NoMailbox,
    NoSuchService,
    OwnChange,
    OwnGone,
    OwnToken,
    Participant,
    ResyncRequired,
    ScopeMissing,
    days,
)
from oc8.world.own.gone import login_edited
from oc8.world.sync import run_world_sync
from tests.capas.registry import as_it_was
from tests.connections.helpers import enable_plugin_row
from tests.world.chart import ship
from tests.world.own.feed import MAX, Feed, mail
from tests.world.own.rows import NOW, login, source
from tests.world.source import MARKER, Bridge, Company, records

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("bridge", "redis_url")]

CAPA = "microsoft365"
DAY = dt.timedelta(days=1)


@dataclass
class Own:
    """Anna's mailbox, connected and switched on."""

    acme: Company
    feed: Feed
    anna: uuid.UUID
    login: uuid.UUID
    id: uuid.UUID
    clock: dt.datetime = NOW
    results: list[sync.PassResult] = field(default_factory=list)

    async def once(self) -> sync.PassResult:
        """A pass, after the time until it is due."""
        done = await sync.sync_own(
            self.id, tenant_id=self.acme.tenant, member_id=self.anna, now=self.clock
        )
        self.clock += dt.timedelta(minutes=15)
        self.results.append(done)
        return done

    async def quiet(self) -> None:
        for _ in range(50):
            assert (await self.once()).problem is None
            if self.results[-1].finished:
                return
        raise AssertionError("it never ends")

    async def source(self) -> m.WorldOwnSource:
        async with self.acme.app_session(self.acme.tenant) as db:
            await bind_member(db, self.anna)
            return await db.get_one(m.WorldOwnSource, self.id)

    async def entries(self) -> dict[str, m.WorldOwnEntry]:
        async with self.acme.app_session(self.acme.tenant) as db:
            await bind_member(db, self.anna)
            return {one.there: one for one in await db.scalars(select(m.WorldOwnEntry))}

    async def notices(self) -> list[m.MemberNotification]:
        async with self.acme.app_session(self.acme.tenant) as db:
            return list(await db.scalars(select(m.MemberNotification)))

    async def sign_in_again(self, **fields: Any) -> None:
        async with self.acme.app_session(self.acme.tenant) as db:
            row = await db.get_one(m.OAuthConnection, self.login)
            for name, value in {"status": "active", **fields}.items():
                setattr(row, name, value)
            await db.flush()
            await login_edited(db, row)


@pytest.fixture
def feed(shipped_capas: None, monkeypatch: pytest.MonkeyPatch) -> Iterator[Feed]:
    """The feed "mail" of two shipped capas, in place of their own."""
    made = Feed()
    with as_it_was():
        for name, login_type in (
            (CAPA, {"provider": "microsoft", "needs_scopes": ("Mail.Read", "Mail.ReadWrite")}),
            ("odoo_mcp", {"credential_type": "odoo_login"}),
        ):
            found = find_plugin(name)
            assert found is not None and load_plugin(found)
            contrib = PluginContributions(name)
            contrib.add_own_feed("mail", made, **login_type)
            contributions.record(contrib)

        async def token(*_: Any, **__: Any) -> str:
            return "access"

        monkeypatch.setattr(tokens, "get_access_token", token)
        yield made


@pytest.fixture
async def own(acme: Company, feed: Feed) -> Own:
    await enable_plugin_row(acme.app_session, acme.tenant, CAPA)
    anna = await acme.person("anna")
    async with acme.app_session(acme.tenant) as db:
        signed_in = await login(db, acme.tenant, anna, "anna@acme.test")
        signed_in.scopes = ["https://graph.microsoft.com/Mail.ReadWrite", "User.Read"]
        of = await source(db, signed_in, feed="mail", state="filling")
        return Own(acme, feed, anna, signed_in.id, of.id)


def _raising(exc: BaseException, at: int = 0) -> Any:
    def before(page: int) -> None:
        if page == at:
            raise exc

    return before


# ------------------------------------------------------------------- what is read


async def test_a_mailbox_is_filled_and_followed(own: Own) -> None:
    own.feed.put(*(mail(f"m{n}") for n in range(5)))
    done = await own.once()
    assert (done.pages, done.finished, done.problem) == (3, True, None)
    row = await own.source()
    assert (row.state, row.problem, row.claimed_until) == ("live", None, None)
    assert row.next_at is not None
    assert sync.INTERVAL <= row.next_at - NOW <= sync.INTERVAL + sync.SPREAD + DAY / 1440
    assert set(await own.entries()) == {f"m{n}" for n in range(5)}
    window = own.feed.windows[0]
    assert (window.since, window.until) == (NOW - 90 * DAY, NOW + 180 * DAY)
    signed_in = own.feed.logins[0]
    assert (signed_in.account, signed_in.fields["access_token"]) == ("anna@acme.test", "access")
    assert "access" not in repr(signed_in)

    own.feed.put(mail("m9"))
    own.feed.change("m0", title="Another")
    own.feed.drop("m1")
    await own.once()
    # Went on where it was, and read nothing twice.
    assert own.feed.began == [None, {"log": 5}]
    found = await own.entries()
    assert set(found) == {"m0", "m2", "m3", "m4", "m9"} and found["m0"].title == "Another"


async def test_when_it_was_last_read(own: Own) -> None:
    """The page reads anew when this changes."""
    assert (await own.source()).read_at is None
    own.feed.before = _raising(Busy())
    await own.once()
    assert (await own.source()).read_at is None
    own.feed.before = None
    began = dt.datetime.now(dt.UTC)
    own.feed.put(*(mail(f"m{n}") for n in range(100)))
    # Also after a pass that does not come to the end: it brought something.
    assert not (await own.once()).finished
    first = (await own.source()).read_at
    assert first is not None and began <= first <= dt.datetime.now(dt.UTC)
    await own.quiet()
    done = (await own.source()).read_at
    assert done is not None and done > first
    own.feed.before = _raising(Busy())
    await own.once()
    assert (await own.source()).read_at == done
    await own.sign_in_again()
    assert (await own.source()).read_at == done
    await own.sign_in_again(account_label="other@acme.test")
    assert (await own.source()).read_at is None


async def test_nothing_reaches_the_shared_map(own: Own) -> None:
    shared = [m.WorldRef, m.WorldKey, m.WorldLink, m.WorldJoin, m.WorldEvent, m.WorldSource]

    async def rows() -> list[int]:
        async with own.acme.app_session(own.acme.tenant) as db:
            return [await db.scalar(select(func.count()).select_from(one)) or 0 for one in shared]

    before = await rows()
    own.feed.put(mail("m1"))
    await own.once()
    assert await rows() == before and await own.entries()


async def test_the_last_of_a_page_counts(own: Own) -> None:
    own.feed.put(mail("m1"))
    await own.once()
    own.feed.ahead = [mail("m2"), OwnGone("m2"), OwnGone("m1"), mail("m1", title="Back")]
    await own.once()
    assert {one: row.title for one, row in (await own.entries()).items()} == {"m1": "Back"}


async def test_moved_and_cancelled_appointments(own: Own) -> None:
    def lunch(there: str, start: dt.datetime, **fields: Any) -> OwnChange:
        ends = start + dt.timedelta(hours=1)
        return mail(there, kind="appointment", starts_at=start, ends_at=ends, **fields)

    # Of a series each one has an id of its own.
    own.feed.put(*(lunch(f"s{n}", NOW + n * DAY) for n in range(3)))
    own.feed.put(lunch("far", NOW + 200 * DAY))
    await own.once()
    assert set(await own.entries()) == {"s0", "s1", "s2"}
    own.feed.change("s0", starts_at=NOW + 200 * DAY, ends_at=NOW + 201 * DAY)
    own.feed.change("s1", cancelled=True)
    own.feed.change("far", starts_at=NOW + DAY, ends_at=NOW + 2 * DAY)
    await own.once()
    found = await own.entries()
    assert {one: row.cancelled for one, row in found.items()} == {
        "s1": True,
        "s2": False,
        "far": False,
    }


@pytest.mark.parametrize("hours", [13, 1, 0, -8])
async def test_an_all_day_one_is_its_days_wherever_the_owner_is(own: Own, hours: int) -> None:
    """However a feed hands it over: by `days`, or as midnight where the owner is."""
    zone = dt.timezone(dt.timedelta(hours=hours))
    first = (NOW + 3 * DAY).date()
    start = dt.datetime.combine(first, dt.time(), zone)
    by_days = days(first, first + 2 * DAY)
    whole: dict[str, Any] = {"kind": "appointment", "all_day": True}
    own.feed.put(
        mail("said", starts_at=start, ends_at=start + 2 * DAY, **whole),
        mail("days", starts_at=by_days[0], ends_at=by_days[1], **whole),
        mail("open", starts_at=start, **whole),
    )
    await own.once()
    midnight = dt.datetime.combine(first, dt.time(), dt.UTC)
    assert {one: (row.starts_at, row.ends_at) for one, row in (await own.entries()).items()} == {
        "said": (midnight, midnight + 2 * DAY),
        "days": (midnight, midnight + 2 * DAY),
        "open": (midnight, midnight + DAY),
    }


async def test_a_login_with_a_password(own: Own) -> None:
    async with own.acme.app_session(own.acme.tenant) as db:
        mailbox = await db.get_one(
            m.Credential, await own.acme.credential(owner=own.anna, username="anna@kunde.test")
        )
        own.id = (
            await source(db, mailbox, feed="mail", account="anna@kunde.test", state="filling")
        ).id
    own.feed.put(mail("m1"))
    await own.once()
    signed_in = own.feed.logins[0]
    assert (signed_in.credential_type, signed_in.provider) == ("odoo_login", None)
    assert signed_in.fields["username"] == "anna@kunde.test" and signed_in.fields["password"]
    assert signed_in.fields["password"] not in repr(signed_in)
    assert set(await own.entries()) == {"m1"}


# ------------------------------------------------------------ in portions, cut off


async def test_a_large_mailbox_is_read_in_portions(own: Own) -> None:
    own.feed.size = 1
    own.feed.put(*(mail(f"m{n:03}") for n in range(45)))
    first = await own.once()
    assert (first.pages, first.finished) == (sync.PASS_PAGES, False) == (20, False)
    row = await own.source()
    # Not done: its turn comes again with the next round, behind the others.
    assert (row.state, row.claimed_until) == ("filling", None)
    assert row.next_at is not None and row.next_at - NOW < dt.timedelta(minutes=1)
    assert len(await own.entries()) == 20
    await own.quiet()
    assert [done.pages for done in own.results] == [20, 20, 5]
    assert len(await own.entries()) == 45 and (await own.source()).state == "live"


async def _once(own: Own) -> sync.PassResult:
    return await asyncio.wait_for(own.once(), timeout=10)


@pytest.mark.parametrize("same", [False, True])
async def test_a_page_without_an_end_is_no_page(
    own: Own, monkeypatch: pytest.MonkeyPatch, same: bool
) -> None:
    """Also of one entry again and again. Nothing of it is stored, and it is tried later."""
    monkeypatch.setattr(sync, "MOST_BETWEEN_TOKENS", 10)
    own.feed.put(mail("m0"))
    own.feed.ahead = [mail("same" if same else f"a{n}") for n in range(10)]
    # As many as may be, then one more.
    own.feed.put(*(mail(f"m{n}") for n in range(1, 8)))
    assert (await _once(own)).pages == 1
    assert (await own.source()).problem == "unreachable"
    assert set(await own.entries()) == {"m0", "m1"}
    own.feed.ahead = own.feed.ahead[:8]
    await own.quiet()
    assert {f"m{n}" for n in range(8)} < set(await own.entries())


@pytest.mark.parametrize("ends", ["time", "stop"])
async def test_a_feed_that_waits_for_nothing_is_bounded(
    own: Own, monkeypatch: pytest.MonkeyPatch, ends: str
) -> None:
    """It gives nobody else a turn by itself, and a time limit is never looked at."""
    monkeypatch.setattr(sync, "MOST_BETWEEN_TOKENS", 10**9)
    monkeypatch.setattr(sync, "PASS_TIMEOUT_S", 0.3 if ends == "time" else 60)
    stop, turns = asyncio.Event(), 0

    async def endless(*_: Any) -> Any:
        n = 0
        while True:
            yield mail(f"m{n % 1000}")
            n += 1

    async def beside() -> None:
        nonlocal turns
        while True:
            await asyncio.sleep(0.01)
            turns += 1
            if turns == 10 and ends == "stop":
                stop.set()

    monkeypatch.setattr(own.feed, "changes", endless)
    other = asyncio.create_task(beside())
    try:
        done = await asyncio.wait_for(
            sync.sync_own(
                own.id, tenant_id=own.acme.tenant, member_id=own.anna, now=NOW, stopping=stop
            ),
            timeout=10,
        )
    finally:
        other.cancel()
    assert turns >= 5 and await own.entries() == {}
    row = await own.source()
    assert (done.finished, row.claimed_until, row.read_at) == (False, None, None)
    # Told to stop is no failure.
    assert row.problem == ("no_answer" if ends == "time" else None)


async def test_a_token_that_is_too_long_is_not_kept(own: Own) -> None:
    own.feed.put(mail("m1"))
    own.feed.ahead = [OwnToken({"at": "x" * (sync.MOST_TOKEN + 1)})]
    assert (await _once(own)).problem == "unreachable"
    assert (await own.source()).token["at"] == {"log": 1}  # type: ignore[index]


async def test_where_a_later_version_left_off_is_no_riddle(own: Own) -> None:
    own.feed.put(mail("m1"))
    await own.once()
    async with own.acme.app_session(own.acme.tenant) as db:
        await bind_member(db, own.anna)
        row = await db.get_one(m.WorldOwnSource, own.id)
        row.token = {**(row.token or {}), "new": 1}
    await own.once()
    assert own.feed.began == [None, {"log": 1}]


async def test_a_pass_ends_with_its_time(own: Own, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sync, "PASS_TIMEOUT_S", 0.3)
    own.feed.put(*(mail(f"m{n}") for n in range(6)))
    own.feed.before = lambda page: asyncio.sleep(30 if page == 2 else 0)
    done = await asyncio.wait_for(own.once(), timeout=10)
    # What came until then is there, and nothing is wrong.
    assert (done.pages, done.finished, done.problem) == (2, False, None)
    assert len(await own.entries()) == 4 and own.feed.now == 0
    own.feed.before = lambda page: asyncio.sleep(30)
    done = await asyncio.wait_for(own.once(), timeout=10)
    assert (done.pages, done.problem) == (0, "no_answer")
    row = await own.source()
    assert (row.state, row.problem) == ("filling", "no_answer") and len(await own.entries()) == 4


async def test_it_goes_on_after_a_crash_between_two_tokens(own: Own) -> None:
    own.feed.put(*(mail(f"m{n}") for n in range(6)))
    own.feed.ahead = [mail("half")]

    def dies(page: int) -> None:
        if page == 1:
            # As when the process ends: nothing that would tidy up runs.
            raise asyncio.CancelledError

    own.feed.before = dies
    with pytest.raises(asyncio.CancelledError):
        await own.once()
    # What came before the token is there with it, what came after it is not.
    assert set(await own.entries()) == {"m0", "m1"}
    own.feed.before, own.feed.ahead = None, []
    own.clock = NOW + dt.timedelta(minutes=1)
    assert (await own.once()).pages == 0
    own.clock = NOW + sync.CLAIM + dt.timedelta(seconds=1)
    await own.once()
    assert own.feed.began == [None, {"after": "m1", "log": 6}]
    assert set(await own.entries()) == {f"m{n}" for n in range(6)}


async def test_a_page_that_cannot_be_stored_leaves_its_token(
    own: Own, monkeypatch: pytest.MonkeyPatch
) -> None:
    own.feed.put(*(mail(f"m{n}") for n in range(4)))
    real, calls = store.remove, 0

    async def fails(*args: Any, **kwargs: Any) -> None:
        nonlocal calls
        calls += 1
        if calls == 2:
            raise RuntimeError
        await real(*args, **kwargs)

    # After the entries of the page were written.
    monkeypatch.setattr(sync, "remove", fails)
    assert (await own.once()).problem == "unreachable"
    assert set(await own.entries()) == {"m0", "m1"}
    await own.quiet()
    assert own.feed.began[1] == {"after": "m1", "log": 4}
    assert len(await own.entries()) == 4


async def test_two_workers_read_once(own: Own) -> None:
    own.feed.put(mail("m1"))
    own.feed.before = lambda _: asyncio.sleep(0.1)
    both = [
        sync.sync_own(own.id, tenant_id=own.acme.tenant, member_id=own.anna, now=NOW)
        for _ in range(2)
    ]
    done = await asyncio.gather(*both)
    assert sorted(one.pages for one in done) == [0, 1] and len(own.feed.began) == 1


# ------------------------------------------------------------- read again as a whole


async def test_a_resync_removes_only_when_the_new_reading_ended(
    own: Own, monkeypatch: pytest.MonkeyPatch
) -> None:
    own.feed.put(*(mail(f"m{n}") for n in range(6)))
    await own.once()
    own.feed.drop("m0", "m5", quietly=True)
    own.feed.put(mail("m7"))
    own.feed.expired = len(own.feed.log)
    monkeypatch.setattr(sync, "PASS_PAGES", 2)
    done = await own.once()
    assert (done.finished, done.problem) == (False, None) and own.feed.began[-1] is None
    # What did not come yet may still come.
    assert {"m0", "m5"} <= set(await own.entries())
    assert (await own.source()).state == "live"
    await own.quiet()
    assert set(await own.entries()) == {"m1", "m2", "m3", "m4", "m7"}


async def test_a_token_that_is_never_taken_is_tried_less_and_less(own: Own) -> None:
    """Though a page of each new reading comes."""
    own.feed.put(*(mail(f"m{n}") for n in range(4)))

    def refuses(page: int) -> None:
        if page or own.feed.began[-1] is not None:
            raise ResyncRequired

    own.feed.before = refuses
    pauses = []
    for _ in range(4):
        began = own.clock
        assert (await own.once()).problem == "no_answer"
        next_at = (await own.source()).next_at
        assert next_at is not None
        pauses.append((next_at - began).total_seconds())
        own.clock = next_at
    assert pauses == [60, 120, 240, 480]

    # Once a new reading has come to its end the next failure is the first one.
    def refuses_the_old(_: int) -> None:
        if own.feed.began[-1] is not None:
            raise ResyncRequired

    own.feed.before = refuses_the_old
    await own.quiet()
    own.feed.before = refuses
    await own.once()
    assert ((await own.source()).token or {})["failures"] == 1


async def test_a_reading_that_fails_removes_nothing(own: Own) -> None:
    own.feed.put(*(mail(f"m{n}") for n in range(4)))
    await own.once()
    own.feed.drop("m0", quietly=True)
    own.feed.expired = 99
    own.feed.log += ["m1"] * 99

    def fails(page: int) -> None:
        if own.feed.began[-1] is None and page == 1:
            raise RuntimeError

    own.feed.before = fails
    assert (await own.once()).problem == "unreachable"
    assert len(await own.entries()) == 4
    own.feed.before = None
    await own.quiet()
    assert set(await own.entries()) == {"m1", "m2", "m3"}


async def test_a_feed_that_only_wants_to_begin_anew_is_left_alone(own: Own) -> None:
    own.feed.put(mail("m1"))
    await own.once()
    own.feed.expired = 99
    assert (await own.once()).problem == "no_answer"
    assert own.feed.began[1:] == [{"log": 1}, None]
    assert set(await own.entries()) == {"m1"}


async def test_every_night_the_whole_is_read_again(own: Own) -> None:
    # At noon: the nights begin between two and six, and one that began between the first
    # two passes would be the one that is meant below.
    noon = own.clock = NOW.replace(hour=12, minute=0, second=0)
    own.feed.put(*(mail(f"m{n}") for n in range(4)))
    await own.once()
    # Gone without a word.
    own.feed.drop("m2", quietly=True)
    await own.once()
    assert len(await own.entries()) == 4
    own.clock = noon + DAY
    await own.once()
    assert own.feed.began == [None, {"log": 4}, None]
    assert own.feed.windows[-1].until == noon + 181 * DAY
    assert set(await own.entries()) == {"m0", "m1", "m3"}
    await own.once()
    assert own.feed.began[-1] == {"log": 4}


async def test_not_all_are_read_anew_at_the_same_time() -> None:
    zone = dt.UTC
    two = dt.datetime(2026, 12, 27, 2, 30, tzinfo=zone)
    nights = [sync.night_of(uuid.uuid4(), two, zone) for _ in range(200)]
    assert {"2026-12-26", "2026-12-27"} == set(nights)
    late = two.replace(hour=2 + sync.NIGHT_HOURS)
    assert {sync.night_of(uuid.uuid4(), late, zone) for _ in range(200)} == {"2026-12-27"}


# ------------------------------------------------------------------ what goes wrong


@pytest.mark.parametrize("how", ["the feed", "the token", "the connection"])
async def test_a_refused_login_stops_and_tells_its_owner_once(
    own: Own, how: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Somebody who is told of the organisation's systems.
    await own.acme.change(m.OrgMember, own.acme.admin, last_token_role="org_admin")
    own.feed.put(mail("m1"))
    await own.once()

    async def refused(*_: Any, **__: Any) -> str:
        raise OAuthReauthRequired(MARKER)

    def refuses(_: int) -> None:
        raise LoginRefused(MARKER)

    if how == "the feed":
        own.feed.before = refuses
    elif how == "the token":
        monkeypatch.setattr(tokens, "get_access_token", refused)
    else:
        async with own.acme.app_session(own.acme.tenant) as db:
            (await db.get_one(m.OAuthConnection, own.login)).status = "needs_reauth"
    for _ in range(3):
        await own.once()
    row = await own.source()
    assert (row.state, row.problem, row.claimed_until) == ("paused", "login_refused", None)
    assert set(await own.entries()) == {"m1"}
    told = await own.notices()
    assert [(one.kind, one.member_id) for one in told] == [("world.own_stopped", own.anna)]
    said = f"{told[0].title} {told[0].body}"
    assert "anna@" not in said and MAX not in said and MARKER not in said

    calls = len(own.feed.began)
    own.feed.before = None
    monkeypatch.undo()
    monkeypatch.setattr(tokens, "get_access_token", _a_token)
    await own.sign_in_again()
    own.feed.put(mail("m2"))
    await own.once()
    # The same account: it goes on where it was.
    assert own.feed.began[calls:] == [{"log": 1}]
    assert set(await own.entries()) == {"m1", "m2"} and (await own.source()).state == "live"


async def _a_token(*_: Any, **__: Any) -> str:
    return "access"


@pytest.mark.parametrize("how", ["said by the feed", "seen before it is asked"])
async def test_a_login_without_the_permission(own: Own, how: str) -> None:
    def missing(_: int) -> None:
        raise ScopeMissing

    if how == "said by the feed":
        own.feed.before = missing
    else:
        await own.sign_in_again(scopes=["User.Read", "Calendars.Read"])
    assert (await own.once()).problem == "scope_missing"
    assert (await own.source()).state == "paused"
    assert len(own.feed.began) == (how == "said by the feed")
    assert [one.member_id for one in await own.notices()] == [own.anna]


async def test_an_account_without_a_mailbox_is_asked_again_only_when_told_to(own: Own) -> None:
    def none(_: int) -> None:
        raise NoMailbox

    own.feed.before = none
    assert (await own.once()).problem == "no_mailbox"
    row = await own.source()
    assert (row.state, row.problem, row.next_at) == ("paused", "no_mailbox", None)
    assert await sync.due_sources(own.acme.tenant, own.clock + 30 * DAY) == []
    assert [one.member_id for one in await own.notices()] == [own.anna]


async def test_what_passes_is_tried_again_later_and_told_nobody(own: Own) -> None:
    def busy(_: int) -> None:
        raise Busy(1800)

    own.feed.before = busy
    began = own.clock
    assert (await own.once()).problem == "busy"
    row = await own.source()
    assert row.next_at is not None and row.next_at >= began + dt.timedelta(minutes=30)
    waits = []
    own.feed.before = lambda _: 1 / 0
    for _ in range(3):
        own.clock = began = own.clock + dt.timedelta(hours=1)
        await own.once()
        row = await own.source()
        assert row.next_at is not None
        waits.append(round((row.next_at - began).total_seconds() / 60))
    assert waits == [2, 4, 8]
    assert (row.state, row.problem) == ("filling", "unreachable") and not await own.notices()
    own.feed.before, own.clock = None, own.clock + DAY
    await own.once()
    assert (await own.source()).problem is None


async def _fail_for(own: Own, hours: float) -> None:
    """A pass each hour, the first one now."""
    began = own.clock
    for hour in range(int(hours) + 1):
        own.clock = began + dt.timedelta(hours=hour)
        await own.once()
    own.clock = began + dt.timedelta(hours=hours)


async def test_a_source_that_gets_no_further_for_a_day_is_paused(own: Own) -> None:
    own.feed.put(mail("m1"))
    await own.once()

    def silent(_: int) -> None:
        raise RuntimeError(MARKER)

    own.feed.before = silent
    await _fail_for(own, 23)
    row = await own.source()
    assert (row.state, row.problem) == ("live", "unreachable") and not await own.notices()
    own.clock += dt.timedelta(hours=1)
    assert (await own.once()).problem == "unreachable"
    row = await own.source()
    assert (row.state, row.problem, row.next_at, row.claimed_until) == (
        "paused",
        "unreachable",
        None,
        None,
    )
    assert set(await own.entries()) == {"m1"}
    # Once, and without guessing that the login is to blame.
    await own.once()
    [told] = await own.notices()
    assert (told.kind, told.member_id) == ("world.own_stopped", own.anna)
    said = f"{told.title} {told.body}"
    assert "anna@" not in said and MARKER not in said and "unreachable" not in said
    assert "sign in" not in said.lower() and "melde" not in said.lower()

    # Who tries again has another day.
    async with own.acme.app_session(own.acme.tenant) as db:
        await bind_member(db, own.anna)
        await sources.switch_on(db, await db.get_one(m.WorldOwnSource, own.id), now=own.clock)
    await _fail_for(own, 23)
    assert (await own.source()).state == "filling"
    own.feed.before = None
    own.clock += DAY
    await own.once()
    assert (await own.source()).state == "live" and len(await own.notices()) == 1


@pytest.mark.parametrize("further", ["a page", "the end"])
async def test_a_pass_that_gets_further_gives_another_day(own: Own, further: str) -> None:
    own.feed.put(*(mail(f"m{n}") for n in range(9)))

    def silent(_: int) -> None:
        raise RuntimeError

    def silent_after_a_page(page: int) -> None:
        if page:
            raise RuntimeError

    own.feed.before = silent
    await _fail_for(own, 21)
    own.feed.before = silent_after_a_page if further == "a page" else None
    # The first page of a new reading alone is no more than there was.
    for _ in range(2):
        own.clock += dt.timedelta(hours=1)
        await own.once()
    own.feed.before = silent
    own.clock += dt.timedelta(hours=1)
    # That very pass got no further either, or this one is the first.
    await _fail_for(own, 21)
    assert (await own.source()).state != "paused" and not await own.notices()
    own.clock += dt.timedelta(hours=4)
    await own.once()
    assert (await own.source()).state == "paused"


async def test_a_link_that_is_refused_for_good_is_paused_though_pages_come(own: Own) -> None:
    """The first page of each new reading is stored, and that is all there ever is."""
    own.feed.put(*(mail(f"m{n}") for n in range(4)))

    def refuses(page: int) -> None:
        if page or own.feed.began[-1] is not None:
            raise ResyncRequired

    own.feed.before = refuses
    await _fail_for(own, 23)
    assert (await own.source()).state == "filling" and len(await own.entries()) == 2
    own.clock += dt.timedelta(hours=1)
    await own.once()
    row = await own.source()
    assert (row.state, row.problem) == ("paused", "no_answer")
    assert len(await own.notices()) == 1


async def test_nor_does_a_token_that_says_so_itself(
    own: Own, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A login refused in doubt and one that is taken, by turns, and never a page."""
    own.feed.put(mail("m1"))
    await own.quiet()
    read_at = (await own.source()).read_at
    known = (await own.source()).token or {}
    began: list[dict[str, Any]] = []

    async def changes(_login: Any, token: dict[str, Any] | None, _window: Any) -> Any:
        at = dict(token or {})
        began.append(dict(at))
        at = {**at, "doubt": 1} if "doubt" not in at else {**known["at"]}
        yield OwnToken(at, is_progress=False)
        raise RuntimeError

    monkeypatch.setattr(own.feed, "changes", changes)
    monkeypatch.setattr(sync, "night_of", lambda *_: known["night"])
    own.clock += dt.timedelta(hours=1)
    await _fail_for(own, 23)
    # It is kept all the same.
    assert ["doubt" in one for one in began[:4]] == [False, True, False, True]
    row = await own.source()
    assert row.state == "live" and row.read_at == read_at
    assert (row.token or {})["failures"] == len(began)
    own.clock += dt.timedelta(hours=1)
    assert (await own.once()).pages == 0
    assert (await own.source()).state == "paused" and len(await own.notices()) == 1


@pytest.mark.parametrize("then", ["breaks off", "hangs", "ends"])
async def test_nor_does_a_page_that_leads_nowhere_new(
    own: Own, monkeypatch: pytest.MonkeyPatch, then: str
) -> None:
    """One folder is fine and has no news, and the next one never answers. Beside it the
    same mailbox in good order: it has no news either, and is never paused."""
    own.feed.put(mail("m1"))
    await own.quiet()
    night = ((await own.source()).token or {})["night"]
    said: dict[str, Any] = {"inbox": (7, 1), "folder": 2}

    async def changes(_login: Any, _token: Any, _window: Any) -> Any:
        yield OwnToken(said)
        if then == "breaks off":
            raise RuntimeError
        if then == "hangs":
            await asyncio.sleep(30)

    monkeypatch.setattr(own.feed, "changes", changes)
    monkeypatch.setattr(sync, "night_of", lambda *_: night)
    monkeypatch.setattr(sync, "PASS_TIMEOUT_S", 0.3)
    # The first time it is news.
    await own.once()
    before = await own.source()
    said = dict(reversed(said.items()))
    ends = then == "ends"
    await _fail_for(own, 23)
    row = await own.source()
    assert row.state == "live" and (row.read_at != before.read_at) is ends
    own.clock += dt.timedelta(hours=1)
    await _fail_for(own, 6)
    assert (await own.source()).state == ("live" if ends else "paused")
    assert len(await own.notices()) == (0 if ends else 1)


async def test_nor_does_the_first_page_of_the_night_count(
    own: Own, monkeypatch: pytest.MonkeyPatch
) -> None:
    own.feed.put(*(mail(f"m{n}") for n in range(4)))
    monkeypatch.setattr(sync, "night_of", lambda *_: "one")
    await own.quiet()

    def only_a_first_page(page: int) -> None:
        if page or own.feed.began[-1] is not None:
            raise RuntimeError

    own.feed.before = only_a_first_page
    await _fail_for(own, 10)
    monkeypatch.setattr(sync, "night_of", lambda *_: "two")
    own.clock += dt.timedelta(hours=1)
    await _fail_for(own, 12)
    assert None in own.feed.began[-13:] and (await own.source()).state == "live"
    own.clock += dt.timedelta(hours=1)
    await own.once()
    assert (await own.source()).state == "paused"


async def test_a_night_without_the_scheduler_pauses_nothing(own: Own) -> None:
    own.feed.put(mail("m1"))
    await own.once()
    own.clock += 3 * DAY
    own.feed.before = lambda _: 1 / 0
    for _ in range(4):
        await own.once()
    assert (await own.source()).state == "live" and not await own.notices()


async def test_a_capa_switched_off_is_not_asked(own: Own) -> None:
    async with own.acme.app_session(own.acme.tenant) as db:
        capa = await db.scalar(select(m.Capa.id).where(m.Capa.name == CAPA))
        installed = await db.scalars(
            select(m.CapaInstallation).where(m.CapaInstallation.capa_id == capa)
        )
        installed.one().status = "installed"
    assert (await own.once()).problem == "not_enabled"
    assert own.feed.began == [] and not await own.notices()


async def test_a_blocked_system_is_not_asked_and_goes_on_once_it_is_open(
    own: Own, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Another capa that is open has a feed of the same name: that shows nothing of this one."""
    from oc8.capas.discovery import find_plugin
    from oc8.connections.blocked import set_blocked_systems

    ship(tmp_path, "desk")
    paths = [*get_settings().capas_path_list, str(tmp_path)]
    monkeypatch.setenv("OC8_CAPAS_PATH", ",".join(paths))
    get_settings.cache_clear()
    made = find_plugin("desk_mcp")
    assert made is not None and load_plugin(made)
    another = PluginContributions("desk_mcp")
    another.add_own_feed("mail", own.feed, credential_type="desk_login")
    contributions.record(another)
    await enable_plugin_row(own.acme.app_session, own.acme.tenant, "desk_mcp")
    found = find_plugin(CAPA)
    integration = sources._integration(found.manifest) if found is not None else None
    assert integration is not None
    system = integration.tool_key
    async with own.acme.app_session(own.acme.tenant) as db:
        slug = f"t{own.acme.tenant.hex[:8]}"
        db.add(
            m.Organization(id=own.acme.tenant, slug=slug, name="A", tier="standard", region="eu")
        )

    async def blocked(*keys: str) -> bool:
        async with own.acme.app_session(own.acme.tenant) as db:
            await set_blocked_systems(db, tenant_id=own.acme.tenant, tool_keys=keys)
            return await sources.has_any(db, tenant_id=own.acme.tenant, member_id=own.anna)

    own.feed.put(mail("m1"))
    await own.once()
    assert await blocked("desk")
    assert not await blocked(system)
    own.feed.put(mail("m2"))
    assert (await own.once()).problem == "not_enabled"
    assert len(own.feed.began) == 1 and set(await own.entries()) == {"m1"}
    assert not await own.notices()
    assert await blocked()
    await own.quiet()
    assert set(await own.entries()) == {"m1", "m2"}


async def test_a_capa_switched_off_for_days_pauses_nothing(own: Own) -> None:
    """Once it is on again it is read again by itself, and has all the time to fail."""

    async def capa(status: str) -> None:
        async with own.acme.app_session(own.acme.tenant) as db:
            of = select(m.Capa.id).where(m.Capa.name == CAPA).scalar_subquery()
            found = select(m.CapaInstallation).where(m.CapaInstallation.capa_id == of)
            (await db.scalars(found)).one().status = status

    own.feed.put(mail("m1"))
    async with own.acme.app_session(own.acme.tenant) as db:
        of = select(m.Capa.id).where(m.Capa.name == CAPA).scalar_subquery()
        found = select(m.CapaInstallation.status).where(m.CapaInstallation.capa_id == of)
        on = await db.scalar(found)
    assert on is not None
    await capa("installed")
    for _ in range(3):
        assert (await own.once()).problem == "not_enabled"
        own.clock += DAY
    source = await own.source()
    assert source.state != "paused" and not await own.notices()
    assert source.next_at is not None and source.next_at <= own.clock
    await capa(on)
    own.feed.before = lambda _: 1 / 0
    assert (await own.once()).problem == "unreachable"
    assert (await own.source()).state != "paused"
    own.feed.before = lambda _: None
    own.clock += DAY / 2
    await own.quiet()
    assert set(await own.entries()) == {"m1"}


@pytest.mark.parametrize("what", ["another account", "the same account", "off", "removed"])
async def test_what_happens_to_the_login_during_a_pass(own: Own, what: str) -> None:
    """The pass that is at it stores nothing more, and undoes nothing."""
    own.feed.put(*(mail(f"m{n}") for n in range(4)))

    async def meanwhile(page: int) -> None:
        if page != 1:
            return
        if what == "another account":
            await own.sign_in_again(account_label="other@acme.test")
        elif what == "the same account":
            await own.sign_in_again()
            raise LoginRefused
        else:
            async with own.acme.app_session(own.acme.tenant) as db:
                if what == "off":
                    await bind_member(db, own.anna)
                    await sources.switch_off(db, await db.get_one(m.WorldOwnSource, own.id))
                else:
                    await db.delete(await db.get_one(m.OAuthConnection, own.login))

    own.feed.before = meanwhile
    done = await own.once()
    assert done.problem is None and not await own.notices()
    kept = {"m0", "m1"} if what == "the same account" else set()
    assert set(await own.entries()) == kept
    if what == "removed":
        return
    row = await own.source()
    assert (row.state, row.next_at) == ("off" if what == "off" else "filling", None)
    own.feed.before = None
    own.clock = NOW + dt.timedelta(seconds=1)
    assert (await own.once()).pages == {"off": 0, "the same account": 1}.get(what, 2)


async def test_an_account_that_changed_without_a_word_is_read_anew(own: Own) -> None:
    own.feed.put(mail("m1"))
    await own.once()
    async with own.acme.app_session(own.acme.tenant) as db:
        (await db.get_one(m.OAuthConnection, own.login)).account_label = "eva@acme.test"
    own.feed.drop("m1")
    own.feed.put(mail("e1"))
    # The old one's are gone before anything of the new one is asked for.
    assert (await own.once()).pages == 0 and await own.entries() == {}
    assert len(own.feed.began) == 1
    await own.once()
    assert own.feed.began[-1] is None and set(await own.entries()) == {"e1"}
    assert (await own.source()).account == "eva@acme.test"


def _broken(**fields: Any) -> OwnChange:
    return replace(mail("m1", title=f"{MARKER} salary"), **fields)


async def test_no_failure_quotes_an_entry(
    own: Own, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Every way a pass fails, with a subject in all that is at hand."""
    caplog.set_level(logging.DEBUG)
    own.feed.put(_broken(), _broken(there="m2"), _broken(there="m3"))
    own.feed.ahead = [_broken(there="ahead")]

    async def no_token(*_: Any, **__: Any) -> str:
        raise OAuthExchangeFailed(MARKER)

    async def no_notice(*_: Any, **__: Any) -> None:
        raise RuntimeError("a notice failed")

    problems: list[str | None] = []

    async def fail() -> None:
        async with own.acme.app_session(own.acme.tenant) as db:
            await bind_member(db, own.anna)
            row = await db.get_one(m.WorldOwnSource, own.id)
            row.state, row.next_at, row.claimed_until, row.token = "filling", None, None, None
        own.clock += DAY
        await sync._guarded((own.acme.tenant, own.anna, own.id), asyncio.Event())
        problems.append((await own.source()).problem)

    for exc in (
        RuntimeError(MARKER),
        TimeoutError(MARKER),
        ResyncRequired(MARKER),
        Busy(MARKER),  # type: ignore[arg-type]
        LoginRefused(MARKER),
        ScopeMissing(MARKER),
        NoMailbox(MARKER),
    ):
        # Once with nothing read, once with an entry waiting for its token.
        for page in range(2):
            own.feed.before = _raising(exc, page)
            await fail()
    own.feed.before = None
    # What is no entry is left out, and the rest is read.
    for broken in (
        _broken(kind="secret"),
        _broken(starts_at=MARKER),
        _broken(starts_at=NOW.replace(tzinfo=None)),
        _broken(people=(Participant(MAX, MARKER, "nobody"),)),  # type: ignore[arg-type]
    ):
        own.feed.there["m1"] = broken
        await fail()
        assert problems.pop() is None

    async def refused(db: Any, of: Any, changes: Any, **_: Any) -> bool:
        """As the database would, which quotes what it was given."""
        if not (changes := list(changes)):
            return await store.put(db, of, changes)
        await db.execute(text("SELECT CAST(:it AS integer)"), {"it": changes[0].title})
        raise AssertionError

    with monkeypatch.context() as patched:
        patched.setattr(sync, "put", refused)
        await fail()
        assert "DBAPIError" in caplog.text or "DataError" in caplog.text
    own.feed.there["m1"] = _broken()
    own.feed.ahead = [MARKER, OwnToken({"at": object()})]
    await fail()
    own.feed.ahead = [OwnToken({MARKER: object()})]
    await fail()
    own.feed.ahead = []
    with monkeypatch.context() as patched:
        patched.setattr(tokens, "get_access_token", no_token)
        await fail()
    with monkeypatch.context() as patched:
        patched.setattr("oc8.notifications.events.notify", no_notice)
        own.feed.before = _raising(LoginRefused(MARKER))
        await fail()
    own.feed.before = _raising(NoSuchService(MARKER))
    await fail()
    # It did fail each time.
    assert set(problems) == {
        "unreachable",
        "no_answer",
        "busy",
        "login_refused",
        "scope_missing",
        "no_mailbox",
        "no_service",
    }
    assert "RuntimeError" in caplog.text and "failed" in caplog.text
    notices = " ".join(f"{one.title} {one.body}" for one in await own.notices())
    for quoted in (MARKER, "salary", MAX, "anna@"):
        assert quoted not in caplog.text and quoted not in notices


# ----------------------------------------------------------- which feeds there are


async def _states(acme: Company, member: uuid.UUID) -> list[tuple[str, str, str | None]]:
    async with acme.app_session(acme.tenant) as db:
        await bind_member(db, member)
        rows = await db.scalars(select(m.WorldOwnSource).order_by(m.WorldOwnSource.account))
        return [(row.account, row.state, row.problem) for row in rows]


async def test_a_new_login_is_switched_on_an_older_one_offered(acme: Company, feed: Feed) -> None:
    anna = await acme.person("anna")
    async with acme.app_session(acme.tenant) as db:
        old = await login(db, acme.tenant, anna, "a-old@acme.test")
        new = await login(db, acme.tenant, anna, "b-new@acme.test")
        less = await login(db, acme.tenant, anna, "c-less@acme.test")
        old.scopes = new.scopes = ["Mail.Read"]
        less.scopes = ["User.Read"]
        # Its capa is not switched on here.
        await sources.connected(db, new)
    assert await _states(acme, anna) == []
    await enable_plugin_row(acme.app_session, acme.tenant, CAPA)
    async with acme.app_session(acme.tenant) as db:
        for id_ in (new.id, less.id):
            await sources.connected(db, await db.get_one(m.OAuthConnection, id_))
    wanted = [
        ("b-new@acme.test", "filling", None),
        ("c-less@acme.test", "paused", "scope_missing"),
    ]
    assert await _states(acme, anna) == wanted
    for _ in range(2):
        async with acme.app_session(acme.tenant) as db:
            await sources.offer(db, acme.tenant)
    assert await _states(acme, anna) == [("a-old@acme.test", "offered", None), *wanted]
    # What is only offered is not read.
    due = await sync.due_sources(acme.tenant, NOW + DAY)
    assert len(due) == 1

    async with acme.app_session(acme.tenant) as db:
        await bind_member(db, anna)
        rows = await db.scalars(select(m.WorldOwnSource).order_by(m.WorldOwnSource.account))
        await sources.switch_on(db, rows.first(), now=NOW)  # type: ignore[arg-type]
    assert len(await sync.due_sources(acme.tenant, NOW + DAY)) == 2


async def test_a_source_that_was_read_before_a_page_came_is_switched_off(own: Own) -> None:
    """Who switches it off read the row while there was nothing yet."""
    own.feed.put(*(mail(f"m{n}") for n in range(6)))
    async with own.acme.app_session(own.acme.tenant) as db:
        await bind_member(db, own.anna)
        early = await db.get_one(m.WorldOwnSource, own.id)
        assert early.token is None
        await own.once()
        await sources.switch_off(db, early)
    row = await own.source()
    assert (row.state, row.token, row.read_at, await own.entries()) == ("off", None, None, {})
    async with own.acme.app_session(own.acme.tenant) as db:
        await bind_member(db, own.anna)
        await sources.switch_on(db, await db.get_one(m.WorldOwnSource, own.id), now=own.clock)
    await own.once()
    assert len(await own.entries()) == 6


async def test_a_capa_that_does_not_know_a_login_does_not_refuse_it(
    acme: Company, feed: Feed, caplog: pytest.LogCaptureFixture
) -> None:
    await enable_plugin_row(acme.app_session, acme.tenant, "odoo_mcp")

    def reads(_: Any) -> bool:
        raise KeyError(MARKER)

    contrib = PluginContributions("odoo_mcp")
    contrib.add_own_feed("mail", feed, credential_type="odoo_login", reads=reads)
    contributions.record(contrib)
    anna = await acme.person("anna")
    row = await acme.credential(owner=anna)
    async with acme.app_session(acme.tenant) as db:
        await sources.connected(db, await db.get_one(m.Credential, row))
        await sources.offer(db, acme.tenant)
    assert await _states(acme, anna) == []
    assert "KeyError" in caplog.text and MARKER not in caplog.text


async def test_only_members_logins_have_feeds(acme: Company, feed: Feed) -> None:
    await enable_plugin_row(acme.app_session, acme.tenant, CAPA)
    anna, left = await acme.person("anna"), await acme.person("left")
    async with acme.app_session(acme.tenant) as db:
        ours = await login(db, acme.tenant, anna, "ours@acme.test")
        ours.owner_member_id = None
        await login(db, acme.tenant, left, "left@acme.test")
        (await db.get_one(m.OrgMember, left)).deleted_at = NOW
        await db.flush()
        await sources.connected(db, ours)
        await sources.offer(db, acme.tenant)
    assert await _states(acme, anna) == await _states(acme, left) == []


async def test_connecting_a_mailbox_with_a_password_switches_it_on(
    acme: Company, feed: Feed
) -> None:
    anna = await acme.person("anna")
    values = {
        "url": "https://odoo.acme.test",
        "database": "acme",
        "username": "anna",
        "password": "p",
    }
    async with acme.app_session(acme.tenant) as db:
        for owner in (anna, None):
            await create_credential(
                db,
                tenant_id=acme.tenant,
                name=f"Mailbox {owner}",
                credential_type="odoo_login",
                field_values={**values, "database": f"acme{owner}"},
                owner_member_id=owner,
            )
    assert await _states(acme, anna) == [("anna", "filling", None)]
    # A feed says which logins of its type it can read.
    contrib = PluginContributions("odoo_mcp")
    contrib.add_own_feed(
        "mail", feed, credential_type="odoo_login", reads=lambda values: values["url"] == "imap"
    )
    contributions.record(contrib)
    async with acme.app_session(acme.tenant) as db:
        row = await db.scalar(select(m.Credential).where(m.Credential.owner_member_id == anna))
        assert row is not None and await sources.feeds_of(db, row) == {}


async def test_a_capa_gets_no_login_but_of_its_own_kind(acme: Company, feed: Feed) -> None:
    """A feed names a login type its capa's tools do not sign in with."""
    contrib = PluginContributions("odoo_mcp")
    contrib.add_own_feed("mail", feed, provider="microsoft")
    contributions.record(contrib)
    anna = await acme.person("anna")
    async with acme.app_session(acme.tenant) as db:
        await sources.connected(db, await login(db, acme.tenant, anna))
    assert await _states(acme, anna) == []


async def test_signing_in_switches_the_feed_on(
    acme: Company, feed: Feed, monkeypatch: pytest.MonkeyPatch
) -> None:
    from types import SimpleNamespace

    from oc8.api.v1 import oauth

    async def kept(*_: Any, **__: Any) -> None:
        return None

    monkeypatch.setattr(oauth, "persist_tokens", kept)
    await enable_plugin_row(acme.app_session, acme.tenant, CAPA)
    anna = await acme.person("anna")

    async def sign_in(label: str, subject: str) -> None:
        async with acme.app_session(acme.tenant) as db:
            assert await oauth._store_connection(
                db,
                st=SimpleNamespace(tenant_id=acme.tenant, member_id=anna, scopes=[]),  # type: ignore[arg-type]
                provider="microsoft",
                owner_member_id=anna,
                client=SimpleNamespace(source="platform"),  # type: ignore[arg-type]
                tokens=SimpleNamespace(  # type: ignore[arg-type]
                    scope="Mail.Read", refresh_token="r", expires_in=3600, id_token=None
                ),
                identity=SimpleNamespace(label=label, subject=subject),  # type: ignore[arg-type]
            )

    await sign_in("anna@acme.test", "1")
    assert await _states(acme, anna) == [("anna@acme.test", "filling", None)]
    async with acme.app_session(acme.tenant) as db:
        await bind_member(db, anna)
        row = (await db.scalars(select(m.WorldOwnSource))).one()
        await sources.switch_off(db, row)
    # Signing in again does not undo what the member chose, under another address neither.
    for address in ("anna@acme.test", "eva@acme.test"):
        await sign_in(address, "1")
        assert await _states(acme, anna) == [(address, "off", None)]
    # One that was removed is a new one.
    async with acme.app_session(acme.tenant) as db:
        await revoke_oauth_connection(db, (await db.scalars(select(m.OAuthConnection))).one())
    assert await _states(acme, anna) == []
    await sign_in("eva@acme.test", "1")
    assert await _states(acme, anna) == [("eva@acme.test", "filling", None)]


async def test_a_mailbox_that_was_switched_off_stays_off_with_other_values(
    acme: Company, feed: Feed
) -> None:
    anna = await acme.person("anna")
    mailbox = await acme.credential(owner=anna)
    async with acme.app_session(acme.tenant) as db:
        await sources.connected(db, await db.get_one(m.Credential, mailbox))
        await bind_member(db, anna)
        await sources.switch_off(db, (await db.scalars(select(m.WorldOwnSource))).one())
    for values in ({"password": "new"}, {"username": "eva"}, {"url": "https://b.acme.test"}):
        async with acme.app_session(acme.tenant) as db:
            await update_credential(
                db, tenant_id=acme.tenant, credential_id=mailbox, field_values=values
            )
        assert [state for _, state, _ in await _states(acme, anna)] == ["off"]


@pytest.mark.parametrize(
    "wrong",
    [
        {"key": ""},
        {"feed": object()},
        {"provider": None},
        {"credential_type": "mail_account"},
    ],
)
async def test_a_feed_is_contributed_whole(wrong: dict[str, Any]) -> None:
    given = {"key": "mail", "feed": Feed(), "provider": "microsoft", **wrong}
    with pytest.raises(ValueError):
        PluginContributions("x").add_own_feed(given.pop("key"), given.pop("feed"), **given)


# -------------------------------------------------------------------------- the runner


async def test_members_do_not_delay_the_organisations_systems(
    own: Own, bridge: Bridge, monkeypatch: pytest.MonkeyPatch
) -> None:
    """200 mailboxes that do not answer, and Odoo beside them."""
    acme = own.acme
    people = [await acme.person(f"p{n}") for n in range(20)]
    async with acme.app_session(acme.tenant) as db:
        for n, who in enumerate(people):
            for k in range(10):
                signed_in = await login(db, acme.tenant, who, f"p{n}-{k}@acme.test")
                signed_in.scopes = ["Mail.Read"]
                await source(db, signed_in, feed="mail", state="filling")
    erp = await acme.on(state="filling")
    bridge.searches = True
    bridge.records = {"res.partner": records(3)}
    stop, full, read = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def hangs(_: int) -> None:
        if own.feed.now == sync.OWN_AT_ONCE:
            full.set()
        await stop.wait()

    async def asked() -> None:
        read.set()

    async def tenants() -> list[uuid.UUID]:
        return [acme.tenant]

    monkeypatch.setattr("oc8.triggers.scheduler.list_runnable_tenant_ids", tenants)
    own.feed.before, bridge.meanwhile = hangs, asked
    members = asyncio.create_task(sync.run_own_sync(stop))
    await asyncio.wait_for(full.wait(), timeout=20)
    theirs = asyncio.create_task(run_world_sync(stop))
    try:
        await asyncio.wait_for(read.wait(), timeout=10)
        assert own.feed.now == own.feed.most == sync.OWN_AT_ONCE == 4
        assert (await acme.source(erp)) is not None
    finally:
        stop.set()
        await asyncio.wait_for(asyncio.gather(members, theirs), timeout=30)
    assert own.feed.most == 4


async def test_a_free_place_is_taken_at_once(monkeypatch: pytest.MonkeyPatch) -> None:
    """Not with the next look: 400 mailboxes are due every ten minutes."""
    tenant, stop = uuid.uuid4(), asyncio.Event()
    waiting = [(tenant, uuid.uuid4(), uuid.uuid4()) for _ in range(40)]
    slow = waiting[0]
    read: list[Any] = []

    async def tenants() -> list[uuid.UUID]:
        return [tenant]

    async def due(*_: Any) -> list[Any]:
        return waiting

    async def nothing(*_: Any) -> None:
        return None

    async def one(which: Any, _: asyncio.Event) -> None:
        read.append(which)
        if len(read) == len(waiting):
            stop.set()
        await (stop.wait() if which == slow else asyncio.sleep(0))

    monkeypatch.setattr("oc8.triggers.scheduler.list_runnable_tenant_ids", tenants)
    monkeypatch.setattr(sync, "due_sources", due)
    monkeypatch.setattr(sync, "_offer", nothing)
    monkeypatch.setattr(sync, "_guarded", one)
    await asyncio.wait_for(sync.run_own_sync(stop), timeout=5)
    assert sorted(read) == sorted(waiting)


@pytest.fixture
def runner(own: Own, monkeypatch: pytest.MonkeyPatch) -> asyncio.Event:
    """What stops it. It looks all the time, at this organisation."""

    async def tenants() -> list[uuid.UUID]:
        return [own.acme.tenant]

    monkeypatch.setattr("oc8.triggers.scheduler.list_runnable_tenant_ids", tenants)
    monkeypatch.setattr(sync, "TICK_S", 0.05)
    monkeypatch.setattr(sync, "GRACE_S", 0.2)
    return asyncio.Event()


async def _until(true: Any) -> None:
    for _ in range(400):
        if await true():
            return
        await asyncio.sleep(0.05)
    raise AssertionError("it never is")


async def test_a_feed_that_does_not_let_itself_be_stopped_is_let_go(
    own: Own,
    runner: asyncio.Event,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.setattr(sync, "OWN_AT_ONCE", 1)
    monkeypatch.setattr(sync, "PASS_TIMEOUT_S", 0.2)
    monkeypatch.setattr(sync, "LONGEST_PASS_S", 0.5)
    real, goes_on, began = own.feed.changes, asyncio.Event(), 0

    async def stubborn(login: Any, token: Any, window: Any) -> Any:
        nonlocal began
        if login.account != "anna@acme.test" or goes_on.is_set():
            async for item in real(login, token, window):
                yield item
            return
        began += 1
        while not goes_on.is_set():
            try:
                await goes_on.wait()
            except asyncio.CancelledError:
                continue
        yield mail("late")
        yield OwnToken({"at": "late"})
        raise RuntimeError(MARKER)

    monkeypatch.setattr(own.feed, "changes", stubborn)
    own.feed.put(mail("m1"))
    ben = await own.acme.person("ben")

    async def left() -> bool:
        return (await own.source()).problem == "no_answer"

    async def read() -> bool:
        async with own.acme.app_session(own.acme.tenant) as db:
            await bind_member(db, ben)
            return bool(await db.scalar(select(func.count()).select_from(m.WorldOwnEntry)))

    async def again() -> bool:
        return "m1" in await own.entries()

    running = asyncio.create_task(sync.run_own_sync(runner))
    try:
        await _until(left)
        row = await own.source()
        assert row.claimed_until is None and row.next_at is not None and row.next_at > NOW
        # Its place is another's now.
        async with own.acme.app_session(own.acme.tenant) as db:
            theirs = await login(db, own.acme.tenant, ben, "ben@acme.test")
            await source(db, theirs, feed="mail", state="filling")
        await _until(read)
        # Due again, it is not begun a second time beside the first.
        async with own.acme.app_session(own.acme.tenant) as db:
            await bind_member(db, own.anna)
            (await db.get_one(m.WorldOwnSource, own.id)).next_at = None
        await asyncio.sleep(0.5)
        assert began == 1
        goes_on.set()
        # Once it has ended there is a new beginning. What it said so late is not taken.
        await _until(again)
        assert set(await own.entries()) == {"m1"} and not sync._LET_GO
    finally:
        goes_on.set()
        runner.set()
        await asyncio.wait_for(running, timeout=10)
    assert MARKER not in caplog.text


async def test_nothing_repeats_what_such_a_feed_said_at_last(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The event loop logs the error of a task that nobody looked at, with its text."""

    async def ends() -> Any:
        raise RuntimeError(MARKER)

    id_, task = uuid.uuid4(), asyncio.create_task(ends())
    sync._LET_GO[id_] = task
    task.add_done_callback(lambda done: sync._at_last(id_, done))
    del task
    await asyncio.sleep(0.01)
    gc.collect()
    assert id_ not in sync._LET_GO and MARKER not in caplog.text


async def test_stopping_does_not_wait_for_a_feed(own: Own, runner: asyncio.Event) -> None:
    own.feed.put(mail("m1"))
    own.feed.before = lambda _: asyncio.sleep(30)

    async def begun() -> bool:
        return bool(own.feed.now)

    running = asyncio.create_task(sync.run_own_sync(runner))
    await _until(begun)
    runner.set()
    await asyncio.wait_for(running, timeout=5)
    row = await own.source()
    # At once after the next start, and nothing is wrong.
    assert (row.claimed_until, row.next_at, row.problem, row.read_at) == (None, None, None, None)


async def test_the_runner_names_an_error_by_its_class(
    own: Own, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    async def fails(*_: Any, **__: Any) -> Any:
        raise RuntimeError(MARKER)

    monkeypatch.setattr(sync._Pass, "_claimed", fails)
    await sync._guarded((own.acme.tenant, own.anna, own.id), asyncio.Event())
    assert "RuntimeError" in caplog.text and MARKER not in caplog.text


async def test_a_tenant_that_fails_holds_up_no_other(
    own: Own, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    broken, stop, real = uuid.uuid4(), asyncio.Event(), sync.due_sources

    async def tenants() -> list[uuid.UUID]:
        return [broken, own.acme.tenant]

    async def due(tenant: uuid.UUID, now: dt.datetime) -> Any:
        if tenant == broken:
            raise RuntimeError(MARKER)
        return await real(tenant, now)

    own.feed.before = lambda _: stop.set()
    monkeypatch.setattr("oc8.triggers.scheduler.list_runnable_tenant_ids", tenants)
    monkeypatch.setattr(sync, "due_sources", due)
    await asyncio.wait_for(sync.run_own_sync(stop), timeout=10)
    assert own.feed.began == [None] and MARKER not in caplog.text


async def test_what_is_due(own: Own) -> None:
    mine = (own.acme.tenant, own.anna, own.id)
    assert await sync.due_sources(own.acme.tenant, NOW) == [mine]
    await own.once()
    assert await sync.due_sources(own.acme.tenant, NOW) == []
    assert await sync.due_sources(own.acme.tenant, NOW + DAY) == [mine]
    async with own.acme.app_session(own.acme.tenant) as db:
        (await db.get_one(m.OrgMember, own.anna)).deleted_at = NOW
    assert await sync.due_sources(own.acme.tenant, NOW + DAY) == []


async def test_the_scheduler_starts_it() -> None:
    import inspect

    from oc8 import cli

    assert "asyncio.create_task(run_own_sync(stop))" in inspect.getsource(cli)

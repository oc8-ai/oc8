"""Reading the company's directory: what is taken over, what is not, and what stops it."""

from __future__ import annotations

import asyncio
import datetime as dt
import logging
import uuid
from dataclasses import dataclass
from typing import Any

import pytest
from sqlalchemy import func, select, text, update

from oc8 import models as m
from oc8.auth.principal import Principal
from oc8.backup.service import restore_from_archive
from oc8.capas.contributions import PluginContributions
from oc8.connections.revoke import revoke_oauth_connection
from oc8.db.engine import get_engine
from oc8.directory import source, store, sync
from oc8.directory.hiding import one_at_a_time
from oc8.oauth.errors import OAuthExchangeFailed, OAuthReauthRequired
from oc8.world.own.contract import Busy, LoginRefused, ScopeMissing
from oc8.world.sources import login_edited
from tests.backup.test_oscar_chats_stay_out import _export, _read
from tests.backup.test_restore_service import _kek  # noqa: F401
from tests.conftest import AppSessionFactory
from tests.connections.helpers import enable_plugin_row
from tests.directory.rows import Firm, firm
from tests.directory.there import (
    CAPA,
    DAY,
    NOW,
    TID,
    Fetching,
    There,
    app_login,
    fetching_firm,
    person,
    signed_in,
)

pytestmark = pytest.mark.asyncio

SECRET = "GEHEIM-4711"
MINUTE = dt.timedelta(minutes=1)


def _admin(tenant: uuid.UUID) -> Principal:
    return Principal(subject="admin", tenant_id=tenant, role="org_admin", kind="operator")


async def _switch(one: Fetching, on: bool) -> None:
    async with one.acme.app_session(one.acme.tenant) as db:
        assert await source.switch(db, _admin(one.acme.tenant), on=on)


async def _remove_login(one: Fetching, login: uuid.UUID | None = None) -> None:
    async with one.acme.app_session(one.acme.tenant) as db:
        await revoke_oauth_connection(db, await db.get_one(m.OAuthConnection, login or one.login))


async def _ask(one: Fetching) -> bool:
    async with one.acme.app_session(one.acme.tenant) as db:
        return await source.ask_to_read(db, one.acme.tenant, now=NOW)


async def _accept(one: Fetching, found: int) -> bool:
    async with one.acme.app_session(one.acme.tenant) as db:
        return await source.accept(db, _admin(one.acme.tenant), found=found, now=NOW)


def _many(count: int, first: int = 0) -> list[Any]:
    return [person(str(n), f"Person {n:03}") for n in range(first, first + count)]


# ------------------------------------------------------------------------ a reading


async def test_a_reading_from_the_first_to_the_next(fetching: Fetching) -> None:
    there = fetching.there
    assert (await fetching.status()).state == "waiting"
    there.people_ = [
        person("a", "Anna Klein", department="Sales", job_title="Lead"),
        person("b", "Ben"),
        person("c", "Carl"),
    ]
    assert await fetching.read() == "ready"
    assert there.logins[0].access_token == "access" and "access" not in repr(there.logins[0])
    assert await fetching.acme.shown() == [
        ("Anna Klein", "Sales", "Lead"),
        ("Ben", None, None),
        ("Carl", None, None),
    ]
    now = await fetching.status()
    assert (now.state, now.read_at, now.people, now.found) == ("ready", NOW, 3, None)
    # Once a day, whoever looks in between.
    assert await fetching.read(NOW + DAY - MINUTE) is None
    assert there.readings == 1
    there.people_ = [person("a", "Anna Maier"), person("c", "Carl"), person("d", "Dora")]
    assert await fetching.read(NOW + DAY) == "ready"
    assert await fetching.names() == ["Anna Maier", "Carl", "Dora"]


async def test_two_organisations(
    fetching: Fetching, there: There, app_session: AppSessionFactory
) -> None:
    other = await fetching_firm(await firm(app_session), there)
    there.people_ = [person("a", "Anna")]
    await fetching.read()
    assert await other.names() == []
    there.people_ = [person("b", "Ben")]
    await other.read()
    assert (await fetching.names(), await other.names()) == (["Anna"], ["Ben"])
    await _switch(other, False)
    await _remove_login(other)
    assert await fetching.names() == ["Anna"]
    assert (await fetching.status()).state == "ready"


async def test_who_is_a_member_says_only_their_own_login(fetching: Fetching) -> None:
    acme = fetching.acme
    anna, ben, carl, dora, eve = [await acme.member(name) for name in "ABCDE"]
    await signed_in(acme, anna, f"{TID.upper()}:a")
    # The same id in another company, at another provider, a removed member, and a login
    # that was withdrawn.
    await signed_in(acme, ben, "22222222-2222-4222-8222-222222222222:b")
    await signed_in(acme, carl, f"{TID}:c", provider="google", azure_tenant_id=None)
    await signed_in(acme, dora, f"{TID}:d")
    await signed_in(acme, eve, f"{TID}:e", status="revoked")
    async with acme.app_session(acme.tenant) as db:
        (await db.get_one(m.OrgMember, dora)).deleted_at = NOW
    fetching.there.people_ = [
        person("A", "Anna Klein"),
        person("b", "Ben Maier"),
        person("c", "Carl Bauer"),
        person("d", "Dora Wolf"),
        person("e", "Eve Lang"),
    ]
    await fetching.read()
    async with acme.app_session(acme.tenant) as db:
        linked = dict(
            (await db.execute(select(m.DirectoryPerson.name, m.DirectoryPerson.member_id)))
            .tuples()
            .all()
        )
    others = ("Ben Maier", "Carl Bauer", "Dora Wolf", "Eve Lang")
    assert linked == {"Anna Klein": anna, **dict.fromkeys(others)}


@dataclass(frozen=True)
class Shared:
    """Mallory has an account of their own, `m`, and knows the password of Reception, `r`."""

    fetching: Fetching
    mallory: uuid.UUID

    async def reads(self) -> list[str]:
        """Everybody who is shown after the next reading, whenever it is due."""
        assert await _ask(self.fetching)
        assert await self.fetching.read() == "ready"
        return await self.fetching.names()

    async def signs_in(self, oid: str, member: uuid.UUID | None = None) -> uuid.UUID:
        return await signed_in(self.fetching.acme, member or self.mallory, f"{TID}:{oid}")

    async def signs_out(self, login: uuid.UUID) -> None:
        async with self.fetching.acme.app_session(self.fetching.acme.tenant) as db:
            await db.delete(await db.get_one(m.OAuthConnection, login))

    async def set_hidden(self, name: str, hidden: bool) -> None:
        async with self.fetching.acme.app_session(self.fetching.acme.tenant) as db:
            id_ = await db.scalar(select(m.DirectoryPerson.id).filter_by(name=name))
            assert id_ is not None
            await store.change(db, _admin(self.fetching.acme.tenant), id_, {"hidden": hidden})

    async def linked(self) -> dict[str, uuid.UUID]:
        async with self.fetching.acme.app_session(self.fetching.acme.tenant) as db:
            row = m.DirectoryPerson
            found = await db.execute(
                select(row.name, row.member_id).where(row.member_id.is_not(None))
            )
            return {name: member for name, member in found.tuples() if member is not None}


@pytest.fixture
async def shared(fetching: Fetching) -> Shared:
    fetching.there.people_ = [person("m", "Mallory"), person("r", "Reception")]
    return Shared(fetching, await fetching.acme.member("Mal"))


BOTH = ["Mallory", "Reception"]


async def test_whoever_signs_in_to_a_shared_account_takes_nobodys_place(shared: Shared) -> None:
    await shared.signs_in("m")
    assert await shared.reads() == BOTH
    assert await shared.linked() == {"Mallory": shared.mallory}
    reception = await shared.signs_in("r")
    assert await shared.reads() == BOTH
    assert await shared.linked() == {}
    await shared.signs_out(reception)
    assert await shared.reads() == BOTH
    assert await shared.linked() == {"Mallory": shared.mallory}


async def test_who_is_hidden_does_not_hide_a_shared_account(shared: Shared) -> None:
    await shared.signs_in("m")
    await shared.reads()
    await shared.set_hidden("Mallory", True)
    reception = await shared.signs_in("r")
    assert await shared.reads() == ["Reception"]
    await shared.signs_out(reception)
    assert await shared.reads() == ["Reception"]
    await shared.set_hidden("Mallory", False)
    assert await shared.fetching.names() == BOTH


async def test_a_hidden_shared_account_hides_nobody_who_signs_in(shared: Shared) -> None:
    await shared.signs_in("m")
    await shared.reads()
    await shared.set_hidden("Reception", True)
    await shared.signs_in("r")
    assert await shared.reads() == ["Mallory"]
    # And shown again is only who an administrator shows.
    await shared.set_hidden("Mallory", True)
    await shared.set_hidden("Mallory", False)
    assert await shared.fetching.names() == ["Mallory"]


async def test_signing_in_to_a_hidden_account_hides_nobody(shared: Shared) -> None:
    """Though it is all they have, and theirs alone."""
    await shared.fetching.acme.entry("Max", member_id=shared.mallory)
    await shared.reads()
    await shared.set_hidden("Reception", True)
    login = await shared.signs_in("r")
    for _ in range(2):
        assert await shared.reads() == ["Mallory", "Max"]
    assert await shared.linked() == {"Max": shared.mallory}
    # Shown again it is theirs, and the two are one.
    await shared.set_hidden("Reception", False)
    assert await shared.reads() == BOTH
    await shared.signs_out(login)
    assert await shared.reads() == ["Mallory", "Max", "Reception"]


async def test_nobody_hides_who_stays_signed_in_there(shared: Shared) -> None:
    """The account is hidden because of the one who leaves it."""
    acme = shared.fetching.acme
    ann = await acme.member("Ann")
    await acme.entry("Ann", member_id=ann)
    await _hidden_member(shared)
    hids = await shared.signs_in("sales")
    anns = await shared.signs_in("sales", ann)
    shared.fetching.there.people_.append(person("sales", "Sales desk"))
    assert await shared.reads() == ["Ann", *BOTH]
    await shared.signs_out(hids)
    assert await shared.reads() == ["Ann", *BOTH]
    await shared.signs_out(anns)
    await shared.signs_in("m", ann)
    # As one with her own account, which says the name.
    assert await shared.reads() == BOTH
    assert (await shared.linked())["Mallory"] == ann


async def test_an_account_of_two_members_is_neithers(shared: Shared) -> None:
    ben = await shared.fetching.acme.member("Ben")
    await shared.signs_in("r", ben)
    assert await shared.reads() == BOTH
    assert await shared.linked() == {"Reception": ben}
    again = await shared.signs_in("r")
    # Mallory's own is not linked either: it is one of two of theirs.
    await shared.signs_in("m")
    await shared.reads()
    assert await shared.linked() == {}
    await shared.signs_out(again)
    await shared.reads()
    assert await shared.linked() == {"Mallory": shared.mallory, "Reception": ben}


async def test_one_account_that_is_all_two_members_have(shared: Shared) -> None:
    await shared.signs_in("r", await shared.fetching.acme.member("Ben"))
    await shared.signs_in("r")
    await shared.reads()
    assert await shared.linked() == {}


async def _hidden_member(shared: Shared) -> None:
    """Hidden before anybody was fetched, by their account in oc8."""
    await shared.fetching.acme.entry("Mal", member_id=shared.mallory)
    await shared.set_hidden("Mal", True)


@pytest.mark.parametrize("accounts", ["m", "mr"])
async def test_a_new_entry_of_a_hidden_member_is_hidden(shared: Shared, accounts: str) -> None:
    """In doubt also a reception's: an administrator sees it and can show it."""
    for one in accounts:
        await shared.signs_in(one)
    await _hidden_member(shared)
    assert await shared.reads() == [one for one in BOTH if one[0].lower() not in accounts]
    for name in BOTH:
        await shared.set_hidden(name, False)
        assert name in await shared.fetching.names()
    # Shown is shown, whatever the next readings find.
    for _ in range(2):
        assert set(BOTH) <= set(await shared.reads())


async def test_who_was_shown_stays_so_when_they_get_a_link(shared: Shared) -> None:
    """With two accounts it had none, and hidden is still the member."""
    await shared.signs_in("m")
    reception = await shared.signs_in("r")
    await _hidden_member(shared)
    assert await shared.reads() == []
    await shared.set_hidden("Mallory", False)
    await shared.signs_out(reception)
    assert await shared.reads() == ["Mallory"]
    # What was typed of them is hidden as before.
    assert await shared.linked() == {"Mal": shared.mallory}


@pytest.mark.parametrize("first", ["hidden", "signed in"])
@pytest.mark.parametrize("accounts", ["r", "mr"])
async def test_who_is_in_the_list_stays_in_it(shared: Shared, accounts: str, first: str) -> None:
    """Whoever signs in there, hidden before or after it."""
    assert await shared.reads() == BOTH
    if first == "hidden":
        await _hidden_member(shared)
    for one in accounts:
        await shared.signs_in(one)
    if first == "signed in":
        await _hidden_member(shared)
    assert await shared.reads() == BOTH
    assert await shared.reads() == BOTH


async def test_hidden_by_their_link_they_stay_so_without_it(shared: Shared) -> None:
    await shared.signs_in("m")
    await shared.reads()
    await _hidden_member(shared)
    assert await shared.fetching.names() == ["Reception"]
    await shared.signs_in("r")
    assert await shared.reads() == ["Reception"]
    async with shared.fetching.acme.app_session(shared.fetching.acme.tenant) as db:
        assert f"microsoft:{TID}:m" in set(await db.scalars(select(m.DirectoryHidden.key)))


async def test_the_same_account_twice_is_one(shared: Shared) -> None:
    for _ in range(2):
        await shared.signs_in("m")
    # Nor does one count that is not in the directory.
    await shared.signs_in("guest")
    await shared.reads()
    assert await shared.linked() == {"Mallory": shared.mallory}


async def test_a_member_changes_from_one_account_to_another(shared: Shared) -> None:
    """Whichever of the two is written first."""
    first, second = await shared.signs_in("m"), None
    for there, name in (("r", "Reception"), ("m", "Mallory"), ("r", "Reception")):
        await shared.reads()
        await shared.signs_out(second or first)
        second = await shared.signs_in(there)
        await shared.reads()
        assert await shared.linked() == {name: shared.mallory}


async def test_a_second_account_while_it_is_read(shared: Shared) -> None:
    await shared.signs_in("m")
    await shared.reads()
    await shared.set_hidden("Mallory", True)

    async def before(n: int) -> None:
        if n == 1:
            await shared.signs_in("r")

    shared.fetching.there.before = before
    assert await shared.reads() == ["Reception"]
    assert await shared.linked() == {}


async def _open_transactions(one: Fetching) -> list[str]:
    """The last thing that each of them did."""
    idle = "SELECT query FROM pg_stat_activity WHERE state LIKE 'idle in transaction%'"
    async with one.acme.app_session(one.acme.tenant) as db:
        return list(await db.scalars(text(idle)))


async def test_the_reading_has_none_open_while_it_gets_a_token(fetching: Fetching) -> None:
    """Only the renewal itself has one, on a connection beside the pool, so that nobody
    else renews it too."""
    seen: list[list[str]] = []
    held: list[int] = []

    async def before_token() -> None:
        seen.append(await _open_transactions(fetching))
        held.append(get_engine().pool.checkedout())  # type: ignore[attr-defined]

    fetching.there.before_token = before_token
    fetching.there.people_ = _many(1)
    assert await fetching.read() == "ready"
    assert ([len(one) for one in seen], held) == ([1], [0])
    # It is kept, for the next one.
    assert await fetching.read(NOW + DAY) == "ready"
    assert (fetching.there.tokens, fetching.there.readings) == (1, 2)


async def test_nobody_reads_it_twice_at_once(fetching: Fetching) -> None:
    fetching.there.people_ = _many(3)
    inside, on = asyncio.Event(), asyncio.Event()

    async def before(n: int) -> None:
        inside.set()
        await on.wait()

    fetching.there.before = before
    first = asyncio.create_task(fetching.read())
    await inside.wait()
    assert (await fetching.status()).state == "reading"
    async with asyncio.timeout(10):
        assert await fetching.read() is None
    # Asked for in the meantime: the one under way is the answer.
    assert await _ask(fetching)
    assert (await fetching.status()).state == "reading"
    # No transaction is open while the directory is asked.
    assert await _open_transactions(fetching) == []
    on.set()
    assert await first == "ready"
    assert fetching.there.readings == 1


async def test_of_many_who_begin_together_one_reads(fetching: Fetching) -> None:
    fetching.there.people_ = _many(1)
    for at in (NOW, NOW + DAY):
        ended = await asyncio.gather(*(fetching.read(at) for _ in range(6)))
        assert sorted(ended, key=str) == [None] * 5 + ["ready"]
    assert fetching.there.readings == 2


async def test_a_process_that_died_holds_it_up_for_a_while(fetching: Fetching) -> None:
    fetching.there.people_ = _many(1)

    async def before(n: int) -> None:
        raise asyncio.CancelledError

    fetching.there.before = before
    with pytest.raises(asyncio.CancelledError):
        await fetching.read()
    # It said so when it was stopped.
    fetching.there.before = None
    async with fetching.acme.app_session(fetching.acme.tenant) as db:
        await db.execute(
            update(m.DirectorySource).values(claim=uuid.uuid4(), claimed_until=NOW + sync.CLAIM)
        )
    assert await fetching.read(NOW + sync.CLAIM - MINUTE) is None
    assert await fetching.read(NOW + sync.CLAIM) == "ready"


# -------------------------------------------------------------------- what goes wrong


@pytest.mark.parametrize(
    ("exc", "state", "again"),
    [
        (RuntimeError(SECRET), "failed", MINUTE),
        (Busy(3600), "failed", dt.timedelta(hours=1)),
        (Busy(10**9), "failed", dt.timedelta(hours=6)),
        (LoginRefused(), "failed", MINUTE),
        (ScopeMissing(), "needs_consent", DAY),
    ],
)
async def test_one_that_breaks_off_changes_nothing(
    fetching: Fetching,
    caplog: pytest.LogCaptureFixture,
    exc: Exception,
    state: str,
    again: dt.timedelta,
) -> None:
    caplog.set_level(logging.DEBUG)
    fetching.there.people_ = _many(4)
    await fetching.read()
    fetching.there.people_ = [person("0", SECRET, department=SECRET), *_many(3, 10)]
    fetching.there.fail(exc, at=3)
    at = NOW + DAY
    assert await fetching.read(at) == state
    assert await fetching.names() == [f"Person 00{n}" for n in range(4)]
    now = await fetching.status(at)
    assert (now.state, now.read_at, now.people) == (state, NOW, 4)
    row = await fetching.row()
    assert row is not None and row.next_at == at + again
    fetching.there.before = None
    assert await fetching.read(at + again) == "ready"
    assert (await fetching.names())[0] == SECRET
    ours = [one for one in caplog.records if one.name.startswith("oc8.directory")]
    assert ours
    for one in ours:
        assert SECRET not in one.getMessage()
        assert one.exc_info is None


@pytest.mark.parametrize(
    "exc", [OAuthReauthRequired(SECRET), OAuthExchangeFailed(SECRET), RuntimeError(SECRET)]
)
async def test_a_login_without_a_token(
    fetching: Fetching, caplog: pytest.LogCaptureFixture, exc: Exception
) -> None:
    fetching.there.no_token = exc
    assert await fetching.read() == "failed"
    assert fetching.there.readings == 0
    assert SECRET not in caplog.text


async def test_failing_again_it_waits_longer(fetching: Fetching) -> None:
    fetching.there.fail(RuntimeError())
    at = NOW
    for wait in (1, 2, 4):
        await fetching.read(at)
        row = await fetching.row()
        assert row is not None and row.next_at == at + wait * MINUTE
        at = row.next_at


async def test_one_that_does_not_end(fetching: Fetching, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sync, "LONGEST_S", 0.05)
    fetching.there.people_ = _many(1)

    async def before(n: int) -> None:
        await asyncio.sleep(60)

    fetching.there.before = before
    assert await fetching.read() == "failed"
    monkeypatch.setattr(sync, "LONGEST_S", 60.0)
    monkeypatch.setattr(sync, "MOST_FETCHED", 2)
    fetching.there.before = None
    fetching.there.people_ = _many(3)
    assert await fetching.read(NOW + DAY) == "failed"
    assert await fetching.names() == []


# ----------------------------------------------------------------- fewer than half


async def test_fewer_than_half_is_asked_about(fetching: Fetching) -> None:
    fetching.there.people_ = _many(5)
    await fetching.read()
    fetching.there.people_ = _many(2)
    assert await fetching.read(NOW + DAY) == "asks"
    assert len(await fetching.names()) == 5
    now = await fetching.status()
    assert (now.state, now.read_at, now.people, now.found) == ("asks", NOW, 5, 2)
    # It is asked the next day again, and more than half of them is no question.
    fetching.there.people_ = _many(3)
    assert await fetching.read(NOW + 2 * DAY) == "ready"
    assert len(await fetching.names()) == 3
    assert (await fetching.status()).found is None


async def test_nobody_at_all_is_asked_about_too(fetching: Fetching) -> None:
    fetching.there.people_ = _many(1)
    await fetching.read()
    # One with a name that nobody can read is none.
    fetching.there.people_ = [person("0", "\u200b")]
    assert await fetching.read(NOW + DAY) == "asks"
    assert (await fetching.status()).found == 0


async def test_accepting_what_was_seen(fetching: Fetching) -> None:
    fetching.there.people_ = _many(10)
    await fetching.read()
    assert not await _accept(fetching, 0)
    fetching.there.people_ = _many(4)
    await fetching.read(NOW + DAY)
    assert await _accept(fetching, 4)
    # Not twice, and nothing is taken over before it was read once more.
    assert not await _accept(fetching, 4)
    assert (await fetching.status()).state == "waiting"
    assert len(await fetching.names()) == 10
    # Fewer than were seen: asked anew.
    fetching.there.people_ = _many(3)
    assert await fetching.read() == "asks"
    assert (await fetching.status()).found == 3
    assert await _accept(fetching, 3)
    # More are fine, and what comes after it is asked about again.
    fetching.there.people_ = _many(4)
    assert await fetching.read() == "ready"
    assert len(await fetching.names()) == 4
    fetching.there.people_ = _many(1)
    assert await fetching.read(NOW + 3 * DAY) == "asks"
    fetching.there.people_ = _many(20)
    assert await fetching.read(NOW + 4 * DAY) == "ready"
    fetching.there.people_ = _many(5)
    assert await fetching.read(NOW + 5 * DAY) == "asks"
    async with fetching.acme.app_session(fetching.acme.tenant) as db:
        said = await db.scalars(
            select(m.AuditEvent.resource).where(m.AuditEvent.action == "directory.reading.accepted")
        )
        assert list(said) == [{"found": 4}, {"found": 3}]


async def test_only_what_was_asked_about_is_accepted(fetching: Fetching) -> None:
    fetching.there.people_ = _many(10)
    await fetching.read()
    fetching.there.people_ = _many(4)
    await fetching.read(NOW + DAY)
    for other in (3, 5):
        assert not await _accept(fetching, other)
    fetching.there.people_ = []
    assert await fetching.read(NOW + 2 * DAY) == "asks"
    # That nobody works there any more is not to be said: it is switched off then.
    assert not await _accept(fetching, 0)


@pytest.mark.parametrize("exc", [RuntimeError(), ScopeMissing()])
async def test_an_acceptance_ends_with_a_reading_that_fails(
    fetching: Fetching, exc: Exception
) -> None:
    fetching.there.people_ = _many(10)
    await fetching.read()
    fetching.there.people_ = _many(4)
    await fetching.read(NOW + DAY)
    assert await _accept(fetching, 4)
    fetching.there.fail(exc)
    assert await fetching.read() in ("failed", "needs_consent")
    fetching.there.before = None
    assert await fetching.read(NOW + 2 * DAY) == "asks"
    assert len(await fetching.names()) == 10


async def test_asking_for_a_reading_accepts_nothing(fetching: Fetching) -> None:
    fetching.there.people_ = _many(10)
    await fetching.read()
    fetching.there.people_ = _many(4)
    await fetching.read(NOW + DAY)
    assert await _accept(fetching, 4)
    assert await _ask(fetching)
    assert await fetching.read() == "asks"


# ----------------------------------------------------------- hidden people (C13, C15)


@pytest.mark.parametrize(
    "hidden", ["the typed entry", "the fetched one, linked", "the fetched one, not linked"]
)
async def test_somebody_is_hidden_while_it_is_read(fetching: Fetching, hidden: str) -> None:
    """All of the person, as far as the last reading said that it is one."""
    acme = fetching.acme
    anna = await acme.member("Anna K.")
    entry = await acme.entry("Anna", member_id=anna)
    if hidden != "the typed entry":
        link = anna if hidden == "the fetched one, linked" else None
        entry = await acme.fetched("Anna Klein", there=f"{TID}:a", member_id=link)
    await signed_in(acme, anna, f"{TID}:a")
    fetching.there.people_ = [person("a", "Anna Klein"), person("b", "Ben")]

    async def before(n: int) -> None:
        if n == 2:
            async with acme.app_session(acme.tenant) as db:
                await store.change(db, _admin(acme.tenant), entry, {"hidden": True})

    fetching.there.before = before
    assert await fetching.read() == "ready"
    theirs = f"microsoft:{TID}:a"
    if hidden == "the fetched one, not linked":
        assert await fetching.names() == ["Anna", "Ben"]
        assert await _kept(fetching) == {theirs}
        return
    assert await fetching.names() == ["Ben"]
    # All of her is kept with the reading itself, not at the next change.
    assert await _kept(fetching) == {theirs, f"member:{anna}", *await _typed(acme)}


async def test_a_hide_that_has_not_ended_is_waited_for(fetching: Fetching) -> None:
    acme = fetching.acme
    anna = await acme.member("Anna K.")
    typed = await acme.entry("Anna", member_id=anna)
    await signed_in(acme, anna, f"{TID}:a")
    fetching.there.people_ = [person("a", "Anna Klein")]
    async with acme.app_session(acme.tenant) as db:

        async def before(n: int) -> None:
            if n == 0:
                await store.change(db, _admin(acme.tenant), typed, {"hidden": True})

        fetching.there.before = before
        reading = asyncio.create_task(fetching.read())
        done, _ = await asyncio.wait({reading}, timeout=1)
        assert not done
    assert await reading == "ready"
    assert await fetching.names() == []
    assert f"microsoft:{TID}:a" in await _kept(fetching)


async def _kept(one: Fetching) -> set[str]:
    async with one.acme.app_session(one.acme.tenant) as db:
        return set(await db.scalars(select(m.DirectoryHidden.key)))


async def _typed(acme: Firm) -> set[str]:
    async with acme.app_session(acme.tenant) as db:
        row = m.DirectoryPerson
        return {
            f"hand:{one}" for one in await db.scalars(select(row.there).filter_by(source="hand"))
        }


async def test_switching_off_that_has_not_ended_is_waited_for(fetching: Fetching) -> None:
    acme = fetching.acme
    fetching.there.people_ = [person("a", "Anna")]
    async with acme.app_session(acme.tenant) as db:

        async def before(n: int) -> None:
            if n == 0:
                await one_at_a_time(db, acme.tenant)

        fetching.there.before = before
        reading = asyncio.create_task(fetching.read())
        done, _ = await asyncio.wait({reading}, timeout=1)
        assert not done
        # The reading holds nothing that this needs: neither stops the other.
        async with asyncio.timeout(0.5):
            assert await source.switch(db, _admin(acme.tenant), on=False)
    assert await reading is None
    assert await _rows(fetching) == (0, 0)


# ---------------------------------------------------- switched off, or no login any more


async def _rows(one: Fetching) -> tuple[int, int]:
    async with one.acme.app_session(one.acme.tenant) as db:
        counts = [
            await db.scalar(select(func.count()).select_from(table))
            for table in (m.DirectoryPerson, m.DirectorySource)
        ]
    return counts[0] or 0, counts[1] or 0


@pytest.mark.parametrize("how", ["switched off", "login removed"])
async def test_what_was_fetched_goes(fetching: Fetching, how: str) -> None:
    acme = fetching.acme
    await acme.entry("Typed")
    fetching.there.people_ = [person("a", "Anna"), person("b", "Ben")]
    await fetching.read()
    async with acme.app_session(acme.tenant) as db:
        anna = await db.scalar(select(m.DirectoryPerson.id).where(m.DirectoryPerson.name == "Anna"))
        assert anna is not None
        await store.change(db, _admin(acme.tenant), anna, {"hidden": True})
    if how == "switched off":
        await _switch(fetching, False)
        now = await fetching.status()
        assert (now.state, now.people, now.read_at) == ("waiting", 0, None)
    else:
        await _remove_login(fetching)
        async with acme.app_session(acme.tenant) as db:
            assert await source.status(db, acme.tenant, now=NOW) is None
            assert not await source.ask_to_read(db, acme.tenant, now=NOW)
    assert await _rows(fetching) == (1, 0)
    assert await fetching.read(NOW + DAY) is None
    # Back again, and who was hidden is so still.
    if how == "switched off":
        await _switch(fetching, True)
    else:
        await app_login(acme, "another")
    assert await fetching.read(NOW + MINUTE) == "ready"
    assert await fetching.names() == ["Ben", "Typed"]


@pytest.mark.parametrize("how", ["switched off", "login removed", "off and on", "restored"])
async def test_a_reading_under_way_writes_nothing_more(fetching: Fetching, how: str) -> None:
    fetching.there.people_ = [person("a", "Anna")]

    async def before(n: int) -> None:
        if n != 1:
            return
        if how == "login removed":
            await _remove_login(fetching)
        elif how == "restored":
            await _restore(fetching, await _export(fetching.acme.app_session, fetching.acme.tenant))
        else:
            await _switch(fetching, False)
            if how == "off and on":
                await _switch(fetching, True)

    fetching.there.before = before
    assert await fetching.read() is None
    assert await _rows(fetching) == (0, 0)


@pytest.mark.parametrize(
    "without_a_word", ["DELETE FROM oauth_connection", "UPDATE organization SET settings = '{}'"]
)
async def test_whoever_changes_it_without_a_word(fetching: Fetching, without_a_word: str) -> None:
    fetching.there.people_ = [person("a", "Anna")]

    async def before(n: int) -> None:
        async with fetching.acme.app_session(fetching.acme.tenant) as db:
            await db.execute(text(without_a_word))

    fetching.there.before = before
    assert await fetching.read() is None
    assert (await _rows(fetching))[0] == 0


async def test_one_that_took_too_long_is_not_listened_to(fetching: Fetching) -> None:
    """Its claim ran out, and another has read since."""
    fetching.there.people_ = [person("a", "Old")]
    inside, on = asyncio.Event(), asyncio.Event()

    async def before(n: int) -> None:
        if n == 1:
            inside.set()
            await on.wait()

    fetching.there.before = before
    first = asyncio.create_task(fetching.read())
    await inside.wait()
    fetching.there.before = None
    fetching.there.people_ = [person("a", "New")]
    assert await fetching.read(NOW + sync.CLAIM) == "ready"
    on.set()
    assert await first is None
    assert await fetching.names() == ["New"]


async def test_a_login_that_leads_to_another_company(fetching: Fetching) -> None:
    acme = fetching.acme
    fetching.there.people_ = _many(5)
    await fetching.read()

    async def lead_to(tid: str) -> None:
        async with acme.app_session(acme.tenant) as db:
            login = await db.get_one(m.OAuthConnection, fetching.login)
            login.azure_tenant_id = tid
            await login_edited(db, login)

    # Written otherwise it is the same one.
    await lead_to(f" {TID.upper()} ")
    assert len(await fetching.names()) == 5
    await lead_to("22222222-2222-4222-8222-222222222222")
    assert await _rows(fetching) == (0, 0)
    fetching.there.people_ = _many(1)
    assert await fetching.read() == "ready"


async def test_a_login_that_was_mended_is_tried_at_once(fetching: Fetching) -> None:
    fetching.there.fail(ScopeMissing())
    assert await fetching.read() == "needs_consent"
    async with fetching.acme.app_session(fetching.acme.tenant) as db:
        await login_edited(db, await db.get_one(m.OAuthConnection, fetching.login))
    assert (await fetching.status()).state == "waiting"
    fetching.there.before = None
    assert await fetching.read(NOW + MINUTE) == "ready"


async def test_which_login_reads(fetching: Fetching) -> None:
    acme = fetching.acme
    fetching.there.people_ = _many(4)
    await fetching.read()
    other = await app_login(acme, "other", "22222222-2222-4222-8222-222222222222")
    same = await app_login(
        acme,
        "same",
        grant_type="client_certificate",
        expires_at=dt.datetime.now(dt.UTC) + dt.timedelta(hours=1),
    )
    async with acme.app_session(acme.tenant) as db:
        (await db.get_one(m.OAuthConnection, fetching.login)).status = "needs_reauth"
    # Another of the same company, and never the one of another.
    await fetching.read(NOW + DAY)
    row = await fetching.row()
    assert row is not None and row.login_id == same
    await _remove_login(fetching, other)
    assert len(await fetching.names()) == 4
    await _remove_login(fetching, same)
    assert await fetching.names() == []


@pytest.mark.parametrize(
    "fields",
    [
        {"provider": "google", "grant_type": "service_account", "azure_tenant_id": None},
        {"grant_type": "authorization_code"},
        {"status": "revoked"},
        "owned",
    ],
)
async def test_no_login_that_could_read_it(acme: Any, there: There, fields: Any) -> None:
    await enable_plugin_row(acme.app_session, acme.tenant, CAPA)
    if fields == "owned":
        fields = {"owner_member_id": await acme.member("Anna")}
    one = Fetching(acme, there, await app_login(acme, **fields))
    async with acme.app_session(acme.tenant) as db:
        assert await source.status(db, acme.tenant, now=NOW) is None
    assert await one.read() is None and there.readings == 0


async def _capa(one: Fetching, status: str) -> None:
    async with one.acme.app_session(one.acme.tenant) as db:
        await db.execute(update(m.CapaInstallation).values(status=status))


async def test_only_of_a_capa_that_is_switched_on(fetching: Fetching) -> None:
    await _capa(fetching, "installed")
    async with fetching.acme.app_session(fetching.acme.tenant) as db:
        assert await source.status(db, fetching.acme.tenant, now=NOW) is None
    assert await fetching.read() is None


async def test_with_the_capa_off_the_list_stays_as_it_is(fetching: Fetching) -> None:
    fetching.there.people_ = _many(10)
    await fetching.read()
    fetching.there.people_ = _many(4)
    assert await fetching.read(NOW + DAY) == "asks"
    await _capa(fetching, "installed")
    now = await fetching.status()
    assert (now.state, now.read_at, now.people, now.found) == ("not_enabled", NOW, 10, None)
    # Neither is anything done that a page from before may still ask for.
    assert not await _accept(fetching, 4) and not await _ask(fetching)
    assert await fetching.read(NOW + 30 * DAY) is None
    assert len(await fetching.names()) == 10 and fetching.there.readings == 2
    await _capa(fetching, "enabled")
    assert (await fetching.status()).state == "asks"
    # The login gone, they go, whether it is on or not.
    await _capa(fetching, "installed")
    await _remove_login(fetching)
    assert await _rows(fetching) == (0, 0)
    async with fetching.acme.app_session(fetching.acme.tenant) as db:
        assert await source.status(db, fetching.acme.tenant, now=NOW) is None


async def test_the_capa_goes_off_while_it_is_read(fetching: Fetching) -> None:
    fetching.there.people_ = _many(3)
    await fetching.read()
    fetching.there.people_ = _many(9)

    async def before(n: int) -> None:
        if n == 1:
            await _capa(fetching, "installed")

    fetching.there.before = before
    assert await fetching.read(NOW + DAY) is None
    assert len(await fetching.names()) == 3
    assert (await fetching.status()).state == "not_enabled"
    # On again nobody waits for the one that was given up.
    fetching.there.before = None
    await _capa(fetching, "enabled")
    assert await fetching.read(NOW + DAY) == "ready"
    assert len(await fetching.names()) == 9


async def _restore(one: Fetching, data: bytes) -> None:
    async with one.acme.app_session(one.acme.tenant) as db:
        await restore_from_archive(
            db,
            tenant_id=one.acme.tenant,
            archive_bytes=data,
            passphrase=None,
            actor_type="operator",
            actor_id=None,
        )


async def test_after_a_restore_it_is_read_anew(fetching: Fetching) -> None:
    fetching.there.people_ = _many(4)
    await fetching.read()
    data = await _export(fetching.acme.app_session, fetching.acme.tenant)
    assert "directory_source" not in _read(data)[1]
    await _restore(fetching, data)
    assert await _rows(fetching) == (0, 0)
    fetching.there.people_ = _many(1)
    assert await fetching.read(NOW + MINUTE) == "ready"


# ---------------------------------------------------------------------- the runner


async def test_the_runner_reads_and_stops(
    fetching: Fetching, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sync, "TICK_S", 0.05)
    fetching.there.people_ = _many(2)
    stop = asyncio.Event()
    running = asyncio.create_task(sync.run_directory_sync(stop))
    try:
        async with asyncio.timeout(20):
            while len(await fetching.names()) < 2:  # noqa: ASYNC110
                await asyncio.sleep(0.05)
        # One that is under way when everything stops is let go of, for the next process.
        inside = asyncio.Event()

        async def before(n: int) -> None:
            inside.set()
            await asyncio.sleep(60)

        fetching.there.before = before
        assert await _ask(fetching)
        async with asyncio.timeout(20):
            await inside.wait()
    finally:
        stop.set()
        async with asyncio.timeout(20):
            await running
    row = await fetching.row()
    assert row is not None and row.claimed_until is None and row.state == "waiting"


async def test_what_a_capa_may_register() -> None:
    contrib = PluginContributions("x")
    for wrong in (
        {"key": "", "source": There(), "credential_type": "a"},
        {"key": "k", "source": object(), "credential_type": "a"},
        {"key": "k", "source": There(), "credential_type": ""},
        {"key": "hand", "source": There(), "credential_type": "a"},
    ):
        with pytest.raises(ValueError):
            contrib.add_directory_source(wrong.pop("key"), wrong.pop("source"), **wrong)  # type: ignore[arg-type]

"""Whoever an administrator hides is in no answer until they are shown again, whatever
happens to them in between and in whatever order. And no member hides or shows anybody."""

from __future__ import annotations

import asyncio
import datetime as dt
import itertools
import random
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

import pytest
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m
from oc8.auth.password import hash_password
from oc8.auth.principal import Principal
from oc8.authz.scope import subject_uuid_for
from oc8.backup.service import restore_from_archive
from oc8.directory.read import MOST_PEOPLE
from oc8.directory.store import (
    Entry,
    FetchedPerson,
    add,
    change,
    entries,
    remove,
    replace_fetched,
)
from tests.backup.test_oscar_chats_stay_out import _export
from tests.backup.test_restore_service import _kek  # noqa: F401
from tests.conftest import AppSessionFactory
from tests.connections.helpers import api, headers
from tests.directory.rows import Firm, firm

pytestmark = pytest.mark.asyncio

BEN = ("Ben", None, None)


def _hers(member: uuid.UUID | None) -> FetchedPerson:
    return FetchedPerson("anna", "Anna Klein", members=frozenset({member} if member else ()))


async def _restore(acme: Firm, data: bytes) -> None:
    async with acme.app_session(acme.tenant) as db:
        await restore_from_archive(
            db,
            tenant_id=acme.tenant,
            archive_bytes=data,
            passphrase=None,
            actor_type="operator",
            actor_id=None,
        )


@dataclass
class Anna:
    """One person: at Microsoft, as a member of oc8, and as an administrator typed her."""

    acme: Firm
    member: uuid.UUID | None = None
    #: She signed in to Microsoft in oc8.
    signed_in: bool = True
    typed: uuid.UUID | None = None
    count: int = 0

    @property
    def admin(self) -> Principal:
        return Principal(
            subject="admin", tenant_id=self.acme.tenant, role="org_admin", kind="operator"
        )

    async def read(self, *, without_her: bool = False, nobody: bool = False) -> None:
        there = [FetchedPerson("ben", "Ben")]
        if not without_her:
            link = self.member if self.signed_in else None
            there.append(_hers(link))
        async with self.acme.app_session(self.acme.tenant) as db:
            await replace_fetched(db, self.acme.tenant, "microsoft", [] if nobody else there)

    async def listed(self) -> list[Entry]:
        async with self.acme.app_session(self.acme.tenant) as db:
            found = await entries(db, self.acme.tenant, text="", after=None, limit=MOST_PEOPLE)
            return found.items

    async def hidden(self) -> list[uuid.UUID]:
        return [one.id for one in await self.listed() if one.hidden]

    async def set_hidden(self, id_: uuid.UUID, hidden: bool) -> None:
        async with self.acme.app_session(self.acme.tenant) as db:
            told = await change(db, self.admin, id_, {"hidden": hidden})
            assert told is not None and told.hidden is hidden

    # ------------------------------------------------------------------ what happens

    async def signs_in_there(self) -> None:
        self.signed_in = True
        await self.read()

    async def signs_out_there(self) -> None:
        self.signed_in = False
        await self.read()

    async def removed_and_back(self) -> None:
        """As a member nobody has hidden: that is for an administrator to do."""
        if self.member is None:
            return
        async with self.acme.app_session(self.acme.tenant) as db:
            (await db.get_one(m.OrgMember, self.member)).deleted_at = dt.datetime.now(dt.UTC)
        assert await self.acme.shown() == [BEN]
        self.member = await self.acme.member("Anna K.")
        await self.signs_in_there()
        assert await self.acme.shown() == [BEN]
        async with self.acme.app_session(self.acme.tenant) as db:
            typed = {"name": "Anna", "member_id": self.member, "hidden": True}
            self.typed = (await add(db, self.admin, typed)).id
        await self.signs_in_there()

    async def missing_and_back(self) -> None:
        await self.read(without_her=True)
        assert await self.acme.shown() == [BEN]
        await self.read()

    async def off_and_on(self) -> None:
        """Whoever was fetched goes with it."""
        await self.read(nobody=True)
        assert await self.acme.shown() == []
        await self.read()

    async def typed_goes(self) -> None:
        if self.typed is not None:
            async with self.acme.app_session(self.acme.tenant) as db:
                assert await remove(db, self.admin, self.typed)
            self.typed = None

    async def typed_anew(self) -> None:
        await self.typed_goes()
        if self.member is not None:
            async with self.acme.app_session(self.acme.tenant) as db:
                typed = {"name": "Anna", "member_id": self.member}
                self.typed = (await add(db, self.admin, typed)).id

    async def typed_is_nobodys(self) -> None:
        await self._link(None)

    async def typed_is_hers(self) -> None:
        await self._link(self.member)

    async def _link(self, member: uuid.UUID | None) -> None:
        if self.typed is not None:
            async with self.acme.app_session(self.acme.tenant) as db:
                await change(db, self.admin, self.typed, {"member_id": member})

    async def renamed(self) -> None:
        if self.member is not None:
            self.count += 1
            async with self.acme.app_session(self.acme.tenant) as db:
                await db.execute(
                    update(m.OrgMember)
                    .where(m.OrgMember.id == self.member)
                    .values(display_name=f"A{self.count}", email=f"a{self.count}@acme.test")
                )

    async def restored(self) -> None:
        await _restore(self.acme, await _export(self.acme.app_session, self.acme.tenant))
        assert await self.acme.shown() == []
        await self.read()


Step = Callable[[Anna], Awaitable[None]]
QUICK: tuple[Step, ...] = (
    Anna.signs_in_there,
    Anna.signs_out_there,
    Anna.removed_and_back,
    Anna.missing_and_back,
    Anna.off_and_on,
    Anna.typed_goes,
    Anna.typed_anew,
    Anna.typed_is_nobodys,
    Anna.typed_is_hers,
    Anna.renamed,
)
STARTS = ("typed one hidden", "fetched one hidden", "nothing typed", "no member")


async def _anna(app_session: AppSessionFactory, start: str) -> Anna:
    acme = await firm(app_session)
    anna = Anna(acme)
    if start != "no member":
        anna.member = await acme.member("Anna K.")
    await anna.read()
    if start in ("typed one hidden", "fetched one hidden"):
        await anna.typed_anew()
    wanted = "hand" if start == "typed one hidden" else "microsoft"
    [row] = [
        one.id
        for one in await anna.listed()
        if (one.name or "").startswith("Anna") and one.source == wanted
    ]
    await anna.set_hidden(row, True)
    assert await acme.shown() == [BEN]
    return anna


def _name(step: Step) -> str:
    return str(getattr(step, "__name__", step))


async def _through(anna: Anna, steps: tuple[Step, ...]) -> None:
    done: list[str] = []
    for step in steps:
        done.append(_name(step))
        await step(anna)
        assert await anna.acme.shown() == [BEN], done
    # What is no longer linked is shown one by one, and then nothing of her stays behind.
    while hidden := await anna.hidden():
        await anna.set_hidden(random.Random(str(done)).choice(hidden), False)
        assert len(await anna.hidden()) < len(hidden), done
    await anna.signs_in_there()
    assert await anna.hidden() == [], done
    assert ("Anna Klein", None, None) in await anna.acme.shown(), done


@pytest.mark.parametrize("start", STARTS)
@pytest.mark.parametrize("first", QUICK)
async def test_nobody_hidden_shows_again(
    app_session: AppSessionFactory, start: str, first: Step
) -> None:
    """Some of all orders of three."""
    others = list(itertools.permutations([one for one in QUICK if one is not first], 2))
    drawn = random.Random(f"{start}{_name(first)}").sample(others, 2)
    for rest in drawn:
        await _through(await _anna(app_session, start), (first, *rest))


@pytest.mark.parametrize("start", STARTS)
@pytest.mark.parametrize("seed", range(3))
async def test_nobody_hidden_shows_again_after_a_restore(
    app_session: AppSessionFactory, start: str, seed: int
) -> None:
    """Long ones, each with two restores somewhere."""
    drawn = random.Random(f"{start}{seed}")
    steps = [*drawn.choices(QUICK, k=8), Anna.restored, Anna.restored]
    drawn.shuffle(steps)
    await _through(await _anna(app_session, start), tuple(steps))


async def test_who_comes_back_as_another_member_is_not_hidden_by_signing_in(
    app_session: AppSessionFactory,
) -> None:
    """Their account at Microsoft stays hidden, and what is new of them is seen."""
    anna = await _anna(app_session, "nothing typed")
    async with app_session(anna.acme.tenant) as db:
        (await db.get_one(m.OrgMember, anna.member)).deleted_at = dt.datetime.now(dt.UTC)
    anna.member = await anna.acme.member("Anna K.")
    await anna.typed_anew()
    for _ in range(2):
        await anna.signs_in_there()
        assert await anna.acme.shown() == [("Anna", None, None), BEN]


async def test_a_backup_from_before_does_not_show_them(app_session: AppSessionFactory) -> None:
    acme = await firm(app_session)
    anna = Anna(acme, member=await acme.member("Anna K."))
    await anna.typed_anew()
    before = await _export(app_session, acme.tenant)
    assert anna.typed is not None
    await anna.set_hidden(anna.typed, True)
    await _restore(acme, before)
    assert await acme.shown() == []


async def test_what_a_backup_has_of_a_hidden_member_is_hidden_for_good(
    app_session: AppSessionFactory,
) -> None:
    """It has an entry that was not there when they were hidden."""
    acme = await firm(app_session)
    anna = Anna(acme, member=await acme.member("Anna K."))
    await anna.typed_anew()
    before, first = await _export(app_session, acme.tenant), anna.typed
    await anna.typed_anew()
    assert anna.typed is not None
    await anna.set_hidden(anna.typed, True)
    await _restore(acme, before)
    anna.typed = first
    await anna.typed_is_nobodys()
    assert await acme.shown() == []


@pytest.mark.parametrize("first", ["the reading", "the hiding"])
async def test_a_reading_and_a_hiding_wait_for_each_other(
    app_session: AppSessionFactory, first: str
) -> None:
    """Else neither knows what the other found, and one id of hers is not kept."""
    acme = await firm(app_session)
    anna = Anna(acme, member=await acme.member("Anna K."))
    await anna.read(without_her=True)
    await anna.typed_anew()

    async def read(db: AsyncSession) -> None:
        there = [FetchedPerson("ben", "Ben"), _hers(anna.member)]
        await replace_fetched(db, acme.tenant, "microsoft", there)

    async def hide(db: AsyncSession) -> None:
        assert anna.typed is not None
        await change(db, anna.admin, anna.typed, {"hidden": True})

    async def apart(what: Callable[[AsyncSession], Awaitable[None]]) -> None:
        async with app_session(acme.tenant) as db:
            await what(db)

    one, other = (read, hide) if first == "the reading" else (hide, read)
    async with app_session(acme.tenant) as db:
        await one(db)
        waiting = asyncio.create_task(apart(other))
        await asyncio.wait({waiting}, timeout=1)
    await waiting
    assert await acme.shown() == [BEN]
    await anna.typed_goes()
    assert await acme.shown() == [BEN]


async def test_showing_undoes_what_hiding_did(app_session: AppSessionFactory) -> None:
    """Also of what is not there just now, and of nobody else."""
    anna = await _anna(app_session, "typed one hidden")
    assert anna.typed is not None
    await anna.acme.fetched("Carl", hidden=True)
    await anna.read(nobody=True)
    await anna.set_hidden(anna.typed, False)
    assert await anna.acme.shown() == [("Anna", None, None)]
    await anna.read()
    assert await anna.acme.shown() == [("Anna Klein", None, None), BEN]
    # Carl is gone from there, and is still told to be hidden.
    assert [(one.name, one.source) for one in await anna.listed() if one.hidden] == [
        (None, "microsoft")
    ]


async def test_two_hidden_apart_are_shown_apart(app_session: AppSessionFactory) -> None:
    """What was linked to both one after the other does not make them one."""
    acme = await firm(app_session)
    one, two = await acme.member("One"), await acme.member("Two")
    anna = Anna(acme, member=one)
    await anna.typed_anew()
    assert anna.typed is not None
    await anna.set_hidden(anna.typed, True)
    anna.member = two
    await anna.typed_is_hers()
    assert await acme.shown() == []
    await anna.set_hidden(anna.typed, False)
    assert await acme.shown() == [("Anna", None, None)]
    [left] = await anna.hidden()
    await anna.set_hidden(left, False)
    assert await acme.shown() == [("Anna", None, None), ("One", None, None)]


async def test_what_is_typed_of_a_hidden_member_is_hidden_for_good(
    app_session: AppSessionFactory,
) -> None:
    """Nothing but the member themselves says so when it is typed."""
    acme = await firm(app_session)
    anna = Anna(acme, member=await acme.member("Anna K."))
    await anna.typed_anew()
    assert anna.typed is not None
    await anna.set_hidden(anna.typed, True)
    await anna.typed_anew()
    assert await anna.hidden() == [anna.typed]
    await anna.typed_is_nobodys()
    assert await acme.shown() == []


# ------------------------------------------------- what a member does to their own account


@pytest.mark.parametrize("is_fetched", [True, False])
async def test_a_member_changes_nobodys_row_but_their_own(
    app_session: AppSessionFactory, is_fetched: bool
) -> None:
    """Whatever they call themselves, and whosever address they take."""
    acme = await firm(app_session)
    boss = await acme.member("Boss", "boss@acme.test")
    victim = await acme.member("Victim", "victim@acme.test")
    mallory = await acme.member("Mallory", "mallory@acme.test")
    await acme.entry("Boss", member_id=boss, hidden=True)
    await acme.entry("Typed", department="Sales")
    if is_fetched:
        await acme.fetched("V. Victim", member_id=victim, job_title="Lead")
        await acme.fetched("Hidden", hidden=True)
        await acme.fetched("M. Mallory", member_id=mallory)
    anna = Anna(acme)

    async def seen() -> tuple[object, ...]:
        told = await acme.people()
        # Theirs is the one that is not a row of somebody else.
        others = [one for one in told if one.name in ("Victim", "V. Victim", "Typed", "Boss")]
        async with app_session(acme.tenant) as db:
            kept = set(await db.scalars(select(m.DirectoryHidden.key)))
        return others, len(told), await anna.listed(), kept

    before = await seen()
    names = ("Mallory", "Hidden", "V. Mallory", "M")
    mails = ("boss@acme.test", "VICTIM@acme.test ", "hidden@acme.test", "", None, "m@acme.test")
    for name, mail in itertools.product(names, mails):
        async with app_session(acme.tenant) as db:
            row = await db.get_one(m.OrgMember, mallory)
            row.display_name, row.email = name, mail
        assert await seen() == before, (name, mail)
        await anna.read(nobody=True) if not is_fetched else None
        assert await seen() == before, (name, mail)


@pytest.mark.usefixtures("redis_url")
@pytest.mark.parametrize("is_fetched", [True, False])
async def test_nor_by_the_ways_a_member_has(
    app_session: AppSessionFactory, is_fetched: bool
) -> None:
    """Without a mail server an address is taken at once, and confirmed by nobody."""
    acme = await firm(app_session)
    boss = await acme.member("Boss", "boss@example.com")
    victim = await acme.member("Victim", "victim@example.com")
    await acme.entry("Boss", member_id=boss, hidden=True)
    if is_fetched:
        await acme.fetched("V. Victim", member_id=victim)
    mine, password = "mallory@example.com", "correct-horse-battery"
    mallory = await acme.member(
        "Mallory",
        mine,
        subject=mine,
        subject_uuid=subject_uuid_for(mine),
        password_hash=hash_password(password),
    )

    async def others() -> tuple[object, ...]:
        told = await acme.people()
        async with app_session(acme.tenant) as db:
            name = await db.scalar(select(m.OrgMember.display_name).filter_by(id=mallory))
            kept = set(await db.scalars(select(m.DirectoryHidden.key)))
        # Two of one name differ by nothing else: theirs is one of them.
        left = [one.name for one in told]
        if not is_fetched:
            left.remove(name or "")
        return left, await Anna(acme).listed(), kept

    before = await others()
    assert before[0] == (["V. Victim"] if is_fetched else ["Victim"])
    for name, mail in (("Boss", "boss@example.com"), ("Victim", "victim@example.com")):
        async with api() as client:
            for path, body in (
                ("display-name", {"displayName": name}),
                ("email", {"currentPassword": password, "newEmail": mail}),
            ):
                sent = headers(acme.tenant, mine)
                got = await client.put(f"/api/v1/auth/me/{path}", json=body, headers=sent)
                assert got.status_code == 200, got.text
                assert await others() == before, (path, name)
        mine = mail
    async with app_session(acme.tenant) as db:
        row = await db.get_one(m.OrgMember, mallory)
        assert (row.display_name, row.email) == ("Victim", "victim@example.com")

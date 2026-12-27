"""Whoever an administrator hides is in no answer until they are shown again, whatever
happens to them in between and in whatever order."""

from __future__ import annotations

import datetime as dt
import itertools
import random
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field

import pytest
from sqlalchemy import select, update

from oc8 import models as m
from oc8.auth.principal import Principal
from oc8.backup.service import restore_from_archive
from oc8.directory.read import MOST_PEOPLE
from oc8.directory.store import (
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
from tests.directory.rows import Firm, firm

pytestmark = pytest.mark.asyncio

ANNA = "anna@acme.test"
BEN = ("Ben", None, None)


@dataclass
class Anna:
    """One person: at Microsoft, as a member of oc8, and as an administrator typed her."""

    acme: Firm
    admin: Principal
    mail_there: str = ANNA
    mail_here: str = ANNA
    gone_there: bool = False
    member: uuid.UUID | None = None
    typed: list[uuid.UUID] = field(default_factory=list)
    count: int = 0

    def another(self) -> str:
        self.count += 1
        return f"anna{self.count}@acme.test"

    async def read(self) -> None:
        there = [FetchedPerson("ben", "Ben")]
        if not self.gone_there:
            there.append(FetchedPerson("anna", "Anna Klein", mail=self.mail_there))
        async with self.acme.app_session(self.acme.tenant) as db:
            await replace_fetched(db, self.acme.tenant, "microsoft", there)

    async def type(self, mail: str | None) -> None:
        async with self.acme.app_session(self.acme.tenant) as db:
            self.typed.append((await add(db, self.admin, {"name": "Anna", "mail": mail})).id)

    async def listed(self) -> list[tuple[uuid.UUID, str | None, bool, str]]:
        async with self.acme.app_session(self.acme.tenant) as db:
            found = await entries(db, self.acme.tenant, text="", after=None, limit=MOST_PEOPLE)
            return [(one.id, one.name, one.hidden, one.source) for one in found.items]

    async def set_hidden(self, id_: uuid.UUID, hidden: bool) -> None:
        async with self.acme.app_session(self.acme.tenant) as db:
            assert await change(db, self.admin, id_, {"hidden": hidden}) is not None

    # ------------------------------------------------------------------ what happens

    async def new_mail_there(self) -> None:
        self.mail_there = self.another()
        await self.read()

    async def new_mail_here(self) -> None:
        await self._mail_here(self.another())

    async def mail_here_as_there(self) -> None:
        await self._mail_here(self.mail_there)

    async def no_mail_here(self) -> None:
        await self._mail_here(None)

    async def _mail_here(self, mail: str | None) -> None:
        if self.member is None:
            return  # Nobody in oc8 to whom it could be.
        self.mail_here = mail or self.mail_here
        async with self.acme.app_session(self.acme.tenant) as db:
            await db.execute(
                update(m.OrgMember)
                .where(m.OrgMember.id == self.member)
                .values(email=mail and mail.upper())
            )

    async def removed_and_back(self) -> None:
        if self.member is not None:
            async with self.acme.app_session(self.acme.tenant) as db:
                row = await db.get_one(m.OrgMember, self.member)
                row.deleted_at = dt.datetime.now(dt.UTC)
        assert await self.acme.shown() == [BEN]
        self.member = await self.acme.member("Anna K.", self.mail_here)

    async def missing_and_back(self) -> None:
        self.gone_there = True
        await self.read()
        assert await self.acme.shown() == [BEN]
        self.gone_there = False
        await self.read()

    async def typed_with_mail_there(self) -> None:
        await self.type(self.mail_there)

    async def typed_with_mail_here(self) -> None:
        await self.type(self.mail_here)

    async def typed_mail_changes(self) -> None:
        if self.typed:
            async with self.acme.app_session(self.acme.tenant) as db:
                await change(db, self.admin, self.typed[-1], {"mail": self.another()})

    async def typed_goes(self) -> None:
        if self.typed:
            async with self.acme.app_session(self.acme.tenant) as db:
                assert await remove(db, self.admin, self.typed.pop(0))

    async def restored(self) -> None:
        tenant = self.acme.tenant
        data = await _export(self.acme.app_session, tenant)
        async with self.acme.app_session(tenant) as db:
            await restore_from_archive(
                db,
                tenant_id=tenant,
                archive_bytes=data,
                passphrase=None,
                actor_type="operator",
                actor_id=None,
            )
        assert await self.acme.shown() in ([], [BEN])
        await self.read()


Step = Callable[[Anna], Awaitable[None]]
QUICK: tuple[Step, ...] = (
    Anna.new_mail_there,
    Anna.new_mail_here,
    Anna.mail_here_as_there,
    Anna.no_mail_here,
    Anna.removed_and_back,
    Anna.missing_and_back,
    Anna.typed_with_mail_there,
    Anna.typed_with_mail_here,
    Anna.typed_mail_changes,
    Anna.typed_goes,
)


def _admin(acme: Firm) -> Principal:
    return Principal(subject="admin", tenant_id=acme.tenant, role="org_admin", kind="operator")


async def _anna(app_session: AppSessionFactory, start: str) -> Anna:
    acme = await firm(app_session)
    anna = Anna(acme, _admin(acme))
    if start != "no member":
        anna.member = await acme.member("Anna K.", ANNA)
    await anna.read()
    if start != "nothing typed":
        await anna.type(ANNA)
    wanted = "hand" if start == "typed one hidden" else "microsoft"
    [row] = [
        id_
        for id_, name, _, source in await anna.listed()
        if (name or "").startswith("Anna") and source == wanted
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
    # Shown again from any one of what is hidden, she is so altogether.
    hidden = [id_ for id_, _, is_hidden, _ in await anna.listed() if is_hidden]
    assert hidden, done
    await anna.set_hidden(random.Random(str(done)).choice(hidden), False)
    assert not any(is_hidden for _, _, is_hidden, _ in await anna.listed()), done
    assert len(await anna.acme.shown()) > 1, done


STARTS = ("typed one hidden", "fetched one hidden", "nothing typed", "no member")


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


async def test_an_address_that_nothing_else_has_kept(app_session: AppSessionFactory) -> None:
    """The second account is the first only by an address both have left since."""
    for last in (Anna.new_mail_here, Anna.no_mail_here):
        anna = await _anna(app_session, "typed one hidden")
        await _through(anna, (Anna.new_mail_here, Anna.removed_and_back, last))


@pytest.mark.parametrize("then", ["read", "changed", "removed"])
async def test_what_only_a_members_new_address_leads_to(
    app_session: AppSessionFactory, then: str
) -> None:
    """Nothing wrote the directory between that and the change that parts them."""
    acme = await firm(app_session)
    anna = Anna(acme, _admin(acme), member=await acme.member("Anna K.", ANNA))
    await anna.type(ANNA)
    await anna.set_hidden(anna.typed[0], True)
    new = anna.mail_there = anna.another()
    if then == "read":
        await anna.read()
    else:
        second = await acme.member("Anna Klein")
        async with app_session(acme.tenant) as db:
            typed = {"name": "Anna", "mail": new, "member_id": second}
            anna.typed = [(await add(db, anna.admin, typed)).id]
    before = await acme.shown()
    assert len(before) == (2 if then == "read" else 1)
    await anna.mail_here_as_there()
    hidden = [BEN] if then == "read" else []
    assert await acme.shown() == hidden
    parted = {
        "read": Anna.new_mail_there,
        "changed": Anna.typed_mail_changes,
        "removed": Anna.typed_goes,
    }[then]
    await parted(anna)
    assert await acme.shown() == hidden


async def test_two_who_turn_out_to_be_one_are_shown_together(
    app_session: AppSessionFactory,
) -> None:
    acme = await firm(app_session)
    anna = Anna(acme, _admin(acme), member=await acme.member("Anna K.", "k@acme.test"))
    await anna.type(ANNA)
    await anna.type("k@acme.test")
    for one in anna.typed:
        await anna.set_hidden(one, True)
    async with app_session(acme.tenant) as db:
        await add(db, anna.admin, {"name": "A", "mail": ANNA, "member_id": anna.member})
    assert {hidden for _, _, hidden, _ in await anna.listed()} == {True}
    await anna.set_hidden(anna.typed[0], False)
    assert {hidden for _, _, hidden, _ in await anna.listed()} == {False}


@pytest.mark.parametrize("by", ["read", "added", "changed"])
async def test_a_new_address_is_kept_when_it_is_written(
    app_session: AppSessionFactory, by: str
) -> None:
    """The second account has it only until its own address changes."""
    acme = await firm(app_session)
    first = await acme.member("Anna K.", ANNA)
    anna = Anna(acme, _admin(acme), member=first)
    await anna.read()
    await anna.type(ANNA)
    await anna.set_hidden(anna.typed[0], True)
    new = anna.another()
    if by == "read":
        anna.mail_there = new
        await anna.read()
    async with app_session(acme.tenant) as db:
        if by == "added":
            await add(db, anna.admin, {"name": "Anna", "mail": new, "member_id": first})
        elif by == "changed":
            await change(db, anna.admin, anna.typed[0], {"mail": new})
    anna.member = await acme.member("Anna Klein", new)
    assert await acme.shown() == [BEN]
    await anna.new_mail_here()
    assert await acme.shown() == [BEN]


async def test_a_backup_from_before_does_not_show_them(app_session: AppSessionFactory) -> None:
    acme = await firm(app_session)
    anna = Anna(acme, _admin(acme))
    await anna.read()
    await anna.type(ANNA)
    before = await _export(app_session, acme.tenant)
    await anna.set_hidden(anna.typed[0], True)
    async with app_session(acme.tenant) as db:
        await restore_from_archive(
            db,
            tenant_id=acme.tenant,
            archive_bytes=before,
            passphrase=None,
            actor_type="operator",
            actor_id=None,
        )
    assert await acme.shown() == []
    await anna.read()
    assert await acme.shown() == [BEN]
    async with app_session(acme.tenant) as db:
        assert await db.scalar(select(m.DirectoryPerson.id).limit(1)) is not None

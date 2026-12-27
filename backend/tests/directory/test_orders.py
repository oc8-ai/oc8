"""Only an administrator's own step hides or shows somebody. Tried in every order of
signing in and out, of accounts coming and going, of hiding, showing and reading: from each
state that can be reached in a few steps every step is taken once, and checked against the
rule itself."""

from __future__ import annotations

import itertools
import uuid
from collections import Counter
from collections.abc import Iterator
from dataclasses import dataclass, field

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m
from oc8.auth.principal import Principal
from oc8.directory.read import people
from oc8.directory.store import FetchedPerson, change, entries, replace_fetched
from tests.conftest import AppSessionFactory
from tests.directory.rows import Firm

pytestmark = pytest.mark.asyncio

#: Who signed in to which account, of those that are there.
World = dict[str, frozenset[str]]
MEMBERS = ("ann", "hid")


@dataclass(frozen=True)
class State:
    #: Of each entry, whose it is.
    entries: frozenset[tuple[str, str | None]]
    #: What is marked as hidden, and whose that was.
    marks: frozenset[tuple[str, str | None]]

    @property
    def hidden(self) -> frozenset[str]:
        return frozenset(key for key, _ in self.marks)

    def all_of(self, key: str) -> frozenset[str]:
        """Everything of the person that this is of."""
        whose = {who for one, who in self.entries | self.marks if one == key and who}
        theirs = {one for one, who in self.entries | self.marks if who in whose}
        return frozenset({key} | theirs | {f"member:{who}" for who in whose})


def _worlds() -> Iterator[World]:
    """ "Sales" is an account of the company that comes and goes, "own" is always there."""
    who = [frozenset(some) for n in range(3) for some in itertools.combinations(MEMBERS, n)]
    for own in who:
        yield {"own": own}
        for sales in who:
            yield {"own": own, "sales": sales}


@dataclass
class Orders:
    db: AsyncSession
    tenant: uuid.UUID
    #: Of each member and typed entry, what they are called here.
    names: dict[str, str]
    members: dict[str, uuid.UUID]
    #: How many steps were still to go when it was looked at.
    seen: dict[State, int] = field(default_factory=dict)
    steps: Counter[str] = field(default_factory=Counter)

    def _called(self, key: str) -> str:
        kind, _, id_ = key.partition(":")
        return f"{kind}:{self.names.get(id_, id_)}"

    async def state(self) -> State:
        row, kept = m.DirectoryPerson, m.DirectoryHidden
        there = await self.db.execute(select(row.source, row.there, row.member_id))
        marks = await self.db.execute(select(kept.key, kept.member_id))
        return State(
            frozenset(
                (self._called(f"{source}:{one}"), self.names.get(str(who)))
                for source, one, who in there
            ),
            frozenset((self._called(key), self.names.get(str(who))) for key, who in marks),
        )

    async def read(self, world: World) -> None:
        persons = [
            FetchedPerson(one, one, members=frozenset(self.members[who] for who in whose))
            for one, whose in world.items()
        ]
        await replace_fetched(self.db, self.tenant, "microsoft", persons)

    async def tried(self, left: int, path: tuple[str, ...]) -> None:
        before = await self.state()
        if self.seen.get(before, 0) >= left:
            return
        self.seen[before] = left
        for world in _worlds():
            path_ = (*path, f"read { ({one: sorted(who) for one, who in world.items()}) }")
            async with self.db.begin_nested() as step:
                await self.read(world)
                await self._read_well(before, world, path_)
                await self.tried(left - 1, path_)
                await step.rollback()
        admin = Principal(subject="admin", tenant_id=self.tenant, role="org_admin", kind="operator")
        found = await entries(self.db, self.tenant, text="", after=None, limit=200)
        for one in found.items:
            path_ = (*path, f"{'show' if one.hidden else 'hide'} {one.name or one.id}")
            async with self.db.begin_nested() as step:
                await change(self.db, admin, one.id, {"hidden": not one.hidden})
                after = await self.state()
                self.steps["show" if one.hidden else "hide"] += 1
                # Of one person, and nobody the other way round.
                changed = before.hidden ^ after.hidden
                assert any(changed <= before.all_of(key) for key in changed), path_
                assert changed.isdisjoint(after.hidden) is one.hidden, path_
                await self._shown_well(after, path_)
                await self.tried(left - 1, path_)
                await step.rollback()

    async def _read_well(self, before: State, world: World, path: tuple[str, ...]) -> None:
        self.steps["read"] += 1
        after = await self.state()
        known = {key for key, _ in before.entries}
        new = {
            f"microsoft:{one}"
            for one, whose in world.items()
            if f"microsoft:{one}" not in known
            and any(f"member:{who}" in before.hidden for who in whose)
        }
        assert after.hidden == before.hidden | new, path
        accounts = Counter(who for whose in world.values() for who in whose)
        for key, who in after.entries:
            if not key.startswith("microsoft:"):
                continue
            whose = world[key.partition(":")[2]]
            alone = next(iter(whose)) if len(whose) == 1 else None
            is_one = (
                alone is not None
                and accounts[alone] == 1
                and (key in after.hidden) == (f"member:{alone}" in after.hidden)
            )
            assert who == (alone if is_one else None), path
        await self._shown_well(after, path)

    async def _shown_well(self, state: State, path: tuple[str, ...]) -> None:
        """Whoever has no mark is in the list, by themselves or as one with their account."""
        for key, who in state.entries:
            is_same = who is None or (key in state.hidden) == (f"member:{who}" in state.hidden)
            assert is_same, path
        found = await people(self.db, text=None, after=None, limit=200)
        shown = {one.name for one in found.items}
        expected = set()
        for key, who in state.entries:
            if key in state.hidden:
                continue
            theirs = {one for one, whose in state.entries if who and whose == who} or {key}
            # What was fetched says the name first.
            expected.add(
                max(theirs, key=lambda one: one.startswith("microsoft:")).partition(":")[2]
            )
        assert shown == expected, path


async def test_only_an_administrator_hides_or_shows(
    acme: Firm, app_session: AppSessionFactory
) -> None:
    names, members = {}, {}
    for who in MEMBERS:
        members[who] = member = await acme.member(who)
        names[str(member)] = who
        there = uuid.uuid4().hex
        await acme.entry(who, member_id=member, there=there)
        names[there] = who
    async with app_session(acme.tenant) as db:
        orders = Orders(db, acme.tenant, names, members)
        await orders.tried(3, ())
        await orders.read({"own": frozenset(), "sales": frozenset()})
        await orders.tried(3, ("both there",))
    assert len(orders.seen) > 40 and min(orders.steps.values()) > 30

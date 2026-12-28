"""Which records of several systems are the same company or person: never two
different ones by themselves, and what a person says of it stays."""

from __future__ import annotations

import asyncio
import datetime as dt
import random
import uuid
from collections.abc import AsyncIterator, Collection
from contextlib import asynccontextmanager
from dataclasses import replace
from itertools import combinations
from typing import Any

import pytest
from sqlalchemy import delete, event, func, select, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m
from oc8.auth import Principal
from oc8.world import joins, sync
from oc8.world.joins import MapBusy, correct, remove, withdraw
from oc8.world.keys import normalise
from oc8.world.sources import mapped, source_of, switch_off
from oc8.world.translate import translate
from oc8.world.write import write
from tests.data_rights.rights import custom
from tests.world.hard_cases import (
    A1,
    A2,
    A3,
    B1,
    B2,
    C1,
    CASES,
    OTHER_VAT,
    VAT,
    Case,
    Pairs,
    R,
    company,
    german,
    pairs,
    person,
    under,
)
from tests.world.source import ADMIN, MARKER, Bridge, Company
from tests.world.test_sync import PARTNER, Erp
from tests.world.test_sync import partner as contact

pytestmark = pytest.mark.asyncio

NOW = dt.datetime.now(dt.UTC).replace(microsecond=0)


class Map:
    """Several systems, all of the shipped declaration, written to as a pass does."""

    def __init__(self, acme: Company) -> None:
        self.acme = acme
        found = mapped(acme.conn)
        assert found is not None
        self.declared, self.world = found
        self.sources: dict[str, uuid.UUID] = {}
        self.clock = NOW

    async def on(self, system: str, **fields: Any) -> uuid.UUID:
        acme = self.acme
        conn = await acme.system(custom(acme.tenant, system))
        async with acme.app_session(acme.tenant) as db:
            source = m.WorldSource(
                tenant_id=acme.tenant,
                connection_id=conn.id,
                state="live",
                **{"system_key": f"capa/{system}", "target": f"place of {system}", **fields},
            )
            db.add(source)
            await db.flush()
            self.sources[system] = source.id
            return source.id

    @asynccontextmanager
    async def held(self, system: str) -> AsyncIterator[tuple[AsyncSession, m.WorldSource]]:
        async with self.acme.app_session(self.acme.tenant) as db:
            yield db, await source_of(db, self.acme.tenant, self.sources[system])

    async def put(self, records: dict[R, dict[str, Any]]) -> None:
        """A page for each system, one after the other."""
        for system in dict.fromkeys(system for system, _ in records):
            if system not in self.sources:
                await self.on(system)
            async with self.held(system) as (db, source):
                await self.page(
                    db, source, {id_: f for (of, id_), f in records.items() if of == system}
                )

    async def page(
        self, db: AsyncSession, source: m.WorldSource, records: dict[int, dict[str, Any]]
    ) -> None:
        self.clock += dt.timedelta(seconds=1)
        decl = self.world.entities[PARTNER]
        empty = dict.fromkeys(decl.fields, False)
        at = {"write_date": NOW.isoformat(), "create_date": NOW.isoformat(), "active": True}
        some = [
            (PARTNER, translate(decl, {**empty, **at, "id": id_, "display_name": "x", **fields}))
            for id_, fields in records.items()
        ]
        # Private persons come only when named, which is not asked here.
        some = [(name, replace(t, waits=False)) for name, t in some]
        written = await write(
            db,
            source,
            some,
            entities=self.world.entities,
            areas=self.declared.data_areas,
            filled_to={},
            asked_at=self.clock,
            now=self.clock,
        )
        await sync._Pass(source.tenant_id, source.id, self.clock)._written(db, source, written)

    async def drop(self, *records: R) -> None:
        for system, id_ in records:
            async with self.held(system) as (db, source):
                ref = await db.scalar(
                    select(m.WorldRef.id).where(
                        m.WorldRef.source_id == source.id, m.WorldRef.record_id == str(id_)
                    )
                )
                assert ref is not None
                assert await remove(db, source, [ref]) == 1

    async def ids(self) -> dict[uuid.UUID, R]:
        names = {source_id: system for system, source_id in self.sources.items()}
        async with self.acme.app_session(self.acme.tenant) as db:
            rows = await db.execute(
                select(m.WorldRef.id, m.WorldRef.source_id, m.WorldRef.record_id)
            )
            return {id_: (names[source], int(record)) for id_, source, record in rows.tuples()}

    async def pairs(self) -> dict[frozenset[R], tuple[str, str]]:
        ids = await self.ids()
        async with self.acme.app_session(self.acme.tenant) as db:
            rows = await db.scalars(select(m.WorldJoin))
            return {
                frozenset((ids[row.ref_a_id], ids[row.ref_b_id])): (row.rule, row.certainty)
                for row in rows
            }

    async def things(self) -> set[frozenset[R]]:
        ids = await self.ids()
        groups: dict[uuid.UUID, set[R]] = {}
        async with self.acme.app_session(self.acme.tenant) as db:
            rows = await db.execute(select(m.WorldRef.id, m.WorldRef.group_id))
            for id_, group in rows.tuples():
                if group is not None:
                    groups.setdefault(group, set()).add(ids[id_])
        assert all(len(some) > 1 for some in groups.values())
        return {frozenset(some) for some in groups.values()}

    async def state(self) -> tuple[Any, Any]:
        return await self.pairs(), await self.things()

    async def says(self, a: R, b: R, verdict: Any) -> None:
        ids = {record: id_ for id_, record in (await self.ids()).items()}
        async with self.acme.app_session(self.acme.tenant) as db:
            await correct(db, actor=self.actor, a=ids[a], b=ids[b], verdict=verdict)

    async def takes_back(self, a: R, b: R) -> None:
        ids = {record: id_ for id_, record in (await self.ids()).items()}
        async with self.acme.app_session(self.acme.tenant) as db:
            await withdraw(db, actor=self.actor, a=ids[a], b=ids[b])

    @property
    def actor(self) -> Principal:
        tenant = self.acme.tenant
        return Principal(subject=ADMIN, tenant_id=tenant, role="org_admin", kind="operator")

    async def clear(self) -> None:
        async with self.acme.app_session(self.acme.tenant) as db:
            await db.execute(delete(m.WorldRef))


@pytest.fixture
async def map_(acme: Company) -> Map:
    return Map(acme)


def _together(things: set[frozenset[R]]) -> Pairs:
    return {frozenset(pair) for some in things for pair in combinations(some, 2)}


def _of(found: dict[frozenset[R], tuple[str, str]], *certainties: str) -> Pairs:
    return {pair for pair, (_, certainty) in found.items() if certainty in certainties}


# ----------------------------------------------------------------- the hard cases


@pytest.mark.parametrize("case", CASES, ids=lambda case: case.name)
async def test_a_hard_case_joins_nothing_wrong(map_: Map, case: Case) -> None:
    orders = [list(case.records.items()), list(reversed(case.records.items()))]
    orders.append(random.Random(1).sample(orders[0], len(orders[0])))
    for one_by_one in (False, True):
        for order in orders:
            for page in [dict([one]) for one in order] if one_by_one else [dict(order)]:
                await map_.put(page)
            found, things = await map_.state()
            assert _together(things) == case.joined
            assert _of(found, "sure") == case.joined
            assert _of(found, "likely") == case.suggested
            await map_.clear()


async def test_there_are_at_least_25_hard_cases() -> None:
    assert len({case.name for case in CASES}) == len(CASES) >= 25


@pytest.mark.parametrize(
    ("rule", "value", "found"),
    [
        ("vat", " de 811.234-565", "DE811234565"),
        ("vat", "ATU13585627", "ATU13585627"),
        ("vat", "ATU13585628", None),
        ("vat", "CHE-116.281.710 MWST", "CHE116281710"),
        ("vat", "CHE-116.281.711", None),
        ("vat", "BE 0403.170.701", "BE0403170701"),
        ("vat", "FR 40 303 265 045", "FR40303265045"),
        ("vat", "IT 00743110157", "IT00743110157"),
        ("vat", "NL 0044 95445 B01", "NL004495445B01"),
        ("vat", "PL 8567346215", "PL8567346215"),
        ("vat", "GR 094259216", "EL094259216"),
        ("vat", "GB 980 7806 84", "GB980780684"),
        ("vat", "XI 980 7806 84", "XI980780684"),
        ("vat", "NO 995 525 828 MVA", "NO995525828"),
        ("vat", "SE556042722001", "SE556042722001"),
        ("vat", "RO12", None),
        ("vat", "\u0664\u0664", None),
        ("vat", "n/a", None),
        ("vat", "DE 000 000 000", None),
        ("mail", " Anna@Solar21.DE", "anna@solar21.de"),
        ("mail", "Anna <anna@solar21.de>", None),
        ("domain", "https://WWW.Solar21.de/kontakt?x=1", "solar21.de"),
        ("domain", "solar21.de:8080", "solar21.de"),
        ("domain", "gmail.com", None),
        ("domain", "www.example.com", None),
        ("domain", "firma.test", None),
        ("domain", "http://[", None),
        ("domain", "localhost", None),
        ("else", "x", None),
    ],
)
async def test_one_spelling(rule: str, value: str, found: str | None) -> None:
    assert normalise(rule, value) == found


# ------------------------------------------------------- what comes, changes and goes


async def test_a_second_owner_makes_a_join_a_suggestion_and_back(map_: Map) -> None:
    one = {A1: company(vat=VAT), B1: company(vat=VAT)}
    await map_.put(one)
    before = await map_.state()
    await map_.put({A2: company("Solar Nord", vat=VAT)})
    found, things = await map_.state()
    assert things == set() and set(_of(found, "likely")) == pairs((A1, B1), (A2, B1), (A1, A2))
    # It gets one of its own, or goes.
    await map_.put({A2: company("Solar Nord", vat=OTHER_VAT)})
    assert await map_.state() == before
    await map_.put({A2: company("Solar Nord", vat=VAT)})
    await map_.drop(A2)
    assert await map_.state() == before


async def test_a_second_owner_that_has_no_pair_of_its_own_counts(map_: Map) -> None:
    """Nothing stored leads from the free-lancer to the two companies."""
    await map_.put({A1: company(vat=VAT), A2: person(vat=VAT), B1: company(vat=VAT)})
    assert await map_.things() == set()
    await map_.put({A2: person(vat=OTHER_VAT)})
    assert await map_.things() == {frozenset((A1, B1))}
    await map_.put({A2: person(vat=VAT)})
    assert await map_.things() == set()
    await map_.drop(A2)
    assert await map_.things() == {frozenset((A1, B1))}


async def test_a_mail_address_used_a_second_time_later(map_: Map) -> None:
    mail = {"email": "anna@solar21.de"}
    await map_.put({A1: person(**mail), B1: person(**mail)})
    assert await map_.things() == {frozenset((A1, B1))}
    await map_.put({B2: person("Bernd", **mail)})
    assert await map_.things() == set()
    await map_.put({B2: person("Bernd", email="bernd@solar21.de")})
    assert await map_.things() == {frozenset((A1, B1))}


async def test_a_company_that_becomes_a_daughter_is_not_joined(map_: Map) -> None:
    await map_.put({A1: company("Holding"), A2: company(vat=VAT), B1: company(vat=VAT)})
    assert await map_.things() == {frozenset((A2, B1))}
    await map_.put({A2: company(vat=VAT, **under(1))})
    assert await map_.things() == set()
    await map_.put({A2: company(vat=VAT)})
    assert await map_.things() == {frozenset((A2, B1))}


async def test_a_daughter_that_comes_and_goes_bears_on_its_parent(map_: Map) -> None:
    await map_.put({A1: company("Holding", vat=VAT), A3: company("Else"), B1: company(vat=VAT)})
    alone = {frozenset((A1, B1))}
    nord = company("Nord")
    assert await map_.things() == alone
    for leave in (
        {A2: nord},
        {A2: {**nord, **under(3)}},
        {A2: person(**under(1))},
        {A2: company(**under(99))},
        None,
    ):
        await map_.put({A2: {**nord, **under(1)}})
        assert await map_.state() == ({frozenset((A1, B1)): ("vat", "likely")}, set())
        await (map_.put(leave) if leave else map_.drop(A2))
        assert await map_.things() == alone, leave
    # The daughter first, its parent after it.
    await map_.drop(A1)
    await map_.put({A2: {**nord, **under(1)}})
    await map_.put({A1: company("Holding", vat=VAT)})
    assert await map_.things() == set()


async def test_a_parent_that_turns_out_a_person_is_no_parent(map_: Map) -> None:
    await map_.put({A1: company(), A2: company(vat=VAT, **under(1)), B1: company(vat=VAT)})
    assert await map_.things() == set()
    await map_.put({A1: person()})
    assert await map_.things() == {frozenset((A2, B1))}
    await map_.put({A1: company()})
    assert await map_.things() == set()


async def test_another_name_at_the_address_decides_again(map_: Map) -> None:
    mail = {"email": "anna@solar21.de"}
    await map_.put({A1: person(**mail), B1: person(**mail)})
    assert await map_.things() == {frozenset((A1, B1))}
    await map_.put({B1: person("Bernd Schulz", **mail)})
    assert await map_.state() == ({frozenset((A1, B1)): ("mail", "likely")}, set())
    await map_.put({B1: person("A. Meier", **mail)})
    assert await map_.things() == {frozenset((A1, B1))}


async def test_the_name_of_the_firm_decides_whenever_it_is_known(map_: Map) -> None:
    mail = {"email": "am1@x.de"}
    meier, schulz = person("Meier Solar", **mail, **under(1)), person("Schulz Solar", **mail)
    await map_.put({A2: meier, B1: schulz})
    alone = {frozenset((A2, B1))}
    assert await map_.things() == alone
    # It arrives after its employee, is renamed, and goes.
    await map_.put({A1: company("Solar21")})
    assert await map_.state() == ({frozenset((A2, B1)): ("mail", "likely")}, set())
    await map_.put({A1: company("Windig AG")})
    assert await map_.things() == alone
    await map_.put({A1: company("Solar21")})
    assert await map_.things() == set()
    await map_.drop(A1)
    assert await map_.things() == alone


async def test_a_record_that_goes_leaves_its_thing(map_: Map) -> None:
    await map_.put({A1: company(vat=VAT), B1: company(vat=VAT), C1: company("Other")})
    await map_.says(A1, C1, "same")
    assert await map_.things() == {frozenset((A1, B1, C1))}
    # The thing rested on it.
    await map_.drop(A1)
    assert await map_.state() == ({}, set())


async def test_a_thing_goes_on_without_one_it_does_not_rest_on(map_: Map) -> None:
    await map_.put({A1: company(vat=VAT), B1: company(vat=VAT), C1: company(vat=VAT)})
    for gone in (A1, B1):
        await map_.drop(gone)
    assert await map_.state() == ({}, set())
    await map_.put({A1: company(vat=VAT), B1: company(vat=VAT)})
    await map_.drop(A1)
    assert await map_.things() == {frozenset((B1, C1))}


async def test_a_source_that_goes_takes_what_rested_on_it(map_: Map) -> None:
    await map_.put(
        {
            A1: company(vat=VAT),
            A2: company(vat=OTHER_VAT),
            A3: company(vat=OTHER_VAT),
            B1: company(vat=VAT),
            B2: company(vat=OTHER_VAT),
            C1: company("Other"),
            ("c", 2): company(vat=OTHER_VAT),
        }
    )
    await map_.says(A1, C1, "same")
    assert await map_.things() == {frozenset((A1, B1, C1))}
    async with map_.held("a") as (db, source):
        await switch_off(db, source, principal=map_.actor)
    assert await map_.state() == (
        {frozenset((B2, ("c", 2))): ("vat", "sure")},
        {frozenset((B2, ("c", 2)))},
    )


async def test_the_strongest_reason_is_kept(map_: Map) -> None:
    both = {"vat": VAT, "website": "solar21.de", "email": "info@solar21.de"}
    await map_.put({A1: company(**both), B1: company(**both)})
    assert await map_.pairs() == {frozenset((A1, B1)): ("vat", "sure")}
    await map_.put({A1: company(**{**both, "vat": False})})
    assert await map_.pairs() == {frozenset((A1, B1)): ("mail", "likely")}
    await map_.put({A1: company(website="solar21.de")})
    assert await map_.pairs() == {frozenset((A1, B1)): ("domain", "likely")}
    await map_.put({A1: company()})
    assert await map_.pairs() == {}


async def test_the_order_in_which_records_come_makes_no_difference(map_: Map) -> None:
    """Any way to the same records and corrections leads to the same things."""
    everyone: list[R] = [(system, id_) for system in "abc" for id_ in (1, 2, 3)]
    some = [
        company(vat=VAT),
        company(vat=OTHER_VAT),
        company(vat=VAT, website="solar21.de"),
        company(vat=OTHER_VAT, website="solar21.de"),
        company(website="solar21.de"),
        company(vat=VAT, **under(1)),
        person(email="anna@solar21.de"),
        person(email="anna@solar21.de", vat=VAT),
        person(email="bernd@solar21.de"),
        company(),
    ]
    for seed in range(6):
        rng = random.Random(seed)
        now: dict[R, dict[str, Any]] = {}
        for _ in range(30):
            step = rng.random()
            if step < 0.65 or len(now) < 2:
                page = {name: rng.choice(some) for name in rng.sample(everyone, rng.randint(1, 4))}
                now |= page
                await map_.put(page)
            elif step < 0.8:
                gone = rng.choice(list(now))
                del now[gone]
                await map_.drop(gone)
            else:
                kind = rng.choice([True, False])
                alike = [name for name, one in now.items() if one["is_company"] is kind]
                if len(alike) < 2:
                    continue
                a, b = rng.sample(alike, 2)
                await map_.says(a, b, rng.choice(["same", "different"]))
        found = await map_.state()
        corrections = await _corrections(map_)
        for a, b in _apart(corrections):
            assert not any({a, b} <= thing for thing in found[1]), seed
        await map_.clear()
        await map_.put(dict(rng.sample(list(now.items()), len(now))))
        assert await map_.state() == found, seed
        await map_.clear()
        async with map_.acme.app_session(map_.acme.tenant) as db:
            await db.execute(delete(m.WorldCorrection))


async def _corrections(map_: Map) -> list[m.WorldCorrection]:
    async with map_.acme.app_session(map_.acme.tenant) as db:
        return list(await db.scalars(select(m.WorldCorrection)))


def _apart(corrections: Collection[m.WorldCorrection]) -> list[tuple[R, R]]:
    return [
        ((c.a_system_key[-1], int(c.a_record_id)), (c.b_system_key[-1], int(c.b_record_id)))
        for c in corrections
        if c.verdict == "different"
    ]


# ------------------------------------------------------------------- corrections


async def test_undo_restores_what_was(map_: Map) -> None:
    await map_.put(
        {
            A1: company(vat=VAT),
            B1: company(vat=VAT),
            A2: company("Windig", website="windig.de"),
            B2: company("Windig AG"),
            C1: company("Windig Nord", website="windig.de"),
        }
    )
    before = await map_.state()
    await map_.says(A2, B2, "same")
    assert (await map_.pairs())[frozenset((A2, B2))] == ("person", "confirmed")
    assert await map_.things() == {frozenset((A1, B1)), frozenset((A2, B2))}
    await map_.says(B2, A2, "different")
    assert await map_.state() == before
    # An automatic one as well.
    await map_.says(A1, B1, "different")
    assert await map_.things() == set() and frozenset((A1, B1)) not in await map_.pairs()
    await map_.says(A1, B1, "same")
    assert await map_.things() == before[1]
    # The last word on each pair, once.
    assert len(await _corrections(map_)) == 2


async def test_a_yes_rests_while_the_two_are_of_different_kinds(map_: Map) -> None:
    await map_.put({A1: company("1"), B1: company("2"), C1: company("3")})
    await map_.says(A1, B1, "same")
    await map_.says(B1, C1, "same")
    joined = await map_.state()
    assert joined[1] == {frozenset((A1, B1, C1))}
    await map_.put({A1: person("1")})
    assert await map_.state() == (
        {frozenset((B1, C1)): ("person", "confirmed")},
        {frozenset((B1, C1))},
    )
    # What was said is still there.
    await map_.put({A1: company("1")})
    assert await map_.state() == joined


async def test_a_correction_withdrawn_leaves_it_to_the_rules(map_: Map) -> None:
    await map_.put(
        {A1: company(vat=VAT), B1: company(vat=VAT), A2: company("Windig"), B2: company("W. AG")}
    )
    before = await map_.state()
    await map_.says(A1, B1, "different")
    await map_.says(A2, B2, "same")
    corrections = {str(c.id) for c in await _corrections(map_)}
    await map_.takes_back(B1, A1)
    assert await map_.things() == {frozenset((A1, B1)), frozenset((A2, B2))}
    await map_.takes_back(A2, B2)
    assert (await map_.state(), await _corrections(map_)) == (before, [])
    async with map_.acme.app_session(map_.acme.tenant) as db:
        told = await db.scalars(
            select(m.AuditEvent).where(m.AuditEvent.action == "world.correction_withdrawn")
        )
        found = [(event.actor_id, event.category, event.resource) for event in told]
    assert {resource["correction_id"] for _, _, resource in found} == corrections
    assert all(
        (actor, category, set(resource)) == (map_.acme.admin, "world", {"correction_id"})
        for actor, category, resource in found
    )
    # There is nothing left to take back.
    with pytest.raises(LookupError):
        await map_.takes_back(A2, B2)


async def test_a_company_is_no_person_whoever_says_so(map_: Map) -> None:
    await map_.put({A1: company(), B1: person()})
    for verdict in ("same", "different"):
        with pytest.raises(ValueError, match="two kinds"):
            await map_.says(A1, B1, verdict)
    assert await _corrections(map_) == []


async def test_a_person_does_not_wait_long_for_a_pass(
    map_: Map, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert joins.PATIENCE == "5s"
    monkeypatch.setattr(joins, "PATIENCE", "100ms")
    await map_.put({A1: company("1"), B1: company("2")})
    ids = {record: id_ for id_, record in (await map_.ids()).items()}
    asked = {"actor": map_.actor, "a": ids[A1], "b": ids[B1]}
    async with map_.acme.app_session(map_.acme.tenant) as db:
        async with map_.held("a"):
            for ask in (correct(db, **asked, verdict="same"), withdraw(db, **asked)):
                with pytest.raises(MapBusy):
                    await asyncio.wait_for(ask, 10)
        # The caller can go on, and waits for others as it did.
        assert await db.scalar(text("SHOW lock_timeout")) == "0"
        await correct(db, **asked, verdict="same")
        assert await db.scalar(text("SHOW lock_timeout")) == "0"
    assert await map_.things() == {frozenset((A1, B1))}


async def test_a_correction_outlives_the_next_sync(acme: Company, bridge: Bridge) -> None:
    """The real pass, and then a refill from nothing."""
    erp = await Erp(acme, bridge).on()
    map_ = Map(acme)
    map_.sources["erp"] = erp.id
    bridge.records[PARTNER] = [contact(1, vat=VAT), contact(2, vat=OTHER_VAT), contact(3)]
    await erp.quiet()
    await map_.put({A1: company(vat=VAT), A2: company(vat=OTHER_VAT), A3: company("Else")})
    one, two, three = (("erp", id_) for id_ in (1, 2, 3))
    assert await map_.things() == {frozenset((one, A1)), frozenset((two, A2))}
    await map_.says(one, A1, "different")
    await map_.says(three, A3, "same")
    want = {frozenset((two, A2)), frozenset((three, A3))}
    assert await map_.things() == want
    for id_ in (1, 2, 3):
        erp.change(PARTNER, id_, city="Bonn")
    await erp.once()
    assert await map_.things() == want
    await erp.night()
    assert await map_.things() == want
    async with acme.app_session(acme.tenant) as db:
        await db.execute(text("DELETE FROM world_ref WHERE source_id = :id"), {"id": erp.id})
        await db.execute(text("DELETE FROM world_cursor WHERE source_id = :id"), {"id": erp.id})
    await erp.quiet()
    assert await map_.things() == want


async def test_a_pass_joins_and_separates(acme: Company, bridge: Bridge) -> None:
    erp = await Erp(acme, bridge).on()
    map_ = Map(acme)
    map_.sources["erp"] = erp.id
    await map_.put({A1: company(vat=VAT), A2: company(vat=OTHER_VAT)})
    bridge.records[PARTNER] = [contact(1, vat=VAT), contact(2), contact(3)]
    await erp.quiet()
    one, two = ("erp", 1), ("erp", 2)
    assert await map_.things() == {frozenset((one, A1))}
    erp.change(PARTNER, 1, vat=OTHER_VAT)
    erp.change(PARTNER, 2, vat=VAT)
    await erp.once()
    assert await map_.things() == {frozenset((one, A2)), frozenset((two, A1))}
    # Deleted there, found by the nightly list.
    erp.drop(PARTNER, 1)
    assert (await erp.night()).removed == 1
    assert await map_.things() == {frozenset((two, A1))}


async def test_a_correction_is_of_one_place(map_: Map) -> None:
    await map_.put({A1: company(vat=VAT), B1: company(vat=VAT)})
    await map_.says(A1, B1, "different")
    assert await map_.things() == set()
    async with map_.held("a") as (db, source):
        await remove(db, source)
        source.target = "another database"
    # The same id there is another record.
    await map_.put({A1: company(vat=VAT)})
    assert await map_.things() == {frozenset((A1, B1))}


async def test_apart_holds_also_by_way_of_a_third(map_: Map) -> None:
    three = {A1: company(vat=VAT), B1: company(vat=VAT), C1: company(vat=VAT)}
    await map_.put(three)
    await map_.says(A1, C1, "different")
    # Which of the two the third is, nobody can tell.
    assert await map_.state() == (
        {frozenset((A1, B1)): ("vat", "likely"), frozenset((B1, C1)): ("vat", "likely")},
        set(),
    )
    await map_.says(B1, C1, "same")
    assert await map_.things() == {frozenset((B1, C1))}
    await map_.says(A1, C1, "same")
    assert await map_.things() == {frozenset((A1, B1, C1))}


async def test_a_yes_that_contradicts_a_no_does_not_join(map_: Map) -> None:
    await map_.put({A1: company("1"), B1: company("2"), C1: company("3")})
    await map_.says(A1, C1, "different")
    await map_.says(A1, B1, "same")
    await map_.says(B1, C1, "same")
    # The newer yes counts.
    assert await map_.state() == (
        {frozenset((B1, C1)): ("person", "confirmed"), frozenset((A1, B1)): ("person", "likely")},
        {frozenset((B1, C1))},
    )


async def test_no_two_records_of_a_system_meet_by_themselves(map_: Map) -> None:
    await map_.put({A1: company(vat=VAT), A2: company(vat=OTHER_VAT), B1: company(vat=OTHER_VAT)})
    assert await map_.things() == {frozenset((A2, B1))}
    await map_.says(A1, B1, "same")
    assert await map_.things() == {frozenset((A1, B1))}
    # A person may say that one system has it twice.
    await map_.says(A1, A2, "same")
    assert await map_.things() == {frozenset((A1, A2, B1))}


async def test_the_audit_names_no_record(map_: Map) -> None:
    await map_.put({A1: company(MARKER, vat=VAT), B1: company(MARKER)})
    await map_.says(A1, B1, "same")
    async with map_.acme.app_session(map_.acme.tenant) as db:
        found = (
            await db.scalars(select(m.AuditEvent).where(m.AuditEvent.action == "world.corrected"))
        ).one()
        correction = (await db.scalars(select(m.WorldCorrection))).one()
    assert found.resource == {"correction_id": str(correction.id), "verdict": "same"}
    assert (found.category, found.actor_id) == ("world", map_.acme.admin)
    assert correction.member_id == map_.acme.admin


async def test_only_two_records_that_are_there_are_corrected(map_: Map) -> None:
    await map_.put({A1: company()})
    (ref,) = await map_.ids()
    async with map_.acme.app_session(map_.acme.tenant) as db:
        with pytest.raises(LookupError):
            await correct(db, actor=map_.actor, a=ref, b=uuid.uuid4(), verdict="same")
        with pytest.raises(ValueError, match="one record"):
            await correct(db, actor=map_.actor, a=ref, b=ref, verdict="same")
    assert await _corrections(map_) == []


# ------------------------------------------- one place twice, and two sources at once


async def test_one_place_read_by_two_connections(map_: Map) -> None:
    """The same record twice is no second owner, and no suggestion."""
    for system in ("a", "z"):
        await map_.on(system, system_key="capa/a", target="one place")
    z1: R = ("z", 1)
    await map_.put({A1: company(vat=VAT), z1: company(vat=VAT)})
    assert await map_.state() == ({}, set())
    await map_.put({B1: company(vat=VAT)})
    assert await map_.things() == {frozenset((A1, z1, B1))}
    # What is said of the record holds for both.
    await map_.says(A1, B1, "different")
    assert await map_.state() == ({}, set())
    await map_.says(z1, B1, "same")
    assert _of(await map_.pairs(), "confirmed") == pairs((A1, B1), (z1, B1))
    # Another record of that place, by either connection, is a second owner.
    await map_.says(z1, B1, "different")
    await map_.put({("z", 2): company(vat=VAT), C1: company(vat=VAT)})
    assert await map_.things() == set()


async def test_two_sources_written_at_once_miss_nothing(map_: Map) -> None:
    """Each brings an owner of the VAT id the other does not see yet."""
    await map_.put({A1: company(vat=VAT), B2: company("Else")})
    ready = asyncio.Event()

    async def first() -> None:
        async with map_.held("a") as (db, source):
            ready.set()
            await map_.page(db, source, {2: company(vat=VAT)})
            await asyncio.sleep(0.3)

    async def second() -> None:
        await ready.wait()
        async with map_.held("b") as (db, source):
            await map_.page(db, source, {1: company(vat=VAT)})

    await asyncio.wait_for(asyncio.gather(first(), second()), 20)
    assert await map_.things() == set()
    assert _of(await map_.pairs(), "likely") == pairs((A1, A2), (A1, B1), (A2, B1))


async def test_passes_and_corrections_at_once_do_not_block_each_other(map_: Map) -> None:
    names: list[R] = [(system, id_) for system in "abc" for id_ in range(1, 21)]
    await map_.put({name: company(vat=german(81000000 + name[1])) for name in names})

    async def passes(system: str) -> None:
        for turn in range(6):
            async with map_.held(system) as (db, source):
                ids = random.Random(turn).sample(range(1, 21), 20)
                await map_.page(db, source, {n: company(str(turn), vat=VAT) for n in ids[:3]})
                await map_.page(db, source, {n: company(vat=german(81000000 + n)) for n in ids})

    async def people() -> None:
        for turn in range(12):
            await map_.says(("a", turn + 1), ("b", turn + 1), ("same", "different")[turn % 2])

    try:
        await asyncio.wait_for(asyncio.gather(*map(passes, "abc"), people()), 60)
    except DBAPIError as exc:  # pragma: no cover
        pytest.fail(f"a deadlock: {type(exc.orig).__name__}")
    things = await map_.things()
    # Of the first twelve every second pair was told apart, and the third with it.
    assert things == {
        frozenset((system, n) for system in "abc") for n in range(1, 21) if n > 12 or n % 2
    }


# ------------------------------------------------------------------ what it costs


async def _statements(map_: Map, system: str, records: dict[int, dict[str, Any]]) -> int:
    count = 0

    def counted(*_: Any) -> None:
        nonlocal count
        count += 1

    async with map_.held(system) as (db, source):
        connection = (await db.connection()).sync_connection
        event.listen(connection, "after_cursor_execute", counted)
        await map_.page(db, source, records)
        event.remove(connection, "after_cursor_execute", counted)
    return count


async def test_a_page_costs_the_same_however_big_its_group(map_: Map) -> None:
    def page(count: int, **fields: Any) -> dict[int, dict[str, Any]]:
        return {n: company(**fields) for n in range(1, count + 1)}

    await map_.put({B1: company(vat=VAT), C1: company(vat=VAT)})
    await map_.put({("a", n): one for n, one in page(100, vat=OTHER_VAT).items()})
    # Changed, joined anew, and joined no more: two of them, or all.
    costs = []
    for count in (2, 100):
        cost = [await _statements(map_, "a", page(count, vat=VAT))]
        if count == 100:
            # All of them suggestions, but not every two of the hundred.
            found = await map_.pairs()
            assert len(found) == 201 and _of(found, "likely") == set(found)
        cost.append(await _statements(map_, "a", page(count, vat=VAT, city=f"{count}")))
        cost.append(await _statements(map_, "a", page(count, vat=OTHER_VAT)))
        costs.append(cost)
    # At most 27 now, 7 of them to look for what agents did to the records.
    assert costs[0] == costs[1] and max(costs[0]) <= 29
    # A hundred that a person joined are one thing.
    await map_.clear()
    await map_.put({("a", n): company(str(n)) for n in range(1, 101)})
    ids = {record: id_ for id_, record in (await map_.ids()).items()}
    async with map_.acme.app_session(map_.acme.tenant) as db:
        for n in range(1, 100):
            await correct(db, actor=map_.actor, a=ids["a", n], b=ids["a", n + 1], verdict="same")
    assert [len(some) for some in await map_.things()] == [100]
    two, all_ = ({n: company(name) for n in range(1, c + 1)} for c, name in ((2, "x"), (100, "y")))
    assert await _statements(map_, "a", two) == await _statements(map_, "a", all_)
    assert [len(some) for some in await map_.things()] == [100]


async def test_a_value_everybody_has_is_no_suggestion(
    map_: Map, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(joins, "MOST_PAIRS", 5)
    page = {(system, n): company(website="solar21.de") for system in "ab" for n in (1, 2)}
    await map_.put(page)
    assert len(await map_.pairs()) == 6
    await map_.put({A3: company(website="solar21.de")})
    assert await map_.pairs() == {}
    await map_.drop(A3)
    assert len(await map_.pairs()) == 6


async def test_a_value_on_too_many_records_is_not_followed(
    map_: Map, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Above the number no pair is left, however it is crossed, and below it all are
    back."""
    monkeypatch.setattr(joins, "MOST_HELD", 6)

    def of(system: str, *ids: int, site: str = "solar21.de") -> dict[R, dict[str, Any]]:
        return {(system, n): company(str(n), website=site) for n in ids}

    await map_.put(of("a", 1, 2, 3) | of("b", 1, 2, 3))
    full = await map_.pairs()
    assert len(full) == 15
    # One by one, and more at once than the number itself.
    for more in ((4,), tuple(range(4, 24))):
        await map_.put(of("a", *more))
        assert await map_.pairs() == {}, len(more)
        await map_.put(of("a", *more, site="else.de"))
        assert full.items() <= (await map_.pairs()).items()
        await map_.put(of("a", *more))
        await map_.drop(*(("a", n) for n in more))
        assert await map_.pairs() == full
    # A whole source comes and goes.
    await map_.put(of("c", *range(1, 21)))
    assert await map_.pairs() == {}
    async with map_.held("c") as (db, source):
        await remove(db, source)
    assert await map_.pairs() == full


async def test_an_emptied_source_does_not_read_all_who_are_left(
    map_: Map, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Every round would follow the value again, with the map held."""
    monkeypatch.setattr(joins, "MOST_HELD", 6)
    monkeypatch.setattr(joins, "_AT_ONCE", 5)
    site = {"website": "solar21.de"}
    ids = range(1, 31)
    await map_.put(
        {
            (system, n): company(vat=german(81000000 + n), **site)
            for system in ("a", "b")
            for n in ids
        }
    )
    assert len(await map_.things()) == 30
    read: list[int] = []
    alike = joins._alike

    async def counted(db: AsyncSession, tenant_id: uuid.UUID, refs: Any) -> Any:
        read.append(len(refs))
        return await alike(db, tenant_id, refs)

    monkeypatch.setattr(joins, "_alike", counted)
    async with map_.held("a") as (db, source):
        await remove(db, source)
    assert await map_.state() == ({}, set())
    assert read == [5] * 6


async def test_a_page_does_not_read_all_who_have_a_value(
    map_: Map, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(joins, "MOST_HELD", 20)
    shared = {"website": "solar21.de"}
    await map_.put({(system, n): company(**shared) for system in "ab" for n in range(1, 101)})
    ids = {record: id_ for id_, record in (await map_.ids()).items()}
    async with map_.held("a") as (db, _):
        asked = {"ids": [ids[A1]], "tenant": map_.acme.tenant, "most": 20 + 1}
        assert list(await db.scalars(joins._REACH, asked)) == [ids[A1]]


async def test_a_customer_is_looked_at_without_its_orders(map_: Map) -> None:
    """They belong to it as well, and there may be thousands."""
    await map_.put({A1: company(), A2: company(**under(1))})
    ids = {record: id_ for id_, record in (await map_.ids()).items()}
    async with map_.held("a") as (db, source):
        order = {"entity": "sale.order", "record_id": "7", "kind": "order", "name": "S7"}
        at = {"tenant_id": source.tenant_id, "changed_there": NOW, "entry": "x:y"}
        ref = m.WorldRef(source_id=source.id, **order, **at)
        db.add(ref)
        await db.flush()
        to = {"to_entity": PARTNER, "to_record_id": "1", "to_ref_id": ids[A1]}
        link = {"tenant_id": source.tenant_id, "from_ref_id": ref.id, "kind": "belongs_to"}
        db.add(m.WorldLink(**link, **to))
        await db.flush()
        for asked, reached in ((ids[A1], {ids[A1], ids[A2]}), (ref.id, {ref.id})):
            found = {"ids": [asked], "tenant": source.tenant_id, "most": 9}
            assert set(await db.scalars(joins._REACH, found)) == reached


async def test_nothing_of_another_organisation_is_joined(map_: Map, acme: Company) -> None:
    from tests.world.source import company as organisation

    other = Map(await organisation(acme.app_session))
    await map_.put({A1: company(vat=VAT)})
    await other.put({B1: company(vat=VAT)})
    assert (await map_.state(), await other.state()) == (({}, set()), ({}, set()))
    async with acme.app_session(acme.tenant) as db:
        assert await db.scalar(select(func.count()).select_from(m.WorldRef)) == 1

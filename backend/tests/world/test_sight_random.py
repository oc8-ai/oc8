"""What is hidden changes nothing: an answer over the whole map is the answer over a map
that never had it. Random maps, and who sees what worked out here a second time.

Among the random records are some that are put together (`World.hard`), as chance alone
rarely makes them. It finds only what an answer says: not how long it took or how many
calls it needed (`test_read`, `test_sight`), nor what comes of rules and logins of agents,
as every agent here reaches the system and all logins lead to one place (`test_sight`).
Two people of one mailbox and more holders of a key than may be alike are too rare here to
rely on: `test_read` has a test for each. On the crowded maps (`World.crowd`) there is more
hidden around everything than any limit lets through."""

from __future__ import annotations

import datetime as dt
import random
import uuid
from collections import defaultdict
from dataclasses import dataclass, field
from typing import Any

import pytest
from sqlalchemy import delete, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m
from oc8.data_rights.asker import AUTOMATIC, OUTSIDE, Asker
from oc8.data_rights.touched import AREAS_KEY, OUTSIDE_WORDS
from oc8.world import joins, read
from oc8.world import sight as sight_module
from oc8.world import things as things_module
from oc8.world.contract import WITHIN_A_THING
from oc8.world.read import changes, path, search, suggestions, view, visible_refs
from oc8.world.sight import world_sight
from tests.data_rights.rights import ALL_ODOO
from tests.world.chart import ENTITIES, NOW, Chart
from tests.world.test_sight import REACH

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("redis_url")]

SEEDS = range(4)
CROWDED = range(4, 6)
#: Of the ten askers so many play on each map, another part of them every time.
EACH = 4
NAMES = ("Solar21", "Solar21 GmbH", "Solar Nord", "Eva Klein", "Klein Bau", "Nord Bau AG")
KEYS = (
    ("vat", "DE811907980"),
    ("mail", "e.klein@solar21.de"),
    ("mail", "info@solar21.de"),
    ("domain", "solar21.de"),
    ("domain", "nord-bau.de"),
)
WHAT = ("created", "status_changed", "confirmed", "paid", "cancelled", "agent_changed")
SECRET = "An agent nobody here may know"
#: An area no release and no login opens.
NOBODYS = "nobody's"
#: Kinds whose records the login shows by their name alone when it may not read the
#: field, and `state`, which a task shows itself without.
CLOSED_FIELDS: tuple[set[str], ...] = (
    {"state"},
    set(),
    {"vat", "priority"},
    {"amount_total"},
)


@dataclass
class Eyes:
    """An asker, and what of the map is theirs."""

    called: str
    asker: Asker
    agent: m.Agent | None = None
    #: Released, by system.
    areas: dict[str, set[str]] = field(default_factory=dict)
    #: What their own login shows: which records, but not these fields.
    shown: set[uuid.UUID] = field(default_factory=set)
    has_login: bool = False
    #: What a run may have read whose work they hear of.
    marks: set[str] = field(default_factory=set)
    closed: set[str] = field(default_factory=set)


@dataclass
class Row:
    id: uuid.UUID
    system: str
    entity: str
    private: bool
    area: str
    #: The same record, whichever connection read it.
    record: tuple[str, str, str]


def _level(eyes: Eyes, row: Row) -> str | None:
    """How much the asker sees of a record, whoever names it: all, all but the
    optional fields, or its name."""
    if row.area in eyes.areas.get(row.record[0], ()):
        return "whole"
    # An agent has only one of the two connections.
    reached = ("odoo",) if eyes.agent else ("odoo", "odoo2")
    if not eyes.has_login or row.system not in reached or row.id not in eyes.shown:
        return None
    needs = {
        "res.partner": {"vat", "website"},
        "sale.order": {"state", "amount_total"},
        "account.move": {"state", "amount_total"},
        "project.task": {"priority"},
        "helpdesk.ticket": {"priority"},
    }[row.entity]
    if needs & eyes.closed:
        return "bare"
    return "required" if row.entity == "project.task" and "state" in eyes.closed else "whole"


def _visible(
    eyes: Eyes, rows: dict[uuid.UUID, Row], links: list[tuple[uuid.UUID, uuid.UUID, str]]
) -> dict[uuid.UUID, str]:
    levels = {id_: level for id_, row in rows.items() if (level := _level(eyes, row))}
    telling = {id_ for id_, level in levels.items() if level != "bare"}
    by_another = {
        to
        for one, to, kind in links
        if kind not in WITHIN_A_THING and one in telling and not rows[one].private
    }
    by_part = {
        to for one, to, kind in links if kind in WITHIN_A_THING and one in telling & by_another
    }
    named = by_another | by_part
    return {id_: how for id_, how in levels.items() if not rows[id_].private or id_ in named}


class World:
    def __init__(self, chart: Chart, seed: int) -> None:
        self.chart, self.dice = chart, random.Random(seed)
        self.rows: dict[uuid.UUID, Row] = {}
        self.links: list[tuple[uuid.UUID, uuid.UUID, str]] = []
        #: One whose events tell of a field a login may lack.
        self.task = uuid.uuid4()
        #: What runs may have read.
        self.marks: list[str] = []

    async def _ref(self, system: str, entity: str = "res.partner", **fields: Any) -> uuid.UUID:
        """A record. Its `area` is one nobody has, where one is named."""
        chart, kind = self.chart, fields.setdefault("kind", ENTITIES[entity][0])
        name = fields.pop("name", f"{kind} Solar {len(self.rows)}")
        area = chart.areas[system] or ENTITIES[entity][1]
        if other := fields.pop("area", None):
            area = other
            fields["entry"] = chart.entry(area, system)
        fields.setdefault("changed_there", NOW - dt.timedelta(hours=len(self.rows)))
        fields.setdefault("record_id", str(1000 + len(self.rows)))
        id_ = await chart.ref(name, entity, system=system, **fields)
        place = "odoo" if system == "odoo2" else system
        record = place, entity, fields["record_id"]
        private = fields.get("only_when_named", False)
        self.rows[id_] = Row(id_, system, entity, private, area, record)
        return id_

    async def fill(self, agents: list[m.Agent]) -> None:
        chart, dice = self.chart, self.dice
        for n in range(26):
            entity = dice.choice(["res.partner"] * 5 + [*ENTITIES][1:])
            system = dice.choice(("odoo", "odoo", "desk"))
            kind = ENTITIES[entity][0]
            if entity == "res.partner":
                kind = dice.choice(("company", "company", "person", "address"))
            fields: dict[str, Any] = {
                "kind": kind,
                "only_when_named": kind == "person" and dice.random() < 0.6,
                "archived": dice.random() < 0.1,
                "is_open": dice.choice((True, False, None)),
                "status": dice.choice(("New", None)),
                "facts": {"priority": str(n), "state": "done"} if entity == "project.task" else {},
                "roles": (
                    [dice.choice(("customer", "supplier"))] if entity != "res.partner" else []
                ),
            }
            if entity == "res.partner":
                fields["name"] = dice.choice(NAMES)
            id_ = await self._ref(system, entity, **fields)
            if system == "odoo" and dice.random() < 0.2:
                same: dict[str, Any] = {"changed_there": NOW - dt.timedelta(hours=n)}
                same |= {"record_id": self.rows[id_].record[2]}
                name = chart.names[id_]
                await self._ref("odoo2", entity, **{**fields, "name": name, **same})
        await self._connect()
        await self.hard()
        await chart.rejoin()
        for id_ in list(self.rows):
            for _ in range(dice.randrange(3)):
                await self._event(id_, agents)

    async def hard(self) -> None:
        """What chance alone rarely puts together."""
        chart = self.chart
        for n in range(3):
            # A private person named by the order of an address of theirs.
            who = await self._ref("odoo", kind="person", only_when_named=True)
            address = await self._ref("odoo", kind="address")
            await self._link(address, who, "part_of")
            await self._link(await self._ref("odoo", "sale.order"), address, "belongs_to")
            # A key only these have, and one a second record has too.
            here, there = await self._ref("odoo"), await self._ref("desk")
            for id_ in (here, there):
                await chart.key(id_, "vat", f"rare {n}")
            if n:
                # The last one nobody sees.
                second = await self._ref("odoo", area=None if n == 1 else NOBODYS)
                await chart.key(second, "vat", f"rare {n}")
        # What came of a field a login may lack.
        self.task = await self._ref(
            "odoo", "project.task", facts={"priority": "1", "state": "done"}
        )
        await chart.event(self.task, "done", params={"field": "state", "to": "done"})
        # And what a run read with somebody's own login: theirs, but not by an agent.
        for mark in self.marks:
            if ":member:" in mark:
                await chart.event(
                    self.task, "task_done", params={"reason": f"<{mark}>"}, read={mark}
                )
        # One of two is sure to be the other, but for a third that nobody sees.
        a, a2 = await self._ref("odoo"), await self._ref("odoo")
        b, hidden = await self._ref("desk"), await self._ref("desk", area=NOBODYS)
        for id_ in (a, b):
            await chart.key(id_, "vat", "held")
        for pair in ((b, a2), (a, hidden), (a2, hidden)):
            await chart.said(*pair)

    async def crowd(self, many: int) -> None:
        """Hidden records before all others: by name, by time, at every key and at every
        partner."""
        chart = self.chart
        partners = [
            row
            for row in self.rows.values()
            if row.entity == "res.partner" and row.system == "odoo"
        ]
        around: list[Any] = []
        tenant = chart.acme.tenant
        newest: dict[str, Any] = {"area": NOBODYS, "changed_there": NOW}
        for n in range(many):
            name = "A Klein Solar"
            firm = await self._ref("odoo", kind="company", name=name, **newest)
            for rule, value in (*KEYS, *(("vat", f"rare {i}") for i in range(3))):
                key = {"rule": rule, "value": value}
                around.append(m.WorldKey(tenant_id=tenant, ref_id=firm, **key))
            order = await self._ref("odoo", "sale.order", name=name, **newest)
            for id_ in (firm, order):
                await chart.event(id_, "created", NOW - dt.timedelta(seconds=n))
                for to in partners:
                    there = {"to_entity": to.entity, "to_record_id": to.record[2]}
                    there |= {"kind": "belongs_to", "to_ref_id": to.id}
                    around.append(m.WorldLink(tenant_id=tenant, from_ref_id=id_, **there))
                    self.links.append((id_, to.id, "belongs_to"))
        await chart.add(*around)
        await chart.rejoin()

    async def _connect(self) -> None:
        chart, dice = self.chart, self.dice
        of = defaultdict(list)
        for row in self.rows.values():
            of[row.system, row.entity == "res.partner"].append(row.id)
        for row in self.rows.values():
            partners = [id_ for id_ in of[row.system, True] if id_ != row.id]
            if not partners:
                continue
            if row.entity != "res.partner":
                await self._link(row.id, dice.choice(partners), "belongs_to")
            elif dice.random() < 0.5:
                kind = dice.choice(("belongs_to", "works_at", "part_of"))
                await self._link(row.id, dice.choice(partners), kind)
            if row.entity == "res.partner":
                for rule, value in dice.sample(KEYS, dice.randrange(3)):
                    if rule != "vat" or dice.random() < 0.7:
                        await chart.key(row.id, rule, value)
        # Of a record read twice only one is named: a second time it would be the same.
        partners = [
            row.id
            for row in self.rows.values()
            if row.entity == "res.partner" and row.system != "odoo2"
        ]
        said = set()
        for _ in range(5):
            a, b = sorted(dice.sample(partners, 2))
            if (a, b) not in said:
                said.add((a, b))
                await chart.said(a, b, dice.choice(("same", "same", "different")))

    async def _link(self, a: uuid.UUID, b: uuid.UUID, kind: str) -> None:
        await self.chart.link(a, b, kind)
        self.links.append((a, b, kind))

    async def _event(self, id_: uuid.UUID, agents: list[m.Agent]) -> None:
        chart, dice = self.chart, self.dice
        what = dice.choice((*WHAT, "agent_changed"))
        at = NOW - dt.timedelta(minutes=dice.randrange(60 * 24))
        if not what.startswith("agent_"):
            params = {"field": dice.choice(("state", "stage_id")), "to": "x"}
            await chart.event(id_, what, at, params=params)
            return
        read: set[str] = set()
        if dice.random() < 0.6:
            read = {dice.choice(self.marks)}
        # It says in words what must be known to hear of it.
        params = {"reason": f"needs <{'>, <'.join(sorted(read))}>", "outcome": "done"}
        params["agent_id"] = str(dice.choice(agents).id)
        await chart.event(id_, what, at, params=params, read=read)
        if dice.random() < 0.7:
            # The source tells of the same change.
            params = {"field": "stage_id", "to": "y"}
            await chart.event(id_, "status_changed", at + dt.timedelta(minutes=1), params=params)

    async def delete_hidden(self, db: AsyncSession, eyes: Eyes, seen: dict[uuid.UUID, str]) -> None:
        """What the asker does not see is not there and never was."""
        sources = {row.id: row for row in await db.scalars(select(m.WorldSource))}
        refs = {row.id: row for row in await db.scalars(select(m.WorldRef))}
        name = {
            id_: (*_place(sources[row.source_id]), row.entity, row.record_id)
            for id_, row in refs.items()
        }
        there = {name[id_] for id_ in seen}
        for said in await db.scalars(select(m.WorldCorrection)):
            sides = [
                tuple(getattr(said, f"{side}_{part}") for part in _PARTS) for side in ("a", "b")
            ]
            if not there.issuperset(sides):
                await db.delete(said)
        await db.flush()
        bare = [id_ for id_, level in seen.items() if level == "bare"]
        partly = [id_ for id_, level in seen.items() if level == "required"]
        event, key, link = m.WorldEvent, m.WorldKey, m.WorldLink
        for one in await db.scalars(select(event).where(event.data_rights.is_not(None))):
            if not set(one.data_rights[AREAS_KEY]) <= eyes.marks:
                await db.delete(one)
        await db.flush()
        by_system = event.origin.startswith("source:")
        await db.execute(delete(event).where(event.ref_id.in_(bare), by_system))
        lost = event.params["field"].astext.in_(eyes.closed)
        await db.execute(delete(event).where(event.ref_id.in_(partly), lost))
        await db.execute(delete(key).where(key.ref_id.in_(bare)))
        await db.execute(delete(link).where(link.from_ref_id.in_(bare)))
        hidden = [id_ for id_ in refs if id_ not in seen]
        # A link to something that is not on the map stays: a parent nobody sees.
        await db.execute(update(link).where(link.to_ref_id.in_(hidden)).values(to_ref_id=None))
        await db.execute(delete(link).where(link.from_ref_id.in_(hidden)))
        for table in (event, key):
            await db.execute(delete(table).where(table.ref_id.in_(hidden)))
        join = m.WorldJoin
        await db.execute(delete(join).where(or_(join.ref_a_id.in_(refs), join.ref_b_id.in_(refs))))
        await db.execute(delete(m.WorldRef).where(m.WorldRef.id.in_(hidden)))
        db.expunge_all()
        await joins.rejoin(db, list(seen), came=0)
        await db.flush()
        db.expunge_all()


_PARTS = ("system_key", "target", "entity", "record_id")


def _place(source: m.WorldSource) -> tuple[str, str]:
    return source.system_key, source.target


async def _everything(
    db: AsyncSession, eyes: Eyes, ids: list[uuid.UUID], pairs: list[tuple[uuid.UUID, uuid.UUID]]
) -> dict[str, Any]:
    once: list[Any] = []

    async def sight() -> Any:
        # What a login was told is of one question.
        if not once or eyes.has_login:
            asked = {"asker": eyes.asker, "agent": eyes.agent, "own_login": eyes.has_login}
            once[:] = [await world_sight(db, **asked)]
        return once[0]

    said: dict[str, Any] = {}
    for text in ("solar", "klein", "solar21.de", "e.klein@solar21.de", "DE811907980"):
        said[f"search {text}"] = await search(db, await sight(), text)
    said["search 2"] = await search(db, await sight(), "a", limit=2)
    said["search people"] = await search(db, await sight(), "e", kinds=["person"])
    for limit in (1, 3, 200):
        since = NOW - dt.timedelta(days=9)
        said[f"changes {limit}"] = await changes(db, await sight(), since, limit=limit)
    said["suggestions"] = await suggestions(db, await sight())
    for id_ in ids:
        said[f"view {id_}"] = await view(db, await sight(), id_)
    for a, b in pairs:
        said[f"path {a} {b}"] = await path(db, await sight(), a, b)
    return said


async def _askers(chart: Chart, dice: random.Random) -> tuple[list[Eyes], list[m.Agent]]:
    def some(least: int = 0) -> list[str]:
        return dice.sample(sorted(ALL_ODOO), dice.randint(least, len(ALL_ODOO)))

    team_areas, own_areas, outside = some(1), some(1), some(1)
    team = await chart.acme.team("Agents", **REACH)
    await chart.acme.release(team, "odoo", team_areas)
    agent = await chart.acme.agent(team, narrowing=REACH["frame"])
    await chart.acme.release_agent(agent, "odoo", outside, None)
    eyes = [
        Eyes("an agent nobody asked", AUTOMATIC, agent, {"odoo": set(team_areas)}),
        Eyes("outside people", OUTSIDE, agent, {"odoo": set(outside)}),
        Eyes("an administrator", Asker("person", chart.acme.admin)),
    ]
    for called, areas, desk, login in (
        ("released", some(1), True, False),
        ("own login", [], False, True),
        ("own login and released", own_areas, True, True),
    ):
        name = called.replace(" ", "-")
        who = await chart.person(name, *areas, desk=desk)
        if login:
            await chart.acme.credential(owner=who)
        theirs = {"odoo": set(areas)} | ({"desk": {"all"}} if desk else {})
        asker = Asker("person", who)
        eyes.append(Eyes(called, asker, None, theirs, has_login=login))
        both = {"odoo": set(areas) & set(team_areas)}
        eyes.append(Eyes(f"{called}, by an agent", asker, agent, both))
        if login and areas:
            eyes.append(Eyes(f"{called}, all by an agent", asker, agent, both, has_login=True))
    for one in eyes:
        one.marks = {chart.entry(area, of) for of, some in one.areas.items() for area in some}
        if one.asker is not OUTSIDE:
            one.marks.add(OUTSIDE_WORDS)
        if one.has_login and one.agent is None:
            one.marks |= {f"{key}:member:{one.asker.member_id}" for key in chart.keys.values()}
    far = await chart.acme.agent(await chart.acme.team("Far"))
    await chart.acme.change(m.Agent, far.id, name=SECRET)
    return eyes, [agent, far]


def _made_from(eyes: Eyes, world: World) -> set[str]:
    """What an answer to them may be made from."""
    if not eyes.has_login:
        return eyes.marks
    return eyes.marks | {f"{world.chart.keys['odoo']}:member:{eyes.asker.member_id}"}


@pytest.mark.parametrize("seed", [*SEEDS, *CROWDED])
async def test_the_answers_are_those_of_a_map_without_what_is_hidden(
    chart: Chart, seed: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    for limit, low in (("MOST_LINKED", 2), ("MOST_CHANGES", 200)):
        monkeypatch.setattr(read, limit, low)
    # How long it may take is not what is asked here.
    monkeypatch.setattr(sight_module, "WITHIN_S", 60)
    if seed % 2:
        # As with thousands of records: back over the events step by step.
        monkeypatch.setattr(read, "_FEW", 0)
    await chart.on("desk")
    # A second connection to the same place.
    await chart.on("odoo2", of="odoo")
    world = World(chart, seed)
    askers, agents = await _askers(chart, world.dice)
    entries = [chart.entry(area) for area in sorted(ALL_ODOO)]
    persons = [f"{chart.keys['odoo']}:member:{eyes.asker.member_id}" for eyes in askers[2:]]
    world.marks = [*entries, chart.entry("all", "desk"), OUTSIDE_WORDS, *sorted({*persons})]
    await world.fill(agents)
    if seed in CROWDED:
        for of, limit, low in (
            # Also the pairs that may be one: more than are shown, as it is with them.
            (read, "MOST_ASKED", 24),
            (read, "MOST_SUGGESTED", 3),
            (read, "_MOST_NEXT_ASKED", 6),
            (sight_module, "MOST_ASKED", 6),
            (things_module, "MOST_ASKED", 6),
        ):
            monkeypatch.setattr(of, limit, low)
        await world.crowd(25)
    ids, told = list(world.rows), 0
    start = seed * EACH % len(askers)
    playing = (askers * 2)[start : start + EACH]
    # Who asks with their own login through an agent, always.
    playing += [one for one in askers if one.has_login and one.agent and one not in playing]
    for eyes in playing:
        chart.bridge.unknown_fields = set()
        await chart.opens()
        if seed % 2:
            monkeypatch.setattr(read, "_BACK", (3, 7, 11))
        if eyes.has_login:
            records = sorted({row.record for row in world.rows.values()})
            open_ = {record for record in records if world.dice.random() < 0.6}
            open_ |= {world.rows[world.task].record}
            open_ -= {row.record for row in world.rows.values() if row.area == NOBODYS}
            eyes.shown = {id_ for id_ in ids if world.rows[id_].record in open_}
            nth = [one.called for one in askers if one.has_login].index(eyes.called)
            eyes.closed = CLOSED_FIELDS[nth % len(CLOSED_FIELDS)]
            first = {world.rows[id_].record: id_ for id_ in ids if id_ in eyes.shown}
            await chart.opens(*(id_ for record, id_ in first.items() if record[0] == "odoo"))
            chart.bridge.unknown_fields = eyes.closed
        seen = _visible(eyes, world.rows, world.links)
        hidden = {str(id_) for id_ in ids if id_ not in seen}
        asked_for = [*world.dice.sample(ids, 8), *list(seen)[:6]]
        pairs = [(a, b) for a, b in (world.dice.sample(ids, 2) for _ in range(6))]
        await chart.forget()
        async with chart.acme.app_session(chart.acme.tenant) as db:
            sight = await world_sight(
                db, asker=eyes.asker, agent=eyes.agent, own_login=eyes.has_login
            )
            assert (await visible_refs(db, sight, ids)).keys() == seen.keys(), eyes.called
            await chart.forget()
            before = await _everything(db, eyes, asked_for, pairs)
            for asked, answer in before.items():
                said = repr(answer)
                assert not [id_ for id_ in hidden if id_ in said], (eyes.called, asked)
                others = {*world.marks} - eyes.marks
                assert not [mark for mark in others if f"<{mark}>" in said], (eyes.called, asked)
                assert SECRET not in said
                if answer is not None:
                    assert answer.made_from <= _made_from(eyes, world), (eyes.called, asked)
            await chart.forget()
            await world.delete_hidden(db, eyes, seen)
            after = await _everything(db, eyes, asked_for, pairs)
            for asked, answer in before.items():
                assert answer == after[asked], (eyes.called, asked)
            told += len(before["changes 200"].lines) + len(before["suggestions"].pairs)
            await db.rollback()
    # Something was there to tell.
    assert told

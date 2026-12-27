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
import inspect
import random
import re
import uuid
from collections import defaultdict
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

import pytest
from sqlalchemy import delete, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m
from oc8.data_rights.asker import AUTOMATIC, OUTSIDE, Asker
from oc8.data_rights.touched import AREAS_KEY, COLLEAGUES, OUTSIDE_WORDS
from oc8.world import fetch, joins, read
from oc8.world import sight as sight_module
from oc8.world import things as things_module
from oc8.world.contract import WITHIN_A_THING
from oc8.world.read import (
    changes,
    history,
    links,
    path,
    search,
    suggestions,
    things,
    view,
    visible_refs,
)
from oc8.world.sight import world_sight
from oc8.world.sources import mapped
from oc8.world.things import maybe_alike
from tests.data_rights.rights import ALL_ODOO
from tests.world.chart import ENTITIES, NOW, Chart, in_one_transaction
from tests.world.test_sight import REACH

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("redis_url")]

SEEDS = range(4)
CROWDED = range(4, 6)
#: Crowded too, with every limit so low that a place a hidden record takes is missed.
NARROW = range(6, 9)
LOW: dict[Any, dict[str, Any]] = {
    read: {
        "MOST_FOUND": 3,
        "MOST_LISTED": 2,
        "MOST_LINKED": 2,
        "MOST_OF_A_KIND": 3,
        "MOST_OPEN": 2,
        "MOST_EVENTS": 2,
        "MOST_CHANGES": 3,
        "MOST_NOTES": 2,
        "MOST_SUGGESTED": 3,
        "MOST_ASKED": 3,
        "_MOST_NEXT": 3,
        "_MOST_NEXT_ASKED": 2,
        "_FEW": 2,
        "_BACK": (2, 3, 3),
    },
    sight_module: {"MOST_ASKED": 3, "_MOST_TOLD": 3, "_MOST_KEYS": 2},
    things_module: {"MOST_ASKED": 3},
    joins: {"MOST_HELD": 3, "MOST_ALIKE": 2},
}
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
        # Somebody who works at a firm nobody sees, and is a private customer too.
        self.eva = await self._ref("desk", kind="person")
        private = await self._ref("odoo", kind="person", only_when_named=True)
        order = await self._ref("odoo", "sale.order")
        for id_ in (self.eva, private):
            await chart.key(id_, "mail", "rare@eva.de")
        await self._link(order, private, "belongs_to")
        await self._link(self.eva, hidden, "works_at")
        self.shown = {self.rows[id_].record for id_ in (self.task, private, order)}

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

    async def write_notes(self, agents: list[m.Agent]) -> None:
        """At every record, hidden or not: of people, and of runs that had read something."""
        # Dice of their own: the maps stay those they were.
        dice = random.Random(len(self.rows))
        # Two connections read one record, whose notes are the same.
        for record in sorted({row.record for row in self.rows.values()}):
            id_ = next(id_ for id_, row in self.rows.items() if row.record == record)
            async with self.chart.acme.app_session(self.chart.acme.tenant) as db:
                ref = await db.get_one(m.WorldRef, id_)
                source = await db.get_one(m.WorldSource, ref.source_id)
                for _ in range(dice.randrange(6)):
                    mark = dice.choice(self.marks) if dice.random() < 0.6 else None
                    of_run = {"agent_id": dice.choice(agents).id}
                    of_run["data_rights"] = {AREAS_KEY: [mark]} if mark else None
                    by_agent = mark is not None or dice.random() < 0.3
                    db.add(
                        m.WorldNote(
                            tenant_id=ref.tenant_id,
                            system_key=source.system_key,
                            target=source.target,
                            entity=ref.entity,
                            record_id=ref.record_id,
                            text=f"needs <{mark}>" if mark else "for all",
                            created_at=NOW - dt.timedelta(minutes=dice.randrange(600)),
                            by_agent=by_agent,
                            **(of_run if by_agent else {}),
                        )
                    )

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
        for note in await db.scalars(select(m.WorldNote)):
            marks = (note.data_rights or {}).get(AREAS_KEY, ())
            at = tuple(getattr(note, part) for part in _PARTS)
            if at not in there or not {*marks} <= eyes.marks:
                await db.delete(note)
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
    chart: Chart,
    db: AsyncSession,
    eyes: Eyes,
    ids: list[uuid.UUID],
    pairs: list[tuple[uuid.UUID, uuid.UUID]],
) -> tuple[dict[str, Any], dict[str, int]]:
    """The answers, and how many calls each took."""
    once: list[Any] = []

    async def sight() -> Any:
        # What a login was told is of one question.
        if not once or eyes.has_login:
            asked = {"asker": eyes.asker, "agent": eyes.agent, "own_login": eyes.has_login}
            once[:] = [await world_sight(db, **asked)]
        return once[0]

    said: dict[str, Any] = {}
    calls: dict[str, int] = {}

    async def ask(name: str, question: Callable[..., Awaitable[Any]], *of: Any, **how: Any) -> None:
        chart.bridge.calls.clear()
        said[name] = await question(db, await sight(), *of, **how)
        calls[name] = len(chart.bridge.calls)

    async def pages(
        name: str, question: Callable[..., Awaitable[Any]], *of: Any, **how: Any
    ) -> None:
        """From the first page to the last, or the third."""
        after = None
        for n in range(3):
            await ask(f"{name}, page {n}", question, *of, after=after, **how)
            answer = said[f"{name}, page {n}"]
            if answer is None:
                return
            after = answer.next_links.get("order") if question is links else answer.next
            if after is None:
                return

    for text in ("solar", "klein", "solar21.de", "e.klein@solar21.de", "DE811907980"):
        await ask(f"search {text}", search, text)
    await ask("search 2", search, "a", limit=2)
    await ask("search people", search, "e", kinds=["person"])
    for limit in (1, 3, 200):
        await ask(f"changes {limit}", changes, NOW - dt.timedelta(days=9), limit=limit)
    await ask("suggestions", suggestions)
    for kind, is_open in (("company", None), ("company", True), ("person", None), ("order", None)):
        await pages(f"{kind} {is_open}", things, kind, is_open=is_open, limit=2)
    for id_ in ids:
        await ask(f"view {id_}", view, id_)
    # What `view` begins with.
    for id_ in ids[:2]:
        await pages(f"links {id_}", links, id_, ["order"], most=read.MOST_LINKED)
        some = {"kinds": ["order", "invoice", "person"], "most": read.MOST_OF_A_KIND}
        await ask(f"links {id_} of some kinds", links, id_, **some)
        await pages(f"history {id_}", history, id_)
    for a, b in pairs:
        await ask(f"path {a} {b}", path, a, b)
    return said, calls


async def _all_stored(db: AsyncSession, _: Any) -> list[tuple[uuid.UUID, str, uuid.UUID]]:
    """What `things.maybe_alike` leaves out has to be for nothing: this leaves out none."""
    join, ref = m.WorldJoin, m.WorldRef
    rows = select(ref.id, ref.name, join.ref_b_id).join(join, join.ref_a_id == ref.id)
    return list((await db.execute(rows.where(join.certainty == "likely"))).tuples())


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
            one.marks |= {OUTSIDE_WORDS, COLLEAGUES}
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


def _small_pages(monkeypatch: pytest.MonkeyPatch) -> None:
    """What a system is asked for ends with a page: of a hundred, no limit is met."""

    def small(conn: m.McpConnection) -> Any:
        if (found := mapped(conn)) is None:
            return None
        declared, world = found
        page = world.page.model_copy(update={"size": 3})
        return declared, world.model_copy(update={"page": page})

    for module in (sight_module, fetch):
        monkeypatch.setattr(module, "mapped", small)


def test_every_limit_is_among_the_low_ones() -> None:
    """A new one has to be tried with the others, or named here."""
    # Steps are links, not places. The pairs of a key: `joins.MOST_HELD` is lower.
    # One transaction's share of a rejoin decides nothing.
    left = {"MOST_STEPS", "MOST_PAIRS", "_LEAST_STEPS"}
    for module, low in LOW.items():
        there = {
            name for name in vars(module) if re.fullmatch(r"_?(MOST|LEAST)_\w+|_FEW|_BACK", name)
        }
        own = {name for name in there if f"\n{name}: Final" in inspect.getsource(module)}
        assert own - left <= low.keys(), module.__name__


@pytest.mark.parametrize("seed", [*SEEDS, *CROWDED, *NARROW])
async def test_the_answers_are_those_of_a_map_without_what_is_hidden(
    chart: Chart, seed: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    for limit, low in (("MOST_LINKED", 2), ("MOST_CHANGES", 200), ("MOST_NOTES", 2)):
        monkeypatch.setattr(read, limit, low)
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
    world.marks = [
        *entries,
        chart.entry("all", "desk"),
        OUTSIDE_WORDS,
        COLLEAGUES,
        *sorted({*persons}),
    ]
    await world.fill(agents)
    if seed in NARROW:
        for of, lows in LOW.items():
            for limit, low in lows.items():
                monkeypatch.setattr(of, limit, low)
        _small_pages(monkeypatch)
        await world.crowd(8)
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
    await world.write_notes(agents)
    in_one_transaction(monkeypatch)
    ids, told, noted = list(world.rows), 0, 0
    start = seed * EACH % len(askers)
    playing = (askers * 2)[start : start + EACH]
    # Who asks with their own login through an agent, always.
    playing += [one for one in askers if one.has_login and one.agent and one not in playing]
    for eyes in playing:
        chart.bridge.unknown_fields = set()
        await chart.opens()
        if seed % 2 and seed not in NARROW:
            monkeypatch.setattr(read, "_BACK", (3, 7, 11))
        if eyes.has_login:
            records = sorted({row.record for row in world.rows.values()})
            open_ = {record for record in records if world.dice.random() < 0.6}
            open_ |= world.shown
            open_ -= {row.record for row in world.rows.values() if row.area == NOBODYS}
            eyes.shown = {id_ for id_ in ids if world.rows[id_].record in open_}
            nth = [one.called for one in askers if one.has_login].index(eyes.called)
            eyes.closed = CLOSED_FIELDS[nth % len(CLOSED_FIELDS)]
            first = {world.rows[id_].record: id_ for id_ in ids if id_ in eyes.shown}
            await chart.opens(*(id_ for record, id_ in first.items() if record[0] == "odoo"))
            chart.bridge.unknown_fields = eyes.closed
        seen = _visible(eyes, world.rows, world.links)
        hidden = {str(id_) for id_ in ids if id_ not in seen}
        asked_for = [world.eva, *world.dice.sample(ids, 8), *list(seen)[:6]]
        pairs = [(a, b) for a, b in (world.dice.sample(ids, 2) for _ in range(6))]
        await chart.forget()
        async with chart.acme.app_session(chart.acme.tenant) as db:
            sight = await world_sight(
                db, asker=eyes.asker, agent=eyes.agent, own_login=eyes.has_login
            )
            with monkeypatch.context() as patch:
                # More than one question ever has: what is asked for has a place in it.
                patch.setattr(sight_module, "_MOST_TOLD", 2000)
                shown = await visible_refs(db, sight, ids)
            assert shown.keys() == seen.keys(), eyes.called
            await chart.forget()
            before, calls = await _everything(chart, db, eyes, asked_for, pairs)
            # Looking for what may be the same makes nothing the same.
            for id_ in asked_for[:5]:
                if (thing := before[f"view {id_}"]) is not None:
                    sight = await world_sight(
                        db, asker=eyes.asker, agent=eyes.agent, own_login=eyes.has_login
                    )
                    alone = await read._records_of(db, sight, id_, read._what_they_name)
                    assert [one.id for one in alone] == [one.ref_id for one in thing.records]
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
            after, calls_after = await _everything(chart, db, eyes, asked_for, pairs)
            for asked, answer in before.items():
                assert answer == after[asked], (eyes.called, asked)
            # A link is of what a visible record says, but where it leads is not on the map:
            # nor may that there is one cost a call.
            await chart.forget()
            await db.execute(delete(m.WorldLink).where(m.WorldLink.to_ref_id.is_(None)))
            unlinked, calls_unlinked = await _everything(chart, db, eyes, asked_for, pairs)
            for asked, answer in before.items():
                assert answer == unlinked[asked], (eyes.called, asked)
            assert calls == calls_after == calls_unlinked, eyes.called
            told += len(before["changes 200"].lines) + len(before["suggestions"].pairs)
            noted += sum(len(before[f"view {id_}"].notes) for id_ in asked_for if id_ in seen)
            await db.rollback()
    # Something was there to tell.
    assert told and noted


@pytest.mark.parametrize("seed", range(3))
async def test_what_is_left_out_unjudged_is_no_suggestion(
    chart: Chart, seed: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Many records of two and three to a key, seen or not, in families, at firms, read
    twice and spoken of."""
    dice = random.Random(seed)
    monkeypatch.setattr(read, "MOST_ASKED", 4)
    await chart.on("desk")
    await chart.on("shop")
    if seed == 2:
        await chart.on("odoo2", of="odoo")
    systems = ("odoo", "desk", "shop")
    firms = [await chart.ref(f"Firm {n}", system=systems[n % 3]) for n in range(6)]
    links: list[tuple[uuid.UUID, uuid.UUID, str]] = []
    for n in range(60):
        kind = dice.choice(("company", "company", "company", "person"))
        rule = "vat" if kind == "company" else "mail"
        value = f"key {n}" if rule == "vat" else f"eva.klein{n}@solar21.de"
        holders: list[uuid.UUID] = []
        first, *others = dice.sample(systems, dice.choice((2, 2, 3)))
        for system in (first, *others):
            hidden = len(holders) == 2 and dice.random() < 0.6
            fields = {"entry": chart.entry(NOBODYS, system)} if hidden else {}
            name = dice.choice(("Eva Klein", "Solar", "Nord Bau"))
            if seed == 2 and system == "odoo" and not holders:
                # Read twice, and only one of the two has all keys.
                fields["record_id"] = f"9{n}"
                twin = await chart.ref(name, system="odoo2", kind=kind, record_id=f"9{n}")
                if kind == "company":
                    # Which has another one at the desk for its own.
                    other = await chart.ref("Z Other", system="desk")
                    for id_ in (twin, other):
                        await chart.key(id_, "vat", f"other {n}")
            holders.append(await chart.ref(name, system=system, kind=kind, **fields))
        if len(holders) == 2 or dice.random() < 0.5:
            # What makes a suggestion of two that are the same, and nobody sees it.
            entry = chart.entry(NOBODYS, "desk")
            holders.append(await chart.ref("Hidden", system="desk", kind=kind, entry=entry))
        if kind == "company" and seed != 2 and dice.random() < 0.5:
            # A daughter of another one: with neither is it a suggestion, but it has the key.
            holders.append(await chart.ref("Z Daughter", system=first))
            links.append((holders[-1], await chart.ref("Above", system=first), "belongs_to"))
        await chart.add(
            *(
                m.WorldKey(tenant_id=chart.acme.tenant, ref_id=id_, rule=rule, value=value)
                for id_ in holders
            )
        )
        turn = dice.randrange(6)
        if turn == 0:
            links.append((holders[0], firms[0], "belongs_to" if rule == "vat" else "works_at"))
        elif turn == 1 and rule == "vat":
            links.append((await chart.ref("Below"), holders[0], "belongs_to"))
        elif turn == 2:
            await chart.said(*holders[:2], "different")
        elif turn == 3:
            await chart.said(holders[1], firms[2], "same" if n % 2 else "different")
    for link in links:
        await chart.link(*link)
    await chart.rejoin()
    team = await chart.acme.team("Team")
    for system in systems:
        await chart.acme.release(team, system, {"contacts" if system == "odoo" else "all"})
    anna = await chart.acme.person("anna@acme.test", team)
    async with chart.asks(anna) as (db, sight):
        few, every = await maybe_alike(db, sight), await _all_stored(db, sight)
        assert few
        assert len(few) < len(every)
        told = []
        for look in (maybe_alike, _all_stored):
            monkeypatch.setattr(read, "maybe_alike", look)
            for most in (*range(1, 12), 1000):
                monkeypatch.setattr(read, "MOST_SUGGESTED", most)
                told.append((await suggestions(db, sight)).pairs)
        half = len(told) // 2
        assert told[:half] == told[half:]
        # Of all of them the first, however few are shown.
        assert [len(some) for some in told[:4]] == [1, 2, 3, 4]
        assert all(some == told[-1][: len(some)] for some in told)
        # Each thing has those of them that it is a side of. What was read twice has one id.
        every_pair = {frozenset((pair.a.record, pair.b.record)) for pair in told[-1]}
        for ref_id in {ref for pair in told[-1][:40] for ref in (pair.a.ref_id, pair.b.ref_id)}:
            thing = await view(db, sight, ref_id)
            assert thing
            its = {one.record for one in thing.records}
            found = {frozenset((pair.a.record, pair.b.record)) for pair in thing.suggestions}
            assert found == {pair for pair in every_pair if pair & its}
            assert all(pair.a.record in its for pair in thing.suggestions)

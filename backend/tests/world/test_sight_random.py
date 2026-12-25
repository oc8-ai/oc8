"""What is hidden changes nothing: an answer over the whole map is the answer over a map
that never had it. Random maps, and who sees what worked out here a second time."""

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
from oc8.world import joins, read
from oc8.world.contract import WITHIN_A_THING
from oc8.world.read import changes, path, search, suggestions, view, visible_refs
from oc8.world.sight import world_sight
from tests.data_rights.rights import ALL_ODOO
from tests.world.chart import ENTITIES, NOW, Chart
from tests.world.test_sight import REACH

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("redis_url")]

SEEDS = range(4)
#: Of the nine askers so many play on each map, another part of them every time.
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
#: Kinds whose records the login shows by their name alone when it may not read the
#: field, and `state`, which a task shows itself without.
CLOSED_FIELDS = ("vat", "website", "state", "amount_total", "priority")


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
    closed: set[str] = field(default_factory=set)


@dataclass
class Row:
    id: uuid.UUID
    system: str
    entity: str
    private: bool


def _level(eyes: Eyes, row: Row) -> str | None:
    """How much the asker sees of a record, whoever names it: all, all but the
    optional fields, or its name."""
    area = "all" if row.system == "desk" else ENTITIES[row.entity][1]
    if area in eyes.areas.get(row.system, ()):
        return "whole"
    if not eyes.has_login or row.system != "odoo" or row.id not in eyes.shown:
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

    async def fill(self, agents: list[m.Agent]) -> None:
        chart, dice = self.chart, self.dice
        for n in range(34):
            entity = dice.choice(["res.partner"] * 5 + [*ENTITIES][1:])
            system = dice.choice(("odoo", "odoo", "desk"))
            kind = ENTITIES[entity][0]
            if entity == "res.partner":
                kind = dice.choice(("company", "company", "person", "address"))
            private = kind == "person" and dice.random() < 0.6
            id_ = await chart.ref(
                dice.choice(NAMES) if entity == "res.partner" else f"{kind} Solar {n}",
                entity,
                system=system,
                kind=kind,
                only_when_named=private,
                archived=dice.random() < 0.1,
                is_open=dice.choice((True, False, None)),
                status=dice.choice(("New", None)),
                facts={"priority": str(n), "state": "done"} if entity == "project.task" else {},
                roles=[dice.choice(("customer", "supplier"))] if entity != "res.partner" else [],
                changed_there=NOW - dt.timedelta(hours=n),
            )
            self.rows[id_] = Row(id_, system, entity, private)
        await self._connect()
        for id_ in self.rows:
            for _ in range(dice.randrange(3)):
                await self._event(id_, agents)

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
        partners = [row.id for row in self.rows.values() if row.entity == "res.partner"]
        said = set()
        for _ in range(5):
            a, b = sorted(dice.sample(partners, 2))
            if (a, b) not in said:
                said.add((a, b))
                await chart.said(a, b, dice.choice(("same", "same", "different")))
        await chart.rejoin()

    async def _link(self, a: uuid.UUID, b: uuid.UUID, kind: str) -> None:
        await self.chart.link(a, b, kind)
        self.links.append((a, b, kind))

    async def _event(self, id_: uuid.UUID, agents: list[m.Agent]) -> None:
        dice = self.dice
        what = dice.choice(WHAT)
        params: dict[str, Any] = {"field": dice.choice(("state", "stage_id")), "to": "x"}
        read: set[str] = set()
        if what.startswith("agent_"):
            params = {"agent_id": str(dice.choice(agents).id), "reason": "asked to"}
            params["outcome"] = "done"
            if dice.random() < 0.5:
                read = {self.chart.entry(dice.choice(sorted(ALL_ODOO)))}
        at = NOW - dt.timedelta(minutes=dice.randrange(60 * 24))
        await self.chart.event(id_, what, at, params=params, read=read)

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

    team_areas, own_areas, outside = some(1), some(), some(1)
    team = await chart.acme.team("Agents", **REACH)
    await chart.acme.release(team, "odoo", team_areas)
    agent = await chart.acme.agent(team)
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
        eyes.append(Eyes(f"{called}, by an agent", asker, agent, both, has_login=False))
    return eyes, [agent, await chart.acme.agent(team)]


@pytest.mark.parametrize("seed", SEEDS)
async def test_the_answers_are_those_of_a_map_without_what_is_hidden(
    chart: Chart, seed: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    for limit, low in (("MOST_LINKED", 2), ("MOST_CHANGES", 200)):
        monkeypatch.setattr(read, limit, low)
    if seed % 2:
        # As with thousands of records: back over the events step by step.
        monkeypatch.setattr(read, "_FEW", 0)
    await chart.on("desk")
    world = World(chart, seed)
    askers, agents = await _askers(chart, world.dice)
    await world.fill(agents)
    ids, told = list(world.rows), 0
    for eyes in (askers * 2)[(first := seed * EACH % len(askers)) : first + EACH]:
        chart.bridge.unknown_fields = set()
        await chart.opens()
        if seed % 2:
            # A login is asked of what is found in two steps, and what is left out the
            # mark says: here they reach everything.
            monkeypatch.setattr(read, "_BACK", (3, 7, 500 if eyes.has_login else 11))
        if eyes.has_login:
            eyes.shown = {id_ for id_ in ids if world.dice.random() < 0.6}
            eyes.closed = set(world.dice.sample(CLOSED_FIELDS, world.dice.randrange(3)))
            await chart.opens(*(id_ for id_ in eyes.shown if world.rows[id_].system == "odoo"))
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
                assert not [id_ for id_ in hidden if id_ in repr(answer)], (eyes.called, asked)
            await chart.forget()
            await world.delete_hidden(db, eyes, seen)
            after = await _everything(db, eyes, asked_for, pairs)
            for asked, answer in before.items():
                assert answer == after[asked], (eyes.called, asked)
            told += len(before["changes 200"].lines) + len(before["suggestions"].pairs)
            await db.rollback()
    # Something was there to tell.
    assert told

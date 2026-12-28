"""What lies around a record of the map for a watch: the records that may be one thing with
it, and those linked to these. Looked up from the record outwards, by index.

Nobody's rights are asked. What is one thing hangs on what somebody sees: a hidden record
that shares a VAT number joins two, or makes them doubtful (`world.things`). So here are all
that are one thing with it for anybody (`things`), and never the stored groups, which are
judged over all records. Who sees what is for `world.watch.rights`; with `Shown` only what a
member sees is looked at."""

from __future__ import annotations

import asyncio
import uuid
from collections import Counter, defaultdict
from collections.abc import AsyncIterator, Collection, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from itertools import chain, combinations, islice, pairwise, zip_longest
from typing import Any, Final, get_args

from sqlalchemy import (
    ARRAY,
    Boolean,
    ColumnElement,
    Text,
    Uuid,
    column,
    func,
    literal,
    not_,
    or_,
    select,
    text,
    true,
    union_all,
)
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from oc8 import models as m
from oc8.db.lists import one_of
from oc8.world.contract import LinkKind
from oc8.world.joins import Key, Name, Sets
from oc8.world.keys import is_shared, may_be_the_company, share_a_word
from oc8.world.sight import WorldSight, visible
from oc8.world.watch.contract import WatchOn

#: The kinds of record a list's condition may hold at too (`WatchOn.link_kind`).
FURTHER: Final = ("company", "person", "project")
#: Two records are linked at most so often: each kind of link, from either end.
_MOST_LINKS: Final = 8
#: So many ways to a condition are told of, counted among what the member sees alone.
MOST_WAYS: Final = 100
#: The rules that can make two records one by themselves, each for one kind (`joins.certainty`).
_JOINING: Final = {"vat": "company", "mail": "person"}
#: Among more that share a mail address nobody compares the names.
_MOST_NAMED: Final = 30

#: So many are gone through before others have their turn (`in_parts`).
_AT_ONCE: Final = 500

_KINDS: Final = ", ".join(f"'{kind}'" for kind in get_args(LinkKind))
#: The links of `{of}`, from either end. All kinds are named for the sake of the plan: an
#: index that is asked for more is taken for the better one (`run._some`). `OFFSET 0` here
#: and below: looked up record by record, whatever the database takes the tables for while
#: they fill.
_LINKS: Final = f"""(
    SELECT from_ref_id, to_ref_id, to_ref_id AS other FROM world_link
    WHERE from_ref_id = {{of}} AND kind IN ({_KINDS}) AND to_ref_id IS NOT NULL
    UNION ALL
    SELECT from_ref_id, to_ref_id, from_ref_id FROM world_link
    WHERE to_ref_id = {{of}} AND tenant_id = :tenant
    OFFSET 0
)"""

_NAMED: Final = text("""
    SELECT asked.n, ref.id
    FROM unnest(CAST(:systems AS text[]), CAST(:places AS text[]), CAST(:entities AS text[]),
        CAST(:records AS text[]))
        WITH ORDINALITY AS asked (system_key, target, entity, record_id, n)
    JOIN world_source source ON source.tenant_id = :tenant
        AND source.system_key = asked.system_key AND source.target = asked.target
    CROSS JOIN LATERAL (
        SELECT id FROM world_ref WHERE source_id = source.id
            AND entity = asked.entity AND record_id = asked.record_id OFFSET 0
    ) AS ref
""")

_BESIDE: Final = text(f"""
    SELECT DISTINCT asked.id, link.other FROM unnest(CAST(:ids AS uuid[])) AS asked (id)
    CROSS JOIN LATERAL {_LINKS.format(of="asked.id")} AS link
""")

#: Of each record the others that somebody called the same.
_SAID: Final = text("""
    SELECT own.id, other.id
    FROM (
        SELECT ref.id, ref.entity, ref.record_id, source.system_key, source.target
        FROM world_ref ref JOIN world_source source ON source.id = ref.source_id
        WHERE ref.id = ANY (CAST(:ids AS uuid[])) OFFSET 0
    ) AS own
    CROSS JOIN LATERAL (
        (SELECT b_system_key AS system_key, b_target AS target, b_entity AS entity,
            b_record_id AS record_id
        FROM world_correction WHERE tenant_id = :tenant AND verdict = 'same'
            AND a_system_key = own.system_key AND a_target = own.target
            AND a_entity = own.entity AND a_record_id = own.record_id OFFSET 0)
        UNION ALL
        (SELECT a_system_key, a_target, a_entity, a_record_id
        FROM world_correction WHERE tenant_id = :tenant AND verdict = 'same'
            AND b_system_key = own.system_key AND b_target = own.target
            AND b_entity = own.entity AND b_record_id = own.record_id OFFSET 0)
    ) AS said
    JOIN world_source there ON there.tenant_id = :tenant
        AND there.system_key = said.system_key AND there.target = said.target
    CROSS JOIN LATERAL (
        SELECT id FROM world_ref WHERE source_id = there.id
            AND entity = said.entity AND record_id = said.record_id OFFSET 0
    ) AS other
""")

_CARRIERS: Final = text("""
    SELECT asked.rule, asked.value, held.ref_id
    FROM unnest(CAST(:rules AS text[]), CAST(:values AS text[])) AS asked (rule, value)
    CROSS JOIN LATERAL (
        SELECT ref_id FROM world_key
        WHERE tenant_id = :tenant AND rule = asked.rule AND value = asked.value OFFSET 0
    ) AS held
""")

_FURTHER: Final = text(f"""
    SELECT DISTINCT asked.id, link.from_ref_id, link.to_ref_id, link.other
    FROM unnest(CAST(:ids AS uuid[])) AS asked (id)
    CROSS JOIN LATERAL {_LINKS.format(of="asked.id")} AS link
    JOIN LATERAL (SELECT kind FROM world_ref WHERE id = link.other OFFSET 0) AS ref
        ON ref.kind = ANY (CAST(:kinds AS text[]))
""")

#: `most` NULL: all of them.
_LINKED: Final = text(f"""
    SELECT asked.id, asked.kind, asked.is_open, found.from_ref_id, found.to_ref_id, found.other,
        found.source_id, found.entity, found.record_id
    FROM unnest(CAST(:ids AS uuid[]), CAST(:kinds AS text[]), CAST(:opens AS boolean[]))
        AS asked (id, kind, is_open)
    CROSS JOIN LATERAL (
        SELECT link.*, ref.* FROM {_LINKS.format(of="asked.id")} AS link
        CROSS JOIN LATERAL (
            SELECT kind, is_open, source_id, entity, record_id FROM world_ref
            WHERE id = link.other OFFSET 0
        ) AS ref
        WHERE ref.kind = asked.kind AND (ref.is_open OR NOT asked.is_open)
        LIMIT CAST(:most AS int)
    ) AS found
""")


@dataclass(frozen=True, slots=True)
class Link:
    """The record that names another, and that one."""

    names: uuid.UUID
    named: uuid.UUID


@dataclass(frozen=True, slots=True)
class Condition:
    """A record of the kind is linked: to the thing of `at`, or for a list also to what a
    company, person or project linked to it is."""

    at: frozenset[uuid.UUID]
    on_list: bool
    kind: str
    is_open: bool


@dataclass(frozen=True, slots=True)
class Place:
    """A record whose links are looked at: one of the thing asked about, or of what `link`
    links `start` of it to."""

    holder: uuid.UUID
    start: uuid.UUID | None = None
    link: Link | None = None
    #: The other end of `link`; `holder` may be one thing with it.
    beyond: uuid.UUID | None = None


@dataclass(frozen=True, slots=True)
class Met:
    """One way a condition holds: `link` links the place's `holder` to `witness`."""

    place: Place
    link: Link
    witness: uuid.UUID
    #: What `witness` is called.
    name: Name


def systems_of(sight: WorldSight, on: WatchOn) -> frozenset[uuid.UUID]:
    """The sources of their own login that may know something a hit of the watch rests on:
    they have records of its kinds, and only records of one kind are ever one thing. That
    hangs on what the watch says alone, never on what there is: else it would tell of hidden
    records which systems are asked. `sight`: with its `looks`."""
    kinds = {of for of, _ in on.events} | {on.list_kind, on.link_kind} - {None}
    if on.record_ref is not None:
        place, entity = on.record_ref[:2], on.record_ref[2]
        looks = [look for id_, look in sight.looks.items() if sight.places[id_] == place]
        decls = [look.entities[entity] for look in looks if entity in look.entities]
        if not decls:
            # Nobody says what it is.
            return frozenset(sight.own)
        kinds |= {kind for decl in decls for kind in decl.kinds}
    if on.list_kind is not None and on.link_kind is not None:
        kinds |= {*FURTHER}
    return frozenset(
        id_
        for id_, one in sight.own.items()
        if any(one.world.entities[entity].kinds & kinds for entity in one.kinds)
    )


@dataclass(frozen=True)
class Shown:
    """What a member sees: what releases show them, and `theirs`, which their own login
    shows (`rights.shown_to`). Sorted out within each question to the database, and none is
    left out for want of something hidden: neither how many there are nor what comes back
    says how much is."""

    sight: WorldSight
    theirs: frozenset[uuid.UUID] = frozenset()
    #: All the watches asked about; of what fits them the events that may be read; and of
    #: the things watched and the records of these events those that are seen.
    ons: tuple[WatchOn, ...] = ()
    events: frozenset[uuid.UUID] = frozenset()
    records: frozenset[uuid.UUID] = frozenset()
    #: Their own login shows more than was read, so that of a hit that does not hold nobody
    #: knows whether it would: "unknown", as with a system that is silent.
    is_cut: bool = False

    def is_unsure_of(self, on: WatchOn) -> bool:
        """Whether a hit of this watch that does not hold might, had all answered that may
        know of it. Another system that is silent says nothing of it."""
        return self.is_cut or not self.sight.asking.silent.isdisjoint(systems_of(self.sight, on))

    def where(self, ref: Any) -> ColumnElement[bool]:
        return or_(visible(self.sight, ref), one_of(ref.id, self.theirs))


@dataclass(frozen=True, slots=True)
class _Row:
    name: Name
    kind: str
    title: str


async def in_parts[T](some: Iterable[T]) -> AsyncIterator[T]:
    """These, and between some of them everything else in this process has its turn."""
    for n, one in enumerate(some, 1):
        yield one
        if n % _AT_ONCE == 0:
            await asyncio.sleep(0)


class Things:
    """What may be one thing with some records."""

    def __init__(self, rows: Mapping[uuid.UUID, _Row]) -> None:
        self._rows = rows
        #: What somebody called the same or two connections read, and that with what keys join.
        self._said, self._all = Sets(rows), Sets(rows)
        self._solid: dict[uuid.UUID, set[uuid.UUID]] = {}
        self._by_place: dict[uuid.UUID, dict[str, set[uuid.UUID]]] = {}
        self._beside: dict[tuple[uuid.UUID, str], frozenset[uuid.UUID]] = {}

    def __contains__(self, id_: uuid.UUID) -> bool:
        return id_ in self._rows

    def name(self, id_: uuid.UUID) -> Name:
        return self._rows[id_].name

    def of(self, id_: uuid.UUID) -> frozenset[uuid.UUID]:
        """Itself among them. Two records of one system only by what somebody said: a key
        never brings these together (`joins.things`)."""
        if id_ not in self._rows:
            return frozenset({id_})
        place, group = self._rows[id_].name[1], self._all.of(id_)
        if (group, place) not in self._beside:
            others = (ids for of, ids in self._by_place[group].items() if of != place)
            self._beside[group, place] = frozenset().union(*others)
        return self._beside[group, place] | self._solid[self._said.of(id_)]

    async def _unite(
        self,
        same: Iterable[tuple[uuid.UUID, uuid.UUID]],
        carriers: Mapping[Key, Sequence[uuid.UUID]],
        once: bool,
    ) -> None:
        """`once`: no record is left out of `carriers` that whoever asks sees."""
        async for a, b in in_parts(same):
            if a in self._rows and b in self._rows:
                self._said.unite(a, b)
                self._all.unite(a, b)
        async for (rule, _), ids in in_parts(carriers.items()):
            some = [id_ async for id_ in in_parts(ids) if id_ in self._rows]
            names = {self._rows[id_].name for id_ in some}
            if once and len({name[1] for name in names}) < len(names):
                continue
            of_kind = {
                id_: self._rows[id_] for id_ in some if self._rows[id_].kind == _JOINING[rule]
            }
            if len({row.name[1] for row in of_kind.values()}) < 2:
                continue
            if rule == "mail" and len(of_kind) <= _MOST_NAMED:
                for (a, one), (b, other) in combinations(of_kind.items(), 2):
                    if one.name[1] != other.name[1] and share_a_word(one.title, other.title):
                        self._all.unite(a, b)
            else:
                async for a, b in in_parts(pairwise(of_kind)):
                    self._all.unite(a, b)
        solid: dict[uuid.UUID, set[uuid.UUID]] = defaultdict(set)
        groups: dict[uuid.UUID, dict[str, set[uuid.UUID]]] = defaultdict(lambda: defaultdict(set))
        async for id_, row in in_parts(self._rows.items()):
            solid[self._said.of(id_)].add(id_)
            groups[self._all.of(id_)][row.name[1]].add(id_)
        self._solid, self._by_place = solid, groups


def condition_of(on: WatchOn, at: Mapping[Name, frozenset[uuid.UUID]]) -> Condition | None:
    """What a watch on a thing demands to be linked to it. `at`: the records of its name."""
    if on.record_ref is None or on.link_kind is None:
        return None
    return Condition(at.get(on.record_ref, frozenset()), False, on.link_kind, bool(on.link_open))


async def named(
    db: AsyncSession, tenant_id: uuid.UUID, names: Collection[Name]
) -> dict[Name, frozenset[uuid.UUID]]:
    """The records that are called so, one of each connection that reads it. Asked also
    about none: that there is none may be for want of something hidden."""
    asked = sorted(set(names))
    systems, places, entities, records = zip(*asked, strict=True) if asked else ((),) * 4
    parts = {"systems": systems, "places": places, "entities": entities, "records": records}
    rows = await db.execute(
        _NAMED, {"tenant": tenant_id, **{part: list(values) for part, values in parts.items()}}
    )
    found: dict[Name, set[uuid.UUID]] = {name: set() for name in asked}
    for n, id_ in rows.tuples():
        found[asked[n - 1]].add(id_)
    return {name: frozenset(ids) for name, ids in found.items()}


async def linked(
    db: AsyncSession, tenant_id: uuid.UUID, ids: Collection[uuid.UUID]
) -> dict[uuid.UUID, set[uuid.UUID]]:
    """What each is linked to directly, from either end."""
    found: dict[uuid.UUID, set[uuid.UUID]] = defaultdict(set)
    if ids:
        rows = await db.execute(_BESIDE, {"tenant": tenant_id, "ids": list(ids)})
        for id_, other in rows.tuples():
            found[id_].add(other)
    return found


async def things(
    db: AsyncSession,
    tenant_id: uuid.UUID,
    ids: Collection[uuid.UUID],
    *,
    shown: Shown | None = None,
) -> Things:
    """All that may be one thing with these. As the rules of `world.joins` say it over any
    of the records there are, whether they hold over all of them or not; with `shown` over
    those. What hangs together is looked up once, however many ask for it, and is not cut:
    by a limit a hidden record could take the place of another."""
    places = await _places(db, tenant_id)
    said = m.WorldCorrection
    is_said = shown is not None or await db.scalar(
        select(said.id).where(said.tenant_id == tenant_id, said.verdict == "same").limit(1)
    )
    rows: dict[uuid.UUID, _Row] = {}
    same: list[tuple[uuid.UUID, uuid.UUID]] = []
    carriers: dict[Key, set[uuid.UUID]] = {}
    met_, new = set(ids), set(ids)
    while new:
        some = await _load(db, places, new, shown)
        rows |= some
        if not some:
            break
        found = await _twins(db, tenant_id, places, some)
        if is_said:
            asked = {"tenant": tenant_id, "ids": list(some)}
            found += (await db.execute(_SAID, asked)).tuples()
        same += found
        beside = {other for _, other in found}
        keys = await _keys(db, some) - carriers.keys()
        for key, held in (await _carriers(db, tenant_id, keys, len(places), shown)).items():
            carriers[key] = held
            beside |= held
        if shown is not None:
            beside = await _seen(db, beside, shown)
        new = beside - met_
        met_ |= new
    around = Things(rows)
    await around._unite(
        same, {key: sorted(held) for key, held in carriers.items()}, shown is not None
    )
    return around


_Places = Mapping[uuid.UUID, tuple[str, str]]


async def _places(db: AsyncSession, tenant_id: uuid.UUID) -> dict[uuid.UUID, tuple[str, str]]:
    """By source."""
    source = m.WorldSource
    rows = await db.execute(
        select(source.id, source.system_key, source.target).where(source.tenant_id == tenant_id)
    )
    return {id_: (system, target) for id_, system, target in rows.tuples()}


async def _load(
    db: AsyncSession, places: _Places, ids: Collection[uuid.UUID], shown: Shown | None
) -> dict[uuid.UUID, _Row]:
    ref = m.WorldRef
    asked = select(ref.id, ref.source_id, ref.entity, ref.record_id, ref.kind, ref.name)
    asked = asked.where(one_of(ref.id, ids))
    rows = await db.execute(asked if shown is None else asked.where(shown.where(ref)))
    return {
        id_: _Row((*places[source_id], entity, record_id), kind, title)
        async for id_, source_id, entity, record_id, kind, title in in_parts(rows.tuples())
        if source_id in places
    }


async def _seen(db: AsyncSession, ids: Collection[uuid.UUID], shown: Shown) -> set[uuid.UUID]:
    ref = m.WorldRef
    return set(await db.scalars(select(ref.id).where(one_of(ref.id, ids), shown.where(ref))))


async def _twins(
    db: AsyncSession,
    tenant_id: uuid.UUID,
    places: _Places,
    some: Mapping[uuid.UUID, _Row],
) -> list[tuple[uuid.UUID, uuid.UUID]]:
    """The same records, read by other connections of their place."""
    counted = Counter(places.values())
    names = {row.name: id_ for id_, row in some.items() if counted[row.name[:2]] > 1}
    found = await named(db, tenant_id, names)
    return [(id_, other) for name, id_ in names.items() for other in found[name] if other != id_]


async def _keys(db: AsyncSession, some: Mapping[uuid.UUID, _Row]) -> set[Key]:
    """Those of their keys that may join them."""
    ids = [id_ for id_, row in some.items() if row.kind in _JOINING.values()]
    if not ids:
        return set()
    key = m.WorldKey
    rows = await db.execute(
        select(key.ref_id, key.rule, key.value).where(
            one_of(key.ref_id, ids), key.rule.in_(_JOINING)
        )
    )
    return {
        (rule, value)
        async for id_, rule, value in in_parts(rows.tuples())
        if some[id_].kind == _JOINING[rule]
        and not (rule == "mail" and (is_shared(value) or may_be_the_company(value)))
    }


async def _carriers(
    db: AsyncSession,
    tenant_id: uuid.UUID,
    keys: Collection[Key],
    systems: int,
    shown: Shown | None,
) -> dict[Key, set[uuid.UUID]]:
    """What has each. With `shown` of what they see, and nothing of a key that more records
    have than there are `systems`: on two of one system it joins nothing."""
    if not keys:
        return {}
    rules, values = [rule for rule, _ in keys], [value for _, value in keys]
    if shown is None:
        given = {"tenant": tenant_id, "rules": rules, "values": values}
        rows = await db.execute(_CARRIERS, given)
    else:
        key, ref = m.WorldKey, m.WorldRef
        asked = _listed(rule=(rules, Text()), value=(values, Text()))
        held = (
            select(ref.id)
            .join(key, key.ref_id == ref.id)
            .where(key.tenant_id == tenant_id, key.rule == asked.c.rule)
            .where(key.value == asked.c.value, shown.where(ref))
            .limit(systems + 1)
            .lateral()
        )
        rows = await db.execute(select(asked.c.rule, asked.c.value, held.c.id).join(held, true()))
    found: dict[Key, set[uuid.UUID]] = {key: set() for key in keys}
    async for rule, value, id_ in in_parts(rows.tuples()):
        found[rule, value].add(id_)
    if shown is None:
        return found
    return {key: ids if len(ids) <= systems else set() for key, ids in found.items()}


def _listed(**columns: tuple[Sequence[Any], Any]) -> Any:
    """Lists as a table."""
    lists = [literal(list(values), ARRAY(of)) for values, of in columns.values()]
    names = [column(name, of) for name, (_, of) in columns.items()]
    return func.unnest(*lists).table_valued(*names).render_derived()


async def met(
    db: AsyncSession,
    tenant_id: uuid.UUID,
    conditions: Collection[Condition],
    *,
    every_way: bool = False,
    shown: Shown | None = None,
) -> dict[Condition, list[Met]]:
    """How each condition holds for somebody; those that do not are missing. By two records,
    as one of them may be what the event is about; or `every_way`, with `shown` of these
    `MOST_WAYS` at most (`_in_turns`). The record itself never counts."""
    asked = list(dict.fromkeys(conditions))
    if not asked:
        return {}
    begun = {id_ for one in asked for id_ in one.at}
    around = await things(db, tenant_id, begun, shown=shown)
    own = {one: sorted({x for id_ in one.at for x in around.of(id_)}) for one in asked}
    if shown is not None:
        own = {one: [id_ for id_ in some if id_ in around] for one, some in own.items()}
    links = await _further(
        db, tenant_id, {x for one in asked if one.on_list for x in own[one]}, shown
    )
    far = {other for some in links.values() for _, other in some}
    beyond = await things(db, tenant_id, far, shown=shown)
    itself = {one: {around.name(id_) for id_ in one.at if id_ in around} for one in asked}
    places: dict[Condition, list[Place]] = {}
    for one in asked:
        places[one] = [Place(id_) for id_ in own[one]]
        for start in own[one] if one.on_list else ():
            for link, other in links.get(start, ()):
                if other in beyond and beyond.name(other) not in itself[one]:
                    places[one] += [Place(x, start, link, other) for x in sorted(beyond.of(other))]
    # Two records may come first that do not count, each read by several connections and
    # linked in several ways: the one asked about and that of the event.
    several = max(Counter((await _places(db, tenant_id)).values()).values(), default=1)
    before = 2 * several * _MOST_LINKS
    witnesses = await _linked(
        db,
        tenant_id,
        {(place.holder, one.kind, one.is_open) for one, some in places.items() for place in some},
        before + MOST_WAYS if shown is not None else None if every_way else before + 1,
        shown,
    )
    found: dict[Condition, list[Met]] = {}
    for one, some in places.items():
        by_place = [
            [
                Met(place, link, witness, name)
                for link, witness, name in witnesses.get((place.holder, one.kind, one.is_open), ())
                if name not in itself[one]
            ]
            for place in some
        ]
        ways = _in_turns(by_place) if shown is not None else chain.from_iterable(by_place)
        if every_way:
            kept = list(ways if shown is None else islice(ways, MOST_WAYS))
        else:
            by_name: dict[Name, Met] = {}
            for way in ways:
                by_name.setdefault(way.name, way)
                if len(by_name) > 1:
                    break
            kept = list(by_name.values())
        if kept:
            found[one] = kept
    return found


def _in_turns(by_place: Sequence[Sequence[Met]]) -> Iterator[Met]:
    """The first of each place, then the second: what hangs on a record that is told apart
    from the thing after all takes no room from what hangs on the thing."""
    for some in zip_longest(*by_place):
        yield from (way for way in some if way is not None)


async def _further(
    db: AsyncSession, tenant_id: uuid.UUID, ids: Collection[uuid.UUID], shown: Shown | None
) -> Mapping[uuid.UUID, Sequence[tuple[Link, uuid.UUID]]]:
    """The companies, persons and projects linked to each; with `shown` `MOST_WAYS` of a
    kind."""
    if not ids:
        return {}
    found: dict[uuid.UUID, list[tuple[Link, uuid.UUID]]] = defaultdict(list)
    if shown is not None:
        asked = {(id_, kind, False) for id_ in ids for kind in FURTHER}
        some = await _linked(db, tenant_id, asked, MOST_WAYS, shown)
        for (id_, _, _), ways in some.items():
            found[id_] += [(link, other) for link, other, _ in ways]
        return found
    given = {"tenant": tenant_id, "ids": list(ids), "kinds": list(FURTHER)}
    for id_, names, named_, other in (await db.execute(_FURTHER, given)).tuples():
        found[id_].append((Link(names, named_), other))
    return found


async def _linked(
    db: AsyncSession,
    tenant_id: uuid.UUID,
    asked: Collection[tuple[uuid.UUID, str, bool]],
    most: int | None,
    shown: Shown | None,
) -> Mapping[tuple[uuid.UUID, str, bool], Sequence[tuple[Link, uuid.UUID, Name]]]:
    """`most` for each that is asked; with `shown` of those they see."""
    if not asked:
        return {}
    ids, kinds, opens = zip(*asked, strict=True)
    if shown is None:
        given = {"ids": list(ids), "kinds": list(kinds), "opens": list(opens), "most": most}
        rows = await db.execute(_LINKED, {"tenant": tenant_id, **given})
    else:
        listed = _listed(id=(ids, Uuid()), kind=(kinds, Text()), is_open=(opens, Boolean()))
        some = _seen_beside(listed, tenant_id, shown).limit(most).lateral()
        rows = await db.execute(select(*listed.c, *some.c).join(some, true()))
    places = await _places(db, tenant_id)
    found: dict[tuple[uuid.UUID, str, bool], list[tuple[Link, uuid.UUID, Name]]] = defaultdict(list)
    for id_, kind, is_open, names, named_, other, source_id, entity, record_id in rows.tuples():
        name = (*places[source_id], entity, record_id)
        found[id_, kind, is_open].append((Link(names, named_), other, name))
    return found


def _seen_beside(asked: Any, tenant_id: uuid.UUID, shown: Shown) -> Any:
    """`_LINKED` for one of `asked`, of what they see: always the same ones first. With
    `OFFSET 0` as there, or all records of the organisation would be read for each."""
    ends = []
    for outward in (True, False):
        link = m.WorldLink
        both: tuple[Any, Any] = (link.from_ref_id, link.to_ref_id)
        near, far = both if outward else both[::-1]
        ends.append(
            select(link.from_ref_id, link.to_ref_id, far.label("other"))
            .where(near == asked.c.id, link.tenant_id == tenant_id, far.is_not(None))
            .where(link.kind.in_(get_args(LinkKind)))
            .correlate(asked)
        )
    links = union_all(*ends).offset(0).subquery()
    row = m.WorldRef
    found = select(row).where(row.id == links.c.other).correlate(links).offset(0).lateral()
    ref = aliased(row, found)
    return (
        select(*links.c, ref.source_id, ref.entity, ref.record_id)
        .join(found, true())
        .where(ref.kind == asked.c.kind, or_(ref.is_open.is_(True), not_(asked.c.is_open)))
        .where(shown.where(ref))
        .correlate(asked)
        .order_by(links.c.other)
    )


__all__ = [
    "MOST_WAYS",
    "Condition",
    "Link",
    "Met",
    "Place",
    "Shown",
    "Things",
    "condition_of",
    "in_parts",
    "linked",
    "met",
    "named",
    "systems_of",
    "things",
]

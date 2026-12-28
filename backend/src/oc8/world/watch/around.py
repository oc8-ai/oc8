"""What lies around a record of the map for a watch: the records that may be one thing with
it, and those linked to these. Looked up from the record outwards, by index.

Nobody's rights are asked. What is one thing hangs on what somebody sees: a hidden record
that shares a VAT number joins two, or makes them doubtful (`world.things`). So here are all
that are one thing with it for anybody (`things`), and never the stored groups, which are
judged over all records. Who sees what is for `world.watch.rights`; with `Shown` only what a
member sees is looked at."""

from __future__ import annotations

import uuid
from collections import Counter, defaultdict
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass
from itertools import combinations, islice, pairwise
from typing import Any, Final, get_args

from sqlalchemy import or_, select, text
from sqlalchemy.ext.asyncio import AsyncSession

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


@dataclass(frozen=True)
class Shown:
    """What a member sees: what releases show them, and `theirs`, which their own login
    shows (`rights.shown_to`)."""

    sight: WorldSight
    theirs: frozenset[uuid.UUID] = frozenset()

    async def of(self, db: AsyncSession, ids: Iterable[uuid.UUID]) -> set[uuid.UUID]:
        some, ref = set(ids), m.WorldRef
        if not some:
            return some
        seen = or_(visible(self.sight, ref), one_of(ref.id, self.theirs))
        return set(await db.scalars(select(ref.id).where(one_of(ref.id, some), seen)))


@dataclass(frozen=True, slots=True)
class _Row:
    name: Name
    kind: str
    title: str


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

    def _unite(
        self,
        same: Iterable[tuple[uuid.UUID, uuid.UUID]],
        carriers: Mapping[Key, Sequence[uuid.UUID]],
        *,
        once: bool,
    ) -> None:
        """`once`: no record is left out of `carriers` that whoever asks sees."""
        for a, b in same:
            if a in self._rows and b in self._rows:
                self._said.unite(a, b)
                self._all.unite(a, b)
        for (rule, _), ids in carriers.items():
            some = [id_ for id_ in ids if id_ in self._rows]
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
                for a, b in pairwise(of_kind):
                    self._all.unite(a, b)
        solid: dict[uuid.UUID, set[uuid.UUID]] = defaultdict(set)
        groups: dict[uuid.UUID, dict[str, set[uuid.UUID]]] = defaultdict(lambda: defaultdict(set))
        for id_, row in self._rows.items():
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
    """The records that are called so, one of each connection that reads it."""
    asked = sorted(set(names))
    if not asked:
        return {}
    systems, places, entities, records = zip(*asked, strict=True)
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
    is_said = await db.scalar(
        select(said.id).where(said.tenant_id == tenant_id, said.verdict == "same").limit(1)
    )
    rows: dict[uuid.UUID, _Row] = {}
    same: list[tuple[uuid.UUID, uuid.UUID]] = []
    carriers: dict[Key, list[uuid.UUID]] = {}
    met_, new = set(ids), set(ids)
    while new:
        if shown is not None:
            new = await shown.of(db, new)
        some = await _load(db, places, new)
        rows |= some
        found = await _twins(db, tenant_id, places, some)
        if is_said is not None and some:
            asked = {"tenant": tenant_id, "ids": list(some)}
            found += (await db.execute(_SAID, asked)).tuples()
        same += found
        beside = {other for _, other in found}
        for key, held in (await _keyed(db, tenant_id, some, carriers.keys())).items():
            if shown is not None:
                held &= await shown.of(db, held)
            carriers[key] = sorted(held)
            # On more than one of a system it joins nothing they see.
            if shown is None or len(held) <= len(places):
                beside |= held
        new = beside - met_
        met_ |= new
    around = Things(rows)
    if shown is not None:
        carriers = {key: held for key, held in carriers.items() if len(held) <= len(places)}
    around._unite(same, carriers, once=shown is not None)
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
    db: AsyncSession, places: _Places, ids: Collection[uuid.UUID]
) -> dict[uuid.UUID, _Row]:
    ref = m.WorldRef
    asked = select(ref.id, ref.source_id, ref.entity, ref.record_id, ref.kind, ref.name)
    rows = await db.execute(asked.where(one_of(ref.id, ids))) if ids else None
    return {
        id_: _Row((*places[source_id], entity, record_id), kind, title)
        for id_, source_id, entity, record_id, kind, title in (rows.tuples() if rows else ())
        if source_id in places
    }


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


async def _keyed(
    db: AsyncSession, tenant_id: uuid.UUID, some: Mapping[uuid.UUID, _Row], known: Collection[Key]
) -> dict[Key, set[uuid.UUID]]:
    """What carries a key of these that may join them, for keys that are not `known`."""
    ids = [id_ for id_, row in some.items() if row.kind in _JOINING.values()]
    if not ids:
        return {}
    key = m.WorldKey
    rows = await db.execute(
        select(key.ref_id, key.rule, key.value).where(
            one_of(key.ref_id, ids), key.rule.in_(_JOINING)
        )
    )
    asked = {
        (rule, value)
        for id_, rule, value in rows.tuples()
        if some[id_].kind == _JOINING[rule]
        and not (rule == "mail" and (is_shared(value) or may_be_the_company(value)))
    } - set(known)
    if not asked:
        return {}
    rules, values = zip(*sorted(asked), strict=True)
    given: dict[str, Any] = {"tenant": tenant_id, "rules": list(rules), "values": list(values)}
    found: dict[Key, set[uuid.UUID]] = defaultdict(set)
    for rule, value, id_ in (await db.execute(_CARRIERS, given)).tuples():
        found[rule, value].add(id_)
    return found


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
    `MOST_WAYS` at most. The record itself never counts."""
    asked = list(dict.fromkeys(conditions))
    if not asked:
        return {}
    begun = {id_ for one in asked for id_ in one.at}
    around = await things(db, tenant_id, begun, shown=shown)
    own = {one: sorted({x for id_ in one.at for x in around.of(id_)}) for one in asked}
    links = await _further(db, tenant_id, {x for one in asked if one.on_list for x in own[one]})
    far = {other for some in links.values() for _, other in some}
    if shown is not None:
        far = await shown.of(db, far)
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
    witnesses = await _linked(
        db,
        tenant_id,
        {(place.holder, one.kind, one.is_open) for one, some in places.items() for place in some},
        None if every_way else 1 + 2 * several * _MOST_LINKS,
        shown,
    )
    found: dict[Condition, list[Met]] = {}
    for one, some in places.items():
        ways = (
            Met(place, link, witness, name)
            for place in some
            for link, witness, name in witnesses.get((place.holder, one.kind, one.is_open), ())
            if name not in itself[one]
        )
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


async def _further(
    db: AsyncSession, tenant_id: uuid.UUID, ids: Collection[uuid.UUID]
) -> Mapping[uuid.UUID, Sequence[tuple[Link, uuid.UUID]]]:
    if not ids:
        return {}
    asked = {"tenant": tenant_id, "ids": list(ids), "kinds": list(FURTHER)}
    found: dict[uuid.UUID, list[tuple[Link, uuid.UUID]]] = defaultdict(list)
    for id_, names, named_, other in (await db.execute(_FURTHER, asked)).tuples():
        found[id_].append((Link(names, named_), other))
    return found


async def _linked(
    db: AsyncSession,
    tenant_id: uuid.UUID,
    asked: Collection[tuple[uuid.UUID, str, bool]],
    most: int | None,
    shown: Shown | None,
) -> Mapping[tuple[uuid.UUID, str, bool], Sequence[tuple[Link, uuid.UUID, Name]]]:
    if not asked:
        return {}
    ids, kinds, opens = zip(*asked, strict=True)
    given = {"ids": list(ids), "kinds": list(kinds), "opens": list(opens), "most": most}
    rows = (await db.execute(_LINKED, {"tenant": tenant_id, **given})).tuples().all()
    if shown is not None:
        seen = await shown.of(db, {row[5] for row in rows})
        # Always the same ones, where there are more than are told of.
        rows = sorted((row for row in rows if row[5] in seen), key=lambda row: row[5])
    places = await _places(db, tenant_id)
    found: dict[tuple[uuid.UUID, str, bool], list[tuple[Link, uuid.UUID, Name]]] = defaultdict(list)
    for id_, kind, is_open, names, named_, other, source_id, entity, record_id in rows:
        name = (*places[source_id], entity, record_id)
        found[id_, kind, is_open].append((Link(names, named_), other, name))
    return found


__all__ = [
    "MOST_WAYS",
    "Condition",
    "Link",
    "Met",
    "Place",
    "Shown",
    "Things",
    "condition_of",
    "linked",
    "met",
    "named",
    "things",
]

"""What lies around a record of the map for a watch: the records that are one thing with it,
and those linked to these. Looked up from the record outwards, by index, whatever hangs on
its neighbours.

It is looked up among all there is and asks for nobody's rights: only the matcher and
`world.watch.rights` use it, which says what is still to be asked."""

from __future__ import annotations

import uuid
from collections import defaultdict
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from itertools import islice
from typing import Final, get_args

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from oc8.world.contract import LinkKind
from oc8.world.joins import Name
from oc8.world.watch.contract import WatchOn

#: The kinds of record a list's condition may hold at too (`WatchOn.link_kind`).
FURTHER: Final = ("company", "person", "project")
#: Two records are linked at most so often: each kind of link, from either end.
_MOST_LINKS: Final = 8

#: Other sources that read the same place: most organisations have none.
BESIDE: Final = """
    beside AS MATERIALIZED (
        SELECT one.id, other.id AS other FROM world_source one JOIN world_source other
            ON other.tenant_id = one.tenant_id AND other.system_key = one.system_key
            AND other.target = one.target AND other.id <> one.id
        WHERE one.tenant_id = :tenant
    )
"""
#: What is one thing with `{of}`, itself among it: the same record read by another
#: connection, and what it is joined with. `OFFSET 0` here and below: looked up record by
#: record, whatever the database takes the tables for while they fill.
THING: Final = """(
    SELECT all_.* FROM world_ref ref CROSS JOIN LATERAL (
        SELECT ref.id, ref.source_id, ref.entity, ref.record_id
        UNION ALL
        SELECT twin.id, twin.source_id, twin.entity, twin.record_id
        FROM beside JOIN world_ref twin ON twin.source_id = beside.other
            AND twin.entity = ref.entity AND twin.record_id = ref.record_id
        WHERE beside.id = ref.source_id
        UNION ALL
        SELECT mate.id, mate.source_id, mate.entity, mate.record_id FROM world_ref mate
        WHERE mate.tenant_id = :tenant AND mate.group_id = ref.group_id AND mate.id <> ref.id
    ) AS all_
    WHERE ref.id = {of} OFFSET 0
)"""
_KINDS: Final = ", ".join(f"'{kind}'" for kind in get_args(LinkKind))
#: The links of `{of}`, from either end. All kinds are named for the sake of the plan:
#: an index that is asked for more is taken for the better one (`run._some`).
LINKS: Final = f"""(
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

_THINGS: Final = text(f"""
    WITH {BESIDE}
    SELECT DISTINCT asked.id, one.id
    FROM unnest(CAST(:ids AS uuid[])) AS asked (id)
    CROSS JOIN LATERAL {THING.format(of="asked.id")} AS one
""")

_FURTHER: Final = text(f"""
    SELECT DISTINCT asked.id, link.from_ref_id, link.to_ref_id, link.other
    FROM unnest(CAST(:ids AS uuid[])) AS asked (id)
    CROSS JOIN LATERAL {LINKS.format(of="asked.id")} AS link
    JOIN LATERAL (SELECT kind FROM world_ref WHERE id = link.other OFFSET 0) AS ref
        ON ref.kind = ANY (CAST(:kinds AS text[]))
""")

#: `most` NULL: all of them.
_LINKED: Final = text(f"""
    SELECT asked.id, asked.kind, asked.is_open, found.from_ref_id, found.to_ref_id, found.other
    FROM unnest(CAST(:ids AS uuid[]), CAST(:kinds AS text[]), CAST(:opens AS boolean[]))
        AS asked (id, kind, is_open)
    CROSS JOIN LATERAL (
        SELECT link.* FROM {LINKS.format(of="asked.id")} AS link
        CROSS JOIN LATERAL (
            SELECT kind, is_open FROM world_ref WHERE id = link.other OFFSET 0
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
    #: The other end of `link`; `holder` is one thing with it.
    beyond: uuid.UUID | None = None


@dataclass(frozen=True, slots=True)
class Met:
    """One way a condition holds: `link` links the place's `holder` to `witness`."""

    place: Place
    link: Link
    witness: uuid.UUID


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


async def things(
    db: AsyncSession, tenant_id: uuid.UUID, ids: Collection[uuid.UUID]
) -> dict[uuid.UUID, frozenset[uuid.UUID]]:
    """Of each what is one thing with it, itself among it."""
    if not ids:
        return {}
    rows = await db.execute(_THINGS, {"tenant": tenant_id, "ids": list(ids)})
    found: dict[uuid.UUID, set[uuid.UUID]] = defaultdict(set)
    for id_, one in rows.tuples():
        found[id_].add(one)
    return {id_: frozenset(some) for id_, some in found.items()}


async def met(
    db: AsyncSession,
    tenant_id: uuid.UUID,
    conditions: Collection[Condition],
    *,
    every_way: bool = False,
) -> dict[Condition, list[Met]]:
    """How each condition holds; those that do not are missing. One way of each, or every
    one. The record itself never counts, nor does what is one thing with it."""
    asked = list(dict.fromkeys(conditions))
    if not asked:
        return {}
    begun = {id_ for one in asked for id_ in one.at}
    whole = dict(await things(db, tenant_id, begun))
    own = {one: frozenset(x for id_ in one.at for x in whole.get(id_, ())) for one in asked}
    links = await _further(
        db, tenant_id, {id_ for one, ids in own.items() if one.on_list for id_ in ids}
    )
    far = {other for some in links.values() for _, other in some}
    whole |= await things(db, tenant_id, far - whole.keys())
    places: dict[Condition, list[Place]] = {}
    for one in asked:
        places[one] = [Place(id_) for id_ in sorted(own[one])]
        for start in sorted(own[one]) if one.on_list else ():
            for link, other in links.get(start, ()):
                if other not in own[one]:
                    places[one] += [Place(x, start, link, other) for x in sorted(whole[other])]
    # Those of the thing itself may come first, each linked in several ways.
    beside = max((len(ids) for ids in own.values()), default=0)
    beside += max((len(whole[id_]) for id_ in far), default=0)
    witnesses = await _linked(
        db,
        tenant_id,
        {(place.holder, one.kind, one.is_open) for one, some in places.items() for place in some},
        None if every_way else 1 + _MOST_LINKS * beside,
    )
    found: dict[Condition, list[Met]] = {}
    for one, some in places.items():
        ways = (
            Met(place, link, witness)
            for place in some
            for link, witness in witnesses.get((place.holder, one.kind, one.is_open), ())
            if witness not in own[one]
            and (place.beyond is None or witness not in whole[place.beyond])
        )
        if kept := list(ways if every_way else islice(ways, 1)):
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
) -> Mapping[tuple[uuid.UUID, str, bool], Sequence[tuple[Link, uuid.UUID]]]:
    if not asked:
        return {}
    ids, kinds, opens = zip(*asked, strict=True)
    rows = await db.execute(
        _LINKED,
        {
            "tenant": tenant_id,
            "ids": list(ids),
            "kinds": list(kinds),
            "opens": list(opens),
            "most": most,
        },
    )
    found: dict[tuple[uuid.UUID, str, bool], list[tuple[Link, uuid.UUID]]] = defaultdict(list)
    for id_, kind, is_open, names, named_, other in rows.tuples():
        found[id_, kind, is_open].append((Link(names, named_), other))
    return found


__all__ = [
    "BESIDE",
    "LINKS",
    "THING",
    "Condition",
    "Link",
    "Met",
    "Place",
    "condition_of",
    "met",
    "named",
    "things",
]

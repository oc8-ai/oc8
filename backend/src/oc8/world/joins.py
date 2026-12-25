"""Which references are the same company or person, and what people said of it.

First the links of a system count: an address and an employee are no thing of their
own there (`translate`), a daughter company is another one than its parent, and two
records of one system are never joined by themselves. Only then are the keys
compared across systems.

A pair is `sure` or `confirmed`, and joined, or `likely`, a suggestion. `sure` is
only a key that one record per system has: a second one, which may come later,
makes it a suggestion again. So does another name at the same mail address, and a
company that has a daughter or a parent: which of them another system means, its
number does not say. A wrong join would show one customer's matters under
another, so an automatic one also yields where it would bring together what a
person or a system keeps apart.

`group_id` is the smallest id among the references that are one thing. Always
computed from what is stored now, for everything that hangs together with the
references that changed: the order in which they came makes no difference.

What is stored was judged over all records. An answer is judged anew over those its
asker may see, by the same rules (`alike`, `corrected`, `things`): see `world.things`.

Whatever writes references or corrections holds the organisation's map (`hold`),
always before its sources (`sources`) and their references: two passes at once
would each miss what the other brings.
"""

from __future__ import annotations

import uuid
from collections import defaultdict
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass
from itertools import combinations, product
from typing import TYPE_CHECKING, Any, Final, Literal, cast

from sqlalchemy import Select, delete, func, select, text, tuple_
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m
from oc8.audit import append_event
from oc8.db.base import uuid7
from oc8.world.keys import RULES, is_shared, may_be_the_company, share_a_word

if TYPE_CHECKING:
    from oc8.auth import Principal

#: `WorldJoin.rule` of what a person said.
BY_PERSON: Final = "person"

#: A key on more records than this in one system says nothing of those among
#: themselves; one that would make more pairs than this between systems, nothing
#: at all.
MOST_ALIKE: Final = 10
MOST_PAIRS: Final = 1000
#: The most changed references whose surroundings are looked at together.
_AT_ONCE: Final = 1000

#: Above so many references a value says nothing, and those that have it are not read.
#: It loses no pair: one more, in two systems, already makes more than `MOST_PAIRS`.
MOST_HELD: Final = MOST_PAIRS + 1
#: How long a person waits for a pass that has the map.
PATIENCE: Final = "5s"


class MapBusy(Exception):
    """A pass had the map for too long: to be asked again."""


# ------------------------------------------------------------------ what is stored


Pair = tuple[uuid.UUID, uuid.UUID]
#: A record as a correction names it.
Name = tuple[str, str, str, str]
#: A rule and the value two have in common.
Key = tuple[str, str]


@dataclass(frozen=True)
class Ref:
    id: uuid.UUID
    system: str
    #: `WorldSource.target`: several sources may read one place.
    place: str
    record: tuple[str, str]
    kind: str
    group: uuid.UUID | None
    title: str
    #: The names of those it works at.
    firms: str
    #: No daughter of another company.
    main: bool
    #: Nor has it one.
    alone: bool

    @property
    def name(self) -> Name:
        return self.system, self.place, *self.record


@dataclass(frozen=True)
class Join:
    rule: str
    certainty: Literal["sure", "likely", "confirmed"]

    @property
    def strength(self) -> tuple[bool, int]:
        return self.certainty == "sure", -RULES.index(self.rule)


#: From a correction's side to the references of the other one. `OFFSET 0`: looked up
#: record by record, whatever is known of the tables' sizes while they fill.
_SAID: Final = """
    SELECT other.id
    FROM (
        SELECT ref.tenant_id, ref.entity, ref.record_id, source.system_key, source.target
        FROM world_ref ref JOIN world_source source ON source.id = ref.source_id
        WHERE ref.id = reach.id OFFSET 0
    ) AS own
    CROSS JOIN LATERAL (
        SELECT * FROM world_correction
        WHERE tenant_id = own.tenant_id AND verdict = 'same'
            AND {a}_system_key = own.system_key AND {a}_target = own.target
            AND {a}_entity = own.entity AND {a}_record_id = own.record_id
        OFFSET 0
    ) AS said
    JOIN world_source there ON there.tenant_id = said.tenant_id
        AND there.system_key = said.{b}_system_key AND there.target = said.{b}_target
    JOIN world_ref other ON other.source_id = there.id
        AND other.entity = said.{b}_entity AND other.record_id = said.{b}_record_id
"""

#: The daughters of `{of}`. Orders and projects belong to a company too, but are none:
#: each is looked up by itself, as above.
_DAUGHTERS: Final = """
    SELECT link.from_ref_id AS id FROM world_link link
    WHERE link.to_ref_id = {of} AND link.kind = 'belongs_to'
        AND (SELECT kind FROM world_ref WHERE id = link.from_ref_id) = 'company'
"""
#: And its parent.
_FAMILY: Final = f"""
    {_DAUGHTERS}
    UNION ALL
    SELECT link.to_ref_id FROM world_link link
    WHERE link.from_ref_id = {{of}} AND link.kind = 'belongs_to' AND link.to_ref_id IS NOT NULL
        AND (SELECT kind FROM world_ref WHERE id = {{of}}) = 'company'
"""

#: Everything whose joins or group the given references may bear on: their parents and
#: daughters, what shares a key or a join with one, and from there on whatever may be
#: one thing with it. A key on more records than there are sources is on two of one
#: system: it joins nothing, and nothing is followed through it. `:most`: see `rejoin`.
_REACH: Final = text(f"""
    WITH RECURSIVE asked (id) AS (
        SELECT id FROM world_ref WHERE id = ANY (CAST(:ids AS uuid[]))
        UNION SELECT family.id FROM unnest(CAST(:ids AS uuid[])) AS one (id)
        CROSS JOIN LATERAL ({_FAMILY.format(of="one.id")}) AS family
    ), said AS MATERIALIZED (
        SELECT DISTINCT rule, value FROM world_key WHERE ref_id IN (SELECT id FROM asked)
    ), near (id) AS (
        SELECT id FROM asked
        UNION SELECT ref_b_id FROM world_join WHERE ref_a_id IN (SELECT id FROM asked)
        UNION SELECT ref_a_id FROM world_join WHERE ref_b_id IN (SELECT id FROM asked)
        UNION SELECT unnest(held.ids) FROM said CROSS JOIN LATERAL (
            SELECT array_agg(first.ref_id) AS ids FROM (
                SELECT ref_id FROM world_key
                WHERE tenant_id = :tenant AND rule = said.rule AND value = said.value
                LIMIT CAST(:most AS int) + 1
            ) AS first
        ) AS held WHERE cardinality(held.ids) <= CAST(:most AS int)
    ), reach (id) AS (
        SELECT id FROM near
        UNION
        SELECT next.id FROM reach CROSS JOIN LATERAL (
            {_SAID.format(a="a", b="b")}
            UNION ALL
            {_SAID.format(a="b", b="a")}
            UNION ALL
            SELECT other.ref_id
            FROM world_key own
            JOIN world_key other ON other.tenant_id = own.tenant_id
                AND other.rule = own.rule AND other.value = own.value
            WHERE own.ref_id = reach.id AND own.rule <> 'domain' AND (
                SELECT count(*) FROM (
                    SELECT 1 FROM world_key same
                    WHERE same.tenant_id = own.tenant_id
                        AND same.rule = own.rule AND same.value = own.value
                    LIMIT (SELECT count(*) + 1 FROM world_source WHERE tenant_id = :tenant)
                ) AS few
            ) <= (SELECT count(*) FROM world_source WHERE tenant_id = :tenant)
        ) AS next
    )
    SELECT id FROM reach
""")

_REFS: Final = text(f"""
    SELECT ref.id, source.system_key, source.target, ref.entity, ref.record_id, ref.kind,
        ref.group_id, ref.name,
        coalesce((
            SELECT string_agg((SELECT name FROM world_ref WHERE id = link.to_ref_id), ' ')
            FROM world_link link WHERE link.from_ref_id = ref.id AND link.kind = 'works_at'
        ), ''),
        ref.kind <> 'company' OR NOT EXISTS (
            SELECT 1 FROM world_link link LEFT JOIN world_ref parent ON parent.id = link.to_ref_id
            WHERE link.from_ref_id = ref.id AND link.kind = 'belongs_to'
                -- One that is not here may be a company.
                AND coalesce(parent.kind, 'company') = 'company'
        ),
        ref.kind <> 'company' OR NOT EXISTS (
            {_DAUGHTERS.format(of="ref.id")}
        )
    FROM world_ref ref JOIN world_source source ON source.id = ref.source_id
    WHERE ref.id = ANY (CAST(:ids AS uuid[]))
""")

_KEYS: Final = text(
    "SELECT rule, value, ref_id FROM world_key WHERE ref_id = ANY (CAST(:ids AS uuid[]))"
)

#: On how many references and records of each place a key is, as far as `MOST_HELD`.
_CARRIED: Final = text("""
    SELECT asked.rule, asked.value, source.target, count(*),
        count(DISTINCT (ref.entity, ref.record_id))
    FROM unnest(CAST(:rules AS text[]), CAST(:values AS text[])) AS asked (rule, value)
    CROSS JOIN LATERAL (
        SELECT ref.source_id, ref.entity, ref.record_id
        FROM world_key key JOIN world_ref ref ON ref.id = key.ref_id
        WHERE key.tenant_id = :tenant AND key.rule = asked.rule AND key.value = asked.value
        LIMIT CAST(:most AS int) + 1
    ) AS ref
    JOIN world_source source ON source.id = ref.source_id
    GROUP BY 1, 2, 3
""")

_CORRECTED: Final = text("""
    SELECT said.a_system_key, said.a_target, said.a_entity, said.a_record_id,
        said.b_system_key, said.b_target, said.b_entity, said.b_record_id, said.verdict
    FROM unnest(CAST(:systems AS text[]), CAST(:places AS text[]), CAST(:entities AS text[]),
        CAST(:records AS text[])) AS own (system_key, target, entity, record_id)
    CROSS JOIN LATERAL (
        SELECT * FROM world_correction
        WHERE tenant_id = :tenant
            AND a_system_key = own.system_key AND a_target = own.target
            AND a_entity = own.entity AND a_record_id = own.record_id
        OFFSET 0
    ) AS said
    ORDER BY said.made_at DESC, said.id DESC
""")

#: Both ends: what a pair with only one here rests on did not change.
_STORED: Final = text("""
    SELECT id, ref_a_id, ref_b_id, rule, certainty FROM world_join
    WHERE ref_a_id = ANY (CAST(:ids AS uuid[])) AND ref_b_id = ANY (CAST(:ids AS uuid[]))
""")

_DROP: Final = text("DELETE FROM world_join WHERE id = ANY (CAST(:ids AS uuid[]))")

_STORE: Final = text("""
    INSERT INTO world_join (id, tenant_id, ref_a_id, ref_b_id, rule, certainty)
    SELECT id, :tenant, a, b, rule, certainty
    FROM unnest(CAST(:ids AS uuid[]), CAST(:a AS uuid[]), CAST(:b AS uuid[]),
        CAST(:rules AS text[]), CAST(:certainties AS text[])) AS made (id, a, b, rule, certainty)
    ON CONFLICT (ref_a_id, ref_b_id)
        DO UPDATE SET rule = excluded.rule, certainty = excluded.certainty
""")

_GROUP: Final = text("""
    UPDATE world_ref SET group_id = made.group_id
    FROM unnest(CAST(:ids AS uuid[]), CAST(:groups AS uuid[])) AS made (id, group_id)
    WHERE world_ref.id = made.id
""")


async def hold(db: AsyncSession, tenant_id: uuid.UUID) -> None:
    """The organisation's map, until the transaction ends."""
    key = f"world-map:{tenant_id}"
    await db.execute(select(func.pg_advisory_xact_lock(func.hashtextextended(key, 0))))


async def rejoin(db: AsyncSession, ref_ids: Collection[uuid.UUID], *, came: int) -> None:
    """The joins and groups of these references, after they came or changed, and of
    all that hang together with them. For a key one lost, or a reference that is
    gone, those that share it (`sharing`, `remove`). `came`: on how many records at
    most a key is now that was not on them before."""
    await db.flush()
    ids = sorted(ref_ids)
    if not ids:
        return
    tenant_id = await db.scalar(
        select(m.WorldRef.tenant_id).where(m.WorldRef.id.in_(ids[:_AT_ONCE])).limit(1)
    )
    if tenant_id is None:
        return
    await hold(db, tenant_id)
    # How far `_REACH` goes the planner guesses far too high: compiling the statement
    # would take longer than running it.
    await db.execute(select(func.set_config("jit", "off", True)))
    # A value had pairs only if at most `MOST_HELD` had it: on more than this now, no
    # pair is left to be taken back.
    most = MOST_HELD + came
    for start in range(0, len(ids), _AT_ONCE):
        await _rejoin(db, tenant_id, ids[start : start + _AT_ONCE], most)


async def _rejoin(db: AsyncSession, tenant_id: uuid.UUID, ids: list[uuid.UUID], most: int) -> None:
    reached = await db.scalars(_REACH, {"ids": ids, "tenant": tenant_id, "most": most})
    rows = await db.execute(_REFS, {"ids": list(reached)})
    refs = {
        id_: Ref(
            id_, system, place, (entity, record), kind, group, title, firms, main, main and top
        )
        for (
            id_,
            system,
            place,
            entity,
            record,
            kind,
            group,
            title,
            firms,
            main,
            top,
        ) in rows.tuples()
    }
    if not refs:
        return
    within = list(refs)
    joined = await db.execute(_STORED, {"ids": within})
    stored = {(a, b): (id_, Join(rule, how)) for id_, a, b, rule, how in joined.tuples()}
    same, apart = await _corrected(db, tenant_id, refs)
    by_keys = await _alike(db, tenant_id, refs)
    joins, groups = things(refs, by_keys, same, apart)

    if gone := [id_ for pair, (id_, _) in stored.items() if pair not in joins]:
        await db.execute(_DROP, {"ids": gone})
    made = [
        (pair, found)
        for pair, found in joins.items()
        if pair not in stored or stored[pair][1] != found
    ]
    if made:
        await db.execute(
            _STORE,
            {
                "tenant": tenant_id,
                "ids": [uuid7() for _ in made],
                "a": [a for (a, _), _ in made],
                "b": [b for (_, b), _ in made],
                "rules": [found.rule for _, found in made],
                "certainties": [found.certainty for _, found in made],
            },
        )
    moved = [ref.id for ref in refs.values() if ref.group != groups.get(ref.id)]
    if moved:
        await db.execute(_GROUP, {"ids": moved, "groups": [groups.get(id_) for id_ in moved]})


async def _corrected(
    db: AsyncSession, tenant_id: uuid.UUID, refs: Mapping[uuid.UUID, Ref]
) -> tuple[list[Pair], set[Pair]]:
    """What people said of every two of `refs`: the same, the newest first, and not."""
    systems, places, entities, records = zip(*{ref.name for ref in refs.values()}, strict=True)
    asked = {"systems": systems, "places": places, "entities": entities, "records": records}
    rows = await db.execute(_CORRECTED, {"tenant": tenant_id, **asked})
    return corrected(refs, rows.tuples())


def corrected(
    refs: Mapping[uuid.UUID, Ref], rows: Iterable[Sequence[str]]
) -> tuple[list[Pair], set[Pair]]:
    """`rows`: the names of both sides and the verdict, the newest first."""
    called: dict[Name, list[uuid.UUID]] = defaultdict(list)
    for ref in refs.values():
        called[ref.name].append(ref.id)
    same: list[Pair] = []
    apart: set[Pair] = set()
    for *sides, verdict in rows:
        # Several connections may read a record.
        first, second = cast(Name, tuple(sides[:4])), cast(Name, tuple(sides[4:]))
        found = product(called.get(first, ()), called.get(second, ()))
        for a, b in found:
            if verdict != "same":
                apart.add(pair_of(a, b))
            elif refs[a].kind == refs[b].kind:
                # Otherwise one became a person since: it rests until they are alike.
                same.append(pair_of(a, b))
    return same, apart


# --------------------------------------------------------------- what is one thing


async def _alike(
    db: AsyncSession, tenant_id: uuid.UUID, refs: Mapping[uuid.UUID, Ref]
) -> dict[Pair, Join]:
    """What the keys say of every two of `refs`."""
    rows = await db.execute(_KEYS, {"ids": list(refs)})
    carriers: dict[Key, list[Ref]] = defaultdict(list)
    for rule, value, ref_id in rows.tuples():
        carriers[rule, value].append(refs[ref_id])
    shared = {name: some for name, some in carriers.items() if len(some) > 1}
    if not shared:
        return {}
    counted: dict[Key, dict[str, int]] = defaultdict(dict)
    held: dict[Key, int] = defaultdict(int)
    asked = {"rules": [r for r, _ in shared], "values": [v for _, v in shared]}
    rows = await db.execute(_CARRIED, {"tenant": tenant_id, "most": MOST_HELD, **asked})
    for rule, value, place, references, count in rows.tuples():
        counted[rule, value][place] = count
        held[rule, value] += references
    return alike(shared, counted, held)


def alike(
    carriers: Mapping[Key, Sequence[Ref]],
    counted: Mapping[Key, Mapping[str, int]],
    held: Mapping[Key, int],
) -> dict[Pair, Join]:
    """What the keys say of those that have them. `counted`: on how many records of
    each place a key is, and `held` on how many references, whether they are among
    the `carriers` or not."""
    found: dict[Pair, Join] = {}
    for (rule, value), some in carriers.items():
        if len(some) < 2 or held[rule, value] > MOST_HELD:
            continue
        in_place = counted[rule, value]
        total = sum(in_place.values())
        if (total**2 - sum(count**2 for count in in_place.values())) // 2 > MOST_PAIRS:
            continue
        once = max(in_place.values()) == 1
        for a, b in _comparable(some, in_place):
            if (certainty := _certainty(rule, value, a, b, once=once)) is None:
                continue
            pair, said = pair_of(a.id, b.id), Join(rule, certainty)
            if pair not in found or said.strength > found[pair].strength:
                found[pair] = said
    return found


def _comparable(some: Sequence[Ref], in_place: Mapping[str, int]) -> Iterable[tuple[Ref, Ref]]:
    """Two of one kind: a company is no person, whatever they share."""
    places: dict[tuple[str, str], list[Ref]] = defaultdict(list)
    for ref in some:
        places[ref.kind, ref.place].append(ref)
    for (kind, place), here in places.items():
        for (other_kind, other), there in places.items():
            if other_kind == kind and place < other:
                yield from ((a, b) for a in here for b in there)
        if in_place[place] <= MOST_ALIKE:
            yield from combinations(here, 2)


def _certainty(
    rule: str, value: str, a: Ref, b: Ref, *, once: bool
) -> Literal["sure", "likely"] | None:
    """`once`: no system has the key on two records, of whatever kind."""
    if rule == "mail" and a.kind == "person" and is_shared(value):
        return None
    main = a.main and b.main
    if a.place == b.place:
        # One record read by two connections, or a company and its daughters: the
        # system has said what they are.
        return "likely" if main and a.record != b.record else None
    if not once:
        return "likely"
    if rule == "vat":
        sure = a.kind == "company" and a.alone and b.alone
    elif rule == "mail":
        # A placeholder and a mailbox of several nobody can list to the last.
        one_person = a.kind == "person" and share_a_word(a.title, b.title, f"{a.firms} {b.firms}")
        sure = one_person and not may_be_the_company(value)
    else:
        sure = False
    return "sure" if sure else "likely"


def things(
    refs: Mapping[uuid.UUID, Ref],
    by_keys: Mapping[Pair, Join],
    same: Iterable[Pair],
    apart: Collection[Pair],
) -> tuple[dict[Pair, Join], dict[uuid.UUID, uuid.UUID]]:
    """The joins to store, and the group of every reference that has one. `same`:
    the newest first."""
    joins = {pair: found for pair, found in by_keys.items() if pair not in apart}
    said = Sets(refs)
    for a, b in same:
        # Two that somebody told apart stay apart, by whatever way they would meet.
        ends = {said.of(a), said.of(b)}
        clash = len(ends) > 1 and any({said.of(x), said.of(y)} == ends for x, y in apart)
        joins[a, b] = Join(BY_PERSON, "likely" if clash else "confirmed")
        if not clash:
            said.unite(a, b)

    sure = [pair for pair, found in joins.items() if found.certainty == "sure"]
    all_ = Sets(refs)
    for id_ in refs:
        all_.unite(id_, said.of(id_))
    for a, b in sure:
        all_.unite(a, b)
    # Which of the automatic joins is the wrong one, nobody can tell.
    doubtful = {all_.of(a) for a, b in apart if all_.of(a) == all_.of(b)}
    seen: dict[tuple[uuid.UUID, str], Ref] = {}
    for ref in refs.values():
        first = seen.setdefault((all_.of(ref.id), ref.place), ref)
        if first.record != ref.record and said.of(first.id) != said.of(ref.id):
            doubtful.add(all_.of(ref.id))
    for a, b in sure:
        if said.of(a) == said.of(b):
            continue
        if all_.of(a) in doubtful:
            joins[a, b] = Join(joins[a, b].rule, "likely")
    for (a, b), found in joins.items():
        if found.certainty == "sure":
            said.unite(a, b)
    members: dict[uuid.UUID, list[uuid.UUID]] = defaultdict(list)
    for id_ in refs:
        members[said.of(id_)].append(id_)
    return joins, {id_: min(ids) for ids in members.values() if len(ids) > 1 for id_ in ids}


class Sets:
    """Which are one, as more and more are united."""

    def __init__(self, ids: Iterable[uuid.UUID]) -> None:
        self._up = {id_: id_ for id_ in ids}

    def of(self, id_: uuid.UUID) -> uuid.UUID:
        while (up := self._up[id_]) != id_:
            self._up[id_] = id_ = self._up[up]
        return id_

    def unite(self, a: uuid.UUID, b: uuid.UUID) -> None:
        self._up[self.of(a)] = self.of(b)


def pair_of(a: uuid.UUID, b: uuid.UUID) -> Pair:
    return (a, b) if a < b else (b, a)


# ----------------------------------------------------------------- what goes away


async def sharing(
    db: AsyncSession, tenant_id: uuid.UUID, keys: Collection[tuple[str, str]]
) -> set[uuid.UUID]:
    """For `rejoin`, one reference that has it for each of the keys that others
    lost."""
    if not keys:
        return set()
    rows = await db.scalars(
        text("""
            SELECT DISTINCT has.ref_id
            FROM unnest(CAST(:rules AS text[]), CAST(:values AS text[])) AS lost (rule, value)
            CROSS JOIN LATERAL (
                SELECT ref_id FROM world_key
                WHERE tenant_id = :tenant AND rule = lost.rule AND value = lost.value LIMIT 1
            ) AS has
        """),
        {"tenant": tenant_id, "rules": [r for r, _ in keys], "values": [v for _, v in keys]},
    )
    return set(rows)


async def working_at(db: AsyncSession, firms: Collection[uuid.UUID]) -> set[uuid.UUID]:
    """For `rejoin`, after these came or have another name (`share_a_word`)."""
    if not firms:
        return set()
    link = m.WorldLink
    who = select(link.from_ref_id).where(link.kind == "works_at", link.to_ref_id.in_(firms))
    return set(await db.scalars(who))


async def remove(
    db: AsyncSession, source: m.WorldSource, ids: Collection[uuid.UUID] | None = None
) -> int:
    """References of a source (None: all), out of the map and out of the things they
    were part of. Keys, links, joins and events go with them. `source`: held."""
    await db.flush()
    await hold(db, source.tenant_id)
    of_it = "source_id = :source" + ("" if ids is None else " AND id = ANY (CAST(:ids AS uuid[]))")
    asked: dict[str, Any] = {"source": source.id, "tenant": source.tenant_id} | (
        {} if ids is None else {"ids": list(ids)}
    )
    # Those that stay and shared a key or a join with one, were its parent or daughter, or
    # worked there.
    left = await db.scalars(
        text(f"""
            WITH gone AS MATERIALIZED (
                SELECT id FROM world_ref WHERE {of_it}
            ), lost AS MATERIALIZED (
                SELECT DISTINCT own.rule, own.value
                FROM gone JOIN world_key own ON own.ref_id = gone.id
            ), beside (id) AS (
                SELECT has.ref_id FROM lost CROSS JOIN LATERAL (
                    SELECT key.ref_id FROM world_key key
                    WHERE key.tenant_id = :tenant AND key.rule = lost.rule
                        AND key.value = lost.value
                        AND NOT EXISTS (SELECT 1 FROM gone too WHERE too.id = key.ref_id)
                    LIMIT 1
                ) AS has
                UNION SELECT family.id FROM gone
                CROSS JOIN LATERAL ({_FAMILY.format(of="gone.id")}) AS family
                UNION SELECT link.from_ref_id FROM gone JOIN world_link link
                    ON link.to_ref_id = gone.id AND link.kind = 'works_at'
                UNION SELECT j.ref_b_id FROM gone JOIN world_join j ON j.ref_a_id = gone.id
                UNION SELECT j.ref_a_id FROM gone JOIN world_join j ON j.ref_b_id = gone.id
            )
            SELECT id FROM beside
            WHERE NOT EXISTS (SELECT 1 FROM gone too WHERE too.id = beside.id)
        """),
        asked,
    )
    beside = set(left)
    removed = await db.scalars(text(f"DELETE FROM world_ref WHERE {of_it} RETURNING id"), asked)
    count = len(removed.all())
    await rejoin(db, beside, came=0)
    return count


# ---------------------------------------------------------------- what people say


#: SQLSTATE of a lock not given within `lock_timeout`.
_LOCK_NOT_AVAILABLE: Final = "55P03"
_NAME: Final = (
    m.WorldSource.system_key,
    m.WorldSource.target,
    m.WorldRef.entity,
    m.WorldRef.record_id,
)


async def correct(
    db: AsyncSession,
    *,
    actor: Principal,
    a: uuid.UUID,
    b: uuid.UUID,
    verdict: Literal["same", "different"],
) -> None:
    """`actor` says that two references are the same thing, or not. The caller has
    checked that they may, and that they see both. Raises LookupError where one is
    not there, ValueError for one record given twice (two connections may read it)
    and for a company and a person, `MapBusy` when a pass has the map for too long.

    "same" joins them unless that would bring together two that somebody told apart:
    it is kept, but joins nothing until that is taken back."""
    said = m.WorldCorrection
    member, (first, second), kinds = await _asked(db, actor, a, b)
    if first[1:] == second[1:]:
        raise ValueError("one record")
    if len(kinds) > 1:
        raise ValueError("two kinds")
    # Not `now()`: of two in one transaction the later one counts.
    judged = {"verdict": verdict, "member_id": member, "made_at": func.clock_timestamp()}
    correction_id = await db.scalar(
        insert(said)
        .values(id=uuid7(), tenant_id=actor.tenant_id, **_sides(first, second), **judged)
        .on_conflict_do_update(constraint="uq_world_correction_pair", set_=judged)
        .returning(said.id)
    )
    told = {"correction_id": str(correction_id), "verdict": verdict}
    await _decided(db, actor, member, "world.corrected", told, first, second)


async def withdraw(db: AsyncSession, *, actor: Principal, a: uuid.UUID, b: uuid.UUID) -> None:
    """`actor` takes back what was said of two references, whoever said it: the rules
    decide again. As `correct`; LookupError also where nothing was said."""
    said = m.WorldCorrection
    member, (first, second), _ = await _asked(db, actor, a, b)
    which = (getattr(said, name) == value for name, value in _sides(first, second).items())
    correction_id = await db.scalar(
        delete(said).where(said.tenant_id == actor.tenant_id, *which).returning(said.id)
    )
    if correction_id is None:
        raise LookupError("no such correction")
    told = {"correction_id": str(correction_id)}
    await _decided(db, actor, member, "world.correction_withdrawn", told, first, second)


async def _asked(
    db: AsyncSession, actor: Principal, a: uuid.UUID, b: uuid.UUID
) -> tuple[uuid.UUID | None, list[Name], set[str]]:
    """The member, the two records in the order a correction has them, and their
    kinds. Holds the map."""
    from oc8.data_rights.systems import member_of

    await db.flush()
    # Before the member's row, as in `sources`.
    await _hold_soon(db, actor.tenant_id)
    member = await member_of(db, actor)
    there = _refs_of(actor.tenant_id).add_columns(m.WorldRef.kind, *_NAME)
    rows = await db.execute(there.where(m.WorldRef.id.in_([a, b])))
    found = {id_: (kind, tuple(name)) for id_, kind, *name in rows.tuples()}
    if found.keys() != {a, b}:
        raise LookupError("no such reference")
    names = sorted((found[a][1], found[b][1]))
    return member, names, {kind for kind, _ in found.values()}


async def _hold_soon(db: AsyncSession, tenant_id: uuid.UUID) -> None:
    before = await db.scalar(select(func.current_setting("lock_timeout")))
    try:
        # Undone, the transaction can go on.
        async with db.begin_nested():
            await db.execute(select(func.set_config("lock_timeout", PATIENCE, True)))
            await hold(db, tenant_id)
            await db.execute(select(func.set_config("lock_timeout", before, True)))
    except DBAPIError as exc:
        if getattr(exc.orig, "sqlstate", None) == _LOCK_NOT_AVAILABLE:
            raise MapBusy from None
        raise


def _refs_of(tenant_id: uuid.UUID) -> Select[Any]:
    joined = select(m.WorldRef.id).join(m.WorldSource, m.WorldSource.id == m.WorldRef.source_id)
    return joined.where(m.WorldRef.tenant_id == tenant_id)


def _sides(first: Name, second: Name) -> dict[str, str]:
    parts = ("system_key", "target", "entity", "record_id")
    return {
        f"{side}_{part}": value
        for side, name in (("a", first), ("b", second))
        for part, value in zip(parts, name, strict=True)
    }


async def _decided(
    db: AsyncSession,
    actor: Principal,
    member: uuid.UUID | None,
    action: str,
    told: dict[str, str],
    *names: Name,
) -> None:
    await append_event(
        db,
        tenant_id=actor.tenant_id,
        actor_type="operator",
        actor_id=member,
        category="world",
        action=action,
        # Not which records: whoever reads the audit may not see them.
        resource=told,
        principal=actor,
    )
    # Several connections may read the same record.
    refs = await db.scalars(_refs_of(actor.tenant_id).where(tuple_(*_NAME).in_(names)))
    await rejoin(db, set(refs), came=0)


__all__ = [
    "Join",
    "Key",
    "MapBusy",
    "Name",
    "Pair",
    "Ref",
    "Sets",
    "alike",
    "correct",
    "corrected",
    "hold",
    "pair_of",
    "rejoin",
    "remove",
    "sharing",
    "things",
    "withdraw",
    "working_at",
]

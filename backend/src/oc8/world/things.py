"""What is one thing for the asker, and what may be.

Judged anew with every answer, by the rules of `world.joins`, over the records, keys,
links and corrections the asker may see: as if there were no others. What is stored
was judged over all records, and a hidden one that has the same mail address, or was
told apart from one of two, would split a visible thing and so tell of itself.
"""

from __future__ import annotations

import uuid
from collections import defaultdict
from collections.abc import Collection, Iterable, Sequence
from dataclasses import dataclass, field
from typing import Final

from sqlalchemy import (
    ARRAY,
    ColumnElement,
    Text,
    func,
    literal,
    select,
    text,
)
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from oc8 import models as m
from oc8.db.lists import one_of
from oc8.world import joins
from oc8.world.joins import Join, Key, Name, Pair, Ref, Sets, alike, corrected, pair_of
from oc8.world.sight import (
    MOST_ASKED,
    SeenRef,
    WorldSight,
    askable,
    confirmed,
    near,
    persons_named,
    visible,
)

_COMPANY: Final = "company"

#: What people said of the given records, and the references of the other side of a
#: "same". `OFFSET 0`: looked up record by record, as in `joins`.
_SAID: Final = text("""
    SELECT said.id, said.made_at, said.a_system_key, said.a_target, said.a_entity,
        said.a_record_id, said.b_system_key, said.b_target, said.b_entity, said.b_record_id,
        said.verdict, other.id
    FROM unnest(CAST(:systems AS text[]), CAST(:places AS text[]), CAST(:entities AS text[]),
        CAST(:records AS text[])) AS own (system_key, target, entity, record_id)
    CROSS JOIN LATERAL (
        (SELECT *, b_system_key AS o1, b_target AS o2, b_entity AS o3, b_record_id AS o4
        FROM world_correction WHERE tenant_id = :tenant
            AND a_system_key = own.system_key AND a_target = own.target
            AND a_entity = own.entity AND a_record_id = own.record_id OFFSET 0)
        UNION ALL
        (SELECT *, a_system_key, a_target, a_entity, a_record_id
        FROM world_correction WHERE tenant_id = :tenant
            AND b_system_key = own.system_key AND b_target = own.target
            AND b_entity = own.entity AND b_record_id = own.record_id OFFSET 0)
    ) AS said
    LEFT JOIN world_source there ON said.verdict = 'same' AND there.tenant_id = :tenant
        AND there.system_key = said.o1 AND there.target = said.o2
    LEFT JOIN world_ref other ON other.source_id = there.id
        AND other.entity = said.o3 AND other.record_id = said.o4
""")


@dataclass
class _Family:
    """The links of a company to its parents and daughters, of a person to where they
    work. None: a parent that is not on the map."""

    parents: list[uuid.UUID | None] = field(default_factory=list)
    firms: list[uuid.UUID] = field(default_factory=list)
    daughters: list[uuid.UUID] = field(default_factory=list)


class Judged:
    """The visible surroundings of some references."""

    def __init__(self, sight: WorldSight, refs: Iterable[SeenRef], *, by_domain: bool) -> None:
        self.sight, self.by_domain = sight, by_domain
        #: Every visible reference that was met.
        self.seen = {ref.id: ref for ref in refs}
        #: Those of which everything that may join them was looked at.
        self.followed: set[uuid.UUID] = set()
        self.joins: dict[Pair, Join] = {}
        #: The pairs people decided about, either way.
        self.decided: set[Pair] = set()
        self._asked = set(self.seen)
        self._holders: dict[Key, set[uuid.UUID]] = {}
        self._twins: set[Pair] = set()
        self._said: dict[uuid.UUID, Sequence[object]] = {}
        self._family: dict[uuid.UUID, _Family] = {}
        self._things: dict[uuid.UUID, list[SeenRef]] = {}

    def thing(self, ref_id: uuid.UUID) -> list[SeenRef]:
        """What is one thing with it, itself among them."""
        return self._things[ref_id]

    async def look(self, db: AsyncSession) -> Judged:
        """How many steps it takes hangs on what is visible alone; with an own login it
        is one also for nothing."""
        follow, relate = set(self.seen), set[uuid.UUID]()
        first = bool(self.sight.own)
        while follow or relate or first:
            first = False
            self.followed |= follow
            new_keys = await self._new_keys(db, follow)
            # What only a login shows, its systems name: a list with hidden ones in it
            # would tell of them by its length.
            theirs = set[uuid.UUID]()
            if self.sight.own:
                theirs = await self._theirs(db, new_keys, relate)
            found = await self._keyed(db, new_keys, theirs)
            found |= await self._read_twice(db, follow)
            others = await self._told(db, follow)
            found |= others | await self._related(db, relate, theirs)
            new = found - self._asked
            self._asked |= new
            rows = await db.scalars(
                select(m.WorldRef).where(one_of(m.WorldRef.id, new), askable(self.sight))
            )
            self.seen |= {ref.id: ref for ref in await confirmed(db, self.sight, list(rows))}
            beside = {id_ for pair in self._twins for id_ in pair} | others
            relate = set()
            for key, some in self._carriers().items():
                once = max(_counted(some).values()) == 1
                if len(some) < 2 or len(some) > joins.MOST_HELD:
                    continue
                # Else it joins nothing: see `joins._certainty`.
                if once and key[0] != "domain":
                    beside |= {ref.id for ref in some}
                if once or self.by_domain:
                    relate |= {ref.id for ref in some}
            follow = (beside & self.seen.keys()) - self.followed
            relate -= self._family.keys()
        self._judge()
        return self

    async def _theirs(
        self, db: AsyncSession, keys: Collection[Key], ids: Collection[uuid.UUID]
    ) -> set[uuid.UUID]:
        theirs = await near(db, self.sight, keys, [self.seen[id_] for id_ in ids])
        return theirs | await persons_named(db, self.sight)

    async def _new_keys(self, db: AsyncSession, ids: Collection[uuid.UUID]) -> set[Key]:
        """The keys of these that nobody met so far had."""
        key = m.WorldKey
        rows = await db.execute(
            select(key.ref_id, key.rule, key.value).where(one_of(key.ref_id, ids))
        )
        new = set[Key]()
        for ref_id, rule, value in rows.tuples():
            if self.seen[ref_id].tells(rule) and (self.by_domain or rule != "domain"):
                if (rule, value) not in self._holders:
                    new.add((rule, value))
                # One that is known already takes no luck to be among the first below.
                self._holders.setdefault((rule, value), set()).add(ref_id)
        return new

    async def _keyed(
        self, db: AsyncSession, new: Collection[Key], theirs: Collection[uuid.UUID]
    ) -> set[uuid.UUID]:
        """Look for all that have one of these keys."""
        key = m.WorldKey
        listed = sorted(new)
        asked = (
            func.unnest(
                literal([rule for rule, _ in listed], ARRAY(Text)),
                literal([value for _, value in listed], ARRAY(Text)),
            )
            .table_valued("rule", "value")
            .render_derived()
        )
        for where, most in _each(self.sight, m.WorldRef, theirs, joins.MOST_HELD + 1):
            some = (
                select(m.WorldRef.id)
                .join(key, key.ref_id == m.WorldRef.id)
                .where(
                    key.tenant_id == self.sight.tenant_id,
                    key.rule == asked.c.rule,
                    key.value == asked.c.value,
                    where,
                )
                .limit(most)
                .lateral()
            )
            found = await db.execute(
                select(asked.c.rule, asked.c.value, some.c.id).join(some, literal(True))
            )
            for rule, value, ref_id in found.tuples():
                self._holders[rule, value].add(ref_id)
        return {ref_id for name in new for ref_id in self._holders[name]}

    async def _read_twice(self, db: AsyncSession, ids: Collection[uuid.UUID]) -> set[uuid.UUID]:
        """The same records, read by other connections of their place."""
        by_place: dict[tuple[str, str], list[uuid.UUID]] = defaultdict(list)
        for source_id, place in self.sight.places.items():
            by_place[place].append(source_id)
        found: set[uuid.UUID] = set()
        for sources in by_place.values():
            if len(sources) < 2:
                continue
            one, other = aliased(m.WorldRef), aliased(m.WorldRef)
            rows = await db.execute(
                select(one.id, other.id).where(
                    one_of(one.id, ids),
                    one_of(one.source_id, sources),
                    one_of(other.source_id, sources),
                    other.source_id != one.source_id,
                    other.entity == one.entity,
                    other.record_id == one.record_id,
                )
            )
            for a, b in rows.tuples():
                self._twins.add(pair_of(a, b))
                found.add(b)
        return found

    async def _told(self, db: AsyncSession, ids: Collection[uuid.UUID]) -> set[uuid.UUID]:
        """What was said of these. The others that somebody called the same."""
        names = [self._name(self.seen[id_]) for id_ in ids]
        parts = [[name[n] for name in names] for n in range(4)]
        asked = dict(zip(("systems", "places", "entities", "records"), parts, strict=True))
        found: set[uuid.UUID] = set()
        rows = await db.execute(_SAID, {"tenant": self.sight.tenant_id, **asked})
        for id_, *said, other in rows.tuples():
            self._said[id_] = said
            if other is not None:
                found.add(other)
        return found

    async def _related(
        self, db: AsyncSession, ids: Collection[uuid.UUID], theirs: Collection[uuid.UUID]
    ) -> set[uuid.UUID]:
        """The parents, daughters and firms of these."""
        self._family |= {id_: _Family() for id_ in ids}
        link = m.WorldLink
        up = await db.execute(
            select(link.from_ref_id, link.kind, link.to_ref_id).where(
                one_of(link.from_ref_id, ids), link.kind.in_(("belongs_to", "works_at"))
            )
        )
        near: set[uuid.UUID] = set()
        for id_, kind, to in up.tuples():
            family = self._family[id_]
            if kind == "belongs_to":
                family.parents.append(to)
            elif to is not None:
                family.firms.append(to)
            if to is not None:
                near.add(to)
        companies = [id_ for id_ in ids if self.seen[id_].kind == _COMPANY]
        asked = (
            func.unnest(literal(companies, ARRAY(m.WorldRef.id.type)))
            .table_valued("id")
            .render_derived()
        )
        daughter = m.WorldRef
        for where, most in _each(self.sight, daughter, theirs, MOST_ASKED):
            some = (
                select(daughter.id)
                .join(link, link.from_ref_id == daughter.id)
                .where(link.to_ref_id == asked.c.id, link.kind == "belongs_to")
                .where(daughter.kind == _COMPANY, where)
                .limit(most)
                .lateral()
            )
            down = await db.execute(select(asked.c.id, some.c.id).join(some, literal(True)))
            for id_, found in down.tuples():
                self._family[id_].daughters.append(found)
                near.add(found)
        return near

    # ------------------------------------------------------------------ judging

    def _name(self, ref: SeenRef) -> Name:
        return (*self.sight.places[ref.source_id], ref.entity, ref.record_id)

    def _carriers(self) -> dict[Key, list[Ref]]:
        """Of each key those that have it, as far as the asker may know."""
        found: dict[Key, list[Ref]] = {}
        for (rule, value), ids in self._holders.items():
            some = [self.seen[id_] for id_ in ids if id_ in self.seen]
            found[rule, value] = [self._ref(ref) for ref in some if ref.tells(rule)]
        return {key: some for key, some in found.items() if some}

    def _ref(self, ref: SeenRef) -> Ref:
        system, place, *_ = self._name(ref)
        family = self._family.get(ref.id, _Family())
        parents = [self.seen.get(id_) if id_ is not None else None for id_ in family.parents]
        firms = [self.seen[id_].name for id_ in family.firms if id_ in self.seen]
        daughters = [self.seen[id_] for id_ in family.daughters if id_ in self.seen]
        company = ref.kind == _COMPANY
        # One that is not here may be a company, and so may one that is hidden.
        main = not company or all(one is not None and one.kind != _COMPANY for one in parents)
        # Whose daughter it is, a bare one does not tell.
        top = not company or all(one.bare for one in daughters)
        return Ref(
            ref.id,
            system,
            place,
            (ref.entity, ref.record_id),
            ref.kind,
            None,
            ref.name,
            " ".join(firms),
            main,
            main and top,
        )

    def _judge(self) -> None:
        members = self.followed | self._family.keys()
        refs = {id_: self._ref(self.seen[id_]) for id_ in members}
        carriers = self._carriers()
        by_keys = alike(
            {
                key: [refs[ref.id] for ref in some if ref.id in refs]
                for key, some in carriers.items()
            },
            {key: _counted(some) for key, some in carriers.items()},
            {key: len(some) for key, some in carriers.items()},
        )
        # The newest first, as `joins` reads them.
        said = sorted(self._said.items(), key=lambda row: (row[1][0], row[0]), reverse=True)
        same, apart = corrected(refs, [[str(part) for part in row[1:]] for _, row in said])
        self.joins, groups = joins.things(refs, by_keys, same, apart)
        self.decided = {*same, *apart}
        sets = Sets(refs)
        for id_, group in groups.items():
            sets.unite(id_, group)
        for a, b in self._twins:
            if a in refs and b in refs:
                sets.unite(a, b)
        by_thing: dict[uuid.UUID, list[SeenRef]] = defaultdict(list)
        for id_ in refs:
            by_thing[sets.of(id_)].append(self.seen[id_])
        for some in by_thing.values():
            some.sort(key=lambda ref: (self.sight.systems[ref.source_id], ref.id))
            self._things |= {ref.id: some for ref in some}


def _counted(some: Iterable[Ref]) -> dict[str, int]:
    """On how many records of each place."""
    records: dict[str, set[tuple[str, str]]] = defaultdict(set)
    for ref in some:
        records[ref.place].add(ref.record)
    return {place: len(there) for place, there in records.items()}


def _each(
    sight: WorldSight, ref: type[m.WorldRef], theirs: Collection[uuid.UUID], most: int
) -> list[tuple[ColumnElement[bool], int | None]]:
    """What may be seen, at most so many, and apart from it what an own login adds."""
    ways: list[tuple[ColumnElement[bool], int | None]] = [(visible(sight, ref), most)]
    return [*ways, (one_of(ref.id, theirs), None)] if sight.own else ways


async def judged(
    db: AsyncSession, sight: WorldSight, refs: Iterable[SeenRef], *, by_domain: bool = False
) -> Judged:
    """What is one thing with each of `refs`. `by_domain`: also what only may be one,
    in `joins` with the certainty "likely"."""
    return await Judged(sight, refs, by_domain=by_domain).look(db)


__all__ = ["Judged", "judged"]

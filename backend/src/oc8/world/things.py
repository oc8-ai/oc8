"""What is one thing for the asker, and what may be.

Judged anew with every answer, by the rules of `world.joins`, over the records, keys,
links and corrections the asker may see: as if there were no others. What is stored
was judged over all records, and a hidden one that has the same mail address, or was
told apart from one of two, would split a visible thing and so tell of itself.
"""

from __future__ import annotations

import uuid
from collections import defaultdict
from collections.abc import Awaitable, Callable, Collection, Iterable, Sequence
from dataclasses import dataclass, field
from typing import Any, Final

from sqlalchemy import (
    ARRAY,
    ColumnElement,
    CompoundSelect,
    Select,
    Text,
    and_,
    case,
    exists,
    func,
    literal,
    not_,
    select,
    text,
    union_all,
)
from sqlalchemy.dialects.postgresql import array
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
    known,
    near,
    persons_named,
    visible,
)

_COMPANY: Final = "company"
#: What shares a key with something, and the family of these.
_LEAST_STEPS: Final = 2
#: The steps that takes with an own login: these, and one that confirms.
STEPS: Final = _LEAST_STEPS + 1

#: What else of some records an answer needs, to be confirmed with them.
Also = Callable[[AsyncSession, WorldSight, Collection[uuid.UUID]], Awaitable[Sequence[m.WorldRef]]]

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
    firms: list[uuid.UUID | None] = field(default_factory=list)
    daughters: list[uuid.UUID] = field(default_factory=list)


class Judged:
    """The visible surroundings of some references."""

    def __init__(
        self,
        sight: WorldSight,
        refs: Iterable[SeenRef],
        *,
        by_domain: bool,
        doubtful: Iterable[m.WorldRef] | None = None,
        also: Also | None = None,
    ) -> None:
        self.sight, self.by_domain, self._also = sight, by_domain, also
        #: Every visible reference that was met.
        self.seen = {ref.id: ref for ref in refs}
        #: The place of those asked about among them: the first matter most.
        self._places = {id_: n for n, id_ in enumerate(self.seen)}
        #: Those of which everything that may join them was looked at.
        self.followed: set[uuid.UUID] = set()
        self.joins: dict[Pair, Join] = {}
        #: The pairs people decided about, either way.
        self.decided: set[Pair] = set()
        #: Met, and whether they may be seen only `confirmed` can tell.
        self._open = {ref.id: ref for ref in doubtful or ()}
        self._doubts = doubtful is not None
        self._asked = {*self.seen, *self._open}
        #: Of once open ones everything but their keys was looked at.
        self._ahead: set[uuid.UUID] = set()
        #: What the systems named by a key of an open one.
        self._beside: dict[Key, set[uuid.UUID]] = {}
        self._holders: dict[Key, set[uuid.UUID]] = {}
        self._first: set[Key] = set()
        self._twins: set[Pair] = set()
        self._said: dict[uuid.UUID, Sequence[object]] = {}
        self._family: dict[uuid.UUID, _Family] = {}
        self._things: dict[uuid.UUID, list[SeenRef]] = {}

    def thing(self, ref_id: uuid.UUID) -> list[SeenRef]:
        """What is one thing with it, itself among them."""
        return self._things[ref_id]

    async def look(self, db: AsyncSession) -> Judged:
        """How many steps it takes hangs on what is visible alone; with an own login it
        is as many for nothing as for most."""
        # To be followed for more than a key: those asked about, twins, and what
        # somebody called the same.
        linked = set(self._asked)
        follow, relate = set(self.seen), set[uuid.UUID]()
        least = _LEAST_STEPS if self.sight.own else 0
        while follow or relate or least > 0:
            least -= 1
            self.followed |= follow
            new_keys = await self._new_keys(db, follow)
            if not self.followed - follow:
                self._first = new_keys
            twins, others = await self._read_twice(db, follow), await self._told(db, follow)
            above = await self._above(db, relate)
            linked |= twins | others
            found = twins | others | above
            theirs, asks = set[uuid.UUID](), False
            if self.sight.own:
                # What only a login shows, its systems name: a list with hidden ones in
                # it would tell of them by its length.
                for key in new_keys & self._beside.keys():
                    theirs |= self._beside[key]
                unasked = new_keys - self._beside.keys()
                asks = least >= 0 or bool(unasked or follow - self._ahead)
                asks = asks or any(self._leads_on(id_) for id_ in relate)
                # What else was found the last step asks about (`_settle`).
                companies = any(self.seen[id_].kind == _COMPANY for id_ in relate)
                if least >= 0 or unasked or companies:
                    theirs |= await self._near(db, unasked, relate, found - self._asked)
                theirs |= await persons_named(db, self.sight)
            found |= await self._keyed(db, new_keys, theirs)
            found |= await self._daughters(db, relate, theirs)
            await self._meet(db, found - self._asked)
            if asks and least <= 0:
                await self._settle(db)
            follow, relate = self._next(linked)
        self._judge()
        return self

    async def _near(
        self,
        db: AsyncSession,
        keys: Collection[Key],
        relate: Collection[uuid.UUID],
        found: Collection[uuid.UUID],
    ) -> set[uuid.UUID]:
        """What the systems name beside them, and `found` as far as they can say at once."""
        others = await db.scalars(select(m.WorldRef).where(one_of(m.WorldRef.id, found)))
        doubtful: set[Key] | None = None
        if self._doubts:
            waiting = self.sight.asking.waiting - self._holders.keys()
            doubtful = {key for key in waiting if self.by_domain or key[0] != "domain"}
        companies = [self.seen[id_] for id_ in relate if self.seen[id_].kind == _COMPANY]
        first = sorted(keys, key=lambda key: (self._place_of(key), key))
        near_ = await near(db, self.sight, first, companies, list(others), doubtful)
        if doubtful is not None:
            # Of no use where hidden ones took the place of others: these are asked again.
            self._beside = {} if near_.cut else dict.fromkeys(doubtful, near_.beside)
            self._doubts = False
        return near_.ids

    def _place_of(self, key: Key) -> int:
        end = len(self._places)
        return min((self._places.get(id_, end) for id_ in self._holders.get(key, ())), default=end)

    async def _meet(self, db: AsyncSession, new: Collection[uuid.UUID]) -> None:
        self._asked |= set(new)
        rows = await db.scalars(
            select(m.WorldRef).where(one_of(m.WorldRef.id, new), askable(self.sight))
        )
        seen, open_ = await known(db, self.sight, list(rows))
        self.seen |= {ref.id: ref for ref in seen}
        self._open |= {ref.id: ref for ref in open_}

    async def _settle(self, db: AsyncSession) -> None:
        """Ask the systems about the open ones, and at once about what else hangs on them:
        those that turn out visible take no further step for it. And about what the answer
        needs of all of them."""
        open_, self._open = self._open, {}
        ahead = {id_ for some in self._beside.values() for id_ in some}
        around = {*open_, *ahead}
        ahead |= await self._read_twice(db, around, look_only=True)
        ahead |= await self._told(db, around, look_only=True)
        ahead |= await self._above(db, around, look_only=True)
        rows = await db.scalars(
            select(m.WorldRef).where(one_of(m.WorldRef.id, ahead), askable(self.sight))
        )
        beside = {ref.id: ref for ref in rows}
        if self._also is not None:
            also = await self._also(db, self.sight, {*self.seen, *around})
            beside |= {ref.id: ref for ref in also}
        for_now = [ref for id_, ref in beside.items() if id_ not in open_]
        shown = await confirmed(db, self.sight, [*(beside | open_).values()], passing=for_now)
        self.seen |= {ref.id: ref for ref in shown if ref.id in open_}
        self._ahead |= around

    def _leads_on(self, id_: uuid.UUID) -> bool:
        """Whether only the systems can say more of its family. Not whether it has a firm:
        that may be a hidden one."""
        return self.seen[id_].kind == _COMPANY or id_ not in self._ahead

    def _next(self, linked: set[uuid.UUID]) -> tuple[set[uuid.UUID], set[uuid.UUID]]:
        """Whom to follow, and of whom the family tells more."""
        beside, relate = set(linked), set[uuid.UUID]()
        for key, some in self._carriers().items():
            once = max(_counted(some).values()) == 1
            if len(some) < 2 or len(some) > joins.MOST_HELD:
                continue
            ids = {ref.id for ref in some}
            # Else it joins nothing: see `joins.certainty`.
            if once and key[0] != "domain":
                beside |= ids
            if once or self.by_domain:
                relate |= ids
            # Of two that only something of the person's own makes a suggestion.
            if self.by_domain and self.sight.own and key in self._first:
                beside |= ids
        return (beside & self.seen.keys()) - self.followed, relate - self._family.keys()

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

    async def _read_twice(
        self, db: AsyncSession, ids: Collection[uuid.UUID], *, look_only: bool = False
    ) -> set[uuid.UUID]:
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
                if not look_only:
                    self._twins.add(pair_of(a, b))
                found.add(b)
        return found

    async def _told(
        self, db: AsyncSession, ids: Collection[uuid.UUID], *, look_only: bool = False
    ) -> set[uuid.UUID]:
        """What was said of these. The others that somebody called the same."""
        names = await self._names(db, ids)
        parts = [[name[n] for name in names] for n in range(4)]
        asked = dict(zip(("systems", "places", "entities", "records"), parts, strict=True))
        found: set[uuid.UUID] = set()
        rows = await db.execute(_SAID, {"tenant": self.sight.tenant_id, **asked})
        for id_, *said, other in rows.tuples():
            if not look_only:
                self._said[id_] = said
            if other is not None:
                found.add(other)
        return found

    async def _names(self, db: AsyncSession, ids: Collection[uuid.UUID]) -> list[Name]:
        ref = m.WorldRef
        rows = await db.execute(
            select(ref.source_id, ref.entity, ref.record_id).where(one_of(ref.id, ids))
        )
        return [(*self.sight.places[of], entity, id_) for of, entity, id_ in rows.tuples()]

    async def _above(
        self, db: AsyncSession, ids: Collection[uuid.UUID], *, look_only: bool = False
    ) -> set[uuid.UUID]:
        """The parents and firms of these."""
        if not look_only:
            self._family |= {id_: _Family() for id_ in ids}
        link = m.WorldLink
        up = await db.execute(
            select(link.from_ref_id, link.kind, link.to_ref_id).where(
                one_of(link.from_ref_id, ids), link.kind.in_(("belongs_to", "works_at"))
            )
        )
        found: set[uuid.UUID] = set()
        for id_, kind, to in up.tuples():
            if not look_only and kind == "belongs_to":
                self._family[id_].parents.append(to)
            elif not look_only:
                self._family[id_].firms.append(to)
            if to is not None:
                found.add(to)
        return found

    async def _daughters(
        self, db: AsyncSession, ids: Collection[uuid.UUID], theirs: Collection[uuid.UUID]
    ) -> set[uuid.UUID]:
        near_: set[uuid.UUID] = set()
        link, daughter = m.WorldLink, m.WorldRef
        companies = [id_ for id_ in ids if self.seen[id_].kind == _COMPANY]
        asked = (
            func.unnest(literal(companies, ARRAY(m.WorldRef.id.type)))
            .table_valued("id")
            .render_derived()
        )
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
                near_.add(found)
        return near_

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
        firms = [self.seen[id_].name for id_ in family.firms if id_ and id_ in self.seen]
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


async def maybe_alike(
    db: AsyncSession, sight: WorldSight
) -> list[tuple[uuid.UUID, str, uuid.UUID]]:
    """The stored suggestions between two that releases show, with the name of the first.
    Left out are those where nothing else that may be seen has to do with either, and by
    what the two have in common they are sure to be the same: a hidden record made them a
    suggestion. There may be thousands of these, and `judged` takes long for so many."""
    join, a, b = m.WorldJoin, aliased(m.WorldRef), aliased(m.WorldRef)
    family = _in_a_family(sight).cte("family").prefix_with("MATERIALIZED")
    # Of a list with a NULL in it nobody is known not to be in it.
    related = select(family.c.id).where(family.c.id.is_not(None))
    said = select(_said_of(sight).cte("said").prefix_with("MATERIALIZED").c.id)
    alone = and_(
        join.rule != "domain",
        a.source_id != b.source_id,
        a.kind == b.kind,
        not_(_others_have_a_key_of(sight, a, b)),
        *(not_(ref.id.in_(some)) for some in (said, related) for ref in (a, b)),
    )
    key, same = aliased(m.WorldKey), aliased(m.WorldKey)
    value = (
        select(key.value)
        .join(same, and_(same.rule == key.rule, same.value == key.value))
        .where(key.ref_id == a.id, same.ref_id == b.id, key.rule == join.rule)
        .limit(1)
        .scalar_subquery()
    )
    asked = [
        *(a.id, a.name, _firms_of(sight, a), b.id, b.name, _firms_of(sight, b)),
        *(a.kind, a.source_id, b.source_id, join.rule),
    ]
    rows = await db.execute(
        select(*asked, case((alone, value)))
        .select_from(join)
        .join(a, a.id == join.ref_a_id)
        .join(b, b.id == join.ref_b_id)
        .where(join.tenant_id == sight.tenant_id, join.certainty == "likely")
        .where(visible(sight, a), visible(sight, b))
    )
    found = []
    for id_, name, firms, other, other_name, other_firms, kind, here, there, rule, shared in rows:
        if shared is not None:
            sides = ((id_, here, name, firms), (other, there, other_name, other_firms))
            one, two = (
                Ref(ref_id, *sight.places[of], ("", ""), kind, None, title, at or "", True, True)
                for ref_id, of, title, at in sides
            )
            if joins.certainty(rule, shared, one, two, once=True) == "sure":
                continue
        found.append((id_, name, other))
    return found


def _others_have_a_key_of(sight: WorldSight, *refs: Any) -> ColumnElement[bool]:
    """Another visible record has a key of one of these. A web address makes nothing sure."""
    own, same, holder = aliased(m.WorldKey), aliased(m.WorldKey), aliased(m.WorldRef)
    return exists().where(
        own.ref_id.in_([ref.id for ref in refs]),
        own.rule != "domain",
        same.tenant_id == sight.tenant_id,
        same.rule == own.rule,
        same.value == own.value,
        same.ref_id.not_in([ref.id for ref in refs]),
        holder.id == same.ref_id,
        visible(sight, holder),
    )


def _said_of(sight: WorldSight) -> CompoundSelect[Any]:
    """The records somebody said something of. All at once: these are few, the pairs many."""
    said, source, ref = m.WorldCorrection, aliased(m.WorldSource), aliased(m.WorldRef)
    sides = (
        (said.a_system_key, said.a_target, said.a_entity, said.a_record_id),
        (said.b_system_key, said.b_target, said.b_entity, said.b_record_id),
    )
    return union_all(
        *(
            select(ref.id)
            .select_from(said)
            .join(source, and_(source.system_key == system, source.target == target))
            .join(
                ref,
                and_(ref.source_id == source.id, ref.entity == entity, ref.record_id == record_id),
            )
            .where(said.tenant_id == sight.tenant_id)
            for system, target, entity, record_id in sides
        )
    )


def _in_a_family(sight: WorldSight) -> Select[Any]:
    """The companies that have a parent, visible or not, or a visible daughter: with a
    hidden one there would be more to judge. All at once too: a company may have thousands
    of orders, which belong to it as a daughter does."""
    link, daughter = m.WorldLink, aliased(m.WorldRef)
    parent = case((visible(sight, daughter), link.to_ref_id))
    return (
        select(func.unnest(array([link.from_ref_id, parent])).label("id"))
        .join(daughter, daughter.id == link.from_ref_id)
        .where(link.tenant_id == sight.tenant_id, link.kind == "belongs_to")
        .where(daughter.kind == _COMPANY)
    )


def _firms_of(sight: WorldSight, ref: Any) -> ColumnElement[str | None]:
    """The names of those a person works at, as far as visible."""
    link, firm = aliased(m.WorldLink), aliased(m.WorldRef)
    return case(
        (
            ref.kind != _COMPANY,
            select(func.string_agg(firm.name, " "))
            .where(link.from_ref_id == ref.id, link.kind == "works_at")
            .where(firm.id == link.to_ref_id, visible(sight, firm))
            .scalar_subquery(),
        )
    )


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
    db: AsyncSession,
    sight: WorldSight,
    refs: Iterable[SeenRef],
    *,
    by_domain: bool = False,
    doubtful: Iterable[m.WorldRef] | None = None,
    also: Also | None = None,
) -> Judged:
    """What is one thing with each of `refs`. `by_domain`: also what only may be one,
    in `joins` with the certainty "likely". `doubtful`: more of them, of which only
    `confirmed` can tell; those that may be seen are in `seen` afterwards. `also`: what
    else to ask about with the last step, so that `known` has it."""
    around = Judged(sight, refs, by_domain=by_domain, doubtful=doubtful, also=also)
    return await around.look(db)


__all__ = ["STEPS", "Judged", "judged", "maybe_alike"]

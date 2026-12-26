"""What the map answers: the only way to its records, for people, agents and the
app.

Everything here is made of references the asker may see (`world.sight`): numbers,
order, names, "there are more". A thing is judged over the visible references alone
(`world.things`) and seen from one of them, so two people may see two things of one
customer. The stored group and whatever leads to something hidden are left out without
a trace, and an unknown id is answered as a hidden one is.

A stored reference comes into no answer: every card is made of a `SeenRef`, which has
only what the asker may see of it.
"""

from __future__ import annotations

import datetime as dt
import uuid
from collections import defaultdict
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Final, Literal, cast

from sqlalchemy import (
    ColumnElement,
    Integer,
    Select,
    and_,
    case,
    exists,
    false,
    func,
    literal,
    not_,
    or_,
    select,
    true,
    tuple_,
    union_all,
)
from sqlalchemy import (
    text as text_,
)
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from oc8 import models as m
from oc8.data_rights.touched import entries_of, holds_only
from oc8.db.lists import one_of
from oc8.ids import uuid_or_none
from oc8.world import joins
from oc8.world.contract import WITHIN_A_THING, LinkKind
from oc8.world.keys import RULES, normalise
from oc8.world.sight import (
    MOST_ASKED,
    SeenRef,
    WorldSight,
    askable,
    confirmed,
    naming,
    newest,
    persons_named,
    released,
    searched,
    visible,
    with_keys,
)
from oc8.world.sync import INTERVAL
from oc8.world.things import judged

#: The most a search answers with.
MOST_FOUND: Final = 50
#: Of a thing, the most linked records of one kind, and events.
MOST_LINKED: Final = 20
MOST_EVENTS: Final = 50
MOST_CHANGES: Final = 100
MOST_SUGGESTED: Final = 50
#: The longest connection looked for, in links.
MOST_STEPS: Final = 3
#: The most neighbours looked at from one step of a connection.
_MOST_NEXT: Final = 5000
#: The most of each kind that an own login adds to them.
_MOST_NEXT_ASKED: Final = 1000
#: Visible records that are few, and how many events are gone back over for many.
_FEW: Final = 2000
_BACK: Final = (1000, 4000, 16000)
#: What an agent did, and what the source tells of the same. Nothing else: that an
#: order was cancelled is not what an agent's change of it says.
_TELLS: Final = {"agent_changed": "status_changed", "agent_created": "created"}
_FROM_SOURCE: Final = "source:"


#: What an answer was made from, as a run is marked that read it in the systems
#: (`data_rights.touched`): the areas, and `<system>:member:<id>` where the asker's own
#: login decided. For whoever puts it into words; no endpoint sends it.
Marks = frozenset[str]


@dataclass(frozen=True)
class Card:
    """One record, as a line of a list has it."""

    ref_id: uuid.UUID
    system: str
    kind: str
    name: str
    status: str | None
    is_open: bool | None
    archived: bool
    due_on: dt.date | None
    changed_at: dt.datetime


@dataclass(frozen=True)
class Record(Card):
    facts: Mapping[str, Any]
    created_at: dt.datetime | None


@dataclass(frozen=True)
class Link:
    kind: LinkKind
    #: Whether the thing names the record, or the record the thing.
    outward: bool
    record: Card


@dataclass(frozen=True)
class Line:
    """Something that happened to a record: in its system, or (`by_agent`) with an
    agent's work, a decision about it included. `agent` and `person` are names, None
    where there is none the asker may know."""

    record: Card
    what: str
    at: dt.datetime
    by_agent: bool
    agent: str | None = None
    person: str | None = None
    reason: str | None = None
    #: What came of a decision. None: nobody can tell, which the text says too.
    outcome: str | None = None
    field: str | None = None
    old: Any = None
    new: Any = None


@dataclass(frozen=True)
class Correction:
    """What somebody said of a record of the thing and another one; it can be taken
    back (`joins.withdraw`), as both are on the map."""

    ref_id: uuid.UUID
    other: Card
    verdict: Literal["same", "different"]


@dataclass(frozen=True)
class Thing:
    #: The reference it is seen from, which is its address.
    ref_id: uuid.UUID
    kind: str
    name: str
    roles: list[str]
    records: list[Record]
    links: list[Link]
    #: The kinds of record of which there are more than `links` has.
    more_of: list[str]
    history: list[Line]
    more_history: bool
    corrections: list[Correction]
    silent: list[str]
    by_own_login: bool
    made_from: Marks


@dataclass(frozen=True)
class Hit:
    """A thing found, by the record that fits best."""

    record: Card
    #: All systems it is in, as far as visible.
    systems: list[str]


@dataclass(frozen=True)
class Found:
    hits: list[Hit]
    more: bool
    silent: list[str]
    by_own_login: bool
    made_from: Marks


@dataclass(frozen=True)
class Changes:
    lines: list[Line]
    more: bool
    silent: list[str]
    by_own_login: bool
    made_from: Marks


@dataclass(frozen=True)
class Step:
    """A thing on the way, by the record the way comes to. `link` leads to it from
    the one before; the first has none."""

    record: Card
    link: LinkKind | None = None
    outward: bool | None = None


@dataclass(frozen=True)
class Way:
    steps: list[Step]
    by_own_login: bool
    made_from: Marks


#: Why two may be the same: a key they have in common, or a person's word.
Reason = Literal["vat", "mail", "domain", "person"]


@dataclass(frozen=True)
class Suggestion:
    """Two records that may be the same thing, and by what: never its value."""

    a: Card
    b: Card
    reason: Reason


@dataclass(frozen=True)
class Suggested:
    pairs: list[Suggestion]
    silent: list[str]
    by_own_login: bool
    made_from: Marks


# --------------------------------------------------------------------- searching


async def search(
    db: AsyncSession,
    sight: WorldSight,
    text: str,
    *,
    kinds: Collection[str] = (),
    limit: int = MOST_FOUND,
) -> Found:
    """Things by their name, a part of it, or a mail address, VAT id or web address
    they have. What only the person's own login shows, its systems search for: a list of
    the map with hidden ones in it would count them by what is missing."""
    limit = max(1, min(limit, MOST_FOUND))
    wanted = text.strip().lower()
    ref = m.WorldRef
    if wanted:
        fits, by_name, keys = _fits(sight, wanted)
    else:
        fits, by_name, keys = false(), literal(None, Integer), []
    if kinds:
        fits = and_(fits, one_of(ref.kind, kinds))
    has = _has_one(sight, keys) if keys else false()
    first = case((has, 0), else_=by_name)
    ranked = (
        select(ref, by_name.label("by_name"), has.label("has"))
        .where(fits)
        .order_by(first, ref.archived, func.lower(ref.name), ref.id)
    )
    rows = list(
        (await db.execute(ranked.where(visible(sight, looked_up=False)).limit(MOST_ASKED))).tuples()
    )
    beside = False
    if sight.own:
        # As it is written there, which may be as it was asked for.
        written = [(rule, sorted({value, wanted})) for rule, value in keys]
        theirs, beside = await searched(db, sight, wanted.split(), written, kinds)
        theirs |= await persons_named(db, sight)
        rows += (await db.execute(ranked.where(one_of(ref.id, theirs)))).tuples()
    fit = {one.id: (name, key) for one, name, key in rows}
    found: dict[uuid.UUID, tuple[Any, SeenRef]] = {}
    for one in await confirmed(db, sight, [one for one, _, _ in rows]):
        name, key = fit[one.id]
        # That it has the address or number is told by a field of it.
        known = key and all(one.tells(rule) for rule, _ in keys)
        if (rank := 0 if known else name) is not None:
            found[one.id] = (rank, one.archived, one.name.lower(), one.id), one
    best = [one for _, one in sorted(found.values(), key=_first)]
    hits, made_from = await _hits(db, sight, best, limit)
    more = beside or len(hits) > limit
    return Found(hits[:limit], more, sorted(sight.silent), sight.by_own_login, made_from)


def _first(row: tuple[Any, SeenRef]) -> Any:
    return row[0]


async def _hits(
    db: AsyncSession, sight: WorldSight, seen: Sequence[SeenRef], limit: int
) -> tuple[list[Hit], Marks]:
    """`seen` as things, each by the first of its records, and what the first `limit`
    were made from."""
    around = await judged(db, sight, seen)
    hits: list[Hit] = []
    made_from: list[SeenRef] = []
    told: set[uuid.UUID] = set()
    for one in seen:
        if one.id in told:
            continue
        thing = around.thing(one.id)
        told |= {ref.id for ref in thing}
        made_from += thing if len(hits) < limit else ()
        hits.append(Hit(_card(sight, one), sorted({_system(sight, ref) for ref in thing})))
    return hits, _marks(sight, made_from)


def _marks(sight: WorldSight, refs: Iterable[SeenRef]) -> Marks:
    """Where an own login may decide it is in every answer, also in that there is
    nothing."""
    return sight.own_marks | {ref.mark for ref in refs}


def _fits(
    sight: WorldSight, wanted: str
) -> tuple[ColumnElement[bool], ColumnElement[int | None], list[tuple[str, str]]]:
    """Whether the queried reference is meant, how well its name fits (less is better,
    NULL: not at all), and the keys that what is `wanted` may be."""
    ref = m.WorldRef
    name = func.lower(ref.name)
    # An address is one person's, not everybody's at its domain.
    rules = [rule for rule in RULES if rule != "domain" or "@" not in wanted]
    keys = [(rule, value) for rule in rules if (value := normalise(rule, wanted)) is not None]
    by_name = and_(*(name.contains(word, autoescape=True) for word in wanted.split()))
    rank = case(
        (name == wanted, 0),
        (name.startswith(wanted, autoescape=True), 1),
        (name.contains(f" {wanted}", autoescape=True), 2),
        (by_name, 3),
    )
    return or_(by_name, _has_one(sight, keys)) if keys else by_name, rank, keys


def _has_one(sight: WorldSight, keys: Sequence[tuple[str, str]]) -> ColumnElement[bool]:
    key = m.WorldKey
    return m.WorldRef.id.in_(
        select(key.ref_id).where(
            key.tenant_id == sight.tenant_id, tuple_(key.rule, key.value).in_(keys)
        )
    )


# ----------------------------------------------------------------- what a record is


def _system(sight: WorldSight, ref: SeenRef) -> str:
    return sight.systems[ref.source_id]


def _record_of(sight: WorldSight, ref: m.WorldRef | SeenRef) -> tuple[tuple[str, str], str, str]:
    """Which record it is, whichever connection read it."""
    return sight.places[ref.source_id], ref.entity, ref.record_id


def _fields(sight: WorldSight, ref: SeenRef) -> dict[str, Any]:
    return {
        "ref_id": ref.id,
        "system": _system(sight, ref),
        "kind": ref.kind,
        "name": ref.name,
        "status": ref.status,
        "is_open": ref.is_open,
        "archived": ref.archived,
        "due_on": ref.due_on,
        "changed_at": ref.changed_there,
    }


def _card(sight: WorldSight, ref: SeenRef) -> Card:
    return Card(**_fields(sight, ref))


# ----------------------------------------------------------------- looking at a thing


async def visible_refs(
    db: AsyncSession, sight: WorldSight, ref_ids: Collection[uuid.UUID]
) -> dict[uuid.UUID, SeenRef]:
    """Those of `ref_ids` the asker may see. A hidden one takes the same way as one
    that is not there."""
    rows = await db.scalars(
        select(m.WorldRef).where(one_of(m.WorldRef.id, ref_ids), askable(sight))
    )
    seen = await confirmed(db, sight, list(rows))
    return {ref.id: ref for ref in seen}


async def view(db: AsyncSession, sight: WorldSight, ref_id: uuid.UUID) -> Thing | None:
    """The thing the reference is of. None: it is not there, or hidden."""
    ref = (await visible_refs(db, sight, [ref_id])).get(ref_id)
    if ref is None:
        return None
    records = (await judged(db, sight, [ref])).thing(ref.id)
    records = [ref, *(one for one in records if one.id != ref.id)]
    linked, more_of, roles, behind = await _linked(db, sight, records)
    about = {one.id: one for one in [*records, *(other for _, _, other in linked)]}
    of_these = and_(one_of(m.WorldRef.id, about), _told_of(about.values()))
    history, more_history, read = await _lines(db, sight, of_these, about, limit=MOST_EVENTS)
    corrections, others = await _corrections(db, sight, records)
    return Thing(
        ref_id=ref.id,
        kind=ref.kind,
        name=ref.name,
        roles=roles,
        records=[
            Record(**_fields(sight, one), facts=one.facts, created_at=one.created_there)
            for one in records
        ],
        links=[Link(kind, outward, _card(sight, other)) for kind, outward, other in linked],
        more_of=more_of,
        history=history,
        more_history=more_history,
        corrections=corrections,
        silent=sorted(sight.silent),
        by_own_login=sight.by_own_login,
        made_from=_marks(sight, [*records, *others]) | behind | read,
    )


_Linked = tuple[LinkKind, bool, SeenRef]


async def _linked(
    db: AsyncSession, sight: WorldSight, records: Sequence[SeenRef]
) -> tuple[list[_Linked], list[str], list[str], Marks]:
    """The visible records linked to those of a thing, open and new ones first; the
    kinds of which there are more; and what the thing is to them, a customer or a
    supplier: an invoice nobody may see makes nobody one. Last what all that was made
    from."""
    link, ref = m.WorldLink, m.WorldRef
    ids = {one.id for one in records}
    telling = {one.id for one in records if not one.bare}

    def ends(outward: bool, *where: ColumnElement[bool]) -> Select[Any]:
        both: tuple[Any, Any] = (link.from_ref_id, link.to_ref_id)
        near, far = both if outward else both[::-1]
        found = select(link.kind.label("link"), literal(outward).label("outward"), ref.id)
        within = one_of(near, telling if outward else ids), not_(one_of(far, ids))
        return (
            found.add_columns(ref.kind, ref.is_open, ref.changed_there)
            .join(ref, ref.id == far)
            .where(*within, *where)
        )

    first = ("is_open", "changed_there", "id", "link", "outward")

    async def of(
        out: ColumnElement[bool], back: ColumnElement[bool], per_kind: int | None
    ) -> list[tuple[LinkKind, bool, m.WorldRef]]:
        rows = union_all(ends(True, out), ends(False, back)).subquery()
        found = select(rows)
        if per_kind is not None:
            is_open, changed, *rest = (rows.c[name] for name in first)
            order = (is_open.desc().nulls_last(), changed.desc(), *rest)
            nth = func.row_number().over(partition_by=rows.c.kind, order_by=order)
            numbered = select(rows, nth.label("nth")).subquery()
            found = select(numbered).where(numbered.c.nth <= per_kind)
        some = found.subquery()
        return [
            cast(Any, tuple(row))
            for row in await db.execute(
                select(some.c.link, some.c.outward, ref).join(ref, ref.id == some.c.id)
            )
        ]

    # One record may be linked in several ways, and read by two connections.
    rows = await of(visible(sight), visible(sight), 3 * (MOST_LINKED + 1))
    if sight.own:
        # What a record names itself is little. Of the many that name it the systems
        # know which are the person's.
        theirs = await naming(db, sight, records) | await persons_named(db, sight)
        rows += await of(true(), one_of(ref.id, theirs), None)
    there = {one.id: one for one in await confirmed(db, sight, [other for _, _, other in rows])}
    # Which record it names, a bare one does not tell.
    links = [
        (kind, outward, there[other.id])
        for kind, outward, other in rows
        if other.id in there and (outward or not there[other.id].bare)
    ]
    roles = {
        role
        for kind, outward, one in links
        if not outward and kind not in WITHIN_A_THING
        for role in one.roles
    }
    behind = {one.mark for _, _, one in links}
    named = select(func.unnest(ref.roles), ref.entry).join(link, link.from_ref_id == ref.id)
    named = named.where(
        one_of(link.to_ref_id, ids), link.kind.not_in(WITHIN_A_THING), visible(sight)
    )
    for role, entry in (await db.execute(named.distinct())).tuples():
        roles.add(role)
        behind.add(entry)
    links.sort(
        key=lambda row: (row[2].kind, not row[2].is_open, -_time(row[2]), row[2].id, *row[:2])
    )
    kept: list[_Linked] = []
    more: set[str] = set()
    told: set[Any] = set()
    count: dict[str, int] = defaultdict(int)
    for kind, outward, one in links:
        if (name := _record_of(sight, one)) in told:
            continue
        told.add(name)
        if count[one.kind] == MOST_LINKED:
            more.add(one.kind)
            continue
        count[one.kind] += 1
        kept.append((kind, outward, one))
    return kept, sorted(more), sorted(roles), frozenset(behind)


def _time(ref: SeenRef) -> float:
    return ref.changed_there.timestamp()


async def _corrections(
    db: AsyncSession, sight: WorldSight, records: Sequence[SeenRef]
) -> tuple[list[Correction], list[SeenRef]]:
    """What was said of the thing's records, and the other sides. Of one whose other side
    is hidden, or no longer on the map, nothing."""
    said, ref, source = m.WorldCorrection, m.WorldRef, m.WorldSource
    here = {(*sight.places[one.source_id], one.entity, one.record_id): one for one in records}
    a = (said.a_system_key, said.a_target, said.a_entity, said.a_record_id)
    b = (said.b_system_key, said.b_target, said.b_entity, said.b_record_id)
    found: dict[tuple[Any, ...], tuple[SeenRef, str]] = {}
    for mine, theirs in ((a, b), (b, a)):
        rows = await db.execute(
            select(*mine, *theirs, said.verdict)
            .where(said.tenant_id == sight.tenant_id, tuple_(*mine).in_(list(here)))
            .order_by(said.id)
        )
        for row in rows:
            other = tuple(row[4:8])
            # Within the thing both sides find it.
            if (*other, *row[:4]) not in found:
                found[(*row[:4], *other)] = here[tuple(row[:4])], row[8]
    # Also with nothing found: one more statement would tell of a hidden side.
    names = {name[4:] for name in found}
    others = await db.scalars(
        select(ref)
        .join(source, source.id == ref.source_id)
        .where(
            tuple_(source.system_key, source.target, ref.entity, ref.record_id).in_(names),
            askable(sight),
        )
        .order_by(ref.id)
    )
    seen = await confirmed(db, sight, list(others))
    there: dict[tuple[Any, ...], SeenRef] = {}
    for one in seen:
        there.setdefault((*sight.places[one.source_id], one.entity, one.record_id), one)
    said_of = [
        Correction(mine.id, _card(sight, there[name[4:]]), cast(Any, verdict))
        for name, (mine, verdict) in found.items()
        if name[4:] in there
    ]
    return said_of, list(there.values())


# ---------------------------------------------------------------- what happened


async def changes(
    db: AsyncSession,
    sight: WorldSight,
    since: dt.datetime,
    *,
    kinds: Collection[str] = (),
    limit: int = MOST_CHANGES,
) -> Changes:
    """What happened after `since`, the newest first. `kinds`: of records."""
    limit = max(1, min(limit, MOST_CHANGES))
    ref = m.WorldRef
    of_kind = one_of(ref.kind, kinds) if kinds else true()
    about: dict[uuid.UUID, SeenRef] = {}
    beside = False
    if sight.own:
        theirs, beside = await newest(db, sight, since, kinds)
        theirs |= await persons_named(db, sight)
        rows = await db.scalars(select(ref).where(one_of(ref.id, theirs), of_kind))
        about = {one.id: one for one in await confirmed(db, sight, list(rows))}
    ways = [and_(one_of(ref.id, about), _told_of(about.values()))] if about else []
    free = and_(visible(sight, looked_up=False), of_kind)
    # Few are looked up one by one: among all the events there is little of them.
    few = list(await db.scalars(select(ref.id).where(free).limit(_FEW + 1)))
    many = len(few) > _FEW
    if few:
        ways.append(free if many else one_of(ref.id, few))
    lines: list[Line] = []
    more, read = False, frozenset[str]()
    if ways:
        lines, more, read = await _lines(
            db, sight, or_(*ways), about, limit=limit, since=since, free=free if many else None
        )
    made_from = sight.own_marks | read
    return Changes(lines, more or beside, sorted(sight.silent), sight.by_own_login, made_from)


#: Where an event is among all, by time.
_At = tuple[dt.datetime, uuid.UUID]
_Happened = tuple[m.WorldEvent, m.WorldRef]


async def _lines(
    db: AsyncSession,
    sight: WorldSight,
    about: ColumnElement[bool],
    known: Mapping[uuid.UUID, SeenRef],
    *,
    limit: int,
    since: dt.datetime | None = None,
    free: ColumnElement[bool] | None = None,
) -> tuple[list[Line], bool, Marks]:
    """The newest events of the references `about` holds for, all of them visible,
    whether there are more, and what they are made from. `known`: some of these as they
    may be shown. Of an agent's work only what its run had read nothing beside. One
    change is one line (`_told_twice`). `free`: many references that may be seen,
    `known` beside them; see `_newest`."""
    event, ref = m.WorldEvent, m.WorldRef
    base = (
        select(event, ref)
        .join(ref, ref.id == event.ref_id)
        .where(event.tenant_id == sight.tenant_id, about)
        .where(_may_read(sight))
    )
    if since is not None:
        base = base.where(event.happened_at > since)
    kept: list[_Happened] = []
    told: set[Any] = set()
    beyond: _At | None = None
    size, left = 2 * limit + 1, list(_BACK) if free is not None else []
    while len(kept) <= limit:
        page, end = base, None
        if beyond is not None:
            page = page.where(tuple_(event.happened_at, event.id) < beyond)
        if left and free is not None:
            of_these = or_(free, one_of(ref.id, known))
            some, end = await _newest(db, sight, of_these, since, beyond, left[0])
            page = page.where(one_of(event.id, {id_ for id_, _ in some}))
            page = page.where(one_of(ref.id, {ref_id for _, ref_id in some}))
        ordered = page.order_by(event.happened_at.desc(), event.id.desc()).limit(size)
        rows = list((await db.execute(ordered)).tuples())
        twice = await _told_twice(db, sight, base, rows)
        for happened, one in rows:
            # The same record read by two connections has everything twice.
            name = _record_of(sight, one), happened.origin.replace(str(one.source_id), "")
            if happened.id not in twice and name not in told:
                told.add(name)
                kept.append((happened, one))
        if len(rows) == size:
            beyond = (rows[-1][0].happened_at, rows[-1][0].id)
            continue
        if not left or end is None:
            break
        left.pop(0)
        beyond = end
    names = await _names(db, sight, [happened for happened, _ in kept[:limit]])
    seen = {**await released(db, sight, [one for _, one in kept[:limit]]), **known}
    lines: list[Line] = []
    made_from: set[str] = set()
    for happened, one in kept[:limit]:
        lines.append(_line(sight, names, happened, seen[one.id]))
        made_from |= {seen[one.id].mark, *entries_of(happened.data_rights)}
    return lines, len(kept) > limit, frozenset(made_from)


async def _newest(
    db: AsyncSession,
    sight: WorldSight,
    of: ColumnElement[bool],
    since: dt.datetime | None,
    beyond: _At | None,
    many: int,
) -> tuple[list[tuple[uuid.UUID, uuid.UUID]], _At | None]:
    """Of the newest `many` events of all those of references `of` holds for, each with
    its reference, and where to go on (None: there are no more). Step by step, each by
    an index: as one question the database sorts all there are, or joins them for
    minutes, while it does not know the tables yet, as right after a fill."""
    event, ref = m.WorldEvent, m.WorldRef
    some = select(event.id, event.ref_id, event.happened_at).where(
        event.tenant_id == sight.tenant_id
    )
    if since is not None:
        some = some.where(event.happened_at > since)
    if beyond is not None:
        some = some.where(tuple_(event.happened_at, event.id) < beyond)
    ordered = some.order_by(event.happened_at.desc(), event.id.desc()).limit(many)
    # The index has them in this order already, whatever the database takes them for.
    await db.execute(text_("SET LOCAL enable_sort = off"))
    rows = list((await db.execute(ordered)).tuples())
    await db.execute(text_("SET LOCAL enable_sort TO DEFAULT"))
    those = {ref_id for _, ref_id, _ in rows}
    seen = set(await db.scalars(select(ref.id).where(one_of(ref.id, those), of)))
    end = (rows[-1][2], rows[-1][0]) if len(rows) == many else None
    return [(id_, ref_id) for id_, ref_id, _ in rows if ref_id in seen], end


def _may_read(sight: WorldSight) -> ColumnElement[bool]:
    """The queried event holds nothing the asker may not see. That most have no mark is
    said for the sake of the plan: the database takes the other test for a rare one."""
    marks = m.WorldEvent.data_rights.expression
    return or_(marks.is_(None), holds_only(marks, sight.marks))


async def _told_twice(
    db: AsyncSession,
    sight: WorldSight,
    base: Select[tuple[m.WorldEvent, m.WorldRef]],
    rows: Sequence[_Happened],
) -> set[uuid.UUID]:
    """Of the source's events those an agent's own event tells of (`_TELLS`): each
    change of an agent and the nearest one of the source to the same record, whichever
    connection read it, within the interval it is read in. An agent's event has only the
    record and the time: in doubt both are told. One the asker may not see is not in
    `base`: the source's line stays, and nothing tells that an agent was there."""
    event, ref = m.WorldEvent, m.WorldRef
    from_source = event.origin.startswith(_FROM_SOURCE)
    own = [
        (happened, one)
        for happened, one in rows
        if happened.origin.startswith(_FROM_SOURCE) and happened.what in _TELLS.values()
    ]
    if not own:
        return set()

    def of(some: Sequence[_Happened]) -> ColumnElement[bool]:
        return one_of(ref.record_id, {one.record_id for _, one in some})

    times = [happened.happened_at for happened, _ in own]
    # Two intervals: a change just outside the first may belong to another one there.
    window = event.happened_at.between(min(times) - 2 * INTERVAL, max(times) + 2 * INTERVAL)
    by_agent = event.what.in_(_TELLS)
    agents = list((await db.execute(base.where(of(own), window, by_agent))).tuples())
    if not agents:
        return set()
    first = min(happened.happened_at for happened, _ in agents) - INTERVAL
    last = max(happened.happened_at for happened, _ in agents) + INTERVAL
    theirs = from_source, event.happened_at.between(first, last)
    sources = await db.execute(
        base.where(of(agents), *theirs, event.what.in_(set(_TELLS.values())))
    )
    # What the source changed at one time is one change, whoever read it.
    writes: dict[Any, dict[dt.datetime, set[uuid.UUID]]] = defaultdict(dict)
    for happened, one in sources.tuples():
        there = writes[_record_of(sight, one), happened.what]
        there.setdefault(happened.happened_at, set()).add(happened.id)
    twice: set[uuid.UUID] = set()
    for happened, one in sorted(agents, key=lambda row: (row[0].happened_at, row[0].id)):
        left = writes[_record_of(sight, one), _TELLS[happened.what]]
        nearest = min(left, key=lambda at: abs(at - happened.happened_at), default=None)
        if nearest is not None and abs(nearest - happened.happened_at) <= INTERVAL:
            twice |= left.pop(nearest)
    return twice


async def _names(
    db: AsyncSession, sight: WorldSight, events: Iterable[m.WorldEvent]
) -> dict[uuid.UUID, str]:
    """The names of the people and agents in the events, by id, as far as the asker
    may know them: a colleague's always, an agent's where they may look."""
    if not sight.inside:
        return {}
    people = {event.member_id for event in events if event.member_id is not None}
    agents = {id_ for event in events if (id_ := uuid_or_none(event.params.get("agent_id")))}
    names: dict[uuid.UUID, str] = {}
    member, agent = m.OrgMember, m.Agent
    if people:
        rows = await db.execute(
            select(member.id, member.display_name).where(
                one_of(member.id, people), member.deleted_at.is_(None)
            )
        )
        names |= {id_: name for id_, name in rows.tuples() if name}
    if agents:
        named = await db.execute(
            select(agent.id, agent.name, agent.department_id).where(one_of(agent.id, agents))
        )
        names |= {id_: name for id_, name, of in named.tuples() if sight.names_agents_of(of)}
    return names


def _told_of(about: Collection[SeenRef]) -> ColumnElement[bool]:
    """Not what is in fields the login may not read: of a bare record that is all its
    system tells, and only what was done in oc8 is left."""
    event = m.WorldEvent
    bare = [ref.id for ref in about if ref.bare]
    told = [not_(and_(one_of(event.ref_id, bare), event.origin.startswith(_FROM_SOURCE)))]
    lacking: dict[frozenset[str], list[uuid.UUID]] = defaultdict(list)
    for ref in about:
        lacking[ref.lacks].append(ref.id)
    for lacks, ids in lacking.items():
        if lacks:
            field_ = func.coalesce(event.params["field"].astext, "")
            told.append(not_(and_(one_of(event.ref_id, ids), one_of(field_, sorted(lacks)))))
    return and_(*told)


def _line(
    sight: WorldSight, names: Mapping[uuid.UUID, str], happened: m.WorldEvent, ref: SeenRef
) -> Line:
    """Only what the text needs: no id of a run, a task or an approval."""
    said = happened.params
    by_agent = not happened.origin.startswith(_FROM_SOURCE)
    agent_id = uuid_or_none(said.get("agent_id"))
    return Line(
        record=_card(sight, ref),
        what=happened.what,
        at=happened.happened_at,
        by_agent=by_agent,
        agent=names.get(agent_id) if agent_id is not None else None,
        person=names.get(happened.member_id) if happened.member_id is not None else None,
        # Somebody of the organisation wrote it for the organisation.
        reason=said.get("reason") if sight.inside else None,
        outcome=said.get("outcome"),
        field=said.get("field"),
        old=said.get("from"),
        new=said.get("to"),
    )


# --------------------------------------------------------- how two are connected


#: From one reference to another: by which link and from which end of it, or because
#: they are one thing.
_Move = tuple[uuid.UUID, uuid.UUID, LinkKind | None, bool]


@dataclass
class _Side:
    """What is reached from one end: each record, and how (`None`: the end)."""

    came: dict[uuid.UUID, tuple[uuid.UUID, LinkKind | None, bool] | None]
    frontier: dict[uuid.UUID, SeenRef]
    seen: dict[uuid.UUID, SeenRef] = field(default_factory=dict)

    def way(self, to: uuid.UUID) -> list[_Move]:
        """The moves from the end to `to`."""
        moves = []
        while (move := self.came[to]) is not None:
            before, kind, outward = move
            moves.append((before, to, kind, outward))
            to = before
        return moves[::-1]


async def path(
    db: AsyncSession, sight: WorldSight, a: uuid.UUID, b: uuid.UUID, *, steps: int = MOST_STEPS
) -> Way | None:
    """The shortest connection of two things over visible ones. None: there is none,
    or one of them is hidden or not there: which of these is not said, as a hidden
    record on the way is none. From both ends, the one with less to look at first."""
    ends = await visible_refs(db, sight, {a, b})
    if ends.keys() != {a, b}:
        return None
    one, other = _Side({a: None}, {a: ends[a]}), _Side({b: None}, {b: ends[b]})
    for side in (one, other):
        await _with_the_same(db, sight, side)
    for left in range(max(0, min(steps, MOST_STEPS)), -1, -1):
        if met := one.came.keys() & other.came.keys():
            middle = min(met)
            back = [
                (to, before, kind, not outward)
                for before, to, kind, outward in reversed(other.way(middle))
            ]
            seen = {**one.seen, **other.seen}
            found, passed = [Step(_card(sight, ends[a]))], [ends[a]]
            for _, to, kind, outward in one.way(middle) + back:
                passed.append(seen[to])
                if kind is not None:  # else the same thing in another system
                    found.append(Step(_card(sight, seen[to]), kind, outward))
            return Way(found, sight.by_own_login, _marks(sight, passed))
        if not left:
            break
        side, far = (one, other) if len(one.frontier) <= len(other.frontier) else (other, one)
        # The last link has to end at what the other side reached.
        await _further(db, sight, side, far.came.keys() if left == 1 else None)
        await _with_the_same(db, sight, side)
    return None


async def _further(
    db: AsyncSession, sight: WorldSight, side: _Side, only: Collection[uuid.UUID] | None
) -> None:
    link, ref = m.WorldLink, m.WorldRef
    ends: tuple[Any, Any] = (link.from_ref_id, link.to_ref_id)
    # Which record it names, a bare one does not tell.
    telling = [id_ for id_, seen in side.frontier.items() if not seen.bare]
    ways: list[tuple[ColumnElement[bool], ColumnElement[bool], int | None]]
    ways = [(visible(sight), visible(sight), _MOST_NEXT)]
    if sight.own:
        back: ColumnElement[bool] = true()
        if only is None:
            theirs = await naming(db, sight, side.frontier.values(), most=_MOST_NEXT_ASKED)
            theirs |= await persons_named(db, sight)
            back = one_of(ref.id, theirs)
        ways.append((true(), back, None))
    moves: list[tuple[uuid.UUID, uuid.UUID, str, bool]] = []
    for (near, far), outward in ((ends, True), (ends[::-1], False)):
        for out, back, most in ways:
            where = out if outward else back
            found = (
                select(near, far, link.kind)
                .join(ref, ref.id == far)
                .where(one_of(near, telling if outward else side.frontier), where)
                .order_by(far, near, link.kind)
                .limit(most)
            )
            if only is not None:
                found = found.where(one_of(far, only))
            moves += [(*row, outward) for row in (await db.execute(found)).tuples()]
    new = {to for _, to, _, _ in moves} - side.came.keys()
    rows = await db.scalars(select(ref).where(one_of(ref.id, new)))
    seen = {one.id: one for one in await confirmed(db, sight, list(rows))}
    side.frontier = {}
    for before, to, kind, outward in moves:
        if to not in seen or to in side.came or (seen[to].bare and not outward):
            continue
        side.came[to] = (before, cast(LinkKind, kind), outward)
        side.frontier[to] = seen[to]


async def _with_the_same(db: AsyncSession, sight: WorldSight, side: _Side) -> None:
    """Add what is one thing with the frontier: that is no step."""
    around = await judged(db, sight, side.frontier.values())
    for id_ in sorted(side.frontier):
        for ref in around.thing(id_):
            if ref.id not in side.came:
                side.came[ref.id] = (id_, None, True)
                side.frontier[ref.id] = ref
    side.seen |= side.frontier


# ------------------------------------------------------------------- suggestions


async def suggestions(db: AsyncSession, sight: WorldSight) -> Suggested:
    """Pairs that may be the same thing, for a person to say, unless somebody has. Both
    sides visible: one alone would tell that there is another. What is stored only
    says where to look: the pairs that may be one over all records (`_Pairs`), and what
    hidden records took out of these (`_Crowded`, `_held_together`)."""
    found: dict[frozenset[Any], tuple[Suggestion, SeenRef, SeenRef]] = {}
    pairs, crowded = _Pairs(sight), _Crowded(sight)
    ways: list[_Pairs | _Crowded] = [pairs, crowded]
    first = await _held_together(db, sight)
    if sight.own:
        # Which of the stored ones are the person's, could only be guessed.
        ref = m.WorldRef
        theirs = await with_keys(db, sight, MOST_ASKED)
        theirs |= await persons_named(db, sight)
        rows = await db.scalars(select(ref).where(one_of(ref.id, theirs)))
        first |= {one.id: one for one in rows}
        # One pass, as each asks the systems: how many of these there are, hidden
        # records decide. Of the pairs a pass has more than are shown.
        while not crowded.done:
            first |= {one.id: one for one in await crowded.next(db)}
    while True:
        refs = {ref.id: ref for way in ways for ref in await way.next(db)} | first
        seen = await confirmed(db, sight, list(refs.values()))
        around = await judged(db, sight, seen, by_domain=True)
        for (a, b), join in sorted(around.joins.items(), key=lambda row: row[0]):
            # Of others not everything that joins them was looked at.
            if join.certainty != "likely" or not {a, b} & around.followed:
                continue
            one, other = around.seen[a], around.seen[b]
            if (a, b) in around.decided or other in around.thing(a):
                continue
            name = frozenset((_record_of(sight, one), _record_of(sight, other)))
            if name not in found:
                cards = _card(sight, one), _card(sight, other)
                found[name] = Suggestion(*cards, cast(Reason, join.rule)), one, other
        first = {}
        # How many visible pairs there are may be told.
        if sight.own or len(found) > MOST_SUGGESTED or all(way.done for way in ways):
            break
    best = sorted(found.values(), key=lambda row: (row[1].name.lower(), row[1].id, row[2].id))
    best = best[:MOST_SUGGESTED]
    made_from = _marks(sight, (ref for _, *both in best for ref in both))
    return Suggested(
        [pair for pair, _, _ in best], sorted(sight.silent), sight.by_own_login, made_from
    )


class _Pairs:
    """The stored suggestions that releases show both sides of, in the order of their
    names."""

    def __init__(self, sight: WorldSight) -> None:
        join, self.a, b = m.WorldJoin, aliased(m.WorldRef), aliased(m.WorldRef)
        both = and_(visible(sight, self.a), visible(sight, b))
        self.size = MOST_ASKED // 2
        self.order = func.lower(self.a.name), self.a.id, b.id
        self.rows = (
            select(self.a, b)
            .select_from(join)
            .join(self.a, self.a.id == join.ref_a_id)
            .join(b, b.id == join.ref_b_id)
            .where(join.tenant_id == sight.tenant_id, join.certainty == "likely", both)
            .order_by(*self.order)
            .limit(self.size)
        )
        self.after: tuple[str, uuid.UUID, uuid.UUID] | None = None
        self.done = False

    async def next(self, db: AsyncSession) -> list[m.WorldRef]:
        if self.done:
            return []
        rows = self.rows.add_columns(self.order[0])
        if self.after is not None:
            rows = rows.where(tuple_(*self.order) > self.after)
        found = list((await db.execute(rows)).tuples())
        self.done = len(found) < self.size
        if found:
            a, b, name = found[-1]
            self.after = name, a.id, b.id
        return [ref for a, b, _ in found for ref in (a, b)]


class _Crowded:
    """The released records that share a key with more than may be alike, though not with
    so many that may be seen: all holders count for what is stored, the visible ones for what
    is told. At most `MOST_ASKED` a round."""

    def __init__(self, sight: WorldSight) -> None:
        key, ref, holder = m.WorldKey, m.WorldRef, aliased(m.WorldKey)
        crowded = (
            select(key.rule, key.value, func.count().label("held"))
            .where(key.tenant_id == sight.tenant_id)
            .group_by(key.rule, key.value)
            .having(func.count() > joins.MOST_ALIKE)
            .cte("crowded")
            .prefix_with("MATERIALIZED")
        )
        there = (
            select(crowded, ref.id, ref.source_id)
            .join(holder, and_(holder.rule == crowded.c.rule, holder.value == crowded.c.value))
            .join(ref, ref.id == holder.ref_id)
            .where(holder.tenant_id == sight.tenant_id)
        )
        shown = there.where(visible(sight)).subquery()
        name = shown.c.rule, shown.c.value
        some = select(
            shown,
            func.count().over(partition_by=name).label("shown"),
            func.count().over(partition_by=(*name, shown.c.source_id)).label("beside"),
        ).subquery()
        found = select(ref).join(some, some.c.id == ref.id)
        found = found.where(some.c.shown < some.c.held, some.c.shown <= joins.MOST_HELD)
        alike = or_(some.c.beside <= joins.MOST_ALIKE, some.c.beside < some.c.shown)
        found = found.where(some.c.shown > 1, alike)
        self.rows = found.order_by(some.c.rule, some.c.value, ref.id)
        self.asked, self.done = 0, False

    async def next(self, db: AsyncSession) -> list[m.WorldRef]:
        if self.done:
            return []
        rows = list(await db.scalars(self.rows.offset(self.asked).limit(MOST_ASKED)))
        self.asked += len(rows)
        self.done = len(rows) < MOST_ASKED
        return rows


async def _held_together(db: AsyncSession, sight: WorldSight) -> dict[uuid.UUID, m.WorldRef]:
    """What may be seen of the things that are joined for certain only with something
    hidden in view: without it, some of it may be a suggestion. Somebody joined them to
    a hidden record, or one is a company below somebody hidden, who may be one too. Only
    of what releases show: those of an own login are all looked at anyway."""
    join, a, b, ref = m.WorldJoin, aliased(m.WorldRef), aliased(m.WorldRef), m.WorldRef
    link, above = aliased(m.WorldLink), aliased(m.WorldRef)
    below = exists().where(
        or_(link.from_ref_id == a.id, link.from_ref_id == b.id),
        link.kind == "belongs_to",
        above.id == link.to_ref_id,
        not_(visible(sight, above)),
    )
    hidden = not_(and_(visible(sight, a), visible(sight, b)))
    groups = (
        select(a.group_id)
        .join(join, join.ref_a_id == a.id)
        .join(b, b.id == join.ref_b_id)
        .where(join.tenant_id == sight.tenant_id)
        .where(
            or_(and_(join.certainty == "confirmed", hidden), and_(join.certainty == "sure", below))
        )
    )
    rows = await db.scalars(
        select(ref).where(
            ref.tenant_id == sight.tenant_id, ref.group_id.in_(groups), visible(sight)
        )
    )
    return {one.id: one for one in rows}


__all__ = [
    "Changes",
    "Found",
    "Suggested",
    "Suggestion",
    "Thing",
    "Way",
    "changes",
    "path",
    "search",
    "suggestions",
    "view",
    "visible_refs",
]

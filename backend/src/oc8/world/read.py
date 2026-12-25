"""What the map answers: the only way to its records, for people, agents and the
app.

Everything here is made of references the asker may see (`world.sight`): numbers,
order, names, "there are more". A thing is the visible references that visible joins
connect, seen from one of them, so two people may see two things of one customer. The
stored group and whatever leads to something hidden are left out without a trace, and
an unknown id is answered as a hidden one is.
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
    Select,
    and_,
    case,
    func,
    literal,
    not_,
    or_,
    select,
    true,
    tuple_,
    union_all,
)
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from oc8 import models as m
from oc8.data_rights.touched import holds_only
from oc8.db.lists import one_of
from oc8.ids import uuid_or_none
from oc8.world.contract import WITHIN_A_THING, KeyRule, LinkKind
from oc8.world.keys import RULES, normalise
from oc8.world.sight import MOST_ASKED, WorldSight, askable, confirmed, is_bare, visible
from oc8.world.sync import INTERVAL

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
#: Of what only a login can confirm, how many events are looked at for each record.
_EVENTS_EACH: Final = 5
#: How often a connection is looked for past a record the person's login does not show.
_MOST_TRIES: Final = 10
#: An agent changed or made the record: the source tells of the same.
_BY_AGENT: Final = ("agent_changed", "agent_created")
_FROM_SOURCE: Final = "source:"
_JOINED: Final = ("sure", "confirmed")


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


@dataclass(frozen=True)
class Changes:
    lines: list[Line]
    more: bool
    silent: list[str]


@dataclass(frozen=True)
class Step:
    """A thing on the way, by the record the way comes to. `link` leads to it from
    the one before; the first has none."""

    record: Card
    link: LinkKind | None = None
    outward: bool | None = None


@dataclass(frozen=True)
class Suggestion:
    """Two records that may be the same thing, and by what: never its value."""

    a: Card
    b: Card
    reason: KeyRule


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
    they have. What only the person's own login can confirm is asked of at most
    `MOST_ASKED` records, the best first."""
    limit = max(1, min(limit, MOST_FOUND))
    ref, wanted = m.WorldRef, text.strip().lower()
    refs: list[m.WorldRef] = []
    named: set[uuid.UUID] = set()
    if wanted:
        fits, rank, by_name = _fits(sight, wanted)
        if kinds:
            fits = and_(fits, one_of(ref.kind, kinds))
        order = (rank, ref.archived, func.lower(ref.name), ref.id)
        ranked = select(ref, rank.label("rank"), by_name.label("by_name")).where(fits)
        refs, named = await _both(db, sight, ranked.order_by(*order).limit(MOST_ASKED))
    seen = await confirmed(db, sight, refs)
    # That it has the address or number is told by a field the login may not read.
    seen = [one for one in seen if one.id in named or not is_bare(sight, one)]
    things = await _things(db, sight, seen)
    hits: list[Hit] = []
    told: set[uuid.UUID] = set()
    for row in seen:
        if row.id in told:
            continue
        thing = things[row.id]
        told |= {one.id for one in thing}
        hits.append(Hit(_card(sight, row), sorted({sight.systems[r.source_id] for r in thing})))
    return Found(hits[:limit], len(hits) > limit, sorted(sight.silent))


def _fits(
    sight: WorldSight, wanted: str
) -> tuple[ColumnElement[bool], ColumnElement[int], ColumnElement[bool]]:
    """Whether the queried reference is meant, how well (less is better), and whether
    its name says so."""
    ref = m.WorldRef
    name = func.lower(ref.name)
    # An address is one person's, not everybody's at its domain.
    rules = [rule for rule in RULES if rule != "domain" or "@" not in wanted]
    values = [(rule, value) for rule in rules if (value := normalise(rule, wanted)) is not None]
    by_name = and_(*(name.contains(word, autoescape=True) for word in wanted.split()))
    exact: ColumnElement[bool] = name == wanted
    fits = by_name
    if values:
        key = m.WorldKey
        has = ref.id.in_(
            select(key.ref_id).where(
                key.tenant_id == sight.tenant_id, tuple_(key.rule, key.value).in_(values)
            )
        )
        exact, fits = or_(exact, has), or_(by_name, has)
    rank = case(
        (exact, 0),
        (name.startswith(wanted, autoescape=True), 1),
        (name.contains(f" {wanted}", autoescape=True), 2),
        else_=3,
    )
    return fits, rank, by_name


async def _both(
    db: AsyncSession, sight: WorldSight, ordered: Select[tuple[m.WorldRef, int, bool]]
) -> tuple[list[m.WorldRef], set[uuid.UUID]]:
    """The first of `ordered` that are visible, and of the others the first the
    person's login can be asked about, in that order, with those whose name fits. Two
    queries: the hidden ones may not take the place of visible ones."""
    rows = list((await db.execute(ordered.where(visible(sight)))).tuples())
    if sight.own:
        rest = await db.execute(ordered.where(askable(sight), not_(visible(sight))))
        rows += list(rest.tuples())
        # Both in one order again.
        rows.sort(key=lambda row: (row[1], row[0].archived, row[0].name.lower(), row[0].id))
    return [ref for ref, _, _ in rows], {ref.id for ref, _, by_name in rows if by_name}


# ------------------------------------------------------------------ what a thing is


async def _things(
    db: AsyncSession, sight: WorldSight, refs: Sequence[m.WorldRef]
) -> dict[uuid.UUID, list[m.WorldRef]]:
    """By each of `refs`, all visible, the references that are one thing with it:
    connected by joins of visible ones, or the same record read by another
    connection."""
    known = {ref.id: ref for ref in refs}
    beside: dict[uuid.UUID, set[uuid.UUID]] = defaultdict(set)
    looked = set(known)
    while looked:
        pairs = await _same(db, sight, looked)
        new = {b for _, b in pairs} - known.keys()
        rows = await db.scalars(
            select(m.WorldRef).where(one_of(m.WorldRef.id, new), askable(sight))
        )
        seen = await confirmed(db, sight, list(rows))
        known |= {ref.id: ref for ref in seen}
        for a, b in pairs:
            if b in known:
                beside[a].add(b)
                beside[b].add(a)
        looked = {ref.id for ref in seen}
    things: dict[uuid.UUID, list[m.WorldRef]] = {}
    for ref in refs:
        if ref.id in things:
            continue
        thing, waiting = {ref.id}, [ref.id]
        while waiting:
            further = beside[waiting.pop()] - thing
            thing |= further
            waiting += further
        rows_ = sorted((known[id_] for id_ in thing), key=lambda r: (_system(sight, r), r.id))
        things |= dict.fromkeys(thing, rows_)
    return things


async def _same(
    db: AsyncSession, sight: WorldSight, ids: Collection[uuid.UUID]
) -> list[tuple[uuid.UUID, uuid.UUID]]:
    """Each of `ids` with every reference joined to it, hidden ones too."""
    join = m.WorldJoin
    certain = join.certainty.in_(_JOINED)
    found = await db.execute(
        select(join.ref_a_id, join.ref_b_id)
        .where(one_of(join.ref_a_id, ids), certain)
        .union_all(select(join.ref_b_id, join.ref_a_id).where(one_of(join.ref_b_id, ids), certain))
    )
    pairs = list(found.tuples())
    by_place: dict[tuple[str, str], list[uuid.UUID]] = defaultdict(list)
    for source_id, place in sight.places.items():
        by_place[place].append(source_id)
    for sources in by_place.values():
        if len(sources) < 2:
            continue
        one, other = aliased(m.WorldRef), aliased(m.WorldRef)
        twins = await db.execute(
            select(one.id, other.id).where(
                one_of(one.id, ids),
                one_of(one.source_id, sources),
                one_of(other.source_id, sources),
                other.source_id != one.source_id,
                other.entity == one.entity,
                other.record_id == one.record_id,
            )
        )
        pairs += twins.tuples()
    return pairs


def _system(sight: WorldSight, ref: m.WorldRef) -> str:
    return sight.systems[ref.source_id]


def _record_of(sight: WorldSight, ref: m.WorldRef) -> tuple[tuple[str, str], str, str]:
    """Which record it is, whichever connection read it."""
    return sight.places[ref.source_id], ref.entity, ref.record_id


def _fields(sight: WorldSight, ref: m.WorldRef) -> dict[str, Any]:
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


def _card(sight: WorldSight, ref: m.WorldRef) -> Card:
    return Card(**_fields(sight, ref))


# ----------------------------------------------------------------- looking at a thing


async def visible_refs(
    db: AsyncSession, sight: WorldSight, ref_ids: Collection[uuid.UUID]
) -> dict[uuid.UUID, m.WorldRef]:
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
    records = (await _things(db, sight, [ref]))[ref.id]
    records = [ref, *(one for one in records if one.id != ref.id)]
    linked, more_of, roles = await _linked(db, sight, records)
    about = {one.id: one for one in [*records, *(other for _, _, other in linked)]}
    of_these = and_(one_of(m.WorldRef.id, about), _told_of(sight, about.values()))
    history, more_history = await _lines(db, sight, of_these, about, limit=MOST_EVENTS)
    corrections = await _corrections(db, sight, records)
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
    )


_Linked = tuple[LinkKind, bool, m.WorldRef]


async def _linked(
    db: AsyncSession, sight: WorldSight, records: Sequence[m.WorldRef]
) -> tuple[list[_Linked], list[str], list[str]]:
    """The visible records linked to those of a thing, open and new ones first; the
    kinds of which there are more; and what the thing is to them, a customer or a
    supplier: an invoice nobody may see makes nobody one."""
    link, ref = m.WorldLink, m.WorldRef
    ids = {one.id for one in records}
    telling = {one.id for one in records if not is_bare(sight, one)}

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

    newest = ("is_open", "changed_there", "id")

    async def of(where: ColumnElement[bool], per_kind: int | None) -> list[_Linked]:
        rows = union_all(ends(True, where), ends(False, where)).subquery()
        is_open, changed, id_ = (rows.c[name] for name in newest)
        order = (is_open.desc().nulls_last(), changed.desc(), id_)
        found: Select[Any]
        if per_kind is None:
            found = select(rows).order_by(*order).limit(MOST_ASKED)
        else:
            nth = func.row_number().over(partition_by=rows.c.kind, order_by=order)
            numbered = select(rows, nth.label("nth")).subquery()
            found = select(numbered).where(numbered.c.nth <= per_kind)
        some = found.subquery()
        return [
            cast(_Linked, tuple(row))
            for row in await db.execute(
                select(some.c.link, some.c.outward, ref).join(ref, ref.id == some.c.id)
            )
        ]

    # One record may be linked in several ways, and read by two connections.
    rows = await of(visible(sight), 3 * (MOST_LINKED + 1))
    if sight.own:
        rest = await of(and_(askable(sight), not_(visible(sight))), None)
        seen = await confirmed(db, sight, [other for _, _, other in rest])
        # Which record one names is told by a field: of a bare one it is not known.
        there = {other.id: other for other in seen}
        rows += [
            (kind, outward, there[other.id])
            for kind, outward, other in rest
            if other.id in there and (outward or not is_bare(sight, there[other.id]))
        ]
        shown = {id_ for id_, other in there.items() if not is_bare(sight, other)}
        roles = {
            role
            for kind, outward, other in rest
            if other.id in shown and not outward and kind not in WITHIN_A_THING
            for role in other.roles
        }
    else:
        roles = set()
    named = select(func.unnest(ref.roles)).join(link, link.from_ref_id == ref.id)
    roles |= set(
        await db.scalars(
            named.where(
                one_of(link.to_ref_id, ids), link.kind.not_in(WITHIN_A_THING), visible(sight)
            ).distinct()
        )
    )
    rows.sort(key=lambda row: (row[2].kind, not row[2].is_open, -_time(row[2]), row[2].id))
    kept: list[_Linked] = []
    more: set[str] = set()
    told: set[Any] = set()
    count: dict[str, int] = defaultdict(int)
    for kind, outward, other in rows:
        if (name := _record_of(sight, other)) in told:
            continue
        told.add(name)
        if count[other.kind] == MOST_LINKED:
            more.add(other.kind)
            continue
        count[other.kind] += 1
        kept.append((kind, outward, other))
    return kept, sorted(more), sorted(roles)


def _time(ref: m.WorldRef) -> float:
    return ref.changed_there.timestamp()


async def _corrections(
    db: AsyncSession, sight: WorldSight, records: Sequence[m.WorldRef]
) -> list[Correction]:
    """What was said of the thing's records. Of one whose other side is hidden, or no
    longer on the map, nothing."""
    said, ref, source = m.WorldCorrection, m.WorldRef, m.WorldSource
    here = {(*sight.places[one.source_id], one.entity, one.record_id): one for one in records}
    a = (said.a_system_key, said.a_target, said.a_entity, said.a_record_id)
    b = (said.b_system_key, said.b_target, said.b_entity, said.b_record_id)
    found: dict[tuple[Any, ...], tuple[m.WorldRef, str]] = {}
    for mine, theirs in ((a, b), (b, a)):
        rows = await db.execute(
            select(*mine, *theirs, said.verdict)
            .where(said.tenant_id == sight.tenant_id, tuple_(*mine).in_(list(here)))
            .order_by(said.id)
            .limit(MOST_ASKED)
        )
        for row in rows:
            other = tuple(row[4:8])
            # Within the thing both sides find it.
            if (*other, *row[:4]) not in found:
                found[(*row[:4], *other)] = here[tuple(row[:4])], row[8]
    if not found:
        return []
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
    there: dict[tuple[Any, ...], m.WorldRef] = {}
    for one in seen:
        there.setdefault((*sight.places[one.source_id], one.entity, one.record_id), one)
    return [
        Correction(mine.id, _card(sight, there[name[4:]]), cast(Any, verdict))
        for name, (mine, verdict) in found.items()
        if name[4:] in there
    ]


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
    ref, event = m.WorldRef, m.WorldEvent
    of_kind = one_of(ref.kind, kinds) if kinds else true()
    seen: list[m.WorldRef] = []
    if sight.own:
        rows = await db.execute(
            select(event.happened_at, ref)
            .join(ref, ref.id == event.ref_id)
            .where(event.tenant_id == sight.tenant_id, event.happened_at > since, of_kind)
            .where(holds_only(event.data_rights.expression, sight.marks))
            .where(askable(sight), not_(visible(sight)))
            .order_by(event.happened_at.desc(), event.id.desc())
            .limit(_EVENTS_EACH * MOST_ASKED)
        )
        about_these = {one.id: one for _, one in rows.tuples()}
        seen = list(about_these.values())[:MOST_ASKED]
    seen = await confirmed(db, sight, seen)
    about = {one.id: one for one in seen}
    ways = [and_(one_of(ref.id, about), _told_of(sight, seen))] if seen else []
    free = and_(visible(sight), of_kind)
    # Else every event there is would be looked at for nothing.
    if await db.scalar(select(ref.id).where(free).limit(1)) is not None:
        ways.append(free)
    if not ways:
        return Changes([], False, sorted(sight.silent))
    lines, more = await _lines(db, sight, or_(*ways), about, limit=limit, since=since)
    return Changes(lines, more, sorted(sight.silent))


_Happened = tuple[m.WorldEvent, m.WorldRef]


async def _lines(
    db: AsyncSession,
    sight: WorldSight,
    about: ColumnElement[bool],
    known: Mapping[uuid.UUID, m.WorldRef],
    *,
    limit: int,
    since: dt.datetime | None = None,
) -> tuple[list[Line], bool]:
    """The newest events of the references `about` holds for, all of them visible,
    and whether there are more. `known`: some of these as they may be shown. Of an
    agent's work only what its run had read nothing
    beside. One change is one line (`_told_twice`)."""
    event, ref = m.WorldEvent, m.WorldRef
    base = (
        select(event, ref)
        .join(ref, ref.id == event.ref_id)
        .where(event.tenant_id == sight.tenant_id, about)
        .where(holds_only(event.data_rights.expression, sight.marks))
    )
    if since is not None:
        base = base.where(event.happened_at > since)
    kept: list[_Happened] = []
    told: set[Any] = set()
    beyond: tuple[dt.datetime, uuid.UUID] | None = None
    size = 2 * limit + 1
    while len(kept) <= limit:
        page = base.order_by(event.happened_at.desc(), event.id.desc()).limit(size)
        if beyond is not None:
            page = page.where(tuple_(event.happened_at, event.id) < beyond)
        rows = list((await db.execute(page)).tuples())
        twice = await _told_twice(db, sight, base, rows)
        for happened, one in rows:
            # The same record read by two connections has everything twice.
            name = _record_of(sight, one), happened.origin.replace(str(one.source_id), "")
            if happened.id not in twice and name not in told:
                told.add(name)
                kept.append((happened, one))
        if len(rows) < size:
            break
        beyond = (rows[-1][0].happened_at, rows[-1][0].id)
    names = await _names(db, sight, [happened for happened, _ in kept[:limit]])
    lines = [
        _line(sight, names, happened, known.get(one.id, one)) for happened, one in kept[:limit]
    ]
    return lines, len(kept) > limit


async def _told_twice(
    db: AsyncSession,
    sight: WorldSight,
    base: Select[tuple[m.WorldEvent, m.WorldRef]],
    rows: Sequence[_Happened],
) -> set[uuid.UUID]:
    """Of the source's events those an agent's own event tells of: each change of an
    agent and the nearest one of the source within the interval it is read in. An
    agent's event has only the record and the time. One the asker may not see is not in
    `base`: the source's line stays, and nothing tells that an agent was there."""
    event = m.WorldEvent
    own = [happened for happened, _ in rows if happened.origin.startswith(_FROM_SOURCE)]
    if not own:
        return set()
    near = one_of(event.ref_id, {happened.ref_id for happened in own})
    times = [happened.happened_at for happened in own]
    # Two intervals: a change just outside the first may belong to another one there.
    window = event.happened_at.between(min(times) - 2 * INTERVAL, max(times) + 2 * INTERVAL)
    by_agent = event.what.in_(_BY_AGENT)
    agents = list((await db.execute(base.where(near, window, by_agent))).tuples())
    if not agents:
        return set()
    touched = one_of(event.ref_id, {happened.ref_id for happened, _ in agents})
    first = min(happened.happened_at for happened, _ in agents) - INTERVAL
    last = max(happened.happened_at for happened, _ in agents) + INTERVAL
    theirs = event.origin.startswith(_FROM_SOURCE), event.happened_at.between(first, last)
    sources = await db.execute(base.where(touched, *theirs))
    # What the source changed at one time is one change, however many events it has.
    writes: dict[uuid.UUID, dict[dt.datetime, set[uuid.UUID]]] = defaultdict(dict)
    for happened, _ in sources.tuples():
        writes[happened.ref_id].setdefault(happened.happened_at, set()).add(happened.id)
    twice: set[uuid.UUID] = set()
    for happened, _ in sorted(agents, key=lambda row: (row[0].happened_at, row[0].id)):
        left = writes[happened.ref_id]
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


def _told_of(sight: WorldSight, about: Collection[m.WorldRef]) -> ColumnElement[bool]:
    """Of a bare record only what was done in oc8: everything its system tells of is
    in fields the login may not read."""
    bare = [ref.id for ref in about if is_bare(sight, ref)]
    event = m.WorldEvent
    return or_(not_(one_of(event.ref_id, bare)), not_(event.origin.startswith(_FROM_SOURCE)))


def _line(
    sight: WorldSight, names: Mapping[uuid.UUID, str], happened: m.WorldEvent, ref: m.WorldRef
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
    """What is reached from one end: each reference, and how (`None`: the end)."""

    came: dict[uuid.UUID, tuple[uuid.UUID, LinkKind | None, bool] | None]
    frontier: set[uuid.UUID] = field(default_factory=set)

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
) -> list[Step] | None:
    """The shortest connection of two things over visible ones. None: there is none,
    or one of them is hidden or not there: which of these is not said, as a hidden
    record on the way is none."""
    ends = await visible_refs(db, sight, {a, b})
    if ends.keys() != {a, b}:
        return None
    refused: set[uuid.UUID] = set()
    # What a bare record names is as little known as a hidden one.
    mute = {id_ for id_, ref in ends.items() if is_bare(sight, ref)}
    for _ in range(_MOST_TRIES):
        steps = max(0, min(steps, MOST_STEPS))
        moves, reached = await _way(db, sight, a, b, steps, refused, mute)
        if moves is None:
            return None
        passed = {a, b, *(to for _, to, _, _ in moves)}
        seen = await visible_refs(db, sight, passed)
        says = {before if outward else to for before, to, kind, outward in moves if kind}
        bare = {id_ for id_, ref in seen.items() if is_bare(sight, ref)}
        if (hidden := passed - seen.keys()) or says & bare:
            # The next way may lead over another one like it: many are asked at once.
            others = [id_ for id_ in reached if id_ not in passed][:MOST_ASKED]
            more = await visible_refs(db, sight, others)
            refused |= hidden | (set(others) - more.keys())
            mute |= bare | {id_ for id_, ref in more.items() if is_bare(sight, ref)}
            continue
        found = [Step(_card(sight, seen[a]))]
        for _, to, kind, outward in moves:
            if kind is not None:  # else the same thing in another system
                found.append(Step(_card(sight, seen[to]), kind, outward))
        return found
    return None


async def _way(
    db: AsyncSession,
    sight: WorldSight,
    a: uuid.UUID,
    b: uuid.UUID,
    steps: int,
    refused: Collection[uuid.UUID],
    mute: Collection[uuid.UUID],
) -> tuple[list[_Move] | None, list[uuid.UUID]]:
    """The moves from `a` to `b` over what may be seen or asked about, without
    `refused` and the links of `mute`, and what was reached looking for them. From
    both ends, the one with less to look at first."""
    one, other = _Side({a: None}, {a}), _Side({b: None}, {b})
    for side in (one, other):
        await _with_the_same(db, sight, side, refused)
    for left in range(steps, -1, -1):
        if met := one.came.keys() & other.came.keys():
            middle = min(met)
            back = [
                (to, before, kind, not outward)
                for before, to, kind, outward in reversed(other.way(middle))
            ]
            return one.way(middle) + back, [*one.came, *other.came]
        if not left:
            break
        side, far = (one, other) if len(one.frontier) <= len(other.frontier) else (other, one)
        # The last link has to end at what the other side reached.
        only = far.came.keys() if left == 1 else None
        await _further(db, sight, side, refused, mute, only)
        await _with_the_same(db, sight, side, refused)
    return None, []


async def _further(
    db: AsyncSession,
    sight: WorldSight,
    side: _Side,
    refused: Collection[uuid.UUID],
    mute: Collection[uuid.UUID],
    only: Collection[uuid.UUID] | None,
) -> None:
    link, ref = m.WorldLink, m.WorldRef
    new: set[uuid.UUID] = set()
    ends: tuple[Any, Any] = (link.from_ref_id, link.to_ref_id)
    for (near, far), outward in ((ends, True), (ends[::-1], False)):
        found = (
            select(near, far, link.kind)
            .join(ref, ref.id == far)
            .where(one_of(near, side.frontier), askable(sight))
            .order_by(far, near, link.kind)
            .limit(_MOST_NEXT)
        )
        if refused:
            found = found.where(not_(one_of(far, refused)))
        if mute:
            found = found.where(not_(one_of(link.from_ref_id, mute)))
        if only is not None:
            found = found.where(one_of(far, only))
        for before, to, kind in (await db.execute(found)).tuples():
            if to not in side.came:
                side.came[to] = (before, cast(LinkKind, kind), outward)
                new.add(to)
    side.frontier = new


async def _with_the_same(
    db: AsyncSession, sight: WorldSight, side: _Side, refused: Collection[uuid.UUID]
) -> None:
    """Add what is one thing with the frontier: that is no step."""
    looked = side.frontier
    while looked:
        pairs = [(a, b) for a, b in await _same(db, sight, looked) if b not in side.came]
        ids = {b for _, b in pairs} - set(refused)
        rows = await db.scalars(
            select(m.WorldRef.id).where(one_of(m.WorldRef.id, ids), askable(sight))
        )
        may = set(rows)
        looked = set()
        for before, to in sorted(pairs):
            if to in may and to not in side.came:
                side.came[to] = (before, None, True)
                looked.add(to)
        side.frontier = side.frontier | looked


# ------------------------------------------------------------------- suggestions


async def suggestions(db: AsyncSession, sight: WorldSight) -> list[Suggestion]:
    """Pairs that may be the same thing, for a person to say. Both sides visible: one
    alone would tell that there is another."""
    join, a, b = m.WorldJoin, aliased(m.WorldRef), aliased(m.WorldRef)
    pairs = (
        select(a, b, join.rule)
        .join(a, a.id == join.ref_a_id)
        .join(b, b.id == join.ref_b_id)
        .where(join.tenant_id == sight.tenant_id, join.certainty == "likely")
        .order_by(func.lower(a.name), a.id, b.id)
        .limit(MOST_ASKED // 2)
    )
    both = and_(visible(sight, a), visible(sight, b))
    rows = list((await db.execute(pairs.where(both))).tuples())
    if sight.own:
        rest = pairs.where(askable(sight, a), askable(sight, b), not_(both))
        rows += list((await db.execute(rest)).tuples())
    refs = {ref.id: ref for one, other, _ in rows for ref in (one, other)}
    seen = await confirmed(db, sight, list(refs.values()))
    shown = {ref.id for ref in seen}
    things = await _things(db, sight, seen)
    found: list[Suggestion] = []
    told: set[Any] = set()
    for one, other, rule in sorted(rows, key=lambda row: (row[0].name.lower(), row[0].id)):
        name = frozenset((_record_of(sight, one), _record_of(sight, other)))
        if not {one.id, other.id} <= shown or name in told or other in things[one.id]:
            continue
        told.add(name)
        found.append(Suggestion(_card(sight, one), _card(sight, other), cast(KeyRule, rule)))
    return found[:MOST_SUGGESTED]


__all__ = [
    "Changes",
    "Found",
    "Suggestion",
    "Thing",
    "changes",
    "path",
    "search",
    "suggestions",
    "view",
    "visible_refs",
]

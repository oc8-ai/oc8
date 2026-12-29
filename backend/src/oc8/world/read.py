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
from collections import Counter, defaultdict
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from types import MappingProxyType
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
from oc8.data_rights.touched import (
    COLLEAGUES,
    entries_of,
    holds_only,
    knowledge_not_said,
    knowledge_there_is,
)
from oc8.db.lists import one_of
from oc8.ids import uuid_or_none
from oc8.world import joins, notes
from oc8.world.contract import WITHIN_A_THING, LinkKind
from oc8.world.joins import Name
from oc8.world.keys import RULES, normalise
from oc8.world.looks import NO_LOOK, Fact, looked
from oc8.world.paging import Place
from oc8.world.sight import (
    MOST_ASKED,
    AllNaming,
    Readers,
    SeenRef,
    WorldSight,
    all_naming,
    askable,
    confirmed,
    known,
    naming,
    newest,
    persons_named,
    released,
    released_to,
    searched,
    tells_open,
    visible,
    with_keys,
)
from oc8.world.sync import INTERVAL
from oc8.world.things import STEPS, Also, Judged, judged, maybe_alike

#: The most a search answers with.
MOST_FOUND: Final = 50
#: One page of all of a kind.
MOST_LISTED: Final = 50
#: Of a thing, the most linked records of one kind, and events.
MOST_LINKED: Final = 20
MOST_OPEN: Final = 20
#: The same where only the linked records of some kinds are asked for.
MOST_OF_A_KIND: Final = 50
MOST_EVENTS: Final = 50
MOST_NOTES: Final = 20
MOST_CHANGES: Final = 100
MOST_SUGGESTED: Final = 50
#: The longest connection looked for, in links.
MOST_STEPS: Final = 3
#: How long the systems may take over one: it has twice the steps of any other question.
PATH_WITHIN_S: Final = 20.0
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
#: What a field was and became, in an event.
_ENDS: Final = ("from", "to")


_NO_WORDS: Final[Mapping[str, str]] = MappingProxyType({})

#: What an answer was made from, as a run is marked that read it in the systems
#: (`data_rights.touched`): the areas, and `<system>:member:<id>` where the asker's own
#: login decided. For whoever puts it into words; no endpoint sends it.
Marks = frozenset[str]


@dataclass(frozen=True)
class Card:
    """One record, as a line of a list has it."""

    ref_id: uuid.UUID
    system: str
    #: Its id there, and the link to it.
    record: str
    url: str | None
    kind: str
    name: str
    status: str | None
    #: How people call the status; the status itself where the capa has no word for it.
    status_label: str | None
    status_label_translations: Mapping[str, str]
    is_open: bool | None
    archived: bool
    due_on: dt.date | None
    changed_at: dt.datetime


@dataclass(frozen=True)
class Record(Card):
    facts: list[Fact]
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
    #: How people call them. Of a value None: it is what there is to show.
    field_label: str | None = None
    field_label_translations: Mapping[str, str] = _NO_WORDS
    old_label: str | None = None
    old_label_translations: Mapping[str, str] = _NO_WORDS
    new_label: str | None = None
    new_label_translations: Mapping[str, str] = _NO_WORDS


@dataclass(frozen=True)
class Note:
    """What somebody wrote at a record of the thing. Of an agent it is the word of a
    model, never a fact of the system."""

    id: uuid.UUID
    #: The record it is at.
    ref_id: uuid.UUID
    text: str
    at: dt.datetime
    by_agent: bool
    #: Their name, if it is known and the asker may know it.
    person: str | None
    agent: str | None
    #: The asker wrote it.
    mine: bool
    #: A person shared it out of what is their own: the kind of entry, all that is known.
    shared_from: str | None = None


@dataclass(frozen=True)
class SharedNote:
    """What the asker shared, for themselves."""

    id: uuid.UUID
    text: str
    shared_from: str
    created_at: dt.datetime
    #: None: hidden from them, or gone. Which of them is not said.
    thing: Card | None


@dataclass(frozen=True)
class SharedNotes:
    notes: list[SharedNote]
    next: Place | None


@dataclass(frozen=True)
class Spot:
    """A record somebody wants to write at, which they see."""

    ref: SeenRef
    name: Name
    card: Card
    made_from: Marks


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
    #: The kinds of record of which there may be more than `links` has.
    more_of: list[str]
    #: Where `links` goes on, for each of these kinds, and where `history` does.
    next_links: dict[str, Place]
    history: list[Line]
    more_history: bool
    next_history: Place | None
    #: Of all that are linked the open ones, the soonest due first.
    open: list[Card]
    more_open: bool
    #: The newest first.
    notes: list[Note]
    more_notes: bool
    corrections: list[Correction]
    #: What may be the same as the thing: `a` is the side of the thing.
    suggestions: list[Suggestion]
    silent: list[str]
    by_own_login: bool
    made_from: Marks


@dataclass(frozen=True)
class Records:
    """Those that were asked for and are to be seen."""

    records: list[Record]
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
class Listed:
    """A page of the things of a kind. `next`: where it goes on, None at the end. `more`
    is also set at the end where an own login may show more than was asked for."""

    hits: list[Hit]
    next: Place | None
    more: bool
    silent: list[str]
    by_own_login: bool
    made_from: Marks


@dataclass(frozen=True)
class Links:
    #: The thing they are linked to.
    of: Card
    links: list[Link]
    #: As of `Thing`.
    more_of: list[str]
    next_links: dict[str, Place]
    silent: list[str]
    by_own_login: bool
    made_from: Marks

    @property
    def more(self) -> bool:
        return bool(self.more_of)


@dataclass(frozen=True)
class History:
    lines: list[Line]
    next: Place | None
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
    is_open: bool | None = None,
    limit: int = MOST_FOUND,
) -> Found:
    """Things by their name, a part of it, or a mail address, VAT id or web address
    they have. `is_open`: only these; where a login may not read it, there may be more.
    What only the person's own login shows, its systems search for: a list of the map with
    hidden ones in it would count them by what is missing."""
    sight.asking.steps = 2 + STEPS
    await looked(db, sight)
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
    meant = ref.is_open.is_(is_open) if is_open is not None else true()
    released = ranked.where(meant, visible(sight, looked_up=False)).limit(MOST_ASKED)
    rows = list((await db.execute(released)).tuples())
    beside = False
    if sight.own:
        # As it is written there, which may be as it was asked for.
        written = [(rule, sorted({value, wanted})) for rule, value in keys]
        theirs, beside = await searched(
            db, sight, wanted.split(), written, kinds, open_only=is_open is True
        )
        theirs |= await persons_named(db, sight)
        # Not by `is_open`: which the login may not read.
        rows += (await db.execute(ranked.where(one_of(ref.id, theirs)))).tuples()
    fit = {one.id: (name, key) for one, name, key in rows}
    seen, doubtful = await known(db, sight, [one for one, _, _ in rows])
    around = await judged(db, sight, seen, doubtful=doubtful)
    found: dict[uuid.UUID, tuple[Any, SeenRef]] = {}
    for one in (around.seen[id_] for id_ in fit if id_ in around.seen):
        name, key = fit[one.id]
        # That it has the address or number is told by a field of it.
        by_key = key and all(one.tells(rule) for rule, _ in keys)
        if (rank := 0 if by_key else name) is None:
            continue
        if is_open is not None and one.is_open is not is_open:
            beside = beside or not tells_open(sight, one)
        else:
            found[one.id] = (rank, one.archived, one.name.lower(), one.id), one
    best = [one for _, one in sorted(found.values(), key=_first)]
    hits, made_from = _hits(sight, around, best, limit)
    more = beside or len(hits) > limit
    return Found(hits[:limit], more, sorted(sight.silent), sight.by_own_login, made_from)


def _first(row: tuple[Any, SeenRef]) -> Any:
    return row[0]


def _hits(
    sight: WorldSight, around: Judged, seen: Sequence[SeenRef], limit: int
) -> tuple[list[Hit], Marks]:
    """`seen` as things, each by the first of its records, and what the first `limit`
    were made from."""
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
    return hits, _marks(sight, made_from) if hits else everything(sight)


def _marks(sight: WorldSight, refs: Iterable[SeenRef]) -> Marks:
    """Where an own login may decide it is in every answer, also in that there is
    nothing."""
    return sight.own_marks | {ref.mark for ref in refs}


def everything(sight: WorldSight) -> Marks:
    """What an answer rests on that says what there is not."""
    return sight.own_marks.union(*sight.entries.values())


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


# -------------------------------------------------------------- all things of a kind

#: Before anything a system may hold.
_EVER: Final = dt.datetime(1970, 1, 1, tzinfo=dt.UTC)


async def things(
    db: AsyncSession,
    sight: WorldSight,
    kind: str,
    *,
    is_open: bool | None = None,
    after: Place | None = None,
    limit: int = MOST_LISTED,
) -> Listed:
    """The things of a kind, the last changed first, from `after` on. `is_open`: only
    these. Of what only the person's own login shows, the page of the kind its systems
    changed last: a list of the map with hidden ones in it would count them."""
    sight.asking.steps = 2 + STEPS
    await looked(db, sight)
    limit = max(1, min(limit, MOST_LISTED))
    ref = m.WorldRef
    of_kind = ref.kind == kind
    free = and_(of_kind, ref.is_open.is_(is_open) if is_open is not None else true())
    changed = tuple_(ref.changed_there, ref.id)
    beyond = changed < (after.at, after.id) if after is not None else true()
    # Two records may be one thing, so there may be fewer of these.
    most = 2 * limit + 1
    ordered = select(ref).order_by(ref.changed_there.desc(), ref.id.desc())
    rows = list(
        await db.scalars(ordered.where(free, beyond, visible(sight, looked_up=False)).limit(most))
    )
    end = _changed(rows[-1]) if len(rows) == most else None

    def is_here(one: m.WorldRef | SeenRef) -> bool:
        # What waits for the next page is not counted here, only passed over.
        behind = after is None or _changed(one) < (after.at, after.id)
        return behind and (end is None or _changed(one) >= end)

    theirs, beside = set[uuid.UUID](), False
    if sight.own:
        theirs, beside = await newest(db, sight, _EVER, [kind], open_only=is_open is True)
        theirs |= await persons_named(db, sight)
        # Not by `is_open`: which the login may not read. And those of other pages too: a
        # thing may have been on one, and a step asks for few of them by their keys.
        there = {one.id for one in rows}
        own = await db.scalars(ordered.where(of_kind, one_of(ref.id, theirs)))
        rows += [one for one in own if one.id not in there]
        # First those of this page: their keys are asked for first.
        rows.sort(key=lambda one: not is_here(one))
    seen, doubtful = await known(db, sight, rows)
    around = await judged(db, sight, seen, doubtful=doubtful)

    def is_meant(one: SeenRef) -> bool:
        return one.kind == kind and is_open in (None, one.is_open)

    found = [around.seen[one.id] for one in rows if one.id in around.seen]
    found = sorted((one for one in found if is_meant(one) and is_here(one)), key=_changed)[::-1]
    # A thing is where its last change is, which may be on an earlier page.
    before = {
        one.id: [
            other.id
            for other in around.thing(one.id)
            if is_meant(other) and _changed(other) > _changed(one)
        ]
        for one in found
    }
    others = {id_ for some in before.values() for id_ in some}
    listed = theirs | set(
        await db.scalars(select(ref.id).where(one_of(ref.id, others), free, visible(sight)))
    )
    first = [one for one in found if listed.isdisjoint(before[one.id])]
    if len(first) > limit:
        end = _changed(first[limit - 1])
    hits, made_from = _hits(sight, around, first[:limit], limit)
    return Listed(
        hits,
        Place(*end) if end is not None else None,
        beside or end is not None,
        sorted(sight.silent),
        sight.by_own_login,
        made_from,
    )


def _changed(ref: m.WorldRef | SeenRef) -> tuple[dt.datetime, uuid.UUID]:
    return ref.changed_there, ref.id


# ----------------------------------------------------------------- what a record is


def _system(sight: WorldSight, ref: SeenRef) -> str:
    return sight.systems[ref.source_id]


def _record_of(sight: WorldSight, ref: m.WorldRef | SeenRef) -> tuple[tuple[str, str], str, str]:
    """Which record it is, whichever connection read it."""
    return sight.places[ref.source_id], ref.entity, ref.record_id


def _fields(sight: WorldSight, ref: SeenRef) -> dict[str, Any]:
    look = sight.looks.get(ref.source_id, NO_LOOK)
    status = look.status(ref)
    return {
        "ref_id": ref.id,
        "system": _system(sight, ref),
        "record": ref.record_id,
        "url": look.url(sight, ref),
        "kind": ref.kind,
        "name": ref.name,
        "status": ref.status,
        "status_label": status.text if status is not None else None,
        "status_label_translations": status.translations if status is not None else {},
        "is_open": ref.is_open,
        "archived": ref.archived,
        "due_on": ref.due_on,
        "changed_at": ref.changed_there,
    }


def _card(sight: WorldSight, ref: SeenRef) -> Card:
    return Card(**_fields(sight, ref))


def _record(sight: WorldSight, ref: SeenRef) -> Record:
    facts = sight.looks.get(ref.source_id, NO_LOOK).facts(ref)
    return Record(**_fields(sight, ref), facts=facts, created_at=ref.created_there)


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


async def seen_without_asking(
    db: AsyncSession, sight: WorldSight, ref_ids: Collection[uuid.UUID]
) -> set[uuid.UUID]:
    """Those of `ref_ids` that releases show: the others `visible_refs` may still see."""
    ref = m.WorldRef
    return set(await db.scalars(select(ref.id).where(one_of(ref.id, ref_ids), visible(sight))))


async def records(db: AsyncSession, sight: WorldSight, ref_ids: Collection[uuid.UUID]) -> Records:
    """These records alone, without what else belongs to the things they are of: one step
    for all of them."""
    await looked(db, sight)
    seen = await visible_refs(db, sight, ref_ids)
    found = [seen[id_] for id_ in ref_ids if id_ in seen]
    # What is missing is said by everything the asker may see.
    made_from = _marks(sight, found) if len(found) == len(ref_ids) else everything(sight)
    shown = [_record(sight, one) for one in found]
    return Records(shown, sorted(sight.silent), sight.by_own_login, made_from)


async def view(db: AsyncSession, sight: WorldSight, ref_id: uuid.UUID) -> Thing | None:
    """The thing the reference is of. None: it is not there, or hidden, or a system that
    would show it is silent (`WorldSight.silent`)."""
    around = await _seen_from(db, sight, ref_id, _around, by_domain=True)
    if around is None:
        return None
    records = _first_of(around, ref_id)
    ref = records[0]
    theirs = await _naming_them(db, sight, records)
    linked, next_links, roles, behind = await _linked(
        db, sight, records, theirs.ids, most=MOST_LINKED
    )
    opened, more_open = await _open(db, sight, records, theirs.ids)
    history, next_history, read = await _history(db, sight, records, linked)
    noted, more_notes, noted_from = await _notes(db, sight, records)
    corrections, others = await _corrections(db, sight, records)
    pairs = _best(_pairs_of(sight, around, of={one.id for one in records}))
    others += [*opened, *(other for _, _, other in pairs)]
    return Thing(
        ref_id=ref.id,
        kind=ref.kind,
        name=ref.name,
        roles=roles,
        records=[_record(sight, one) for one in records],
        links=[Link(kind, outward, _card(sight, other)) for kind, outward, other in linked],
        more_of=sorted(next_links.keys() | theirs.more),
        next_links=next_links,
        history=history,
        more_history=next_history is not None,
        next_history=next_history,
        open=[_card(sight, one) for one in opened],
        more_open=more_open or theirs.more_open,
        notes=noted,
        more_notes=more_notes,
        corrections=corrections,
        suggestions=[pair for pair, _, _ in pairs],
        silent=sorted(sight.silent),
        by_own_login=sight.by_own_login,
        made_from=_marks(sight, [*records, *others]) | behind | read | noted_from,
    )


async def spot(db: AsyncSession, sight: WorldSight, ref_id: uuid.UUID) -> Spot | None:
    """The record. None: as in `view`."""
    await looked(db, sight)
    ref = (await visible_refs(db, sight, [ref_id])).get(ref_id)
    if ref is None:
        return None
    return Spot(ref, _named(sight, ref), _card(sight, ref), _marks(sight, [ref]))


async def cards(db: AsyncSession, sight: WorldSight, names: Collection[Name]) -> dict[Name, Card]:
    """Those of these records the asker sees: one that is hidden is missing, as one that is
    gone is."""
    await looked(db, sight)
    refs = await _refs_named(db, sight, names)
    seen = await visible_refs(db, sight, [ref.id for ref in refs])
    # Two connections may read one record.
    at = {_named(sight, seen[ref.id]): seen[ref.id] for ref in reversed(refs) if ref.id in seen}
    return {name: _card(sight, ref) for name, ref in at.items()}


async def as_note(db: AsyncSession, sight: WorldSight, row: m.WorldNote, at: Spot) -> Note:
    """A note at this record, as the asker sees it. Asks no system."""
    [told], _ = await _told_notes(db, sight, [row], [at.ref])
    return told


async def note(
    db: AsyncSession, sight: WorldSight, note_id: uuid.UUID
) -> tuple[m.WorldNote, Note] | None:
    """A note and how the asker sees it. None: it is not there, or it or its record is
    hidden."""
    found = await notes.readable(db, sight, note_id)
    refs = await _refs_named(db, sight, [notes.record_of(found)] if found is not None else [])
    seen = await visible_refs(db, sight, {ref.id for ref in refs})
    if found is None or not seen:
        return None
    [told], _ = await _told_notes(db, sight, [found], list(seen.values()))
    return found, told


async def shared_notes(
    db: AsyncSession, sight: WorldSight, *, after: Place | None = None, with_map: bool = True
) -> SharedNotes:
    """What the asker shared out of their own. Of a note whose record is hidden or gone
    only that it has none: the words are theirs, the record is not. `with_map`: off, they
    are told as if the map had nothing."""
    rows = await notes.own_shared(db, sight, after=after, limit=MOST_NOTES + 1)
    page = rows[:MOST_NOTES]
    at = await cards(db, sight, [notes.record_of(one) for one in page]) if with_map else {}
    told = [
        SharedNote(
            id=one.id,
            text=one.text,
            shared_from=one.shared_from or "",
            created_at=one.created_at,
            thing=at.get(notes.record_of(one)),
        )
        for one in page
    ]
    last = page[-1] if len(rows) > MOST_NOTES else None
    return SharedNotes(told, Place(last.created_at, last.id) if last is not None else None)


async def _notes(
    db: AsyncSession, sight: WorldSight, records: Sequence[SeenRef]
) -> tuple[list[Note], bool, Marks]:
    """What was written at these, whether there is more that the asker may see, and what it
    was made from."""
    here = {_named(sight, one) for one in records}
    rows = await notes.shown(db, sight, here, limit=MOST_NOTES + 1)
    told, made_from = await _told_notes(db, sight, rows[:MOST_NOTES], records)
    return told, len(rows) > MOST_NOTES, made_from


async def _told_notes(
    db: AsyncSession, sight: WorldSight, rows: Sequence[m.WorldNote], records: Sequence[SeenRef]
) -> tuple[list[Note], Marks]:
    # Two connections may read one record.
    at = {_named(sight, one): one.id for one in reversed(records)}
    people = {row.member_id for row in rows if row.member_id is not None}
    names = await _names(db, sight, people, {row.agent_id for row in rows if row.agent_id})
    told = [
        Note(
            id=row.id,
            ref_id=at[notes.record_of(row)],
            text=row.text,
            at=row.created_at,
            by_agent=row.by_agent,
            person=names.get(row.member_id) if row.member_id is not None else None,
            agent=names.get(row.agent_id) if row.agent_id is not None else None,
            mine=row.member_id is not None and row.member_id == sight.member_id,
            shared_from=row.shared_from,
        )
        for row in rows
    ]
    if not told:
        return told, frozenset()
    # An agent's note may be older than what says that its run had read such knowledge.
    wrote = {row.run_id for row in rows if row.by_agent}
    unsaid = await (knowledge_there_is(db) if None in wrote else knowledge_not_said(db, wrote))
    # What was written here stays in the house, also in what a run makes of it.
    marks = (entries_of(row.data_rights) for row in rows)
    return told, frozenset({COLLEAGUES}).union(unsaid, *marks)


async def links(
    db: AsyncSession,
    sight: WorldSight,
    ref_id: uuid.UUID,
    kinds: Collection[str],
    *,
    most: int,
    after: Place | None = None,
) -> Links | None:
    """The records of these kinds that are linked to the thing, as `view` has the first of
    them: of a single one from `after` on, and of each at most `most`. None: as there."""
    records = await _records_of(db, sight, ref_id, _what_they_name)
    if not records:
        return None
    theirs = await _naming_them(db, sight, records)
    linked, next_links, _, behind = await _linked(
        db, sight, records, theirs.ids, kinds=kinds, after=after, most=most
    )
    return Links(
        _card(sight, records[0]),
        [Link(how, outward, _card(sight, other)) for how, outward, other in linked],
        sorted(next_links.keys() | (theirs.more & set(kinds))),
        next_links,
        sorted(sight.silent),
        sight.by_own_login,
        _marks(sight, records) | behind,
    )


async def history(
    db: AsyncSession, sight: WorldSight, ref_id: uuid.UUID, *, after: Place | None = None
) -> History | None:
    """What happened to the thing and the records `view` shows with it. None: as there."""
    records = await _records_of(db, sight, ref_id, _what_they_name)
    if not records:
        return None
    theirs = await _naming_them(db, sight, records)
    linked, _, _, behind = await _linked(db, sight, records, theirs.ids, most=MOST_LINKED)
    lines, next_, read = await _history(db, sight, records, linked, after)
    made_from = _marks(sight, records) | behind | read
    return History(lines, next_, sorted(sight.silent), sight.by_own_login, made_from)


async def readers(
    db: AsyncSession, sight: WorldSight, ref_id: uuid.UUID
) -> list[tuple[Card, Readers]] | None:
    """To whom releases show the records of the thing that the asker sees. None: as there."""
    records = await _records_of(db, sight, ref_id, _what_they_name)
    if not records:
        return None
    to = await released_to(db, {(one.source_id, one.entity) for one in records})
    return [(_card(sight, one), to[one.source_id, one.entity]) for one in records]


async def _records_of(
    db: AsyncSession, sight: WorldSight, ref_id: uuid.UUID, also: Also
) -> list[SeenRef]:
    """The records of the thing, first the one it is seen from; none if that is not to be
    seen."""
    around = await _seen_from(db, sight, ref_id, also)
    return _first_of(around, ref_id) if around is not None else []


async def _seen_from(
    db: AsyncSession, sight: WorldSight, ref_id: uuid.UUID, also: Also, *, by_domain: bool = False
) -> Judged | None:
    """What is around the reference. None: it is not to be seen."""
    sight.asking.steps = 3 + STEPS
    await looked(db, sight)
    ref = (await visible_refs(db, sight, [ref_id])).get(ref_id)
    if ref is None:
        return None
    return await judged(db, sight, [ref], by_domain=by_domain, also=also)


def _first_of(around: Judged, ref_id: uuid.UUID) -> list[SeenRef]:
    return [around.seen[ref_id], *(one for one in around.thing(ref_id) if one.id != ref_id)]


async def _what_they_name(
    db: AsyncSession, sight: WorldSight, ids: Collection[uuid.UUID]
) -> list[m.WorldRef]:
    """What names them the systems say (`naming`)."""
    ref, link = m.WorldRef, m.WorldLink
    to = select(link.to_ref_id).where(one_of(link.from_ref_id, ids))
    return list(await db.scalars(select(ref).where(ref.id.in_(to), askable(sight))))


async def _around(
    db: AsyncSession, sight: WorldSight, ids: Collection[uuid.UUID]
) -> list[m.WorldRef]:
    """What these name, and the other sides of what was said of them."""
    here = list(await db.scalars(select(m.WorldRef).where(one_of(m.WorldRef.id, ids))))
    sides = [other for _, other, _ in await _said_of(db, sight, here)]
    return [*await _what_they_name(db, sight, ids), *await _refs_named(db, sight, sides)]


_Linked = tuple[LinkKind, bool, SeenRef]


def _rank(ref: SeenRef) -> tuple[bool, float, uuid.UUID]:
    """Where a record is among the linked ones of its kind: open and new ones first."""
    return not ref.is_open, -_time(ref), ref.id


async def _naming_them(
    db: AsyncSession, sight: WorldSight, records: Sequence[SeenRef]
) -> AllNaming:
    """What a record names itself is little. Of the many that name it the systems know
    which are the person's."""
    if not sight.own:
        return AllNaming(set(), frozenset(), False)
    found = await all_naming(db, sight, records)
    return replace(found, ids=found.ids | await persons_named(db, sight))


def _ends(records: Sequence[SeenRef], outward: bool, *where: ColumnElement[bool]) -> Select[Any]:
    """The links of a thing to others, each with the reference at its other end: the ones
    it names (`outward`), or the ones that name it."""
    link, ref = m.WorldLink, m.WorldRef
    ids = {one.id for one in records}
    # Which record it names, a bare one does not tell.
    telling = {one.id for one in records if not one.bare}
    both: tuple[Any, Any] = (link.from_ref_id, link.to_ref_id)
    near, far = both if outward else both[::-1]
    return (
        select(link.kind.label("link"), literal(outward).label("outward"), ref.id)
        .join(ref, ref.id == far)
        .where(one_of(near, telling if outward else ids), not_(one_of(far, ids)), *where)
    )


async def _open(
    db: AsyncSession, sight: WorldSight, records: Sequence[SeenRef], theirs: Collection[uuid.UUID]
) -> tuple[list[SeenRef], bool]:
    """The open ones of all that is linked to the thing, the soonest due first, and whether
    there are more. `theirs`: as for `_linked`."""
    ref = m.WorldRef
    # Several connections may have read one record.
    ways: list[tuple[ColumnElement[bool], ColumnElement[bool], int | None]]
    ways = [(visible(sight), visible(sight), (MOST_OPEN + 1) * max(len(sight.places), 1))]
    if sight.own:
        ways.append((true(), one_of(ref.id, theirs), None))
    rows: dict[uuid.UUID, m.WorldRef] = {}
    for out, back, most in ways:
        ends = union_all(_ends(records, True, out), _ends(records, False, back)).subquery()
        found = await db.scalars(
            select(ref)
            .where(ref.id.in_(select(ends.c.id)), ref.is_open.is_(True))
            .order_by(ref.due_on.nulls_last(), ref.changed_there.desc(), ref.id)
            .limit(most)
        )
        rows |= {one.id: one for one in found}
    seen, _ = await known(db, sight, list(rows.values()))
    opened: dict[Any, SeenRef] = {}
    for one in sorted((one for one in seen if one.is_open), key=_due):
        opened.setdefault(_record_of(sight, one), one)
    return list(opened.values())[:MOST_OPEN], len(opened) > MOST_OPEN


def _due(ref: SeenRef) -> tuple[dt.date, float, uuid.UUID]:
    return ref.due_on or dt.date.max, -_time(ref), ref.id


async def _linked(
    db: AsyncSession,
    sight: WorldSight,
    records: Sequence[SeenRef],
    theirs: Collection[uuid.UUID],
    *,
    most: int,
    kinds: Collection[str] = (),
    after: Place | None = None,
) -> tuple[list[_Linked], dict[str, Place], list[str], Marks]:
    """The visible records linked to those of a thing, open and new ones first; by the
    kinds of which there are more, where they go on; and what the thing is to them, a
    customer or a supplier: an invoice nobody may see makes nobody one. Last what all that
    was made from. `theirs`: whom `_naming_them` has. `most`: of each kind. `kinds`: only
    these, and of a single one from `after` on."""
    link, ref = m.WorldLink, m.WorldRef
    ids = {one.id for one in records}
    of_kinds = [ref.kind.in_(kinds)] if kinds else []

    def ends(outward: bool, where: ColumnElement[bool]) -> Select[Any]:
        found = _ends(records, outward, *of_kinds, where)
        return found.add_columns(ref.kind, ref.is_open, ref.changed_there)

    first = ("is_open", "changed_there", "id", "link", "outward")

    async def of(
        out: ColumnElement[bool], back: ColumnElement[bool], per_kind: int | None
    ) -> list[tuple[LinkKind, bool, m.WorldRef]]:
        rows = union_all(ends(True, out), ends(False, back)).subquery()
        found = select(rows)
        if per_kind is not None:
            is_open, changed, *rest = (rows.c[name] for name in first)
            # What is neither open nor closed is among the closed ones, as in `_rank`.
            closed = not_(func.coalesce(is_open, false()))
            nth = func.row_number().over(
                partition_by=rows.c.kind, order_by=(closed, changed.desc(), *rest)
            )
            beyond: ColumnElement[bool] = true()
            if after is not None:
                later = or_(changed < after.at, and_(changed == after.at, rows.c.id > after.id))
                beyond = or_(closed, later) if after.is_open else and_(closed, later)
            numbered = select(rows, nth.label("nth")).where(beyond).subquery()
            found = select(numbered).where(numbered.c.nth <= per_kind)
        some = found.subquery()
        return [
            cast(Any, tuple(row))
            for row in await db.execute(
                select(some.c.link, some.c.outward, ref).join(ref, ref.id == some.c.id)
            )
        ]

    # One record may be linked in several ways, and read by two connections.
    wide = 3 * (most + 1)
    rows = await of(visible(sight), visible(sight), wide)
    cut = {name for name, n in Counter(one.kind for _, _, one in rows).items() if n == wide}
    free = {one.id for _, _, one in rows}
    if after is not None:
        # One that another connection read too may have been on an earlier page.
        names = {_named(sight, one) for _, _, one in rows}
        twins = one_of(ref.id, {one.id for one in await _refs_named(db, sight, names)})
        rows += await of(and_(visible(sight), twins), and_(visible(sight), twins), None)
    if sight.own:
        rows += await of(true(), one_of(ref.id, theirs), None)
    # A private person who names them is one only if something else was seen to name them.
    seen, _ = await known(db, sight, [other for _, _, other in rows])
    there = {one.id: one for one in seen}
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
    links.sort(key=lambda row: (row[2].kind, _rank(row[2]), *row[:2]))
    # Behind the last of a full page there may be more than was looked at.
    full: dict[str, SeenRef] = {}
    for _, _, one in links:
        # Sorted: the last one stays. None, if all were withdrawn meanwhile.
        if one.kind in cut and one.id in free:
            full[one.kind] = one
    passed = (not after.is_open, -after.at.timestamp(), after.id) if after is not None else None
    kept: list[_Linked] = []
    more = {name: _place_of(one) for name, one in full.items()}
    told: set[Any] = set()
    last: dict[str, list[SeenRef]] = defaultdict(list)
    for how, outward, one in links:
        if (name := _record_of(sight, one)) in told:
            continue
        told.add(name)
        if passed is not None and _rank(one) <= passed:
            continue
        if one.kind in full and _rank(one) > _rank(full[one.kind]):
            continue
        if len(last[one.kind]) == most:
            more[one.kind] = _place_of((last[one.kind] or [one])[-1])
            continue
        last[one.kind].append(one)
        kept.append((how, outward, one))
    return kept, more, sorted(roles), frozenset(behind)


def _place_of(ref: SeenRef) -> Place:
    return Place(ref.changed_there, ref.id, bool(ref.is_open))


def _time(ref: SeenRef) -> float:
    return ref.changed_there.timestamp()


async def _corrections(
    db: AsyncSession, sight: WorldSight, records: Sequence[SeenRef]
) -> tuple[list[Correction], list[SeenRef]]:
    """What was said of the thing's records, and the other sides. Of one whose other side
    is hidden, or no longer on the map, nothing."""
    here = {_named(sight, one): one for one in records}
    found = {(mine, other): verdict for mine, other, verdict in await _said_of(db, sight, records)}
    others = await _refs_named(db, sight, [other for _, other in found])
    # The step that found the records has asked about them (`_around`).
    seen, _ = await known(db, sight, others)
    there: dict[tuple[Any, ...], SeenRef] = {}
    for one in seen:
        there.setdefault((*sight.places[one.source_id], one.entity, one.record_id), one)
    said_of = [
        Correction(here[mine].id, _card(sight, there[other]), cast(Any, verdict))
        for (mine, other), verdict in found.items()
        if other in there
    ]
    return said_of, list(there.values())


def _named(sight: WorldSight, ref: m.WorldRef | SeenRef) -> Name:
    return (*sight.places[ref.source_id], ref.entity, ref.record_id)


async def _said_of(
    db: AsyncSession, sight: WorldSight, records: Sequence[m.WorldRef | SeenRef]
) -> list[tuple[Name, Name, str]]:
    """What was said of these: which of them, the other side, and the verdict. Within
    them both sides find it, and it is there once."""
    said = m.WorldCorrection
    here = {_named(sight, one) for one in records}
    a = (said.a_system_key, said.a_target, said.a_entity, said.a_record_id)
    b = (said.b_system_key, said.b_target, said.b_entity, said.b_record_id)
    found: dict[tuple[Name, Name], str] = {}
    for mine, theirs in ((a, b), (b, a)):
        rows = await db.execute(
            select(*mine, *theirs, said.verdict)
            .where(said.tenant_id == sight.tenant_id, tuple_(*mine).in_(here))
            .order_by(said.id)
        )
        for *sides, verdict in rows:
            one, other = cast(Name, tuple(sides[:4])), cast(Name, tuple(sides[4:]))
            if (other, one) not in found:
                found[one, other] = verdict
    return [(*sides, verdict) for sides, verdict in found.items()]


async def _refs_named(
    db: AsyncSession, sight: WorldSight, names: Collection[Name]
) -> list[m.WorldRef]:
    """Also of no names: one more statement would tell of a hidden side."""
    ref, source = m.WorldRef, m.WorldSource
    rows = await db.scalars(
        select(ref)
        .join(source, source.id == ref.source_id)
        .where(
            tuple_(source.system_key, source.target, ref.entity, ref.record_id).in_(set(names)),
            askable(sight),
        )
        .order_by(ref.id)
    )
    return list(rows)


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
    sight.asking.steps = 3
    await looked(db, sight)
    limit = max(1, min(limit, MOST_CHANGES))
    ref = m.WorldRef
    of_kind = one_of(ref.kind, kinds) if kinds else true()
    about: dict[uuid.UUID, SeenRef] = {}
    beside = False
    if sight.own:
        theirs, beside = await newest(db, sight, since, kinds)
        theirs |= await persons_named(db, sight)
        rows = await db.scalars(select(ref).where(one_of(ref.id, theirs), of_kind))
        about = {one.id: one for one in await _confirmed_if_private(db, sight, list(rows))}
    ways = [and_(one_of(ref.id, about), _told_of(about.values()))] if about else []
    free = and_(visible(sight, looked_up=False), of_kind)
    # Few are looked up one by one: among all the events there is little of them.
    few = list(await db.scalars(select(ref.id).where(free).limit(_FEW + 1)))
    many = len(few) > _FEW
    if few:
        ways.append(free if many else one_of(ref.id, few))
    lines: list[Line] = []
    next_, read = None, frozenset[str]()
    if ways:
        lines, next_, read = await _lines(
            db, sight, or_(*ways), about, limit=limit, since=since, free=free if many else None
        )
    made_from = sight.own_marks | read if lines else everything(sight)
    more = beside or next_ is not None
    return Changes(lines, more, sorted(sight.silent), sight.by_own_login, made_from)


async def _confirmed_if_private(
    db: AsyncSession, sight: WorldSight, theirs: Sequence[m.WorldRef]
) -> list[SeenRef]:
    """`confirmed`, of what the systems have just named. That is left to do only where a
    kind the login decides about may have private persons."""
    if any(
        own.world.entities[kind].only_when_linked
        for own in sight.own.values()
        for kind in own.kinds
    ):
        return await confirmed(db, sight, theirs)
    return (await known(db, sight, theirs))[0]


async def readable_events(
    db: AsyncSession, sight: WorldSight, event_ids: Collection[uuid.UUID]
) -> set[uuid.UUID]:
    """Those of these events that hold nothing the asker may not see. Whether they see the
    record is still to be asked."""
    event = m.WorldEvent
    return set(
        await db.scalars(
            select(event.id).where(
                event.tenant_id == sight.tenant_id, one_of(event.id, event_ids), _may_read(sight)
            )
        )
    )


async def happened(
    db: AsyncSession,
    sight: WorldSight,
    seen: Mapping[uuid.UUID, SeenRef],
    *,
    after: Place | None = None,
) -> History:
    """These events, the newest first, a page from `after` on. `seen`: by the event's id, the
    record as the asker sees it, maybe by another connection than the one that told of it."""
    event = m.WorldEvent
    rows = await db.execute(select(event.id, event.ref_id).where(one_of(event.id, seen)))
    about = {ref_id: seen[id_] for id_, ref_id in rows.tuples()}
    of_these = one_of(event.id, seen)
    lines, next_, read = await _lines(db, sight, of_these, about, limit=MOST_EVENTS, after=after)
    return History(lines, next_, sorted(sight.silent), sight.by_own_login, read)


#: Where an event is among all, by time.
_At = tuple[dt.datetime, uuid.UUID]
_Happened = tuple[m.WorldEvent, m.WorldRef]


async def _history(
    db: AsyncSession,
    sight: WorldSight,
    records: Sequence[SeenRef],
    linked: Sequence[_Linked],
    after: Place | None = None,
) -> tuple[list[Line], Place | None, Marks]:
    about = {one.id: one for one in [*records, *(other for _, _, other in linked)]}
    of_these = and_(one_of(m.WorldRef.id, about), _told_of(about.values()))
    return await _lines(db, sight, of_these, about, limit=MOST_EVENTS, after=after)


async def _lines(
    db: AsyncSession,
    sight: WorldSight,
    about: ColumnElement[bool],
    known: Mapping[uuid.UUID, SeenRef],
    *,
    limit: int,
    since: dt.datetime | None = None,
    free: ColumnElement[bool] | None = None,
    after: Place | None = None,
) -> tuple[list[Line], Place | None, Marks]:
    """The newest events of the references `about` holds for, all of them visible, from
    `after` on; where they go on; and what they are made from. `known`: some of these as they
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
    if after is not None:
        beyond = after.at, after.id
        # What two connections read has one time: half of it may be on the page before.
        at_once = base.where(event.happened_at == after.at, event.id >= after.id)
        told |= {_told_as(sight, *row) for row in (await db.execute(at_once)).tuples()}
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
            name = _told_as(sight, happened, one)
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
    events = [happened for happened, _ in kept[:limit]]
    names = await _names(
        db,
        sight,
        {one.member_id for one in events if one.member_id is not None},
        {id_ for one in events if (id_ := uuid_or_none(one.params.get("agent_id")))},
    )
    seen = {**await released(db, sight, [one for _, one in kept[:limit]]), **known}
    lines: list[Line] = []
    made_from: set[str] = set()
    for happened, one in kept[:limit]:
        line = _line(sight, names, happened, seen[one.id])
        lines.append(line)
        made_from |= {seen[one.id].mark, *entries_of(happened.data_rights)}
        if line.person or line.reason:
            made_from.add(COLLEAGUES)  # As of a note (`_told_notes`).
    last = kept[limit - 1][0] if len(kept) > limit else None
    next_ = Place(last.happened_at, last.id) if last is not None else None
    return lines, next_, frozenset(made_from)


def _told_as(sight: WorldSight, happened: m.WorldEvent, one: m.WorldRef) -> Any:
    """The same record read by two connections has everything twice."""
    return _record_of(sight, one), happened.origin.replace(str(one.source_id), "")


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
    db: AsyncSession,
    sight: WorldSight,
    people: Collection[uuid.UUID],
    agents: Collection[uuid.UUID],
) -> dict[uuid.UUID, str]:
    """The names of these, by id, as far as the asker may know them: a colleague's always,
    an agent's where they may look."""
    if not sight.inside:
        return {}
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
    look, field_ = sight.looks.get(ref.source_id, NO_LOOK), said.get("field")
    called = look.field(ref, field_) if field_ else None
    old, new = (look.value(ref, field_, said.get(end)) if field_ else None for end in _ENDS)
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
        field_label=called.text if called is not None else None,
        field_label_translations=called.translations if called is not None else _NO_WORDS,
        old_label=old.text if old is not None else None,
        old_label_translations=old.translations if old is not None else _NO_WORDS,
        new_label=new.text if new is not None else None,
        new_label_translations=new.translations if new is not None else _NO_WORDS,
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
    record on the way is none. Or a system that would show it is silent
    (`WorldSight.silent`). From both ends, the one with less to look at first."""
    steps = max(0, min(steps, MOST_STEPS))
    # The last link is no step: it only leads to what is known.
    sight.asking.steps = 2 + STEPS + max(steps - 1, 0) * (1 + STEPS)
    sight.asking.within_s = PATH_WITHIN_S
    await looked(db, sight)
    ends = await visible_refs(db, sight, {a, b})
    if ends.keys() != {a, b}:
        return None
    one, other = _Side({a: None}, {a: ends[a]}), _Side({b: None}, {b: ends[b]})
    await _with_the_same(db, sight, one, other)
    for left in range(steps, -1, -1):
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
        if left > 1:
            await _with_the_same(db, sight, side)
        side.seen |= side.frontier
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
    # What the frontier names was asked about with it, and the last link leads to what the
    # other side has seen.
    seen = {one.id: one for one in (await known(db, sight, list(rows)))[0]}
    side.frontier = {}
    for before, to, kind, outward in moves:
        if to not in seen or to in side.came or (seen[to].bare and not outward):
            continue
        side.came[to] = (before, cast(LinkKind, kind), outward)
        side.frontier[to] = seen[to]


async def _with_the_same(db: AsyncSession, sight: WorldSight, *sides: _Side) -> None:
    """Add what is one thing with the frontiers: that is no step."""
    refs = {id_: ref for side in sides for id_, ref in side.frontier.items()}
    around = await judged(db, sight, refs.values(), also=_what_they_name)
    for side in sides:
        for id_ in sorted(side.frontier):
            for ref in around.thing(id_):
                if ref.id not in side.came:
                    side.came[ref.id] = (id_, None, True)
                    side.frontier[ref.id] = ref
        side.seen |= side.frontier


# ------------------------------------------------------------------- suggestions


async def suggestions(db: AsyncSession, sight: WorldSight) -> Suggested:
    """Pairs that may be the same thing, for a person to say, unless somebody has. Both
    sides visible: one alone would tell that there is another."""
    sight.asking.steps = 3 + STEPS
    await looked(db, sight)
    found = await _released_suggestions(db, sight)
    if sight.own:
        # Which of the stored ones are the person's, could only be guessed. One pass, as
        # each asks the systems.
        ref = m.WorldRef
        some = {one.id for _, *both in _best(found) for one in both}
        some |= await with_keys(db, sight, MOST_ASKED) | await persons_named(db, sight)
        rows = await db.scalars(select(ref).where(one_of(ref.id, some)))
        found = await _suggested(db, sight, list(rows))
    best = _best(found)
    made_from = _marks(sight, (ref for _, *both in best for ref in both))
    made_from = made_from if best else everything(sight)
    return Suggested(
        [pair for pair, _, _ in best], sorted(sight.silent), sight.by_own_login, made_from
    )


_Pair = tuple[Suggestion, SeenRef, SeenRef]


def _place(one: SeenRef, other: SeenRef) -> tuple[str, uuid.UUID, uuid.UUID]:
    """Where a suggestion is among all. `one` has the smaller id."""
    return one.name.lower(), one.id, other.id


def _best(found: Mapping[frozenset[Any], _Pair]) -> list[_Pair]:
    return sorted(found.values(), key=lambda row: _place(*row[1:]))[:MOST_SUGGESTED]


async def _suggested(
    db: AsyncSession, sight: WorldSight, refs: Sequence[m.WorldRef]
) -> dict[frozenset[Any], _Pair]:
    """The suggestions around `refs`, each pair of records once."""
    seen = await confirmed(db, sight, refs)
    return _pairs_of(sight, await judged(db, sight, seen, by_domain=True))


def _pairs_of(
    sight: WorldSight, around: Judged, *, of: Collection[uuid.UUID] | None = None
) -> dict[frozenset[Any], _Pair]:
    """The suggestions in what was looked at. `of`: only those of these records, whose side
    comes first."""
    found: dict[frozenset[Any], _Pair] = {}
    for (a, b), join in around.joins.items():
        # Of others not everything that joins them was looked at.
        if join.certainty != "likely" or not {a, b} & around.followed:
            continue
        one, other = around.seen[a], around.seen[b]
        if (a, b) in around.decided or other in around.thing(a):
            continue
        if of is not None and a not in of:
            if b not in of:
                continue
            one, other = other, one
        pair = Suggestion(_card(sight, one), _card(sight, other), cast(Reason, join.rule))
        _add(found, sight, (pair, one, other))
    return found


def _add(found: dict[frozenset[Any], _Pair], sight: WorldSight, pair: _Pair) -> None:
    """Of a record that was read twice always the same one, in whatever order they come."""
    name = frozenset(_record_of(sight, one) for one in pair[1:])
    if name not in found or _place(*pair[1:]) < _place(*found[name][1:]):
        found[name] = pair


async def _released_suggestions(db: AsyncSession, sight: WorldSight) -> dict[frozenset[Any], _Pair]:
    """The first `MOST_SUGGESTED` between records that releases show, and maybe some after
    them: which, hidden records decide. What is stored only says where to look: the pairs
    that may be one over all records, and what hidden records took out of these (`_crowded`,
    `_held_together`).

    Many of them are nothing for this asker, and how many, hidden records decide too. So no
    list of them is ever cut: they are gone through until enough are found that nothing left
    can come before."""
    sight = replace(sight, own={})
    ref = m.WorldRef
    there = [*await maybe_alike(db, sight), *(await db.execute(_crowded(sight))).tuples()]
    left = sorted((name.lower(), id_, other) for id_, name, other in there)
    found = await _suggested(db, sight, await _held_together(db, sight))
    size, at = MOST_ASKED // 2, 0
    while at < len(left):
        # What is found from here on comes from a record at this place or later.
        if sum(_place(*pair[1:]) < left[at] for pair in found.values()) >= MOST_SUGGESTED:
            break
        ids = {id_ for _, *both in left[at : at + size] for id_ in both}
        rows = await db.scalars(select(ref).where(one_of(ref.id, ids)))
        for pair in (await _suggested(db, sight, list(rows))).values():
            _add(found, sight, pair)
        at, size = at + size, size * 4
    return found


def _crowded(sight: WorldSight) -> Select[tuple[uuid.UUID, str, uuid.UUID]]:
    """The released records that share a key with more than may be alike, though not with
    so many that may be seen: all holders count for what is stored, the visible ones for what
    is told. Each beside itself, as if it were a pair."""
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
        select(crowded, ref.id, ref.name, ref.source_id)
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
    alike = or_(some.c.beside <= joins.MOST_ALIKE, some.c.beside < some.c.shown)
    return (
        select(some.c.id, some.c.name, some.c.id)
        .where(some.c.shown < some.c.held, some.c.shown <= joins.MOST_HELD)
        .where(some.c.shown > 1, alike)
        .distinct()
    )


async def _held_together(db: AsyncSession, sight: WorldSight) -> Sequence[m.WorldRef]:
    """What may be seen of the things that are joined for certain only with something
    hidden in view: without it, some of it may be a suggestion. Somebody joined them to
    a hidden record, or one is a company below somebody hidden, who may be one too."""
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
    return rows.all()


__all__ = [
    "Changes",
    "Found",
    "History",
    "Links",
    "Listed",
    "Suggested",
    "Suggestion",
    "Thing",
    "Way",
    "as_note",
    "cards",
    "changes",
    "happened",
    "history",
    "links",
    "note",
    "path",
    "readable_events",
    "readers",
    "search",
    "seen_without_asking",
    "spot",
    "suggestions",
    "things",
    "view",
    "visible_refs",
]

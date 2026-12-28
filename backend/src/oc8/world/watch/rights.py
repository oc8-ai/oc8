"""What has to be asked before anybody is told of a hit.

The matcher looks among all there is. That something fits may rest on records, links and
joins that whoever watches may not see, and to tell them would tell of these; or it may fit
for somebody else alone. So each of the following has to hold as they see the map
(`Needed.holds`), which is as their own page of the thing shows it (`world.read.history`):

- the record it happened to, the field that changed, and with "only open ones" whether it is
  open;
- of a watch on a thing: the thing, and the link that connects the record with it, or that
  the two are one thing. If it was made, that they are not: a thing's own `created` is none;
- of a link condition: the linked record, the link, that it is open if that is asked for,
  and on a list the company, person or project on the way with its link. And that it is
  neither the record it happened to nor the thing.

Often there are several ways, and one is enough. They are looked up as they are now: what is
no longer so is not told.

Of what `needed` finds nothing is ever to be cut without `shown`: how much of it is hidden
would decide whether they are told. First `shown_to`, the one place here that asks systems,
then `needed` with it: that looks only among what they see, and a limit counts only this."""

from __future__ import annotations

import uuid
from collections import defaultdict
from collections.abc import Callable, Collection, Iterator, Mapping, Sequence
from dataclasses import dataclass, replace
from typing import Final

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m
from oc8.db.lists import one_of
from oc8.world import read
from oc8.world.joins import Name
from oc8.world.looks import looked
from oc8.world.sight import SeenRef, WorldSight, all_naming, askable, known, persons_named
from oc8.world.things import STEPS, judged
from oc8.world.watch.around import (
    FURTHER,
    Condition,
    Link,
    Met,
    Shown,
    Things,
    condition_of,
    met,
    named,
    systems_of,
    things,
)
from oc8.world.watch.contract import WatchOn

#: Whether two records that are both seen are one thing for the asker (`world.things.judged`).
OneThing = Callable[[uuid.UUID, uuid.UUID], bool]

#: The most records of a kind that an own login adds in one round, and as many open ones.
_MOST_NAMING: Final = 2000

_BETWEEN: Final = text("""
    SELECT from_ref_id, to_ref_id FROM world_link
    WHERE from_ref_id = ANY (CAST(:some AS uuid[])) AND to_ref_id = ANY (CAST(:others AS uuid[]))
    UNION
    SELECT from_ref_id, to_ref_id FROM world_link
    WHERE from_ref_id = ANY (CAST(:others AS uuid[])) AND to_ref_id = ANY (CAST(:some AS uuid[]))
""")


@dataclass(frozen=True, slots=True)
class Way:
    """All of this together."""

    sees: frozenset[uuid.UUID] = frozenset()
    #: Known from the record that names the other.
    links: tuple[Link, ...] = ()
    one_thing: tuple[tuple[uuid.UUID, uuid.UUID], ...] = ()
    is_open: frozenset[uuid.UUID] = frozenset()
    #: Of a condition the linked record.
    witness: uuid.UUID | None = None
    #: These are not one thing.
    apart: tuple[tuple[uuid.UUID, uuid.UUID], ...] = ()

    def holds(self, seen: Mapping[uuid.UUID, SeenRef], one_thing: OneThing) -> bool:
        return (
            self.sees <= seen.keys()
            and all(not seen[link.names].bare for link in self.links)
            and all(seen[id_].is_open is True for id_ in self.is_open)
            and all(a == b or one_thing(a, b) for a, b in self.one_thing)
            and not any(a == b or one_thing(a, b) for a, b in self.apart)
        )


@dataclass(frozen=True, slots=True)
class Needed:
    """What whoever watches has to see to be told of one event."""

    #: The record it happened to, as each connection that reads it has it: one is enough.
    record: tuple[uuid.UUID, ...]
    #: The field that changed.
    field: str | None
    #: Told only as the record is open, or was.
    tells_open: bool
    #: How each of `record` belongs to the watched thing. None: the watch is on a list.
    belongs: Mapping[uuid.UUID, tuple[Way, ...]] | None
    #: How the link condition holds. None: there is none.
    condition: tuple[Way, ...] | None

    def refs(self) -> frozenset[uuid.UUID]:
        """All to ask about, in one question: `needed` was told what they see (`shown`), or
        this may be thousands."""
        return frozenset(self.record).union(*(way.sees for way in self._ways()))

    def judged(self) -> frozenset[uuid.UUID]:
        """Those of `refs` of which `holds` asks what is one thing with them: `one_thing(a, b)`
        always with one of these as `a`."""
        pairs = (pair for way in self._ways() for pair in (*way.one_thing, *way.apart))
        return frozenset({*self.record, *(a for a, _ in pairs)})

    def holds(self, seen: Mapping[uuid.UUID, SeenRef], one_thing: OneThing) -> bool:
        """`seen`: those of `refs` that the asker sees, and nothing else."""
        return any(self._of(id_, seen, one_thing) for id_ in self.record if id_ in seen)

    def _of(self, id_: uuid.UUID, seen: Mapping[uuid.UUID, SeenRef], one_thing: OneThing) -> bool:
        if not self._is_told(seen[id_]):
            return False
        if self.belongs is not None and not any(
            way.holds(seen, one_thing) for way in self.belongs[id_]
        ):
            return False
        return self.condition is None or any(
            way.holds(seen, one_thing)
            and way.witness != id_
            and not (way.witness is not None and one_thing(id_, way.witness))
            for way in self.condition
        )

    def _is_told(self, ref: SeenRef) -> bool:
        if ref.bare or (self.field is not None and self.field in ref.lacks):
            return False
        return not self.tells_open or ref.is_open is not None

    def _ways(self) -> Iterator[Way]:
        yield from self.condition or ()
        for ways in (self.belongs or {}).values():
            yield from ways


async def shown_to(
    db: AsyncSession,
    sight: WorldSight,
    ons: Collection[WatchOn],
    hits: Sequence[tuple[WatchOn, uuid.UUID]],
) -> Shown:
    """What the member sees around `hits`, for `needed`. `ons`: all the watches that are
    asked about, whether anything fits them or not. How often the systems are asked hangs on
    these alone, and without a login of their own none is. What the database is asked hangs
    on what they see besides: a hit they may not know of, by its record or by what the event
    holds, is here as if it were none. `db` must not have written anything.

    Only the systems are asked that have the kinds the watches are about. All further
    questions about these hits go by `Shown.sight`, which knows no others: else one that is
    dead would hold up and put in doubt what has nothing to do with it."""
    conditions = [on for on in ons if on.link_kind is not None]
    lists = any(on.list_kind is not None for on in conditions)
    # Seen; what is one thing, what names them and maybe the open ones, once more for a list;
    # and of whoever asks with it what is seen and what is one thing.
    rounds = 2 if lists else 1 if conditions else 0
    sight.asking.steps = 1 + (rounds * (STEPS + 2) or STEPS) + 1 + STEPS
    # As a path, and for the same reason.
    sight.asking.within_s = read.PATH_WITHIN_S
    await looked(db, sight)
    asks = frozenset[uuid.UUID]().union(*(systems_of(sight, on) for on in ons))
    readable = await read.readable_events(db, sight, {id_ for _, id_ in hits})
    sight = replace(sight, own={id_: own for id_, own in sight.own.items() if id_ in asks})
    events = await _events(db, sight.tenant_id, readable)
    things_ = {on.record_ref for on in ons if on.record_ref is not None}
    at = await named(db, sight.tenant_id, things_ | {one.name for one in events.values()})
    seen = await read.visible_refs(db, sight, {id_ for ids in at.values() for id_ in ids})
    asked = tuple(ons), frozenset(readable), frozenset(seen)
    if not sight.own:
        return Shown(sight, frozenset(), *asked)
    of_lists = {id_ for on, id_ in hits if on.link_kind is not None and on.list_kind is not None}
    begun = things_ | {events[id_].name for id_ in of_lists & events.keys()}
    first = {id_: seen[id_] for name in begun for id_ in at[name] if id_ in seen}
    if not conditions:
        return Shown(sight, frozenset((await judged(db, sight, [*first.values()])).seen), *asked)
    theirs, beside, is_cut = await _around(db, sight, first, conditions, on_way=lists)
    if lists:
        further = {id_: ref for id_, ref in beside.items() if ref.kind in FURTHER}
        listed = [on for on in conditions if on.list_kind is not None]
        found, _, is_cut_too = await _around(db, sight, further, listed, on_way=False)
        theirs, is_cut = theirs | found, is_cut or is_cut_too
    return Shown(sight, frozenset(theirs | seen.keys()), *asked, is_cut)


async def _around(
    db: AsyncSession,
    sight: WorldSight,
    seen: Mapping[uuid.UUID, SeenRef],
    conditions: Collection[WatchOn],
    *,
    on_way: bool,
) -> tuple[set[uuid.UUID], dict[uuid.UUID, SeenRef], bool]:
    """What the member sees of what is one thing with them, and of what is linked to that
    and matters for `conditions`; the latter once more by itself; and whether more of it was
    left out. `on_way`: also what a list looks beyond. As `read.history`: what names a record
    the systems say, as a list of all there is would tell them of hidden ones."""
    around = await judged(db, sight, list(seen.values()), also=_named_by)
    whole = {one.id: one for id_ in seen for one in around.thing(id_)}
    kinds = {on.link_kind for on in conditions if on.link_kind} | {*(FURTHER if on_way else ())}
    naming = await all_naming(db, sight, [*whole.values()], kinds=kinds, most=_MOST_NAMING)
    is_cut = (on_way and not naming.more.isdisjoint(FURTHER)) or any(
        naming.more_open if on.link_open else on.link_kind in naming.more for on in conditions
    )
    beside = naming.ids | await persons_named(db, sight)
    rows = list(await _named_by(db, sight, [id_ for id_, ref in whole.items() if not ref.bare]))
    rows += await db.scalars(select(m.WorldRef).where(one_of(m.WorldRef.id, beside)))
    linked = {ref.id: ref for ref in (await known(db, sight, rows))[0]}
    return {*around.seen, *linked}, linked, is_cut


async def _named_by(
    db: AsyncSession, sight: WorldSight, ids: Collection[uuid.UUID]
) -> Sequence[m.WorldRef]:
    """What these name."""
    ref, link = m.WorldRef, m.WorldLink
    to = select(link.to_ref_id).where(one_of(link.from_ref_id, ids))
    return (await db.scalars(select(ref).where(ref.id.in_(to), askable(sight)))).all()


@dataclass(frozen=True, slots=True)
class _Event:
    name: Name
    #: The field that changed.
    field: str | None
    is_made: bool


async def _events(
    db: AsyncSession, tenant_id: uuid.UUID, ids: Collection[uuid.UUID]
) -> dict[uuid.UUID, _Event]:
    event, ref, source = m.WorldEvent, m.WorldRef, m.WorldSource
    rows = await db.execute(
        select(
            event.id,
            source.system_key,
            source.target,
            ref.entity,
            ref.record_id,
            event.params["field"].astext,
            event.what,
        )
        .join(ref, ref.id == event.ref_id)
        .join(source, source.id == ref.source_id)
        .where(event.tenant_id == tenant_id, one_of(event.id, ids))
    )
    return {
        id_: _Event((system, target, entity, record), field, what == "created")
        for id_, system, target, entity, record, field, what in rows.tuples()
    }


async def needed(
    db: AsyncSession,
    tenant_id: uuid.UUID,
    hits: Sequence[tuple[WatchOn, uuid.UUID]],
    *,
    shown: Shown | None = None,
) -> list[Needed | None]:
    """For each hit, of its watch and the id of its event. None: the event is gone. `shown`:
    what the member sees (`shown_to` of the same hits); then nothing hidden is in the answer,
    None is also an event they may not read, and of the ways to a condition there are so many
    that all may be asked about. A record they do not see is none that `holds` finds. Without
    `shown` a customer may have thousands of ways, such as to "has an invoice"."""
    ids = {id_ for _, id_ in hits}
    ons = [on for on, _ in hits]
    if shown is not None:
        # All the watches, or it would show that something hidden fits one.
        ids, ons = ids & shown.events, [*shown.ons]
    events = await _events(db, tenant_id, ids)
    on_things = {on.record_ref for on in ons if on.record_ref is not None}
    at = await named(db, tenant_id, on_things | {one.name for one in events.values()})
    if shown is not None:
        at = {name: some & shown.records for name, some in at.items()}
    begun = {id_ for name in on_things for id_ in at[name]}
    whole = await things(db, tenant_id, begun, shown=shown)
    records = {id_ for one in events.values() for id_ in at[one.name]}
    links = await _between(db, records, {x for id_ in begun for x in whole.of(id_)})
    conditions = {
        n: condition
        for n, (on, id_) in enumerate(hits)
        if id_ in events and (condition := _condition(on, at, events[id_].name)) is not None
    }
    of_things = [one for on in ons if (one := condition_of(on, at)) is not None]
    asked = [one for one in (*of_things, *conditions.values()) if one.at]
    ways = {
        condition: tuple(way for one in found for way in _ways_of(condition, one))
        for condition, found in (
            await met(db, tenant_id, asked, every_way=True, shown=shown)
        ).items()
    }
    found: list[Needed | None] = []
    for n, (on, id_) in enumerate(hits):
        if id_ not in events:
            found.append(None)
            continue
        event = events[id_]
        record = tuple(sorted(at[event.name]))
        if not record:
            # They do not see it. To ask about the rest would show that it is there.
            found.append(Needed((), event.field, on.open_only, None, None))
            continue
        belongs = None
        if on.record_ref is not None:
            starts = sorted(at[on.record_ref])
            belongs = {
                ref: tuple(_belonging(ref, starts, whole, links, event.is_made)) for ref in record
            }
        held = ways.get(conditions[n], ()) if n in conditions else None
        found.append(Needed(record, event.field, on.open_only, belongs, held))
    return found


def _condition(
    on: WatchOn, at: Mapping[Name, frozenset[uuid.UUID]], record: Name
) -> Condition | None:
    if on.link_kind is None or on.record_ref is not None:
        return condition_of(on, at)
    return Condition(at[record], True, on.link_kind, bool(on.link_open))


def _belonging(
    one: uuid.UUID,
    starts: Sequence[uuid.UUID],
    whole: Things,
    links: Mapping[uuid.UUID, Sequence[tuple[Link, uuid.UUID]]],
    is_made: bool,
) -> Iterator[Way]:
    for start in starts:
        around = whole.of(start)
        if one in around and not is_made:
            yield Way(frozenset({one, start}), one_thing=((start, one),))
        apart = ((start, one),) if is_made else ()
        for link, holder in links.get(one, ()):
            if holder in around:
                sees = frozenset({one, start, holder})
                yield Way(sees, (link,), ((start, holder),), apart=apart)


def _ways_of(condition: Condition, one: Met) -> Iterator[Way]:
    place = one.place
    is_open = frozenset({one.witness} if condition.is_open else ())
    for start in sorted(condition.at):
        sees = {start, place.holder, one.witness}
        if place.link is None:
            same, apart = ((start, place.holder),), ((start, one.witness),)
            yield Way(frozenset(sees), (one.link,), same, is_open, one.witness, apart)
        elif place.start is not None and place.beyond is not None:
            sees |= {place.start, place.beyond}
            both = (start, place.start), (place.beyond, place.holder)
            # That it is not the record itself `Needed.holds` asks.
            yield Way(frozenset(sees), (place.link, one.link), both, is_open, one.witness)


async def _between(
    db: AsyncSession, some: set[uuid.UUID], others: set[uuid.UUID]
) -> Mapping[uuid.UUID, Sequence[tuple[Link, uuid.UUID]]]:
    """The links between them, by the one of `some`, with the other end."""
    found: dict[uuid.UUID, list[tuple[Link, uuid.UUID]]] = defaultdict(list)
    for names, to in (
        await db.execute(_BETWEEN, {"some": list(some), "others": list(others)})
    ).tuples():
        for one, other in ((names, to), (to, names)):
            if one in some and other in others:
                found[one].append((Link(names, to), other))
    return found


__all__ = ["Needed", "OneThing", "Way", "needed", "shown_to"]

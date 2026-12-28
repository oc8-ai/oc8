"""What has to be asked before anybody is told of a hit.

The matcher looks among all there is. That something fits may rest on records, links and
joins that whoever watches may not see, and to tell them would tell of these. So each of the
following has to hold as they see the map (`Needed.holds`):

- the record it happened to, the field that changed, and with "only open ones" whether it is
  open;
- of a watch on a thing: the thing, and the link that connects the record with it, or that
  the two are one thing;
- of a link condition: the linked record, the link, that it is open if that is asked for,
  and on a list the company, person or project on the way with its link.

Often there are several ways, and one is enough. They are looked up as they are now: what is
no longer so is not told. Here nobody's rights are asked and no system is."""

from __future__ import annotations

import uuid
from collections import defaultdict
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from typing import Final

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m
from oc8.db.lists import one_of
from oc8.world.joins import Name
from oc8.world.sight import SeenRef
from oc8.world.watch.around import Condition, Link, Met, condition_of, met, named, things
from oc8.world.watch.contract import WatchOn

#: Whether two records that are both seen are one thing for the asker (`world.things.judged`).
OneThing = Callable[[uuid.UUID, uuid.UUID], bool]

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

    def holds(self, seen: Mapping[uuid.UUID, SeenRef], one_thing: OneThing) -> bool:
        return (
            self.sees <= seen.keys()
            and all(not seen[link.names].bare for link in self.links)
            and all(seen[id_].is_open is True for id_ in self.is_open)
            and all(a == b or one_thing(a, b) for a, b in self.one_thing)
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
        """All to ask about, in one question."""
        return frozenset(self.record).union(*(way.sees for way in self._ways()))

    def holds(self, seen: Mapping[uuid.UUID, SeenRef], one_thing: OneThing) -> bool:
        """`seen`: those of `refs` that the asker sees, and nothing else."""

        def some(ways: Sequence[Way]) -> bool:
            return any(way.holds(seen, one_thing) for way in ways)

        if self.condition is not None and not some(self.condition):
            return False
        return any(
            self._is_told(seen[id_]) and (self.belongs is None or some(self.belongs[id_]))
            for id_ in self.record
            if id_ in seen
        )

    def _is_told(self, ref: SeenRef) -> bool:
        if ref.bare or (self.field is not None and self.field in ref.lacks):
            return False
        return not self.tells_open or ref.is_open is not None

    def _ways(self) -> Iterator[Way]:
        yield from self.condition or ()
        for ways in (self.belongs or {}).values():
            yield from ways


async def needed(
    db: AsyncSession, tenant_id: uuid.UUID, hits: Sequence[tuple[WatchOn, uuid.UUID]]
) -> list[Needed | None]:
    """For each hit, of its watch and the id of its event. None: the event is gone. A
    customer may have thousands of ways to a condition such as "has an invoice"."""
    event, ref, source = m.WorldEvent, m.WorldRef, m.WorldSource
    rows = await db.execute(
        select(
            event.id,
            source.system_key,
            source.target,
            ref.entity,
            ref.record_id,
            event.params["field"].astext,
        )
        .join(ref, ref.id == event.ref_id)
        .join(source, source.id == ref.source_id)
        .where(event.tenant_id == tenant_id, one_of(event.id, {id_ for _, id_ in hits}))
    )
    events: dict[uuid.UUID, tuple[Name, str | None]] = {
        id_: ((system, target, entity, record), field)
        for id_, system, target, entity, record, field in rows.tuples()
    }
    on_things = {on.record_ref for on, _ in hits if on.record_ref is not None}
    at = await named(db, tenant_id, on_things | {name for name, _ in events.values()})
    whole = await things(db, tenant_id, {id_ for name in on_things for id_ in at[name]})
    records = {id_ for name, _ in events.values() for id_ in at[name]}
    links = await _between(db, records, {id_ for some in whole.values() for id_ in some})
    conditions = {
        n: condition
        for n, (on, id_) in enumerate(hits)
        if id_ in events and (condition := _condition(on, at, events[id_][0])) is not None
    }
    ways = {
        condition: tuple(way for one in found for way in _ways_of(condition, one))
        for condition, found in (
            await met(db, tenant_id, conditions.values(), every_way=True)
        ).items()
    }
    found: list[Needed | None] = []
    for n, (on, id_) in enumerate(hits):
        if id_ not in events:
            found.append(None)
            continue
        name, field = events[id_]
        record = tuple(sorted(at[name]))
        belongs = None
        if on.record_ref is not None:
            starts = sorted(at[on.record_ref])
            belongs = {one: tuple(_belonging(one, starts, whole, links)) for one in record}
        held = ways.get(conditions[n], ()) if n in conditions else None
        found.append(Needed(record, field, on.open_only, belongs, held))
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
    whole: Mapping[uuid.UUID, frozenset[uuid.UUID]],
    links: Mapping[uuid.UUID, Sequence[tuple[Link, uuid.UUID]]],
) -> Iterator[Way]:
    for start in starts:
        if one in whole[start]:
            yield Way(frozenset({one, start}), one_thing=((start, one),))
        for link, holder in links.get(one, ()):
            if holder in whole[start]:
                yield Way(frozenset({one, start, holder}), (link,), ((start, holder),))


def _ways_of(condition: Condition, one: Met) -> Iterator[Way]:
    place = one.place
    is_open = frozenset({one.witness} if condition.is_open else ())
    for start in sorted(condition.at):
        sees = {start, place.holder, one.witness}
        if place.link is None:
            same, links = ((start, place.holder),), (one.link,)
            yield Way(frozenset(sees), links, same, is_open)
        elif place.start is not None and place.beyond is not None:
            sees |= {place.start, place.beyond}
            both = (start, place.start), (place.beyond, place.holder)
            yield Way(frozenset(sees), (place.link, one.link), both, is_open)


async def _between(
    db: AsyncSession, some: set[uuid.UUID], others: set[uuid.UUID]
) -> Mapping[uuid.UUID, Sequence[tuple[Link, uuid.UUID]]]:
    """The links between them, by the one of `some`, with the other end."""
    if not some or not others:
        return {}
    found: dict[uuid.UUID, list[tuple[Link, uuid.UUID]]] = defaultdict(list)
    for names, to in (
        await db.execute(_BETWEEN, {"some": list(some), "others": list(others)})
    ).tuples():
        for one, other in ((names, to), (to, names)):
            if one in some and other in others:
                found[one].append((Link(names, to), other))
    return found


__all__ = ["Needed", "OneThing", "Way", "needed"]

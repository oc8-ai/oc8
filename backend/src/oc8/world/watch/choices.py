"""What can be watched at a thing or on a list. It is what the connected systems declare
(`world.contract`), so that a system connected later has its own.

Said by declarations and rights alone: that something could be linked, never that it is.
Asks no system."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Final, get_args

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m
from oc8.world.contract import CoreKind, EntityDecl, EventCode
from oc8.world.looks import looked
from oc8.world.sight import SeenRef, WorldSight
from oc8.world.sync import RUNNING

#: Where a list's condition may hold too (`WatchOn.link_kind`).
_ALSO_AT: Final[frozenset[CoreKind]] = frozenset({"company", "person", "project"})
_CODES: Final[tuple[EventCode, ...]] = get_args(EventCode)


@dataclass(frozen=True, slots=True)
class EventChoice:
    kind: str
    what: list[EventCode]


@dataclass(frozen=True, slots=True)
class LinkChoice:
    kind: str
    #: Its records can be open.
    has_open: bool


@dataclass(frozen=True, slots=True)
class Choices:
    events: list[EventChoice]
    links: list[LinkChoice]


@dataclass
class _Declared:
    """Of all the systems that are read, what the person may see."""

    events: dict[str, set[EventCode]] = field(default_factory=lambda: defaultdict(set))
    #: By kind, what a link can lead to or come from.
    beside: dict[str, set[str]] = field(default_factory=lambda: defaultdict(set))
    can_be_open: set[str] = field(default_factory=set)

    def choices(self, events: Mapping[str, set[EventCode]], links: set[str]) -> Choices:
        return Choices(
            [
                EventChoice(kind, [code for code in _CODES if code in events[kind]])
                for kind in sorted(events)
                if events[kind]
            ],
            [LinkChoice(kind, kind in self.can_be_open) for kind in sorted(links)],
        )


async def at_thing(db: AsyncSession, sight: WorldSight, ref: SeenRef) -> Choices:
    """Of its own kind, but not that it was made, and of those that can be linked to it."""
    # By its kind and not by its system: it may be one with a record of another.
    declared = await _declared(db, sight)
    beside = declared.beside[ref.kind]
    events = {kind: declared.events[kind] for kind in beside}
    events[ref.kind] = declared.events[ref.kind] - {"created"}
    return declared.choices(events, beside)


async def on_list(db: AsyncSession, sight: WorldSight, kind: str) -> Choices:
    """Nothing for a kind the person may not see, as for one there is not."""
    declared = await _declared(db, sight)
    beside = declared.beside[kind]
    further = [declared.beside[one] for one in beside & _ALSO_AT]
    return declared.choices({kind: declared.events[kind]}, beside.union(*further))


async def _declared(db: AsyncSession, sight: WorldSight) -> _Declared:
    await looked(db, sight)
    read = await db.scalars(select(m.WorldSource.id).where(m.WorldSource.state.in_(RUNNING)))
    found = _Declared()
    for source_id in read:
        own = sight.own.get(source_id)
        may = {*sight.kinds.get(source_id, ()), *(own.kinds if own is not None else ())}
        look = sight.looks.get(source_id)
        if look is None:
            continue
        entities = {name: decl for name, decl in look.entities.items() if name in may}
        for decl in entities.values():
            for kind in decl.kinds:
                found.events[kind] |= {event.what for event in decl.events}
                if decl.open_when is not None:
                    found.can_be_open.add(kind)
            for near, far in _links(decl):
                if far in entities:
                    for other in entities[far].kinds:
                        found.beside[near].add(other)
                        found.beside[other].add(near)
    return found


def _links(decl: EntityDecl) -> Iterator[tuple[str, str]]:
    """The kinds of its records, each with the entity such a one can name."""
    part = decl.part_of
    # A part names what it belongs to and nothing else.
    whole: Sequence[str] = sorted(decl.kinds - ({part.kind} if part is not None else set()))
    yield from ((kind, link.entity) for kind in whole for link in decl.links)
    if part is not None:
        yield part.kind, part.entity

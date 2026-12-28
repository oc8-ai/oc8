"""Which watches does something that happened fit.

From the event outwards: its record, what that is linked to directly and what may be one
thing with these (`world.watch.around`); then the watches on them, by index. However many
events and watches there are, the number of questions to the database is the same.

It decides nothing about rights. What fits may be of something hidden, and may fit for
somebody else alone: what is one thing hangs on what somebody sees. Whoever watches is told
what their own page shows as "History", and `world.watch.rights` says what has to be asked
for that."""

from __future__ import annotations

import asyncio
import logging
import uuid
from collections import defaultdict
from collections.abc import Collection, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from itertools import batched
from typing import Any, Final, get_args

from sqlalchemy import func, or_, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m
from oc8.db.lists import one_of
from oc8.world.contract import EventCode
from oc8.world.joins import Name
from oc8.world.watch.around import (
    Condition,
    condition_of,
    in_parts,
    linked,
    met,
    named,
    things,
)
from oc8.world.watch.arrivals import Arrived
from oc8.world.watch.contract import WORLD_CHANGED, Hit, WatchOn

logger = logging.getLogger(__name__)

_CODES: Final = frozenset(get_args(EventCode))
#: So many are read before others have their turn in this process.
_AT_ONCE: Final = 500
#: Those that were logged: once is enough.
_unreadable: Final[set[uuid.UUID]] = set()


@dataclass(frozen=True, slots=True)
class Watch:
    id: uuid.UUID
    member_id: uuid.UUID
    #: It starts an agent: a `Trigger`, not a `WorldWatch`.
    is_trigger: bool
    on: WatchOn


#: What the condition of a list is: only open ones, and the kind and state of what is linked.
_Demand = tuple[bool, str | None, bool | None]

#: The watches of members on things, by the thing's name.
_ON_THINGS: Final = text("""
    SELECT asked.n, watch.id
    FROM unnest(CAST(:pairs AS text[]), CAST(:systems AS text[]), CAST(:places AS text[]),
        CAST(:entities AS text[]), CAST(:records AS text[]))
        WITH ORDINALITY AS asked (pair, system_key, target, entity, record_id, n)
    CROSS JOIN LATERAL (
        SELECT id FROM world_watch
        WHERE tenant_id = :tenant AND kind = 'thing' AND ended_at IS NULL
            AND system_key = asked.system_key AND target = asked.target
            AND entity = asked.entity AND record_id = asked.record_id
            AND asked.pair = ANY (events)
        OFFSET 0
    ) AS watch
""")

_DEMANDS: Final = text("""
    SELECT DISTINCT asked.pair, watch.open_only, watch.link_kind, watch.link_open
    FROM unnest(CAST(:kinds AS text[]), CAST(:pairs AS text[])) AS asked (kind, pair)
    CROSS JOIN LATERAL (
        SELECT open_only, link_kind, link_open FROM world_watch
        WHERE tenant_id = :tenant AND kind = 'list' AND ended_at IS NULL
            AND list_kind = asked.kind AND asked.pair = ANY (events)
        OFFSET 0
    ) AS watch
""")

_ON_LISTS: Final = text("""
    SELECT asked.n, watch.id
    FROM unnest(CAST(:kinds AS text[]), CAST(:pairs AS text[]), CAST(:only AS boolean[]),
        CAST(:links AS text[]), CAST(:opens AS boolean[]))
        WITH ORDINALITY AS asked (kind, pair, open_only, link_kind, link_open, n)
    CROSS JOIN LATERAL (
        SELECT id FROM world_watch
        WHERE tenant_id = :tenant AND kind = 'list' AND ended_at IS NULL
            AND list_kind = asked.kind AND asked.pair = ANY (events)
            AND open_only = asked.open_only
            AND link_kind IS NOT DISTINCT FROM asked.link_kind
            AND link_open IS NOT DISTINCT FROM asked.link_open
        OFFSET 0
    ) AS watch
""")


@dataclass
class Matching:
    """The watches that some events may fit, all looked up."""

    watches: dict[uuid.UUID, Watch] = field(default_factory=dict)
    #: By record and what happened to it.
    _things: dict[tuple[uuid.UUID, str], list[Watch]] = field(
        default_factory=lambda: defaultdict(list)
    )
    #: By what happened, and what the lists demand of the record.
    _lists: dict[str, dict[_Demand, list[Watch]]] = field(default_factory=lambda: defaultdict(dict))
    #: By what each condition holds: the names of two records at least, if there are.
    _met: Mapping[Condition, Collection[Name]] = field(default_factory=dict)
    _at: Mapping[Name, frozenset[uuid.UUID]] = field(default_factory=dict)
    #: What was told already, of a record that another connection reads too.
    _told: set[tuple[uuid.UUID, Name, str]] = field(default_factory=set)

    def hits(self, one: Arrived) -> Iterator[Hit]:
        """What fits an event. In the order of arrival, each event once."""
        pair = _pair(one)
        fitting = [
            watch
            for watch in self._things.get((one.ref_id, pair), ())
            if self._is_met(one, condition_of(watch.on, self._at) or True)
        ]
        for demand, watches in self._lists.get(pair, {}).items():
            if self._is_met(one, _demanded(one, demand)):
                fitting += watches
        for watch in fitting:
            told = watch.id, one.record_ref, one.origin
            if told in self._told or not _is_after(one, watch.on):
                continue
            self._told.add(told)
            yield Hit(watch.id, watch.on, one.id, one.record_ref, one.happened_at)

    def _is_met(self, one: Arrived, demanded: bool | Condition) -> bool:
        if not isinstance(demanded, Condition):
            return demanded
        # Not by the very record the event is about.
        return any(name != one.record_ref for name in self._met.get(demanded, ()))


async def matching(db: AsyncSession, tenant_id: uuid.UUID, events: Sequence[Arrived]) -> Matching:
    """`db`: bound by `bind_watch_matcher`."""
    found = Matching()
    # What agents did is told of in codes of its own, and comes from the system as well.
    events = [one for one in events if one.what in _CODES]
    if not events:
        return found
    started = await _started(db, tenant_id)
    on_things = await _on_things(db, tenant_id, events, started)
    demands = await _demands(db, tenant_id, events, started)
    ids = {id_ async for _, _, id_ in in_parts(on_things)}
    found.watches = await _read(db, ids, started)
    found._at = await named(
        db,
        tenant_id,
        {
            watch.on.record_ref
            for watch in found.watches.values()
            if watch.on.record_ref is not None and watch.on.link_kind is not None
        },
    )
    asked: list[bool | Condition | None] = [
        *(condition_of(watch.on, found._at) for watch in found.watches.values()),
        *(_demanded(one, demand) for one in events for demand in demands.get(_pair(one), ())),
    ]
    conditions = [one for one in asked if isinstance(one, Condition)]
    ways = await met(db, tenant_id, conditions)
    found._met = {one: [way.name for way in some] for one, some in ways.items()}
    async for ref_id, pair, id_ in in_parts(on_things):
        if id_ in found.watches:
            found._things[ref_id, pair].append(found.watches[id_])
    # Only of the lists whose demand is met by one of them.
    fitting = {
        (one.kind, _pair(one), demand): None
        for one in events
        for demand in demands.get(_pair(one), ())
        if found._is_met(one, _demanded(one, demand))
    }
    await _on_lists(db, tenant_id, list(fitting), started, found)
    found._told = await _told_before(db, tenant_id, events)
    return found


def _demanded(one: Arrived, demand: _Demand) -> bool | Condition:
    """Whether the record is as the list demands; or what has to hold for that."""
    open_only, kind, is_open = demand
    if open_only and not one.is_open:
        return False
    if kind is None:
        return True
    return Condition(frozenset({one.ref_id}), True, kind, bool(is_open))


def _is_after(one: Arrived, on: WatchOn) -> bool:
    """Not what was there before the watch was, nor of a record made before."""
    return one.stored_at >= on.since and (one.what != "created" or one.happened_at > on.since)


def _pair(one: Arrived) -> str:
    return f"{one.kind}:{one.what}"


async def _started(db: AsyncSession, tenant_id: uuid.UUID) -> dict[uuid.UUID, Watch]:
    """The watches that start agents. They are few, and all looked at."""
    trigger = m.Trigger
    rows = await db.execute(
        select(trigger.id, trigger.created_by_member_id, trigger.event_config).where(
            trigger.tenant_id == tenant_id,
            trigger.kind == "event",
            trigger.event_source == "core",
            trigger.event_type == WORLD_CHANGED,
            trigger.enabled.is_(True),
            or_(trigger.ends_at.is_(None), trigger.ends_at > func.now()),
            trigger.created_by_member_id.is_not(None),
        )
    )
    return _parsed((id_, member, True, config) for id_, member, config in rows.tuples())


async def _read(
    db: AsyncSession, ids: Collection[uuid.UUID], started: Mapping[uuid.UUID, Watch]
) -> dict[uuid.UUID, Watch]:
    """Those of members by id, and of `started` the ones among them."""
    found = {id_: started[id_] for id_ in ids if id_ in started}
    if left := [id_ for id_ in ids if id_ not in started]:
        watch = m.WorldWatch
        rows = await db.execute(select(watch.__table__).where(one_of(watch.id, left)))
        for some in batched(rows.mappings(), _AT_ONCE):
            found |= _parsed((row["id"], row["member_id"], False, row) for row in some)
            await asyncio.sleep(0)
    return found


def _parsed(rows: Iterable[tuple[uuid.UUID, Any, bool, Any]]) -> dict[uuid.UUID, Watch]:
    """One that cannot be read is no watch, and holds up no other."""
    found: dict[uuid.UUID, Watch] = {}
    for id_, member_id, is_trigger, given in rows:
        try:
            found[id_] = Watch(id_, member_id, is_trigger, WatchOn.parse(given))
        except ValueError:
            if id_ not in _unreadable:
                _unreadable.add(id_)
                logger.warning("watches: one cannot be read and is left out")
    return found


async def _on_things(
    db: AsyncSession,
    tenant_id: uuid.UUID,
    events: Sequence[Arrived],
    started: Mapping[uuid.UUID, Watch],
) -> list[tuple[uuid.UUID, str, uuid.UUID]]:
    """Record, what happened to it, and the watch."""
    happened = list(dict.fromkeys((one.ref_id, _pair(one), one.what) for one in events))
    refs = {ref_id for ref_id, _, _ in happened}
    beside = await linked(db, tenant_id, refs)
    around = await things(db, tenant_id, refs.union(*beside.values()))
    #: By a thing's name and what it may be told of, the records that happened to.
    asked: dict[tuple[str, Name], set[uuid.UUID]] = defaultdict(set)
    names: dict[tuple[uuid.UUID, bool], set[Name]] = {}
    async for ref_id, pair, what in in_parts(happened):
        made = what == "created"
        if (ref_id, made) not in names:
            whole = set[uuid.UUID]()
            async for other in in_parts([*beside.get(ref_id, ()), *(() if made else (ref_id,))]):
                whole |= around.of(other)
            # Each may be one thing with thousands.
            names[ref_id, made] = {
                around.name(id_) async for id_ in in_parts(whole) if id_ in around
            }
            if made:
                # That it was made is no event of its own, nor of what is one thing with it:
                # whether they are, only whoever watches can say.
                names[ref_id, made].discard(around.name(ref_id))
        async for name in in_parts(names[ref_id, made]):
            asked[pair, name].add(ref_id)
    if not asked:
        return []
    listed = list(asked)
    pairs, called = zip(*listed, strict=True)
    parts = [list(some) for some in zip(*called, strict=True)]
    given = dict(zip(("systems", "places", "entities", "records"), parts, strict=True))
    rows = await db.execute(_ON_THINGS, {"tenant": tenant_id, "pairs": list(pairs), **given})
    wanted = [(listed[n - 1], id_) async for n, id_ in in_parts(rows.tuples())]
    wanted += [
        ((pair, watch.on.record_ref), watch.id)
        for watch in started.values()
        if watch.on.record_ref is not None
        for pair in {f"{of}:{what}" for of, what in watch.on.events}
        if (pair, watch.on.record_ref) in asked
    ]
    found = ((ref_id, key[0], id_) for key, id_ in wanted for ref_id in asked[key])
    return [one async for one in in_parts(found)]


async def _demands(
    db: AsyncSession,
    tenant_id: uuid.UUID,
    events: Sequence[Arrived],
    started: Mapping[uuid.UUID, Watch],
) -> dict[str, set[_Demand]]:
    """By what happened, what the lists that it is on demand."""
    pairs = {_pair(one): one.kind for one in events}
    rows = await db.execute(
        _DEMANDS, {"tenant": tenant_id, "kinds": list(pairs.values()), "pairs": list(pairs)}
    )
    found: dict[str, set[_Demand]] = defaultdict(set)
    for pair, *demand in rows:
        found[pair].add((demand[0], demand[1], demand[2]))
    for watch in started.values():
        for pair in _listed(watch) & pairs.keys():
            found[pair].add(_demand(watch.on))
    return found


async def _on_lists(
    db: AsyncSession,
    tenant_id: uuid.UUID,
    fitting: Sequence[tuple[str, str, _Demand]],
    started: Mapping[uuid.UUID, Watch],
    found: Matching,
) -> None:
    if not fitting:
        return
    rows = await db.execute(
        _ON_LISTS,
        {
            "tenant": tenant_id,
            "kinds": [kind for kind, _, _ in fitting],
            "pairs": [pair for _, pair, _ in fitting],
            "only": [demand[0] for _, _, demand in fitting],
            "links": [demand[1] for _, _, demand in fitting],
            "opens": [demand[2] for _, _, demand in fitting],
        },
    )
    ids = [(fitting[n - 1], id_) for n, id_ in rows.tuples()]
    ids += [
        (one, watch.id)
        for watch in started.values()
        for one in fitting
        if one[1] in _listed(watch) and one[2] == _demand(watch.on)
    ]
    found.watches |= await _read(db, {id_ for _, id_ in ids} - found.watches.keys(), started)
    for (_, pair, demand), id_ in ids:
        if id_ in found.watches:
            found._lists[pair].setdefault(demand, []).append(found.watches[id_])


def _demand(on: WatchOn) -> _Demand:
    return on.open_only, on.link_kind, on.link_open


def _listed(watch: Watch) -> set[str]:
    if watch.on.list_kind is None:
        return set()
    return {f"{of}:{what}" for of, what in watch.on.events}


async def _told_before(
    db: AsyncSession, tenant_id: uuid.UUID, events: Sequence[Arrived]
) -> set[tuple[uuid.UUID, Name, str]]:
    """The hits there are of the same, read by another connection some minutes ago. One that
    was dropped, as the member may not see it that way, does not stand in the way."""
    source, event, hit = m.WorldSource, m.WorldEvent, m.WorldWatchHit
    rows = await db.execute(
        select(source.id, source.system_key, source.target).where(source.tenant_id == tenant_id)
    )
    places: dict[tuple[str, str], list[uuid.UUID]] = defaultdict(list)
    for id_, system, target in rows.tuples():
        places[system, target].append(id_)
    # Its origin names the source, right behind the first word.
    others = {
        f"source:{id_}{one.origin.removeprefix('source:')}": one
        for one in events
        for id_ in places[one.record_ref[0], one.record_ref[1]]
        if id_ != one.source_id
    }
    if not others:
        return set()
    told = await db.execute(
        select(func.coalesce(hit.watch_id, hit.trigger_id), event.origin)
        .join(event, event.id == hit.event_id)
        .where(event.tenant_id == tenant_id, one_of(event.origin, others))
    )
    return {(of, others[origin].record_ref, others[origin].origin) for of, origin in told.tuples()}


__all__ = ["Matching", "Watch", "matching"]

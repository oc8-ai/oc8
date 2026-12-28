"""Records of a source become rows of the map.

Called with the source held (`sources.source_of`), so nobody else writes to it.
Links are resolved within the source only: the same id in another system is
another record.
"""

from __future__ import annotations

import datetime as dt
import uuid
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Final

from sqlalchemy import delete, select, text, tuple_, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from oc8 import models as m
from oc8.db.base import uuid7
from oc8.world.contract import WITHIN_A_THING, EntityDecl
from oc8.world.retention import KEPT_FOR
from oc8.world.translate import LinkTo, Translated, Watched, same

#: A record as its system names it: kind of record and id.
Named = tuple[str, str]

#: How many steps up from an address or person the record it belongs to is looked
#: for. A system may have them in a circle.
MOST_STEPS: Final = 6
#: When what was there before the map was filled "arrived" (`WorldEvent.stored_at`): the
#: watches never come upon it.
LONG_AGO: Final = dt.datetime(1970, 1, 1, tzinfo=dt.UTC)


@dataclass
class Written:
    """What a page did to the map, known in its transaction."""

    #: Every one stored, also as it was.
    delivered: list[m.WorldRef] = field(default_factory=list)
    new: list[m.WorldRef] = field(default_factory=list)
    #: Also those whose keys or links changed.
    changed: list[m.WorldRef] = field(default_factory=list)
    #: Keys (rule and value) that one of them has no longer.
    lost: set[tuple[str, str]] = field(default_factory=set)
    #: Those that one of them belongs to no longer.
    left: set[uuid.UUID] = field(default_factory=set)
    #: Those that have another name now.
    renamed: set[uuid.UUID] = field(default_factory=set)


async def write(
    db: AsyncSession,
    source: m.WorldSource,
    records: Sequence[tuple[str, Translated]],
    *,
    entities: dict[str, EntityDecl],
    areas: Mapping[str, str],
    filled_to: Mapping[str, dt.datetime | None],
    asked_at: dt.datetime,
    now: dt.datetime,
) -> Written:
    """`records`: each with its entity, all asked for at `asked_at` or later. One
    that waits for another record to name it, and that none names, is left out.
    `filled_to`: by entity, up to where its first filling goes; what was made until then is
    no news. None: it did not begin yet."""
    done = Written()

    async def store(some: Sequence[tuple[str, Translated]]) -> None:
        for entity in dict.fromkeys(entity for entity, _ in some):
            of_it = {t.ref["record_id"]: t for name, t in some if name == entity}
            entry = f"{source.system_key}:{areas[entity]}"
            await _store(
                db,
                source,
                entity,
                entities[entity],
                of_it,
                entry,
                filled_to.get(entity),
                asked_at,
                now,
                done,
            )

    await store([(entity, t) for entity, t in records if not t.waits])
    waiting = {(entity, t.ref["record_id"]): t for entity, t in records if t.waits}
    # One that comes in may be what brings in the next.
    while waiting:
        come = await stored(db, source.id, waiting) | await named(db, source.id, waiting)
        if not come:
            break
        await store([(name[0], waiting.pop(name)) for name in come])
    return done


async def stored(db: AsyncSession, source_id: uuid.UUID, records: Collection[Named]) -> set[Named]:
    if not records:
        return set()
    rows = await db.execute(
        select(m.WorldRef.entity, m.WorldRef.record_id).where(
            m.WorldRef.source_id == source_id,
            tuple_(m.WorldRef.entity, m.WorldRef.record_id).in_(list(records)),
        )
    )
    return {(entity, record_id) for entity, record_id in rows.tuples()}


_NAMED: Final = text("""
    WITH RECURSIVE asked AS (
        SELECT * FROM unnest(CAST(:entities AS text[]), CAST(:ids AS text[])) AS a (entity, id)
    ), part (of_entity, of_id, entity, id, step) AS (
        SELECT entity, id, entity, id, 1 FROM asked
        UNION
        SELECT part.of_entity, part.of_id, ref.entity, ref.record_id, part.step + 1
        FROM part
        JOIN world_link link ON link.to_entity = part.entity AND link.to_record_id = part.id
            AND link.kind = ANY (:within)
        JOIN world_ref ref ON ref.id = link.from_ref_id AND ref.source_id = :source_id
        WHERE part.step < :steps
    )
    SELECT DISTINCT part.of_entity, part.of_id
    FROM part WHERE EXISTS (
        SELECT 1 FROM world_link link
        JOIN world_ref ref ON ref.id = link.from_ref_id AND ref.source_id = :source_id
        WHERE link.to_entity = part.entity AND link.to_record_id = part.id
            AND link.kind <> ALL (:within)
    )
""")


async def named(db: AsyncSession, source_id: uuid.UUID, records: Collection[Named]) -> set[Named]:
    """Those another record names, or that a person or address belongs to which
    another record names. `works_at` and `part_of` alone name nobody."""
    if not records:
        return set()
    asked = list(records)
    rows = await db.execute(
        _NAMED,
        {
            "entities": [entity for entity, _ in asked],
            "ids": [record_id for _, record_id in asked],
            "within": sorted(WITHIN_A_THING),
            "source_id": source_id,
            "steps": MOST_STEPS,
        },
    )
    return {(entity, record_id) for entity, record_id in rows.tuples()}


@dataclass(frozen=True)
class Compared:
    """How a range of a system's list differs from the map."""

    missing: list[int]
    unknown: list[int]
    #: With another change time, newer or older.
    differing: list[int]


_COMPARED: Final = text("""
    SELECT coalesce(listed.id, ref.id), listed.id IS NULL, ref.id IS NULL
    FROM unnest(CAST(:ids AS bigint[]), CAST(:times AS timestamptz[])) AS listed (id, changed)
    FULL JOIN (
        SELECT record_number AS id, changed_there FROM world_ref
        WHERE source_id = :source_id AND entity = :entity
            AND record_number > :beyond AND record_number <= :until
    ) AS ref ON ref.id = listed.id
    WHERE listed.id IS NULL OR ref.id IS NULL OR listed.changed <> ref.changed_there
    ORDER BY 1
""")


async def compared(
    db: AsyncSession,
    source_id: uuid.UUID,
    entity: str,
    listed: Mapping[int, dt.datetime | None],
    *,
    beyond: int | None,
    until: int | None,
) -> Compared:
    """`listed`: every record of the system with an id above `beyond`, up to and
    with `until`, and when it changed; None says nothing."""
    rows = await db.execute(
        _COMPARED,
        {
            "ids": list(listed),
            "times": list(listed.values()),
            "source_id": source_id,
            "entity": entity,
            "beyond": -1 if beyond is None else beyond,
            "until": 2**63 - 1 if until is None else until,
        },
    )
    found = Compared([], [], [])
    for id_, missing, unknown in rows.tuples():
        kind = found.missing if missing else found.unknown if unknown else found.differing
        kind.append(id_)
    return found


async def links_of(
    db: AsyncSession, source_id: uuid.UUID, records: Collection[Named]
) -> dict[Named, set[LinkTo]]:
    """The stored links of the records the map has; the others are missing."""
    if not records:
        return {}
    rows = await db.execute(
        select(
            m.WorldRef.entity,
            m.WorldRef.record_id,
            m.WorldLink.kind,
            m.WorldLink.to_entity,
            m.WorldLink.to_record_id,
        )
        .outerjoin(m.WorldLink, m.WorldLink.from_ref_id == m.WorldRef.id)
        .where(
            m.WorldRef.source_id == source_id,
            tuple_(m.WorldRef.entity, m.WorldRef.record_id).in_(list(records)),
        )
    )
    found: dict[Named, set[LinkTo]] = {}
    for entity, record_id, kind, to_entity, to_id in rows.tuples():
        links = found.setdefault((entity, record_id), set())
        if kind is not None:
            links.add(LinkTo(kind, to_entity, to_id))
    return found


async def _store(
    db: AsyncSession,
    source: m.WorldSource,
    entity: str,
    decl: EntityDecl,
    records: dict[str, Translated],
    entry: str,
    filled_to: dt.datetime | None,
    asked_at: dt.datetime,
    now: dt.datetime,
    done: Written,
) -> None:
    rows = await db.scalars(
        select(m.WorldRef).where(
            m.WorldRef.source_id == source.id,
            m.WorldRef.entity == entity,
            m.WorldRef.record_id.in_(list(records)),
        )
    )
    refs = {ref.record_id: ref for ref in rows}
    # Asked for again since, by somebody whose answer was stored first. A time in
    # the future says nothing: the clock was set back.
    records = {
        id_: t
        for id_, t in records.items()
        if id_ not in refs or not asked_at < refs[id_].seen_at <= now
    }
    before = {ref.id for ref in refs.values()}
    events: list[dict[str, Any]] = []
    changed: dict[uuid.UUID, m.WorldRef] = {}
    for record_id, t in records.items():
        ref = refs.get(record_id)
        if ref is None:
            ref = m.WorldRef(
                id=uuid7(),
                tenant_id=source.tenant_id,
                source_id=source.id,
                entity=entity,
                entry=entry,
                only_when_named=t.waits,
                **t.ref,
            )
            db.add(ref)
            refs[record_id] = ref
            done.new.append(ref)
            events += _created(source, ref, t, filled_to, asked_at)
        else:
            events += _happened(source, ref, decl, t, asked_at)
            if ref.name != t.ref["name"]:
                done.renamed.add(ref.id)
            if _change(ref, decl, {**t.ref, "entry": entry, "only_when_named": t.waits}):
                changed[ref.id] = ref
        ref.seen_at = asked_at
        done.delivered.append(ref)
    await db.flush()
    of_them = {refs[record_id].id: t for record_id, t in records.items()}
    other = await _store_keys(db, source.tenant_id, of_them, before, done.lost)
    other |= await _store_links(db, source.tenant_id, of_them, before, done.left)
    for ref in refs.values():
        if ref.id in other and ref.id in before:
            changed[ref.id] = ref
    done.changed += changed.values()
    await _resolve(db, source, of_them.keys(), of_them.keys() - before)
    if events:
        # The time of what is news is the database's, as it is written.
        news = [event for event in events if "stored_at" not in event]
        for some in (news, [event for event in events if "stored_at" in event]):
            if some:
                await db.execute(insert(m.WorldEvent).values(some).on_conflict_do_nothing())


def _change(ref: m.WorldRef, decl: EntityDecl, now: dict[str, Any]) -> bool:
    """What is not known now stays as it is stored."""
    facts = {**ref.facts, **now["facts"]}
    now = {**now, "facts": {name: facts[name] for name in decl.facts if name in facts}}
    changed = False
    for column, value in now.items():
        if getattr(ref, column) != value:
            setattr(ref, column, value)
            changed = True
    return changed


async def _store_keys(
    db: AsyncSession,
    tenant_id: uuid.UUID,
    records: dict[uuid.UUID, Translated],
    before: Collection[uuid.UUID],
    lost: set[tuple[str, str]],
) -> set[uuid.UUID]:
    old: dict[tuple[uuid.UUID, str], list[m.WorldKey]] = {}
    known = [ref_id for ref_id in records if ref_id in before]
    if known:
        for key in await db.scalars(select(m.WorldKey).where(m.WorldKey.ref_id.in_(known))):
            old.setdefault((key.ref_id, key.rule), []).append(key)
    changed: set[uuid.UUID] = set()
    gone: list[uuid.UUID] = []
    made: list[m.WorldKey] = []
    for ref_id, t in records.items():
        for rule, value in t.keys.items():
            rows = old.get((ref_id, rule), [])
            if [row.value for row in rows] == ([] if value is None else [value]):
                continue
            changed.add(ref_id)
            gone += [row.id for row in rows]
            lost |= {(rule, row.value) for row in rows if row.value != value}
            if value is not None:
                made.append(m.WorldKey(tenant_id=tenant_id, ref_id=ref_id, rule=rule, value=value))
    if gone:
        await db.execute(delete(m.WorldKey).where(m.WorldKey.id.in_(gone)))
    db.add_all(made)
    await db.flush()
    return changed


async def _store_links(
    db: AsyncSession,
    tenant_id: uuid.UUID,
    records: dict[uuid.UUID, Translated],
    before: Collection[uuid.UUID],
    left: set[uuid.UUID],
) -> set[uuid.UUID]:
    old: dict[uuid.UUID, dict[LinkTo, tuple[uuid.UUID, uuid.UUID | None]]] = {}
    known = [ref_id for ref_id in records if ref_id in before]
    if known:
        link = m.WorldLink
        rows = await db.execute(
            select(
                link.from_ref_id,
                link.id,
                link.to_ref_id,
                link.kind,
                link.to_entity,
                link.to_record_id,
            ).where(link.from_ref_id.in_(known))
        )
        for ref_id, link_id, target, kind, entity, record_id in rows.tuples():
            old.setdefault(ref_id, {})[LinkTo(kind, entity, record_id)] = (link_id, target)
    changed: set[uuid.UUID] = set()
    gone: list[uuid.UUID] = []
    for ref_id, t in records.items():
        was = old.get(ref_id, {})
        if was.keys() == t.links:
            continue
        changed.add(ref_id)
        for to, (link_id, target) in was.items():
            if to in t.links:
                continue
            gone.append(link_id)
            if to.kind == "belongs_to" and target is not None:
                left.add(target)
        db.add_all(
            m.WorldLink(
                tenant_id=tenant_id,
                from_ref_id=ref_id,
                kind=to.kind,
                to_entity=to.entity,
                to_record_id=to.record_id,
            )
            for to in t.links - was.keys()
        )
    if gone:
        await db.execute(delete(m.WorldLink).where(m.WorldLink.id.in_(gone)))
    await db.flush()
    return changed


async def _resolve(
    db: AsyncSession,
    source: m.WorldSource,
    written: Collection[uuid.UUID],
    new: Collection[uuid.UUID],
) -> None:
    """Point the links of the written records at what they name, and those of
    others at the new ones."""
    origin, target = aliased(m.WorldRef), aliased(m.WorldRef)
    for some, side in ((written, origin.id), (new, target.id)):
        if not some:
            continue
        await db.execute(
            update(m.WorldLink)
            .where(
                m.WorldLink.tenant_id == source.tenant_id,
                m.WorldLink.to_ref_id.is_(None),
                m.WorldLink.from_ref_id == origin.id,
                m.WorldLink.to_entity == target.entity,
                m.WorldLink.to_record_id == target.record_id,
                origin.source_id == source.id,
                target.source_id == source.id,
                side.in_(list(some)),
            )
            .values(to_ref_id=target.id)
            .execution_options(synchronize_session=False)
        )


# -------------------------------------------------------------------- events


def _created(
    source: m.WorldSource,
    ref: m.WorldRef,
    t: Translated,
    filled_to: dt.datetime | None,
    now: dt.datetime,
) -> Iterable[dict[str, Any]]:
    """A filling reads nothing that changed after `filled_to`, so by that and not by the way
    it came is told what is new: the changes are read beside a filling, and an old record
    may come by any way. A change of a record that is stored is always news."""
    at = ref.created_there
    if at is None or at < now - KEPT_FOR:
        return
    is_news = filled_to is not None and min(at, ref.changed_there) > filled_to
    for watched in t.events:
        if not watched.field:
            happened = _event(source, ref, watched, at, _was_open(ref.is_open))
            yield happened if is_news else {**happened, "stored_at": LONG_AGO}


def _was_open(*states: bool | None) -> dict[str, Any]:
    """For the watches of what is open: later the record says only what it is then."""
    return {"was_open": True} if any(states) else {}


def _happened(
    source: m.WorldSource, ref: m.WorldRef, decl: EntityDecl, t: Translated, now: dt.datetime
) -> Iterable[dict[str, Any]]:
    """What changed between the stored record and this one. One stored without
    the field says nothing of what it was."""
    moved = t.ref["changed_there"] > ref.changed_there
    at = t.ref["changed_there"] if moved else now
    for watched in t.events:
        if not watched.field:
            continue
        if watched.is_status:
            was, known = ref.status, ref.status is not None or watched.field not in decl.optional
        else:
            was, known = ref.facts.get(watched.field), watched.field in ref.facts
        if known and _is_event(watched, was, moved=moved):
            params = {"field": watched.field, "from": was, "to": watched.value}
            # Also of the change that closed it.
            params |= _was_open(ref.is_open, t.ref.get("is_open"))
            yield _event(source, ref, watched, at, params)


def _is_event(watched: Watched, was: Any, *, moved: bool) -> bool:
    if same(was, watched.value):
        return False
    if watched.to:
        reached = [any(same(value, one) for one in watched.to) for value in (was, watched.value)]
        return reached == [False, True]
    # The stage was renamed there; the record is where it was.
    return moved or not watched.is_relation


def _event(
    source: m.WorldSource,
    ref: m.WorldRef,
    watched: Watched,
    at: dt.datetime,
    params: dict[str, Any],
) -> dict[str, Any]:
    # With the source: origins are unique in the organisation, record ids are not.
    origin = f"source:{source.id}:{ref.entity}:{ref.record_id}:{watched.what}"
    if watched.field:
        origin += f":{watched.field}:{at.isoformat()}"
    return {
        "id": uuid7(),
        "tenant_id": source.tenant_id,
        "ref_id": ref.id,
        "what": watched.what,
        "happened_at": at,
        "params": params,
        "origin": origin,
    }

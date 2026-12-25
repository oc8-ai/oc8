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

from sqlalchemy import delete, select, tuple_, update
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


@dataclass
class Written:
    """What a page did to the map, known in its transaction."""

    new: list[m.WorldRef] = field(default_factory=list)
    #: Also those whose keys or links changed.
    changed: list[m.WorldRef] = field(default_factory=list)


async def write(
    db: AsyncSession,
    source: m.WorldSource,
    records: Sequence[tuple[str, Translated]],
    *,
    entities: dict[str, EntityDecl],
    areas: Mapping[str, str],
    asked_at: dt.datetime,
) -> Written:
    """`records`: each with its entity, all asked for at `asked_at` or later. One
    that waits for another record to name it, and that none names, is left out."""
    done = Written()

    async def store(some: Sequence[tuple[str, Translated]]) -> None:
        for entity in dict.fromkeys(entity for entity, _ in some):
            of_it = {t.ref["record_id"]: t for name, t in some if name == entity}
            entry = f"{source.system_key}:{areas[entity]}"
            await _store(db, source, entity, entities[entity], of_it, entry, asked_at, done)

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


async def named(db: AsyncSession, source_id: uuid.UUID, records: Collection[Named]) -> set[Named]:
    """Those another record names, or that a person or address belongs to which
    another record names. `works_at` and `part_of` alone name nobody."""
    found: set[Named] = set()
    # Who is looked at -> on whose behalf.
    looked: dict[Named, set[Named]] = {record: {record} for record in records}
    known: set[tuple[Named, Named]] = set()
    for _ in range(MOST_STEPS):
        if not looked:
            break
        rows = await db.execute(
            select(
                m.WorldLink.kind,
                m.WorldLink.to_entity,
                m.WorldLink.to_record_id,
                m.WorldRef.entity,
                m.WorldRef.record_id,
            )
            .join(m.WorldRef, m.WorldRef.id == m.WorldLink.from_ref_id)
            .where(
                m.WorldRef.source_id == source_id,
                tuple_(m.WorldLink.to_entity, m.WorldLink.to_record_id).in_(list(looked)),
            )
            .distinct()
        )
        further: dict[Named, set[Named]] = {}
        for kind, to_entity, to_id, entity, record_id in rows.tuples():
            asking = looked[to_entity, to_id]
            if kind not in WITHIN_A_THING:
                found |= asking
                continue
            for one in asking:
                if (one, (entity, record_id)) not in known:
                    known.add((one, (entity, record_id)))
                    further.setdefault((entity, record_id), set()).add(one)
        looked = {}
        for record, asking in further.items():
            if left := asking - found:
                looked[record] = left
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
    asked_at: dt.datetime,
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
    # Asked for again since, by somebody whose answer was stored first.
    records = {
        id_: t for id_, t in records.items() if id_ not in refs or refs[id_].seen_at <= asked_at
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
                **t.ref,
            )
            db.add(ref)
            refs[record_id] = ref
            done.new.append(ref)
            events += _created(source, ref, t, asked_at)
        else:
            events += _happened(source, ref, decl, t, asked_at)
            if _change(ref, decl, {**t.ref, "entry": entry}):
                changed[ref.id] = ref
        ref.seen_at = asked_at
    await db.flush()
    of_them = {refs[record_id].id: t for record_id, t in records.items()}
    other = await _store_keys(db, source.tenant_id, of_them, before)
    other |= await _store_links(db, source.tenant_id, of_them, before)
    for ref in refs.values():
        if ref.id in other and ref.id in before:
            changed[ref.id] = ref
    done.changed += changed.values()
    await _resolve(db, source, of_them.keys(), of_them.keys() - before)
    if events:
        await db.execute(insert(m.WorldEvent).values(events).on_conflict_do_nothing())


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
) -> set[uuid.UUID]:
    old: dict[uuid.UUID, dict[LinkTo, uuid.UUID]] = {}
    known = [ref_id for ref_id in records if ref_id in before]
    if known:
        link = m.WorldLink
        rows = await db.execute(
            select(link.from_ref_id, link.id, link.kind, link.to_entity, link.to_record_id).where(
                link.from_ref_id.in_(known)
            )
        )
        for ref_id, link_id, kind, entity, record_id in rows.tuples():
            old.setdefault(ref_id, {})[LinkTo(kind, entity, record_id)] = link_id
    changed: set[uuid.UUID] = set()
    gone: list[uuid.UUID] = []
    for ref_id, t in records.items():
        was = old.get(ref_id, {})
        if was.keys() == t.links:
            continue
        changed.add(ref_id)
        gone += [link_id for to, link_id in was.items() if to not in t.links]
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
    source: m.WorldSource, ref: m.WorldRef, t: Translated, now: dt.datetime
) -> Iterable[dict[str, Any]]:
    at = ref.created_there
    if at is None or at < now - KEPT_FOR:
        return
    for watched in t.events:
        if not watched.field:
            yield _event(source, ref, watched, at, {})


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

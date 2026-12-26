"""Notes at a record of the map: what people and agents of departments want others to
know of it. They are the organisation's own and no copy of a system, so nothing here is
fetched again, and none goes with its source or with time.

Whoever sees the record sees a person's note. An agent's was made from what its run had
read by then, so it also takes the rights to that, as an event of a run does. A model
wrote it, maybe steered by a mail: it is shown as the agent's word, never as a fact.

Who may see the record is the caller's to ask (`read.spot`, `read.view`).
"""

from __future__ import annotations

import uuid
from collections import deque
from collections.abc import Collection
from typing import Any, Final

from sqlalchemy import ColumnElement, false, func, or_, select, tuple_
from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m
from oc8.audit import append_event
from oc8.auth.principal import Principal
from oc8.data_rights.touched import holds_only
from oc8.guardrails.setup_audit import take_within
from oc8.world.joins import Name
from oc8.world.sight import WorldSight
from oc8.world.tool_schemas import MOST_NOTE_CHARS

#: How many one person may write in `WINDOW_S`, and a run in all its legs.
PER_WINDOW: Final = 10
WINDOW_S: Final = 60.0
PER_RUN: Final = 10
_written: dict[uuid.UUID, deque[float]] = {}


def cleaned(words: Any) -> str:
    """The text as it is kept. Raises ValueError, which says what is wrong with it."""
    from oc8.copilot.redaction import carries_secret_value

    if not isinstance(words, str) or not (kept := words.strip()):
        raise ValueError("cannot be empty")
    if len(kept) > MOST_NOTE_CHARS:
        raise ValueError(f"has at most {MOST_NOTE_CHARS} characters")
    if "\0" in kept:
        raise ValueError("cannot hold a NUL character")
    if carries_secret_value(kept):
        raise ValueError("cannot hold a password, key or token: others read it")
    return kept


# ------------------------------------------------------------------------- who reads them


def _may_read(sight: WorldSight) -> ColumnElement[bool]:
    """The queried note is one for the asker, if its record is."""
    if not sight.inside:
        return false()
    marks = m.WorldNote.data_rights.expression
    return or_(marks.is_(None), holds_only(marks, sight.marks))


async def shown(
    db: AsyncSession, sight: WorldSight, records: Collection[Name], *, limit: int
) -> list[m.WorldNote]:
    """The newest notes at these records, all of which the asker sees."""
    note = m.WorldNote
    at = tuple_(note.system_key, note.target, note.entity, note.record_id)
    rows = await db.scalars(
        select(note)
        .where(note.tenant_id == sight.tenant_id, at.in_(set(records)), _may_read(sight))
        .order_by(note.created_at.desc(), note.id.desc())
        .limit(limit)
    )
    return list(rows)


async def readable(db: AsyncSession, sight: WorldSight, note_id: uuid.UUID) -> m.WorldNote | None:
    """The note, unless its marks hide it. Whether its record does is still to be asked."""
    note = m.WorldNote
    found: m.WorldNote | None = await db.scalar(
        select(note).where(note.tenant_id == sight.tenant_id, note.id == note_id, _may_read(sight))
    )
    return found


def record_of(note: m.WorldNote) -> Name:
    return note.system_key, note.target, note.entity, note.record_id


# ------------------------------------------------------------------------ who writes them


async def take_place(member_id: uuid.UUID) -> int | None:
    """Count a note of the person, before anything is looked up. Returns the seconds to
    wait if there are too many."""
    return await take_within(
        f"oc8:world_notes:{member_id}",
        _written,
        member_id,
        name="map-note",
        most=PER_WINDOW,
        window_s=WINDOW_S,
    )


async def full(db: AsyncSession, run: m.AgentRun) -> bool:
    note = m.WorldNote
    of_it = select(func.count()).where(note.tenant_id == run.tenant_id, note.run_id == run.id)
    return (await db.scalar(of_it) or 0) >= PER_RUN


async def write(
    db: AsyncSession, record: Name, words: str, *, actor: Principal, member_id: uuid.UUID | None
) -> m.WorldNote:
    """A person's. `words`: `cleaned`."""
    note = _note(actor.tenant_id, record, words, by_agent=False, member_id=member_id)
    db.add(note)
    await db.flush()
    await _audit(db, note, "world.noted", actor)
    return note


async def write_for_run(db: AsyncSession, record: Name, words: str, *, run: m.AgentRun) -> None:
    """The agent's, with what its run has read up to now, the look at the record included."""
    from oc8.world.touches import mark_now

    mark = await mark_now(db, run.id)
    of = {"agent_id": run.agent_id, "run_id": run.id, "data_rights": mark}
    db.add(_note(run.tenant_id, record, words, by_agent=True, **of))
    await db.flush()


def _note(tenant_id: uuid.UUID, record: Name, words: str, **of: Any) -> m.WorldNote:
    system_key, target, entity, record_id = record
    return m.WorldNote(
        tenant_id=tenant_id,
        system_key=system_key,
        target=target,
        entity=entity,
        record_id=record_id,
        text=words,
        **of,
    )


async def remove(db: AsyncSession, note: m.WorldNote, *, actor: Principal) -> None:
    await db.delete(note)
    await _audit(db, note, "world.note_deleted", actor)


async def _audit(db: AsyncSession, note: m.WorldNote, action: str, actor: Principal) -> None:
    from oc8.data_rights.systems import member_of

    await append_event(
        db,
        tenant_id=actor.tenant_id,
        actor_type="operator",
        actor_id=await member_of(db, actor),
        category="world",
        action=action,
        # Not at which record or what it says: whoever reads the audit may not see it.
        resource={"note_id": str(note.id)},
        principal=actor,
    )


__all__ = [
    "PER_RUN",
    "PER_WINDOW",
    "cleaned",
    "full",
    "readable",
    "record_of",
    "remove",
    "shown",
    "take_place",
    "write",
    "write_for_run",
]

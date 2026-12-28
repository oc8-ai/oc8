"""Notes at a record of the map: what people and agents of departments want others to
know of it. They are the organisation's own and no copy of a system, so nothing here is
fetched again, and none goes with its source. Only what is no longer there loses its old
notes (`retention`).

Whoever sees the record sees a person's note. An agent's was made from what its run had
read by then, so it also takes the rights to that, as an event of a run does. A model
wrote it, maybe steered by a mail: it is shown as the agent's word, never as a fact.

Who may see the record is the caller's to ask (`read.spot`, `read.view`).

A person may write one out of their own appointments, mails and chats (`world.own`), and
others are told of which kind the entry was. That is all there is of it here. Only their
own web request says so: `write_for_run` has no such thing.
"""

from __future__ import annotations

import datetime as dt
import uuid
from collections import deque
from collections.abc import Collection
from typing import Any, Final

from sqlalchemy import ColumnElement, false, func, or_, select, tuple_
from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m
from oc8.audit import append_event
from oc8.auth.principal import Principal
from oc8.data_rights.private_work import holds_private_words
from oc8.data_rights.touched import entries_of, holds_only, member_of
from oc8.guardrails.setup_audit import take_within
from oc8.world.joins import Name
from oc8.world.own.store import Kind as OwnKind
from oc8.world.paging import Place
from oc8.world.sight import WorldSight
from oc8.world.tool_schemas import MOST_NOTE_CHARS

#: How many one person may write in `WINDOW_S`, and a run in all its legs.
PER_WINDOW: Final = 10
WINDOW_S: Final = 60.0
PER_RUN: Final = 10
#: How long the same words of a person at the same record are the same note: they press
#: again when the answer did not reach them.
SAME_FOR: Final = dt.timedelta(minutes=5)
_written: dict[uuid.UUID, deque[float]] = {}


class PrivateWords(Exception):
    """The run was told words out of a private conversation, and others read notes."""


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


async def own(db: AsyncSession, sight: WorldSight, note_id: uuid.UUID) -> m.WorldNote | None:
    """The note, if the asker wrote it, whether or not they still see its record."""
    note = m.WorldNote
    found: m.WorldNote | None = await db.scalar(
        select(note).where(
            note.tenant_id == sight.tenant_id,
            note.id == note_id,
            note.member_id == sight.member_id,
            note.member_id.is_not(None),
        )
    )
    return found


async def own_shared(
    db: AsyncSession, sight: WorldSight, *, after: Place | None, limit: int
) -> list[m.WorldNote]:
    """What the asker shared out of their own, the newest first, whether or not they still
    see the records."""
    note = m.WorldNote
    fits = [
        note.tenant_id == sight.tenant_id,
        note.member_id == sight.member_id,
        note.member_id.is_not(None),
        note.shared_from.is_not(None),
    ]
    if after is not None:
        fits.append(tuple_(note.created_at, note.id) < (after.at, after.id))
    rows = await db.scalars(
        select(note).where(*fits).order_by(note.created_at.desc(), note.id.desc()).limit(limit)
    )
    return list(rows)


async def for_member(
    db: AsyncSession, note_ids: Collection[uuid.UUID], member_id: uuid.UUID | None
) -> frozenset[uuid.UUID]:
    """Those of these notes that agents wrote in a run that was for the person. A note made
    through their own login is, too: nobody else sees that it is there."""
    from oc8.data_rights.asker import resolve_asker

    if member_id is None or not note_ids:
        return frozenset()
    note = m.WorldNote
    rows = list(await db.scalars(select(note).where(note.id.in_(note_ids), note.by_agent)))
    runs = await db.scalars(
        select(m.AgentRun).where(m.AgentRun.id.in_({row.run_id for row in rows} - {None}))
    )
    theirs = set[uuid.UUID]()
    for run in runs:
        asker = await resolve_asker(db, run)
        if asker.kind == "person" and asker.member_id == member_id:
            theirs.add(run.id)
    return frozenset(
        row.id
        for row in rows
        if row.run_id in theirs
        or member_id in {member_of(entry) for entry in entries_of(row.data_rights)}
    )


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


async def has_written(db: AsyncSession, run: m.AgentRun, words: str) -> bool:
    """These words, wherever it was."""
    note = m.WorldNote
    of_it = note.tenant_id == run.tenant_id, note.run_id == run.id, note.text == words
    return await db.scalar(select(note.id).where(*of_it).limit(1)) is not None


async def _the_same(
    db: AsyncSession, record: Name, words: str, by: uuid.UUID, *whose: ColumnElement[bool]
) -> m.WorldNote | None:
    """The note that says this there already. Whoever writes the same at the same time
    waits here until the first one is stored, and whoever takes it back until the caller is
    done with it."""
    note = m.WorldNote
    key = "\x1f".join(("world-note", str(by), *record, words))
    await db.execute(select(func.pg_advisory_xact_lock(func.hashtextextended(key, 0))))
    at = tuple_(note.system_key, note.target, note.entity, note.record_id)
    found: m.WorldNote | None = await db.scalar(
        select(note)
        .where(at == record, note.text == words, *whose)
        .order_by(note.created_at)
        .limit(1)
        .with_for_update()
    )
    return found


async def write(
    db: AsyncSession,
    record: Name,
    words: str,
    *,
    actor: Principal,
    member_id: uuid.UUID | None,
    shared_from: OwnKind | None = None,
) -> m.WorldNote:
    """A person's. `words`: `cleaned`. The first one, when they just wrote the same.
    `shared_from`: the caller has asked `own.read.shows_any` whether they can."""
    if member_id is not None:
        whose = (
            m.WorldNote.tenant_id == actor.tenant_id,
            m.WorldNote.member_id == member_id,
            m.WorldNote.created_at > func.clock_timestamp() - SAME_FOR,
        )
        if (first := await _the_same(db, record, words, member_id, *whose)) is not None:
            # They press again, maybe after an answer that did not come: what they said
            # last holds, and one note never tells of two origins.
            first.shared_from = shared_from
            await db.flush()
            return first
    of = {"member_id": member_id, "shared_from": shared_from}
    note = _note(actor.tenant_id, record, words, by_agent=False, **of)
    db.add(note)
    await db.flush()
    await _audit(db, note, "world.noted", actor)
    return note


async def write_for_run(db: AsyncSession, record: Name, words: str, *, run: m.AgentRun) -> bool:
    """The agent's, with what its run has read up to now, the look at the record included.
    What the run wrote there already stays as it is. False: it has written its last.
    Raises `PrivateWords`: they may have come since the tool was called."""
    from oc8.world.touches import mark_now

    whose = m.WorldNote.tenant_id == run.tenant_id, m.WorldNote.run_id == run.id
    if await _the_same(db, record, words, run.id, *whose) is not None:
        return True
    if await full(db, run):
        return False
    mark = await mark_now(db, run.id)
    if await holds_private_words(db, run):
        raise PrivateWords
    of = {"agent_id": run.agent_id, "run_id": run.id, "data_rights": mark}
    db.add(_note(run.tenant_id, record, words, by_agent=True, **of))
    await db.flush()
    return True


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
    "SAME_FOR",
    "PrivateWords",
    "cleaned",
    "for_member",
    "full",
    "has_written",
    "own",
    "own_shared",
    "readable",
    "record_of",
    "remove",
    "shown",
    "take_place",
    "write",
    "write_for_run",
]

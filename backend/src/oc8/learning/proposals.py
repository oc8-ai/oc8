"""What a person does with an agent's notes and lessons: edit one, restore an
archived one, accept or reject a proposed (control) lesson.

Shared by the agent's memory tab (`api/v1/agent_memory.py`, for whoever may
edit the agent) and a member's own Copilot notes (`copilot/notes.py`, for
that member only); the callers decide who may, this module what happens.

* **Edit** (`edit_record`) -- a rejected record is not edited (it is kept for
  the audit only). A learned lesson stays within `LESSON_MAX_CHARS` (counted
  on one line, as recall renders it) so an edit cannot push it out of
  recall; it stays `learned` and is marked edited
  (`EDITED_BY_KEY`/`EDITED_AT_KEY`), and no later lesson supersedes it
  (`reconcile.person_edited`). An agent's own note becomes `manual`. The new
  text is re-embedded; a local-only note only on a local model, and without
  an embedder there is no embedding (never the old text's). One a person wrote
  by hand is not marked edited: nothing in it was ever an agent's. A note of
  Oscar's takes no credential, and may have a title.
* **Restore** (`restore_record`) -- only an archived record. Lessons change
  copy-on-write (`metadata.previous_record_id` links new -> old), so the
  record belongs to a chain: walked back to its root and forward through
  every link, and every other live record of the chain is archived -- one
  live version per chain, whichever link is restored, in whatever order.
  Restoring counts as a use (`last_used_at`), so the nightly archive does
  not retire it again straight away; it keeps the chain's highest use count.
* **Accept / reject** (`accept_proposal`, `reject_proposal`) -- only a
  learned, pending, live record: approved by the person (accepting counts as
  a use), or rejected and kept for the audit.
"""

from __future__ import annotations

import datetime as dt
import uuid
from typing import Final

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m
from oc8.chat.told import restricted_runs
from oc8.learning.reconcile import EDITED_BY_KEY, person_edited
from oc8.learning.reflect import LESSON_MAX_CHARS
from oc8.memory.router import (
    LOCAL_ONLY_KEY,
    checked_title,
    embed_query,
    embedded_text,
    refuse_secrets,
)

#: When a person last edited a record (beside `EDITED_BY_KEY`).
EDITED_AT_KEY: Final = "edited_at"
#: The metadata key of a copy-on-write link (new -> old).
PREVIOUS_KEY: Final = "previous_record_id"
#: A copy-on-write chain is never followed further than this; a cycle stops too.
MAX_CHAIN: Final = 100


class ProposalConflict(Exception):
    """The record is in no state for this (409)."""


class LessonTooLong(ValueError):
    """A learned lesson's new wording is longer than `LESSON_MAX_CHARS` (422)."""


def _one_line(text: str) -> str:
    return " ".join(text.split())


async def edit_record(
    db: AsyncSession,
    *,
    agent: m.Agent,
    record: m.MemoryRecord,
    content: str,
    member_id: uuid.UUID,
    title: str | None = None,
) -> m.MemoryRecord:
    """A person rewords `record` (see the module docstring). `title`: a member's note with
    Oscar has it from now on, None for its first line."""
    if record.status == "rejected":
        raise ProposalConflict("a rejected record is kept for the audit and not edited")
    if record.origin == "learned" and len(_one_line(content)) > LESSON_MAX_CHARS:
        raise LessonTooLong(f"a lesson is at most {LESSON_MAX_CHARS} characters")
    if agent.is_tenant_assistant:
        title = checked_title(title, content)
        refuse_secrets(content, title)
        record.title = title
    # One from before a restricted run's notes were marked gets the mark now.
    local_only = bool((record.record_metadata or {}).get(LOCAL_ONLY_KEY)) or bool(
        await restricted_runs(db, [record.source_run_id])
    )
    if local_only:
        record.record_metadata = {**(record.record_metadata or {}), LOCAL_ONLY_KEY: True}
    record.embedding = await embed_query(
        db,
        agent=agent,
        tenant_id=agent.tenant_id,
        text=embedded_text(content, record.title),
        model_locality="local" if local_only else None,
    )
    by_hand = record.origin == "manual" and record.source_run_id is None
    if not by_hand or person_edited(record):
        record.record_metadata = {
            **(record.record_metadata or {}),
            EDITED_BY_KEY: str(member_id),
        }
    record.content = content
    if record.origin == "agent":
        record.origin = "manual"
    record.record_metadata = {
        **(record.record_metadata or {}),
        EDITED_AT_KEY: dt.datetime.now(dt.UTC).isoformat(),
    }
    await db.flush()
    return record


def _previous(record: m.MemoryRecord) -> uuid.UUID | None:
    raw = (record.record_metadata or {}).get(PREVIOUS_KEY)
    try:
        return uuid.UUID(str(raw)) if raw else None
    except ValueError:
        return None


async def chain_of(db: AsyncSession, record: m.MemoryRecord) -> list[m.MemoryRecord]:
    """Every record of `record`'s copy-on-write chain in its store, `record`
    included: back to the root through `previous_record_id`, then forward
    from the root through every record pointing at one already found.
    Bounded by `MAX_CHAIN`; a cycle ends the walk."""
    root = record
    seen = {record.id}
    while len(seen) < MAX_CHAIN:
        previous_id = _previous(root)
        if previous_id is None or previous_id in seen:
            break
        previous = await db.scalar(
            select(m.MemoryRecord).where(
                m.MemoryRecord.id == previous_id, m.MemoryRecord.store_id == record.store_id
            )
        )
        if previous is None:
            break
        seen.add(previous.id)
        root = previous
    found: dict[uuid.UUID, m.MemoryRecord] = {root.id: root}
    frontier = [root.id]
    while frontier and len(found) < MAX_CHAIN:
        rows = (
            await db.execute(
                select(m.MemoryRecord).where(
                    m.MemoryRecord.store_id == record.store_id,
                    m.MemoryRecord.record_metadata[PREVIOUS_KEY].astext.in_(
                        [str(i) for i in frontier]
                    ),
                )
            )
        ).scalars()
        frontier = []
        for row in rows:
            if row.id not in found:
                found[row.id] = row
                frontier.append(row.id)
    found.setdefault(record.id, record)
    return list(found.values())


async def restore_record(db: AsyncSession, record: m.MemoryRecord) -> list[m.MemoryRecord]:
    """Restore the archived `record` and archive every other live record of
    its chain; the records archived."""
    if record.archived_at is None:
        raise ProposalConflict("only an archived record can be restored")
    now = dt.datetime.now(dt.UTC)
    others = [r for r in await chain_of(db, record) if r.id != record.id]
    archived = [r for r in others if r.archived_at is None]
    for other in archived:
        other.archived_at = now
    record.archived_at = None
    record.last_used_at = now
    record.use_count = max([record.use_count or 0, *(r.use_count or 0 for r in others)])
    await db.flush()
    return archived


def _check_proposal(record: m.MemoryRecord) -> None:
    if record.origin != "learned" or record.status != "pending" or record.archived_at is not None:
        raise ProposalConflict("only a proposed lesson can be decided")


async def accept_proposal(
    db: AsyncSession, record: m.MemoryRecord, *, member_id: uuid.UUID
) -> m.MemoryRecord:
    """A person accepts a proposed lesson: approved by them, and it counts as a
    use so a proposal that waited long is not archived at once."""
    _check_proposal(record)
    record.status = "approved"
    record.approved_by = member_id
    record.last_used_at = dt.datetime.now(dt.UTC)
    await db.flush()
    return record


async def reject_proposal(db: AsyncSession, record: m.MemoryRecord) -> m.MemoryRecord:
    """A person rejects a proposed lesson: kept for the audit, never recalled,
    not listed."""
    _check_proposal(record)
    record.status = "rejected"
    await db.flush()
    return record


__all__ = [
    "EDITED_AT_KEY",
    "LessonTooLong",
    "ProposalConflict",
    "accept_proposal",
    "chain_of",
    "edit_record",
    "reject_proposal",
    "restore_record",
]

"""The member-facing side of the Copilot's personal notes (§7a.5)."""

from __future__ import annotations

import uuid
from collections.abc import Collection

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m


async def member_behind_run_task(
    db: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    task: m.Task | None,
    run_id: uuid.UUID | None = None,
) -> uuid.UUID | None:
    """The member whose chat session opened `task`, or None.

    None as well when `run_id` is a chat run whose turn that member did not
    write -- the same rule as `control_tools._resolve_agent_actor`, told by the
    writer's id (`person.wrote_the_turn`), never by a sign-in name: that may be
    the member's own by now. A colleague's words in her chat neither read nor
    write her notes."""
    if task is None:
        return None
    from oc8.agent.control_tools import _member_behind_task, turn_is_members

    member = await _member_behind_task(db, tenant_id=tenant_id, task=task)
    if member is None or not await turn_is_members(
        db, tenant_id=tenant_id, run_id=run_id, member=member
    ):
        return None
    return member.id


async def _copilot_store_id(
    db: AsyncSession, *, tenant_id: uuid.UUID, assistant_id: uuid.UUID
) -> uuid.UUID | None:
    store_id: uuid.UUID | None = await db.scalar(
        select(m.MemoryStore.id).where(
            m.MemoryStore.tenant_id == tenant_id,
            m.MemoryStore.tier == "agent",
            m.MemoryStore.owner_id == assistant_id,
        )
    )
    return store_id


async def list_notes(
    db: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    member_id: uuid.UUID,
    assistant_id: uuid.UUID,
    include_rejected: bool = False,
) -> list[m.MemoryRecord]:
    """The member's own Copilot notes, newest first -- proposals (`pending`,
    lessons waiting for the member) among them; rejected proposals, kept for
    the audit, only with `include_rejected`."""
    store_id = await _copilot_store_id(db, tenant_id=tenant_id, assistant_id=assistant_id)
    if store_id is None:
        return []
    stmt = (
        select(m.MemoryRecord)
        .where(
            m.MemoryRecord.store_id == store_id,
            m.MemoryRecord.record_metadata["member_id"].astext == str(member_id),
        )
        .order_by(m.MemoryRecord.created_at.desc())
    )
    if not include_rejected:
        stmt = stmt.where(m.MemoryRecord.status != "rejected")
    rows = await db.execute(stmt)
    return list(rows.scalars())


async def hidden_notes(
    db: AsyncSession, tenant_id: uuid.UUID, notes: Collection[m.MemoryRecord]
) -> frozenset[uuid.UUID]:
    """Those that hold what was read on a person's own login from a system an administrator
    has blocked since: until the block ends their text is shown to nobody, not even to that
    person (`data_rights.touched.closed_entries`)."""
    from oc8.data_rights.touched import closed_entries, entries_of

    holds = {note.id: entries_of(note.record_metadata) for note in notes}
    closed = await closed_entries(db, tenant_id, frozenset().union(*holds.values()))
    return frozenset(note_id for note_id, entries in holds.items() if entries & closed)


async def member_note(
    db: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    member_id: uuid.UUID,
    assistant_id: uuid.UUID,
    note_id: uuid.UUID,
) -> m.MemoryRecord | None:
    """The member's own Copilot note `note_id` (rejected ones too), or None --
    another member's note is a miss. What the member may do with it (edit,
    restore, accept or reject a proposed lesson) is `learning.proposals`."""
    store_id = await _copilot_store_id(db, tenant_id=tenant_id, assistant_id=assistant_id)
    if store_id is None:
        return None
    note: m.MemoryRecord | None = await db.scalar(
        select(m.MemoryRecord).where(
            m.MemoryRecord.id == note_id,
            m.MemoryRecord.store_id == store_id,
            m.MemoryRecord.record_metadata["member_id"].astext == str(member_id),
        )
    )
    return note


async def delete_note(
    db: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    member_id: uuid.UUID,
    assistant_id: uuid.UUID,
    note_id: uuid.UUID,
) -> bool:
    for note in await list_notes(
        db,
        tenant_id=tenant_id,
        member_id=member_id,
        assistant_id=assistant_id,
        include_rejected=True,
    ):
        if note.id == note_id:
            await db.delete(note)
            await db.flush()
            return True
    return False


async def delete_member_notes(
    db: AsyncSession, *, tenant_id: uuid.UUID, member_id: uuid.UUID
) -> None:
    from oc8.agent.assistant import _load_assistant

    # Never create one: a tenant without a Copilot has no notes to remove.
    assistant = await _load_assistant(db, tenant_id=tenant_id)
    if assistant is None:
        return
    store_id = await _copilot_store_id(db, tenant_id=tenant_id, assistant_id=assistant.id)
    if store_id is None:
        return
    await db.execute(
        delete(m.MemoryRecord).where(
            m.MemoryRecord.store_id == store_id,
            m.MemoryRecord.record_metadata["member_id"].astext == str(member_id),
        )
    )

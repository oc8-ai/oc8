"""The member-facing side of the Copilot's personal notes (§7a.5)."""

from __future__ import annotations

import datetime as dt
import uuid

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

    None as well when `run_id` is a chat run someone OTHER than that member
    posted (the `copilot:manage` oversight carve-out) -- the same rule as
    `control_tools._resolve_agent_actor`: an operator replying in a
    colleague's session neither reads nor writes that colleague's notes."""
    if task is None:
        return None
    from oc8.agent.control_tools import _member_behind_task

    member = await _member_behind_task(db, tenant_id=tenant_id, task=task)
    if member is None:
        return None
    if run_id is not None:
        run = await db.get(m.AgentRun, run_id)
        if run is not None and run.tenant_id == tenant_id and run.source == "chat":
            operator = (run.context or {}).get("originating_operator")
            if isinstance(operator, str) and operator and operator != member.subject:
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


async def decide_proposal(
    db: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    member_id: uuid.UUID,
    assistant_id: uuid.UUID,
    note_id: uuid.UUID,
    accept: bool,
) -> m.MemoryRecord | None:
    """The member accepts (approved) or rejects (kept, not listed) a lesson
    their Copilot proposed. None when `note_id` is no proposal of theirs."""
    for note in await list_notes(
        db, tenant_id=tenant_id, member_id=member_id, assistant_id=assistant_id
    ):
        if note.id == note_id and note.origin == "learned" and note.status == "pending":
            note.status = "approved" if accept else "rejected"
            if accept:
                note.approved_by = member_id
                # Accepting counts as a use (`learning.archive`).
                note.last_used_at = dt.datetime.now(dt.UTC)
            await db.flush()
            return note
    return None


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

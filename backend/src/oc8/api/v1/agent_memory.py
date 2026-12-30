"""An agent's memory, for whoever may edit the agent: what it noted and what it
learned (`/agents/{id}/memory`).

* `GET` lists the agent's notes -- where each came from (`origin`), why a
  lesson was learned (`reason`) and from which run, whether it is archived,
  and proposals (`status="pending"`: control lessons waiting for a person).
  Rejected proposals are kept for the audit and not listed; nor is a note
  from data the caller may not see (`data_rights.results`).
* `PATCH .../{rid}` -- a person rewords a note; `POST .../{rid}/restore`
  brings an archived one back (archiving every other live version of its
  copy-on-write chain); `POST .../{rid}/accept` / `reject` decide a proposed
  lesson. What each does, and when it is refused (409; 422 for a lesson
  worded too long), is `learning.proposals`.
* `DELETE .../{rid}` removes a note.

Every route sits behind `require_agent_write` and then
`authorize_agent_write` for the agent's department; whoever may not edit the
agent gets the same 404 as a missing agent (memory is content: a 403 would
confirm the agent to someone who may only look at it). A personal agent's
memory is its owner's alone. A member's Copilot notes (`metadata.member_id`)
never show up here: they are that member's, through `/copilot/notes`.
"""

from __future__ import annotations

import datetime as dt
import uuid
from collections.abc import Collection, Iterator
from contextlib import contextmanager
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m
from oc8.api.deps import DbSession, authorize_agent_write, require_agent_write
from oc8.audit import append_event
from oc8.authz.scope import HumanActor
from oc8.data_rights.results import notes_seen_by
from oc8.data_rights.touched import entries_of, of_systems
from oc8.departments.personal import withholds_content_from_trail
from oc8.learning.proposals import (
    EDITED_AT_KEY,
    LessonTooLong,
    ProposalConflict,
    accept_proposal,
    edit_record,
    reject_proposal,
    restore_record,
)
from oc8.learning.reconcile import person_edited
from oc8.memory.router import MemoryWriteError, local_model_only
from oc8.schemas.dto import MemoryListDTO, MemoryRecordDTO
from oc8.schemas.requests import MemoryRecordUpdateRequest

router = APIRouter()

Writer = Annotated[HumanActor, Depends(require_agent_write())]


@contextmanager
def domain_errors() -> Iterator[None]:
    """`learning.proposals`' refusals as HTTP: a record in no state for it is
    409, a lesson worded too long or a credential in a note of Oscar's 422."""
    try:
        yield
    except ProposalConflict as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, str(exc)) from exc
    except (LessonTooLong, MemoryWriteError) as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, str(exc)) from exc


def _iso(value: dt.datetime | None) -> str | None:
    return value.isoformat() if value is not None else None


def memory_record_dto(
    record: m.MemoryRecord, *, not_given: Collection[uuid.UUID]
) -> MemoryRecordDTO:
    """`not_given`: `memory.router.local_model_only`."""
    meta = record.record_metadata or {}
    edited_at = meta.get(EDITED_AT_KEY)
    return MemoryRecordDTO(
        id=str(record.id),
        content=record.content,
        status=record.status,
        created_at=record.created_at.isoformat(),
        written_by=str(record.written_by),
        origin=record.origin,
        reason=record.reason,
        source_run_id=str(record.source_run_id) if record.source_run_id else None,
        archived=record.archived_at is not None,
        archived_at=_iso(record.archived_at),
        last_used_at=_iso(record.last_used_at),
        use_count=record.use_count or 0,
        edited=person_edited(record),
        edited_at=edited_at if isinstance(edited_at, str) else None,
        local_model_only=record.id in not_given,
    )


async def _dto(db: AsyncSession, agent: m.Agent, record: m.MemoryRecord) -> MemoryRecordDTO:
    """To be asked for before the commit: it unbinds the organisation."""
    return memory_record_dto(record, not_given=await local_model_only(db, agent, [record]))


def _agent_not_found() -> HTTPException:
    return HTTPException(status.HTTP_404_NOT_FOUND, "agent not found")


async def _writable_agent(
    db: AsyncSession, request: Request, actor: HumanActor, agent_id: uuid.UUID
) -> m.Agent:
    """The agent, if `actor` may edit it; else the 404 of a missing agent."""
    agent = await db.get(m.Agent, agent_id)
    if agent is None or agent.deleted_at is not None:
        raise _agent_not_found()
    try:
        await authorize_agent_write(
            request, db, actor, agent.department_id, not_found=_agent_not_found()
        )
    except HTTPException as exc:
        if exc.status_code == status.HTTP_403_FORBIDDEN:
            # A viewer of the department: memory is content, so it gets the
            # same answer as anybody else who may not edit the agent.
            raise _agent_not_found() from exc
        raise
    return agent


async def _store(db: AsyncSession, agent: m.Agent) -> m.MemoryStore | None:
    store: m.MemoryStore | None = await db.scalar(
        select(m.MemoryStore).where(
            m.MemoryStore.tenant_id == agent.tenant_id,
            m.MemoryStore.tier == "agent",
            m.MemoryStore.owner_id == agent.id,
        )
    )
    return store


def _members_own(agent: m.Agent, record: m.MemoryRecord) -> bool:
    """A member's personal Copilot note: only that member reaches it, through
    `/copilot/notes`."""
    return bool(agent.is_tenant_assistant) and "member_id" in (record.record_metadata or {})


async def _record(
    db: AsyncSession, agent: m.Agent, record_id: uuid.UUID, actor: HumanActor
) -> m.MemoryRecord:
    """The agent's own record `record_id` -- scoped by its store, not only the
    tenant, so another agent's (or the department's) record is a miss. So is
    one from data `actor` may not see."""
    store = await _store(db, agent)
    record: m.MemoryRecord | None = (
        None
        if store is None
        else await db.scalar(
            select(m.MemoryRecord).where(
                m.MemoryRecord.id == record_id,
                m.MemoryRecord.store_id == store.id,
                await notes_seen_by(db, store.id, agent=agent, member_id=actor.member.id),
            )
        )
    )
    if record is None or _members_own(agent, record):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "memory record not found")
    return record


async def _audit(
    db: AsyncSession,
    *,
    actor: HumanActor,
    agent: m.Agent,
    record: m.MemoryRecord,
    action: str,
    **extra: Any,
) -> None:
    principal = actor.principal
    resource: dict[str, Any] = {"agent_id": str(agent.id), "record_id": str(record.id)}
    if (
        not agent.is_tenant_assistant
        and not of_systems(entries_of(record.record_metadata))
        and not await withholds_content_from_trail(db, agent.id)
    ):
        # Never a Copilot note's content in the audit trail, nor a personal
        # agent's memory (spec A4): both are personal. Nor what a run read:
        # the trail's readers need no right to it.
        resource["content_snippet"] = record.content[:200]
    resource.update(extra)
    resource["by"] = principal.subject
    await append_event(
        db,
        tenant_id=principal.tenant_id,
        actor_type="operator",
        actor_id=None,
        category="admin",
        action=action,
        resource=resource,
        principal=principal,
    )


@router.get("/agents/{agent_id}/memory", response_model=MemoryListDTO)
async def list_agent_memory(
    agent_id: uuid.UUID, db: DbSession, request: Request, actor: Writer
) -> MemoryListDTO:
    agent = await _writable_agent(db, request, actor, agent_id)
    store = await _store(db, agent)
    if store is None:
        return MemoryListDTO(records=[])
    stmt = (
        select(m.MemoryRecord)
        .where(
            m.MemoryRecord.store_id == store.id,
            m.MemoryRecord.status.in_(("approved", "pending")),
            await notes_seen_by(db, store.id, agent=agent, member_id=actor.member.id),
        )
        .order_by(m.MemoryRecord.created_at.desc(), m.MemoryRecord.id)
    )
    if agent.is_tenant_assistant:
        stmt = stmt.where(m.MemoryRecord.record_metadata["member_id"].astext.is_(None))
    rows = list(await db.scalars(stmt))
    not_given = await local_model_only(db, agent, rows)
    return MemoryListDTO(records=[memory_record_dto(r, not_given=not_given) for r in rows])


@router.patch("/agents/{agent_id}/memory/{record_id}", response_model=MemoryRecordDTO)
async def update_agent_memory(
    agent_id: uuid.UUID,
    record_id: uuid.UUID,
    body: MemoryRecordUpdateRequest,
    db: DbSession,
    request: Request,
    actor: Writer,
) -> MemoryRecordDTO:
    agent = await _writable_agent(db, request, actor, agent_id)
    record = await _record(db, agent, record_id, actor)
    with domain_errors():
        await edit_record(
            db, agent=agent, record=record, content=body.content, member_id=actor.member.id
        )
    await _audit(db, actor=actor, agent=agent, record=record, action="agent.memory.updated")
    dto = await _dto(db, agent, record)
    await db.commit()
    return dto


@router.post("/agents/{agent_id}/memory/{record_id}/restore", response_model=MemoryRecordDTO)
async def restore_agent_memory(
    agent_id: uuid.UUID, record_id: uuid.UUID, db: DbSession, request: Request, actor: Writer
) -> MemoryRecordDTO:
    agent = await _writable_agent(db, request, actor, agent_id)
    record = await _record(db, agent, record_id, actor)
    with domain_errors():
        archived = await restore_record(db, record)
    await _audit(
        db,
        actor=actor,
        agent=agent,
        record=record,
        action="agent.memory.restored",
        archived_successor_ids=[str(r.id) for r in archived],
    )
    dto = await _dto(db, agent, record)
    await db.commit()
    return dto


@router.post("/agents/{agent_id}/memory/{record_id}/accept", response_model=MemoryRecordDTO)
async def accept_agent_memory(
    agent_id: uuid.UUID, record_id: uuid.UUID, db: DbSession, request: Request, actor: Writer
) -> MemoryRecordDTO:
    agent = await _writable_agent(db, request, actor, agent_id)
    record = await _record(db, agent, record_id, actor)
    with domain_errors():
        await accept_proposal(db, record, member_id=actor.member.id)
    await _audit(db, actor=actor, agent=agent, record=record, action="agent.memory.accepted")
    dto = await _dto(db, agent, record)
    await db.commit()
    return dto


@router.post("/agents/{agent_id}/memory/{record_id}/reject", response_model=MemoryRecordDTO)
async def reject_agent_memory(
    agent_id: uuid.UUID, record_id: uuid.UUID, db: DbSession, request: Request, actor: Writer
) -> MemoryRecordDTO:
    agent = await _writable_agent(db, request, actor, agent_id)
    record = await _record(db, agent, record_id, actor)
    with domain_errors():
        await reject_proposal(db, record)
    await _audit(db, actor=actor, agent=agent, record=record, action="agent.memory.rejected")
    dto = await _dto(db, agent, record)
    await db.commit()
    return dto


@router.delete(
    "/agents/{agent_id}/memory/{record_id}",
    status_code=status.HTTP_204_NO_CONTENT,
)
async def delete_agent_memory(
    agent_id: uuid.UUID, record_id: uuid.UUID, db: DbSession, request: Request, actor: Writer
) -> Response:
    agent = await _writable_agent(db, request, actor, agent_id)
    record = await _record(db, agent, record_id, actor)
    # Audited before the delete, while the row is still there to quote.
    await _audit(db, actor=actor, agent=agent, record=record, action="agent.memory.deleted")
    await db.delete(record)
    await db.flush()
    return Response(status_code=status.HTTP_204_NO_CONTENT)

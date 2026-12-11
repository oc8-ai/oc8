"""An agent's memory, for whoever may edit the agent: what it noted and what it
learned (`/agents/{id}/memory`).

* `GET` lists the agent's notes -- where each came from (`origin`), why a
  lesson was learned (`reason`) and from which run, whether it is archived,
  and proposals (`status="pending"`: control lessons waiting for a person).
  Rejected proposals are kept for the audit and not listed.
* `PATCH .../{rid}` -- a person rewords a note. It is re-embedded (a
  local-only note only ever on a local model; without one it keeps no
  embedding, never a stale or a cloud one). An agent's own note becomes
  `manual`; a learned lesson stays `learned` but is marked as edited
  (`metadata.edited_by_member_id`, `edited_at`), and no later lesson
  supersedes it (`learning.reconcile.person_edited`).
* `POST .../{rid}/restore` brings an archived note back. Lessons change
  copy-on-write (`metadata.previous_record_id` links new -> old), so the
  archived record may have a live successor: restoring archives that
  successor (kept, restorable in turn) -- one live version per chain, never
  two, and nothing is refused. Restoring counts as a use, so the nightly
  archive (`learning.archive`) does not retire it again straight away.
* `POST .../{rid}/accept` / `reject` decide a proposed lesson (learned,
  pending): approved, or rejected and kept for the audit.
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
from typing import Annotated, Any, Final

from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m
from oc8.api.deps import DbSession, authorize_agent_write, require_agent_write
from oc8.audit import append_event
from oc8.authz.scope import HumanActor
from oc8.departments.personal import withholds_content_from_trail
from oc8.learning.reconcile import EDITED_BY_KEY, person_edited
from oc8.memory.router import LOCAL_ONLY_KEY, embed_query
from oc8.schemas.dto import MemoryListDTO, MemoryRecordDTO
from oc8.schemas.requests import MemoryRecordUpdateRequest

router = APIRouter()

#: When a person last edited a record (beside `EDITED_BY_KEY`).
EDITED_AT_KEY: Final = "edited_at"
#: A copy-on-write chain is never longer than this; a cycle stops here too.
_MAX_CHAIN: Final = 100

Writer = Annotated[HumanActor, Depends(require_agent_write())]


def _iso(value: dt.datetime | None) -> str | None:
    return value.isoformat() if value is not None else None


def memory_record_dto(record: m.MemoryRecord) -> MemoryRecordDTO:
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
    )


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


async def _record(db: AsyncSession, agent: m.Agent, record_id: uuid.UUID) -> m.MemoryRecord:
    """The agent's own record `record_id` -- scoped by its store, not only the
    tenant, so another agent's (or the department's) record is a miss."""
    store = await _store(db, agent)
    record: m.MemoryRecord | None = (
        None
        if store is None
        else await db.scalar(
            select(m.MemoryRecord).where(
                m.MemoryRecord.id == record_id, m.MemoryRecord.store_id == store.id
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
    if not agent.is_tenant_assistant and not await withholds_content_from_trail(db, agent.id):
        # Never a Copilot note's content in the audit trail, nor a personal
        # agent's memory (spec A4): both are personal.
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
        )
        .order_by(m.MemoryRecord.created_at.desc(), m.MemoryRecord.id)
    )
    if agent.is_tenant_assistant:
        stmt = stmt.where(m.MemoryRecord.record_metadata["member_id"].astext.is_(None))
    rows = (await db.execute(stmt)).scalars()
    return MemoryListDTO(records=[memory_record_dto(r) for r in rows])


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
    record = await _record(db, agent, record_id)
    local_only = bool((record.record_metadata or {}).get(LOCAL_ONLY_KEY))
    # A local-only note is embedded on a local model or not at all; without
    # an embedder there is no embedding -- never the old text's.
    record.embedding = await embed_query(
        db,
        agent=agent,
        tenant_id=agent.tenant_id,
        text=body.content,
        model_locality="local" if local_only else None,
    )
    record.content = body.content
    if record.origin == "agent":
        record.origin = "manual"
    record.record_metadata = {
        **(record.record_metadata or {}),
        EDITED_BY_KEY: str(actor.member.id),
        EDITED_AT_KEY: dt.datetime.now(dt.UTC).isoformat(),
    }
    await db.flush()
    await _audit(db, actor=actor, agent=agent, record=record, action="agent.memory.updated")
    await db.commit()
    return memory_record_dto(record)


async def _live_successors(db: AsyncSession, record: m.MemoryRecord) -> list[m.MemoryRecord]:
    """The live records a copy-on-write chain led to from `record`: follow
    `metadata.previous_record_id` forward, through archived links."""
    live: list[m.MemoryRecord] = []
    seen = {record.id}
    frontier = [record.id]
    while frontier and len(seen) < _MAX_CHAIN:
        rows = (
            await db.execute(
                select(m.MemoryRecord).where(
                    m.MemoryRecord.store_id == record.store_id,
                    m.MemoryRecord.record_metadata["previous_record_id"].astext.in_(
                        [str(i) for i in frontier]
                    ),
                )
            )
        ).scalars()
        frontier = []
        for row in rows:
            if row.id in seen:
                continue
            seen.add(row.id)
            frontier.append(row.id)
            if row.archived_at is None:
                live.append(row)
    return live


@router.post("/agents/{agent_id}/memory/{record_id}/restore", response_model=MemoryRecordDTO)
async def restore_agent_memory(
    agent_id: uuid.UUID, record_id: uuid.UUID, db: DbSession, request: Request, actor: Writer
) -> MemoryRecordDTO:
    agent = await _writable_agent(db, request, actor, agent_id)
    record = await _record(db, agent, record_id)
    if record.archived_at is None:
        return memory_record_dto(record)
    now = dt.datetime.now(dt.UTC)
    successors = await _live_successors(db, record)
    for successor in successors:
        successor.archived_at = now
    # Being restored is a use: the nightly archive does not retire it again
    # at once. It keeps the chain's usage, which its successor carried.
    record.archived_at = None
    record.last_used_at = now
    record.use_count = max([record.use_count or 0, *(s.use_count or 0 for s in successors)])
    await db.flush()
    await _audit(
        db,
        actor=actor,
        agent=agent,
        record=record,
        action="agent.memory.restored",
        archived_successor_ids=[str(s.id) for s in successors],
    )
    await db.commit()
    return memory_record_dto(record)


def _proposal(record: m.MemoryRecord) -> m.MemoryRecord:
    if record.origin != "learned" or record.status != "pending":
        raise HTTPException(status.HTTP_409_CONFLICT, "only a proposed lesson can be decided")
    return record


@router.post("/agents/{agent_id}/memory/{record_id}/accept", response_model=MemoryRecordDTO)
async def accept_agent_memory(
    agent_id: uuid.UUID, record_id: uuid.UUID, db: DbSession, request: Request, actor: Writer
) -> MemoryRecordDTO:
    agent = await _writable_agent(db, request, actor, agent_id)
    record = _proposal(await _record(db, agent, record_id))
    accept_proposal(record, member_id=actor.member.id)
    await db.flush()
    await _audit(db, actor=actor, agent=agent, record=record, action="agent.memory.accepted")
    await db.commit()
    return memory_record_dto(record)


@router.post("/agents/{agent_id}/memory/{record_id}/reject", response_model=MemoryRecordDTO)
async def reject_agent_memory(
    agent_id: uuid.UUID, record_id: uuid.UUID, db: DbSession, request: Request, actor: Writer
) -> MemoryRecordDTO:
    agent = await _writable_agent(db, request, actor, agent_id)
    record = _proposal(await _record(db, agent, record_id))
    record.status = "rejected"
    await db.flush()
    await _audit(db, actor=actor, agent=agent, record=record, action="agent.memory.rejected")
    await db.commit()
    return memory_record_dto(record)


def accept_proposal(record: m.MemoryRecord, *, member_id: uuid.UUID) -> None:
    """A person accepts a proposed lesson: approved, by them. Accepting counts
    as a use, so a proposal that waited long is not archived at once."""
    record.status = "approved"
    record.approved_by = member_id
    record.last_used_at = dt.datetime.now(dt.UTC)


@router.delete(
    "/agents/{agent_id}/memory/{record_id}",
    status_code=status.HTTP_204_NO_CONTENT,
)
async def delete_agent_memory(
    agent_id: uuid.UUID, record_id: uuid.UUID, db: DbSession, request: Request, actor: Writer
) -> Response:
    agent = await _writable_agent(db, request, actor, agent_id)
    record = await _record(db, agent, record_id)
    # Audited before the delete, while the row is still there to quote.
    await _audit(db, actor=actor, agent=agent, record=record, action="agent.memory.deleted")
    await db.delete(record)
    await db.flush()
    return Response(status_code=status.HTTP_204_NO_CONTENT)

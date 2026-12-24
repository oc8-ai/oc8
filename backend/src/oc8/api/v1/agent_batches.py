"""Batch runs over HTTP: a spreadsheet run row by row through one agent.

Who may do what. Reading (list, detail, rows, download, source) is whoever may
see the agent's runs (`run:view` reach, the personal-department 404 included):
a batch's results are run content. Uploading, editing, rehearsing and starting
are the creator's -- every row acts as them -- and need the agent inside their
`run:start` reach; so are resume and retry, which start rows too, and they
refuse an archived agent. Pause and cancel are the creator's or anyone whose
`run:control` reach (`cancel_reach`) admits the agent. An agent outside the
caller's reach, or a batch of another agent, is a 404. Every change is
audited.
"""

from __future__ import annotations

import asyncio
import re
import unicodedata
import uuid
from collections.abc import Collection, Sequence
from pathlib import PurePosixPath
from typing import Annotated, Any, Literal
from urllib.parse import quote

from fastapi import (
    APIRouter,
    Depends,
    File,
    Form,
    HTTPException,
    Query,
    Request,
    Response,
    UploadFile,
    status,
)
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m
from oc8.agents.repo import (
    agent_runnable_in,
    resolve_cancel_reach,
    resolve_run_reach,
    resolve_start_reach,
    run_reachable_agent,
)
from oc8.api.deps import DbSession, require_departmental
from oc8.audit import append_event
from oc8.authz.permissions import RUN, RUN_START, VIEW, perm
from oc8.authz.scope import HumanActor
from oc8.batches import driver
from oc8.batches.export import ExportRow, export_rows
from oc8.batches.runs import runs_of_rows
from oc8.batches.sheet import MAX_FILE_BYTES, SheetRejected, parse_sheet
from oc8.batches.template import (
    ResultColumnsInvalid,
    parse_result_columns,
    unknown_placeholders,
)
from oc8.config import get_settings
from oc8.data_rights.results import flow_hidden, hidden_among
from oc8.runtime.cancellation import PARKING_ACTIONS
from oc8.runtime.states import RunState
from oc8.schemas.dto import (
    AgentBatchCountsDTO,
    AgentBatchCreatorDTO,
    AgentBatchDTO,
    AgentBatchesDTO,
    AgentBatchRowDTO,
)
from oc8.schemas.paging import Page
from oc8.schemas.requests import (
    MAX_BATCH_TOKEN_CAP,
    AgentBatchStartRequest,
    AgentBatchUpdateRequest,
)
from oc8.storage import s3

router = APIRouter()

_RunViewer = Annotated[HumanActor, Depends(require_departmental(perm(RUN, VIEW)))]
_RunStarter = Annotated[HumanActor, Depends(require_departmental(RUN_START))]

#: Tokens per row a fresh batch may spend before it pauses itself.
_TOKENS_PER_ROW = 50_000
_PREVIEW_ROWS = 5
_MAX_BATCHES = 200
_EDITABLE = ("draft", "ready")
_CAP_EDITABLE = ("draft", "ready", "paused")
_XLSX_TYPE = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
_CSV_TYPE = "text/csv; charset=utf-8"
_COUNT_KEYS = ("queued", "running", "waiting", "done", "failed", "skipped")


# ----------------------------------------------------------------- helpers


def _fail(code: int, error: str, **extra: Any) -> HTTPException:
    return HTTPException(code, {"error": error, **extra})


async def _agent_in_view_reach(
    request: Request, db: DbSession, actor: HumanActor, agent_id: uuid.UUID
) -> m.Agent:
    reach = await resolve_run_reach(request, db, actor, perm(RUN, VIEW))
    agent = await run_reachable_agent(
        db, reach=reach, tenant_id=actor.principal.tenant_id, agent_id=agent_id
    )
    if agent is None or agent.tenant_id != actor.principal.tenant_id:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "agent not found")
    return agent


async def _agent_in_start_reach(
    request: Request, db: DbSession, actor: HumanActor, agent_id: uuid.UUID
) -> m.Agent:
    agent = await _agent_in_view_reach(request, db, actor, agent_id)
    reach = await resolve_start_reach(request, db, actor)
    if not agent_runnable_in(reach, agent):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "agent not found")
    return agent


async def _batch_of(
    db: DbSession, agent: m.Agent, batch_id: uuid.UUID, *, lock: bool = False
) -> m.AgentBatch:
    stmt = select(m.AgentBatch).where(
        m.AgentBatch.id == batch_id,
        m.AgentBatch.agent_id == agent.id,
        m.AgentBatch.tenant_id == agent.tenant_id,
    )
    if lock:
        stmt = stmt.with_for_update()
    batch = (await db.execute(stmt.execution_options(populate_existing=True))).scalar_one_or_none()
    if batch is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "batch not found")
    return batch


def _require_creator(actor: HumanActor, batch: m.AgentBatch) -> None:
    if batch.created_by != actor.member.id:
        raise _fail(status.HTTP_403_FORBIDDEN, "not_your_batch")


async def _may_control(
    request: Request, db: DbSession, actor: HumanActor, agent: m.Agent, batch: m.AgentBatch
) -> bool:
    if batch.created_by == actor.member.id:
        return True
    reach = await resolve_cancel_reach(request, db, actor)
    reachable = await run_reachable_agent(
        db, reach=reach, tenant_id=actor.principal.tenant_id, agent_id=agent.id
    )
    return reachable is not None


async def _audit(
    db: DbSession, actor: HumanActor, action: str, agent: m.Agent, batch: m.AgentBatch, **extra: Any
) -> None:
    await append_event(
        db,
        tenant_id=actor.principal.tenant_id,
        actor_type="operator",
        actor_id=None,
        category="admin",
        action=action,
        resource={"agent_id": str(agent.id), "batch_id": str(batch.id), **extra},
        principal=actor.principal,
    )


async def _stats(
    db: DbSession, batch_ids: list[uuid.UUID]
) -> tuple[dict[uuid.UUID, dict[str, int]], dict[uuid.UUID, int], dict[uuid.UUID, int]]:
    """Per batch: real rows by status (one GROUP BY), tokens the real rows
    used, tokens the rehearsal used."""
    counts: dict[uuid.UUID, dict[str, int]] = {b: {} for b in batch_ids}
    used: dict[uuid.UUID, int] = dict.fromkeys(batch_ids, 0)
    rehearsal: dict[uuid.UUID, int] = dict.fromkeys(batch_ids, 0)
    if not batch_ids:
        return counts, used, rehearsal
    row = m.AgentBatchRow
    grouped = await db.execute(
        select(row.batch_id, row.rehearsal, row.status, func.count(), func.sum(row.tokens))
        .where(row.batch_id.in_(batch_ids))
        .group_by(row.batch_id, row.rehearsal, row.status)
    )
    for batch_id, is_rehearsal, row_status, count, tokens in grouped.all():
        if is_rehearsal:
            rehearsal[batch_id] += int(tokens or 0)
        else:
            counts[batch_id][row_status] = int(count)
            used[batch_id] += int(tokens or 0)
    return counts, used, rehearsal


async def _batch_dtos(
    request: Request,
    db: DbSession,
    actor: HumanActor,
    agent: m.Agent,
    batches: list[m.AgentBatch],
    *,
    preview: bool = False,
) -> list[AgentBatchDTO]:
    counts, used, rehearsal = await _stats(db, [b.id for b in batches])
    version_ids = {b.agent_version_id for b in batches if b.agent_version_id} | (
        {agent.current_version_id} if agent.current_version_id else set()
    )
    version_nos: dict[uuid.UUID, int] = {}
    if version_ids:
        version_nos = {
            vid: no
            for vid, no in (
                await db.execute(
                    select(m.AgentVersion.id, m.AgentVersion.version_no).where(
                        m.AgentVersion.id.in_(version_ids)
                    )
                )
            ).all()
        }
    members = {
        mem.id: mem
        for mem in (
            await db.execute(
                select(m.OrgMember).where(m.OrgMember.id.in_({b.created_by for b in batches}))
            )
        )
        .scalars()
        .all()
    }
    startable = agent_runnable_in(await resolve_start_reach(request, db, actor), agent)
    cancel_all = (
        await run_reachable_agent(
            db,
            reach=await resolve_cancel_reach(request, db, actor),
            tenant_id=actor.principal.tenant_id,
            agent_id=agent.id,
        )
        is not None
    )
    out: list[AgentBatchDTO] = []
    for batch in batches:
        creator = members.get(batch.created_by)
        mine = batch.created_by == actor.member.id
        flow = driver.is_flow_batch(batch)
        first_rows: list[dict[str, str]] = []
        if preview:
            first_rows = [
                dict(r)
                for r in (
                    await db.execute(
                        select(m.AgentBatchRow.input)
                        .where(
                            m.AgentBatchRow.batch_id == batch.id,
                            m.AgentBatchRow.rehearsal.is_(False),
                        )
                        .order_by(m.AgentBatchRow.row_index)
                        .limit(_PREVIEW_ROWS)
                    )
                )
                .scalars()
                .all()
            ]
        out.append(
            AgentBatchDTO(
                id=str(batch.id),
                agent_id=str(batch.agent_id),
                name=batch.name,
                status=batch.status,
                pause_reason=batch.pause_reason,
                error=batch.error,
                instruction=batch.instruction,
                columns=list(batch.columns),
                result_columns=list(batch.result_columns),
                token_cap=batch.token_cap,
                tokens_used=used[batch.id],
                rehearsal_tokens=rehearsal[batch.id],
                counts=AgentBatchCountsDTO(**{k: counts[batch.id].get(k, 0) for k in _COUNT_KEYS}),
                row_count=batch.row_count,
                version_no=version_nos.get(batch.agent_version_id)
                if batch.agent_version_id
                else None,
                current_version_no=(
                    version_nos.get(agent.current_version_id) if agent.current_version_id else None
                ),
                created_by=AgentBatchCreatorDTO(
                    id=str(batch.created_by),
                    name=(creator.display_name or creator.subject) if creator else "",
                ),
                may_control=mine or cancel_all,
                # A flow's batch runs by itself: nobody resumes, retries or
                # re-caps it (the routes answer 409 `flow_batch`).
                may_resume=mine and startable and not flow,
                may_edit=mine and startable and batch.status in _CAP_EDITABLE and not flow,
                created_at=batch.created_at.isoformat(),
                started_at=batch.started_at.isoformat() if batch.started_at else None,
                finished_at=batch.finished_at.isoformat() if batch.finished_at else None,
                preview=first_rows,
                flow_run_id=str(batch.flow_run_id) if flow else None,
                has_source=batch.source_key is not None,
            )
        )
    return out


async def _one_dto(
    request: Request, db: DbSession, actor: HumanActor, agent: m.Agent, batch: m.AgentBatch
) -> AgentBatchDTO:
    await db.refresh(batch)
    [dto] = await _batch_dtos(request, db, actor, agent, [batch], preview=True)
    return dto


async def _availability(
    db: DbSession, agent: m.Agent
) -> Literal["runtime", "unpublished", "paused"] | None:
    try:
        await driver._check_available(db, agent)
    except driver.BatchUnavailable as exc:
        return exc.reason
    return None


async def _versions_changed(db: DbSession, exc: driver.VersionChanged) -> HTTPException:
    nos = {
        vid: no
        for vid, no in (
            await db.execute(
                select(m.AgentVersion.id, m.AgentVersion.version_no).where(
                    m.AgentVersion.id.in_((exc.rehearsed_version_id, exc.current_version_id))
                )
            )
        ).all()
    }
    return _fail(
        status.HTTP_409_CONFLICT,
        "version_changed",
        rehearsedVersion=nos.get(exc.rehearsed_version_id),
        currentVersion=nos.get(exc.current_version_id),
    )


async def _run_action(db: DbSession, call: Any) -> Any:
    """Run a driver action, answering its refusals the way every route does.
    Returns what the action returns."""
    try:
        return await call
    except driver.BatchUnavailable as exc:
        raise _fail(status.HTTP_409_CONFLICT, "batch_unavailable", reason=exc.reason) from exc
    except driver.BatchIncomplete as exc:
        raise _fail(status.HTTP_409_CONFLICT, "batch_incomplete", errors=exc.errors) from exc
    except driver.VersionChanged as exc:
        raise await _versions_changed(db, exc) from exc
    except driver.BatchStateError as exc:
        if exc.status == driver.TOKEN_CAP:
            raise _fail(status.HTTP_409_CONFLICT, "token_cap") from exc
        if exc.status == driver.FLOW_BATCH:
            # A flow's batch runs by itself and can only be cancelled.
            raise _fail(status.HTTP_409_CONFLICT, "flow_batch") from exc
        raise _fail(status.HTTP_409_CONFLICT, "invalid_state", status=exc.status) from exc


def _safe_filename(name: str, fallback: str) -> str:
    cleaned = re.sub(r'[\x00-\x1f"\\/;]+', "_", name).strip()
    return cleaned or fallback


#: Letters an ASCII spelling writes out rather than strips: German readers
#: expect "ae" for "ä", not "a".
_SPELLED_OUT = str.maketrans(
    {"ä": "ae", "ö": "oe", "ü": "ue", "ß": "ss", "Ä": "Ae", "Ö": "Oe", "Ü": "Ue", "ẞ": "SS"}
)


#: What a quoted `filename` parameter must never hold.
_HEADER_UNSAFE = '"\\/;'


def _ascii_filename(filename: str) -> str:
    """`filename` in ASCII, still readable: umlauts spelled out, accents
    dropped (NFKD), anything left "_". Cleaned after normalising, as the
    last step: NFKD turns a fullwidth quote, backslash or semicolon into the
    plain one `_safe_filename` already removed."""
    composed = unicodedata.normalize("NFC", filename)  # "a" + U+0308 is an "ä" too
    decomposed = unicodedata.normalize("NFKD", composed.translate(_SPELLED_OUT))
    stripped = "".join(c for c in decomposed if not unicodedata.combining(c))
    return "".join(
        c if c.isascii() and c.isprintable() and c not in _HEADER_UNSAFE else "_" for c in stripped
    )


def _attachment(filename: str) -> dict[str, str]:
    """A Content-Disposition that survives any name: an ASCII fallback in
    `filename` and the real one percent-encoded in `filename*` (RFC 6266)."""
    ascii_name = _ascii_filename(filename)
    return {
        "Content-Disposition": (
            f"attachment; filename=\"{ascii_name}\"; filename*=UTF-8''{quote(filename, safe='')}"
        )
    }


# ------------------------------------------------------------------ routes


@router.get("/agents/{agent_id}/batches", response_model=AgentBatchesDTO)
async def list_agent_batches(
    agent_id: uuid.UUID, request: Request, db: DbSession, actor: _RunViewer
) -> AgentBatchesDTO:
    agent = await _agent_in_view_reach(request, db, actor, agent_id)
    reason = await _availability(db, agent)
    start_reach = await resolve_start_reach(request, db, actor)
    batches = list(
        (
            await db.execute(
                select(m.AgentBatch)
                .where(m.AgentBatch.agent_id == agent.id, m.AgentBatch.tenant_id == agent.tenant_id)
                .order_by(m.AgentBatch.created_at.desc(), m.AgentBatch.id.desc())
                .limit(_MAX_BATCHES)
            )
        )
        .scalars()
        .all()
    )
    return AgentBatchesDTO(
        available=reason is None,
        unavailable_reason=reason,
        may_start=reason is None and agent_runnable_in(start_reach, agent),
        batches=await _batch_dtos(request, db, actor, agent, batches),
    )


@router.post(
    "/agents/{agent_id}/batches",
    response_model=AgentBatchDTO,
    status_code=status.HTTP_201_CREATED,
)
async def create_agent_batch(
    agent_id: uuid.UUID,
    request: Request,
    db: DbSession,
    actor: _RunStarter,
    file: Annotated[UploadFile, File()],
    name: Annotated[str | None, Form(max_length=200)] = None,
) -> AgentBatchDTO:
    agent = await _agent_in_start_reach(request, db, actor, agent_id)
    reason = await _availability(db, agent)
    if reason is not None:
        raise _fail(status.HTTP_409_CONFLICT, "batch_unavailable", reason=reason)
    filename = _safe_filename(PurePosixPath(file.filename or "").name, "upload")
    raw = await file.read(MAX_FILE_BYTES + 1)
    try:
        parsed = await asyncio.to_thread(parse_sheet, raw, filename)
    except SheetRejected as exc:
        code = status.HTTP_413_CONTENT_TOO_LARGE if exc.code == "too_large" else 422
        raise _fail(code, exc.code, message=exc.message) from exc

    batch_id = uuid.uuid4()
    tenant_id = actor.principal.tenant_id
    source_key = f"{tenant_id}/agent_batch/{batch_id}/{filename}"
    await s3.put_object(source_key, raw, parsed.content_type)
    title = (name or "").strip() or PurePosixPath(filename).stem or filename
    batch = m.AgentBatch(
        id=batch_id,
        tenant_id=tenant_id,
        agent_id=agent.id,
        created_by=actor.member.id,
        name=title,
        columns=parsed.columns,
        token_cap=min(_TOKENS_PER_ROW * len(parsed.rows), MAX_BATCH_TOKEN_CAP),
        source_key=source_key,
        source_filename=filename,
        source_content_type=parsed.content_type,
        row_count=len(parsed.rows),
    )
    db.add(batch)
    await db.flush()
    db.add_all(
        [
            m.AgentBatchRow(tenant_id=tenant_id, batch_id=batch_id, row_index=i, input=row)
            for i, row in enumerate(parsed.rows)
        ]
    )
    await db.flush()
    await _audit(db, actor, "agent_batch.create", agent, batch, rows=batch.row_count)
    return await _one_dto(request, db, actor, agent, batch)


@router.get("/agents/{agent_id}/batches/{batch_id}", response_model=AgentBatchDTO)
async def get_agent_batch(
    agent_id: uuid.UUID, batch_id: uuid.UUID, request: Request, db: DbSession, actor: _RunViewer
) -> AgentBatchDTO:
    agent = await _agent_in_view_reach(request, db, actor, agent_id)
    batch = await _batch_of(db, agent, batch_id)
    return await _one_dto(request, db, actor, agent, batch)


@router.patch("/agents/{agent_id}/batches/{batch_id}", response_model=AgentBatchDTO)
async def update_agent_batch(
    agent_id: uuid.UUID,
    batch_id: uuid.UUID,
    body: AgentBatchUpdateRequest,
    request: Request,
    db: DbSession,
    actor: _RunStarter,
) -> AgentBatchDTO:
    agent = await _agent_in_start_reach(request, db, actor, agent_id)
    batch = await _batch_of(db, agent, batch_id, lock=True)
    _require_creator(actor, batch)
    sent = body.model_fields_set
    content = {"instruction", "result_columns"} & sent
    if content and batch.status not in _EDITABLE:
        raise _fail(status.HTTP_409_CONFLICT, "invalid_state", status=batch.status)
    if "token_cap" in sent and driver.is_flow_batch(batch):
        # Its flow set the cap (per item); a flow batch never waits on it.
        raise _fail(status.HTTP_409_CONFLICT, "flow_batch")
    if "token_cap" in sent and batch.status not in _CAP_EDITABLE:
        raise _fail(status.HTTP_409_CONFLICT, "invalid_state", status=batch.status)

    if body.instruction is not None:
        unknown = unknown_placeholders(body.instruction, list(batch.columns))
        if unknown:
            raise _fail(422, "unknown_columns", columns=unknown)
    parsed_columns = None
    if body.result_columns is not None:
        try:
            parsed_columns = parse_result_columns(
                body.result_columns, source_columns=list(batch.columns)
            )
        except ResultColumnsInvalid as exc:
            raise _fail(422, "result_columns_invalid", message=str(exc)) from exc

    if body.name is not None:
        batch.name = body.name.strip() or batch.name
    if body.instruction is not None:
        batch.instruction = body.instruction
    if parsed_columns is not None:
        batch.result_columns = [
            {
                "name": c.name,
                "description": c.description,
                "type": c.type,
                **({"options": list(c.options)} if c.options else {}),
            }
            for c in parsed_columns
        ]
    if body.token_cap is not None:
        batch.token_cap = body.token_cap
    if content and batch.status == "ready":
        batch.status = "draft"
    await db.flush()
    await _audit(db, actor, "agent_batch.update", agent, batch, fields=sorted(sent))
    return await _one_dto(request, db, actor, agent, batch)


@router.post("/agents/{agent_id}/batches/{batch_id}/rehearse", response_model=AgentBatchDTO)
async def rehearse_agent_batch(
    agent_id: uuid.UUID, batch_id: uuid.UUID, request: Request, db: DbSession, actor: _RunStarter
) -> AgentBatchDTO:
    agent = await _agent_in_start_reach(request, db, actor, agent_id)
    batch = await _batch_of(db, agent, batch_id)
    _require_creator(actor, batch)
    await _run_action(db, driver.rehearse(db, batch=batch, agent=agent))
    await _audit(db, actor, "agent_batch.rehearse", agent, batch)
    return await _one_dto(request, db, actor, agent, batch)


@router.post("/agents/{agent_id}/batches/{batch_id}/start", response_model=AgentBatchDTO)
async def start_agent_batch(
    agent_id: uuid.UUID,
    batch_id: uuid.UUID,
    request: Request,
    db: DbSession,
    actor: _RunStarter,
    body: AgentBatchStartRequest | None = None,
) -> AgentBatchDTO:
    agent = await _agent_in_start_reach(request, db, actor, agent_id)
    batch = await _batch_of(db, agent, batch_id)
    _require_creator(actor, batch)
    keep = body.keep_rehearsed_version if body is not None else False
    await _run_action(db, driver.start(db, batch=batch, agent=agent, keep_rehearsed_version=keep))
    await _audit(db, actor, "agent_batch.start", agent, batch, kept_version=keep)
    return await _one_dto(request, db, actor, agent, batch)


async def _controlled(
    request: Request, db: DbSession, actor: HumanActor, agent_id: uuid.UUID, batch_id: uuid.UUID
) -> tuple[m.Agent, m.AgentBatch]:
    agent = await _agent_in_view_reach(request, db, actor, agent_id)
    batch = await _batch_of(db, agent, batch_id)
    if not await _may_control(request, db, actor, agent, batch):
        raise _fail(status.HTTP_403_FORBIDDEN, "not_your_batch")
    return agent, batch


async def _restartable(
    request: Request, db: DbSession, actor: HumanActor, agent_id: uuid.UUID, batch_id: uuid.UUID
) -> tuple[m.Agent, m.AgentBatch]:
    """Resume and retry start rows, each acting as the creator: theirs alone,
    inside their `run:start` reach, and never on an archived agent."""
    agent = await _agent_in_view_reach(request, db, actor, agent_id)
    batch = await _batch_of(db, agent, batch_id)
    _require_creator(actor, batch)
    if agent.deleted_at is not None:
        raise _fail(status.HTTP_409_CONFLICT, "batch_unavailable", reason="archived")
    if not agent_runnable_in(await resolve_start_reach(request, db, actor), agent):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "agent not found")
    return agent, batch


@router.post("/agents/{agent_id}/batches/{batch_id}/pause", response_model=AgentBatchDTO)
async def pause_agent_batch(
    agent_id: uuid.UUID, batch_id: uuid.UUID, request: Request, db: DbSession, actor: _RunViewer
) -> AgentBatchDTO:
    agent, batch = await _controlled(request, db, actor, agent_id, batch_id)
    await _run_action(db, driver.pause(db, batch))
    await _audit(db, actor, "agent_batch.pause", agent, batch)
    return await _one_dto(request, db, actor, agent, batch)


@router.post("/agents/{agent_id}/batches/{batch_id}/resume", response_model=AgentBatchDTO)
async def resume_agent_batch(
    agent_id: uuid.UUID, batch_id: uuid.UUID, request: Request, db: DbSession, actor: _RunStarter
) -> AgentBatchDTO:
    agent, batch = await _restartable(request, db, actor, agent_id, batch_id)
    await _run_action(db, driver.resume(db, batch))
    await _audit(db, actor, "agent_batch.resume", agent, batch)
    return await _one_dto(request, db, actor, agent, batch)


@router.post("/agents/{agent_id}/batches/{batch_id}/cancel", response_model=AgentBatchDTO)
async def cancel_agent_batch(
    agent_id: uuid.UUID, batch_id: uuid.UUID, request: Request, db: DbSession, actor: _RunViewer
) -> AgentBatchDTO:
    agent, batch = await _controlled(request, db, actor, agent_id, batch_id)
    await _run_action(
        db, driver.cancel(db, batch, member_id=actor.member.id, principal=actor.principal)
    )
    await _audit(db, actor, "agent_batch.cancel", agent, batch)
    return await _one_dto(request, db, actor, agent, batch)


@router.post("/agents/{agent_id}/batches/{batch_id}/retry", response_model=AgentBatchDTO)
async def retry_agent_batch(
    agent_id: uuid.UUID, batch_id: uuid.UUID, request: Request, db: DbSession, actor: _RunStarter
) -> AgentBatchDTO:
    agent, batch = await _restartable(request, db, actor, agent_id, batch_id)
    queued = await _run_action(db, driver.retry_failed(db, batch))
    await _audit(db, actor, "agent_batch.retry", agent, batch, rows=queued)
    return await _one_dto(request, db, actor, agent, batch)


async def _waiting_items(db: AsyncSession, runs: Sequence[Any]) -> dict[uuid.UUID, str]:
    """For each waiting `(run id, state, task id)`: the id of the pending
    approval it parks on, or of its open question -- the item My work opens.
    The newest one when there are several; a card naming another run of the
    same task is not this run's."""
    found: dict[uuid.UUID, str] = {}
    by_task = {
        task_id: run_id
        for run_id, state, task_id in runs
        if state == RunState.WAITING_FOR_APPROVAL.value and task_id is not None
    }
    if by_task:
        cards = await db.execute(
            select(m.ApprovalRequest)
            .where(
                m.ApprovalRequest.task_id.in_(list(by_task)),
                m.ApprovalRequest.status == "pending",
                m.ApprovalRequest.action_type.in_(PARKING_ACTIONS),
            )
            .order_by(m.ApprovalRequest.created_at)
        )
        for card in cards.scalars().all():
            run_id = by_task[card.task_id]
            named = (card.payload or {}).get("run_id")
            if named is None or str(named) == str(run_id):
                found[run_id] = str(card.id)
    asking = [run_id for run_id, state, _task in runs if state == RunState.WAITING_FOR_INPUT.value]
    if asking:
        questions = await db.execute(
            select(m.Clarification.run_id, m.Clarification.id)
            .where(m.Clarification.run_id.in_(asking), m.Clarification.status == "open")
            .order_by(m.Clarification.created_at)
        )
        for run_id, clar_id in questions.all():
            found[run_id] = str(clar_id)
    return found


@router.get("/agents/{agent_id}/batches/{batch_id}/rows", response_model=Page[AgentBatchRowDTO])
async def list_agent_batch_rows(
    agent_id: uuid.UUID,
    batch_id: uuid.UUID,
    request: Request,
    db: DbSession,
    actor: _RunViewer,
    row_status: Annotated[
        Literal["queued", "running", "waiting", "done", "failed", "skipped"] | None,
        Query(alias="status"),
    ] = None,
    rehearsal: bool = False,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> Page[AgentBatchRowDTO]:
    agent = await _agent_in_view_reach(request, db, actor, agent_id)
    batch = await _batch_of(db, agent, batch_id)
    row = m.AgentBatchRow
    base = select(row).where(row.batch_id == batch.id, row.rehearsal.is_(rehearsal))
    if row_status is not None:
        base = base.where(row.status == row_status)
    total = (await db.execute(select(func.count()).select_from(base.subquery()))).scalar_one()
    rows = list(
        (await db.execute(base.order_by(row.row_index).limit(limit).offset(offset))).scalars().all()
    )
    waiting_on: dict[uuid.UUID, str] = {}
    items_of: dict[uuid.UUID, str] = {}
    run_ids = [r.agent_run_id for r in rows if r.status == "waiting" and r.agent_run_id]
    if run_ids:
        waiting_runs = (
            await db.execute(
                select(m.AgentRun.id, m.AgentRun.state, m.AgentRun.task_id).where(
                    m.AgentRun.id.in_(run_ids)
                )
            )
        ).all()
        waiting_on = {rid: state for rid, state, _task in waiting_runs}
        items_of = await _waiting_items(db, waiting_runs)
    withheld = await _withheld_rows(db, batch, rows, member_id=actor.member.id)
    kind = {
        RunState.WAITING_FOR_APPROVAL.value: "approval",
        RunState.WAITING_FOR_INPUT.value: "input",
    }
    return Page[AgentBatchRowDTO](
        items=[
            AgentBatchRowDTO(
                index=r.row_index + 1,
                status=r.status,
                input={} if r.id in withheld and batch.flow_run_id else dict(r.input),
                result=None if r.id in withheld else r.result,
                error=None if r.id in withheld else r.error,
                content_hidden=r.id in withheld,
                run_id=str(r.agent_run_id) if r.agent_run_id else None,
                waiting_for=(
                    kind.get(waiting_on.get(r.agent_run_id, "")) if r.agent_run_id else None
                ),
                waiting_on_id=items_of.get(r.agent_run_id) if r.agent_run_id else None,
                attempts=r.attempts,
                tokens=r.tokens,
            )
            for r in rows
        ],
        total_count=total,
    )


@router.get("/agents/{agent_id}/batches/{batch_id}/download")
async def download_agent_batch(
    agent_id: uuid.UUID,
    batch_id: uuid.UUID,
    request: Request,
    db: DbSession,
    actor: _RunViewer,
    format: Literal["xlsx", "csv"] = "xlsx",
) -> Response:
    agent = await _agent_in_view_reach(request, db, actor, agent_id)
    batch = await _batch_of(db, agent, batch_id)
    data = await batch_results(
        request, db, batch, fmt=format, link_runs=True, member_id=actor.member.id
    )
    await _audit(db, actor, "agent_batch.download", agent, batch, format=format)
    filename = _safe_filename(batch.name, "batch")
    return results_response(data, format, f"{filename}-results.{format}")


async def _withheld_rows(
    db: AsyncSession,
    batch: m.AgentBatch,
    rows: Collection[m.AgentBatchRow],
    *,
    member_id: uuid.UUID,
) -> set[uuid.UUID]:
    """The rows whose result is from data the member may not see. The items of a
    flow's batch come from its earlier stages: before a run took one over, what
    the flow holds decides."""
    had = runs_of_rows(m.AgentBatchRow.id.in_([r.id for r in rows]))
    runs = (await db.execute(select(had.c.row_id, had.c.run_id))).all()
    hidden = await hidden_among(db, (run_id for _, run_id in runs), member_id=member_id)
    withheld = {row_id for row_id, run_id in runs if run_id in hidden}
    flow_run = await db.get(m.FlowRun, batch.flow_run_id) if batch.flow_run_id else None
    if flow_run is not None and await flow_hidden(db, flow_run, member_id=member_id):
        withheld |= {r.id for r in rows if r.agent_run_id is None}
    return withheld


async def batch_results(
    request: Request,
    db: AsyncSession,
    batch: m.AgentBatch,
    *,
    fmt: Literal["xlsx", "csv"],
    link_runs: bool,
    member_id: uuid.UUID,
) -> bytes:
    """Every (non-rehearsal) row of `batch` with its result, as a file
    (`export_rows`: no live formulas). `link_runs`: each row's run as a link
    into the agent's live log, for a reader who may open it. A row from data
    the member may not see keeps its status alone (`_withheld_rows`)."""
    # The configured public URL, as every other link oc8 hands out: never the
    # request's Origin, which the client chooses.
    base = (get_settings().frontend_base_url.strip() or str(request.base_url)).rstrip("/")
    rows = (
        (
            await db.execute(
                select(m.AgentBatchRow)
                .where(m.AgentBatchRow.batch_id == batch.id, m.AgentBatchRow.rehearsal.is_(False))
                .order_by(m.AgentBatchRow.row_index)
            )
        )
        .scalars()
        .all()
    )
    withheld = await _withheld_rows(db, batch, rows, member_id=member_id)
    export = [
        ExportRow(
            input={} if r.id in withheld and batch.flow_run_id else dict(r.input),
            result=None if r.id in withheld else r.result,
            status=r.status,
            error=None if r.id in withheld else r.error,
            run_url=(
                f"{base}/agents/{batch.agent_id}?tab=livelog&runId={r.agent_run_id}"
                if link_runs and r.agent_run_id
                else None
            ),
        )
        for r in rows
    ]
    return await asyncio.to_thread(
        export_rows,
        columns=list(batch.columns),
        result_columns=[str(c["name"]) for c in batch.result_columns],
        rows=export,
        fmt=fmt,
    )


def results_response(data: bytes, fmt: Literal["xlsx", "csv"], filename: str) -> Response:
    """An export as a download named `filename` (any name; `_attachment`)."""
    return Response(
        content=data,
        media_type=_XLSX_TYPE if fmt == "xlsx" else _CSV_TYPE,
        headers=_attachment(filename),
    )


@router.get("/agents/{agent_id}/batches/{batch_id}/source")
async def download_agent_batch_source(
    agent_id: uuid.UUID, batch_id: uuid.UUID, request: Request, db: DbSession, actor: _RunViewer
) -> Response:
    agent = await _agent_in_view_reach(request, db, actor, agent_id)
    batch = await _batch_of(db, agent, batch_id)
    if batch.source_key is None:  # a flow's batch: nothing was uploaded
        raise _fail(status.HTTP_404_NOT_FOUND, "source_missing")
    try:
        data = await s3.get_object(batch.source_key)
    except Exception as exc:
        raise _fail(status.HTTP_404_NOT_FOUND, "source_missing") from exc
    await _audit(db, actor, "agent_batch.source_download", agent, batch)
    filename = _safe_filename(batch.source_filename or "", "source")
    return Response(
        content=data,
        media_type=batch.source_content_type or "application/octet-stream",
        headers=_attachment(filename),
    )

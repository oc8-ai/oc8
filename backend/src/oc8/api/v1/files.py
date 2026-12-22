"""File attachments: upload endpoints scoped by owner (chat session or agent
instructions), plus the shared GET/DELETE by attachment id. See
docs/superpowers/specs/2026-09-03-chat-and-instruction-file-attachments-design.md's
Security Considerations -- no presigned URLs, every byte flows through here
after the same ownership/RLS checks every other protected resource uses."""

from __future__ import annotations

import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Request, UploadFile, status
from fastapi.responses import Response

from oc8 import models as m
from oc8.api.deps import DbSession, require_departmental
from oc8.api.v1._chat_common import session_owned_by_caller
from oc8.approvals.repo import lists_preview
from oc8.authz.authority import authority_for_principal
from oc8.authz.permissions import AGENT, APPROVAL_DECIDE, COPILOT_USE, VIEW, perm
from oc8.authz.scope import HumanActor
from oc8.chat.audio_files import enqueue_audio_transcription
from oc8.chat.files_kb import enqueue_chat_file_ingest, forget_chat_file
from oc8.schemas.dto import FileAttachmentDTO
from oc8.storage import s3
from oc8.storage.attachment_access import decider_may_open, member_may_open_attachment
from oc8.storage.attachments import (
    AttachmentTooLarge,
    UnsupportedContentType,
    delete_attachment_blobs,
    store_attachment_bytes,
    transcription_state,
    upload_content_type,
)

router = APIRouter()

#: Who may ask for a file at all: beside `agent:view`, every member with Oscar
#: (the files of their own runs) and whoever decides approvals (the files a
#: card lists). Which file, `_readable_attachment` decides: a 404 for the rest.
_Reader = Annotated[
    HumanActor,
    Depends(require_departmental(perm(AGENT, VIEW), or_tenant_wide=(COPILOT_USE, APPROVAL_DECIDE))),
]


def _attachment_dto(row: m.FileAttachment) -> FileAttachmentDTO:
    transcription, note_code, note = transcription_state(row)
    return FileAttachmentDTO(
        id=str(row.id),
        filename=row.filename,
        content_type=row.content_type,
        size_bytes=row.size_bytes,
        is_image=row.is_image,
        created_at=row.created_at.isoformat(),
        transcription=transcription,
        transcription_note_code=note_code,
        transcription_note=note,
    )


async def _store_upload(
    db: DbSession, *, tenant_id: uuid.UUID, owner_type: str, owner_id: uuid.UUID, file: UploadFile
) -> m.FileAttachment:
    raw = await file.read()
    filename = file.filename or "upload"
    # Some systems send an office document without its type (a .pptx on a
    # machine without the office suite): its extension says what it is. An
    # audio file likewise, and an audio type's other names become canonical.
    content_type = upload_content_type(file.content_type, filename)
    try:
        return await store_attachment_bytes(
            db,
            tenant_id=tenant_id,
            owner_type=owner_type,
            owner_id=owner_id,
            filename=filename,
            raw=raw,
            content_type=content_type,
        )
    except UnsupportedContentType as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, str(exc)) from exc
    except AttachmentTooLarge as exc:
        raise HTTPException(status.HTTP_413_REQUEST_ENTITY_TOO_LARGE, str(exc)) from exc


@router.post(
    "/chat/sessions/{session_id}/attachments",
    response_model=FileAttachmentDTO,
    status_code=status.HTTP_201_CREATED,
)
async def upload_chat_attachment(
    session_id: uuid.UUID,
    db: DbSession,
    actor: Annotated[HumanActor, Depends(require_departmental(perm(AGENT, VIEW)))],
    file: UploadFile,
) -> FileAttachmentDTO:
    session = await session_owned_by_caller(session_id, db, actor)
    row = await _store_upload(
        db,
        tenant_id=actor.principal.tenant_id,
        owner_type="chat_message",
        owner_id=session_id,
        file=file,
    )
    # At upload, not at send: the file is usually indexed by the time the
    # message goes out (spec §5.4). Only a large file is queued.
    await enqueue_chat_file_ingest(db, attachment=row, session=session)
    await db.commit()
    # An audio file is transcribed in the background, charged to the uploader;
    # queued once its row is committed, so the worker can read it.
    await enqueue_audio_transcription(db, attachment=row, member_id=actor.member.id)
    return _attachment_dto(row)


async def _owned_attachment(
    request: Request, db: DbSession, actor: HumanActor, attachment_id: uuid.UUID
) -> m.FileAttachment:
    """The rule itself is `storage.attachment_access.member_may_open_attachment`,
    shared with the chat context resolver so pinning and downloading a file
    cannot disagree.

    Same ownership contract every other protected read enforces: either the
    row does not exist, or it exists but this caller may not see it -- both
    404 identically, so a caller can never learn which is true.

    The `chat_message` branch has two shapes because `FileAttachment.owner_id`
    changes meaning partway through a turn's life (see the design doc's Data
    Model section): it is a `ChatSession.id` from the moment a file is
    uploaded until the message that references it is actually sent, and a
    `ChatMessage.id` from `chat/service.py`'s `send_message` re-point onward.
    Try the session lookup directly first (the pre-send shape, and the
    overwhelmingly common one -- most attachments are read back moments after
    upload, before the surrounding message exists at all); only fall back to
    resolving through the message once that comes back empty, then re-run the
    exact same session-ownership check against the message's session. Either
    branch failing -- session/message missing, or found but not owned by this
    actor -- is the same 404 as above.

    `agent_run` (a file an agent produced during a run -- see
    `oc8.runtime.workspace`/`write_output_file`) shares the `agent_instructions`
    visibility check: `owner_id` is the `AgentRun.id`, resolved to its
    `agent_id` first, then gated the same way -- AND by the run rule
    (`resolve_run_reach` with `run:view`), because a run's output file is run
    output: a seat that may see the agent but holds no `run:view` must not
    download what `GET /runs/{id}` would refuse it.
    """
    row = await db.get(m.FileAttachment, attachment_id)
    if row is None or row.tenant_id != actor.principal.tenant_id:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "file not found")
    authority = await authority_for_principal(request, db, actor.principal)
    if not await member_may_open_attachment(
        db, member=actor.member, authority=authority, scope=actor.scope, row=row
    ):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "file not found")
    return row


async def _readable_attachment(
    request: Request, db: DbSession, actor: HumanActor, attachment_id: uuid.UUID
) -> m.FileAttachment:
    """`_owned_attachment`, or a file on a card this caller may decide
    (`decider_may_open`). For the routes that read, never the one that deletes."""
    try:
        return await _owned_attachment(request, db, actor, attachment_id)
    except HTTPException:
        row = await db.get(m.FileAttachment, attachment_id)
        if row is not None and await decider_may_open(db, actor=actor, row=row):
            return row
        raise


@router.get("/files/{attachment_id}")
async def download_file(
    attachment_id: uuid.UUID,
    request: Request,
    db: DbSession,
    actor: _Reader,
) -> Response:
    row = await _readable_attachment(request, db, actor, attachment_id)
    raw = await s3.get_object(row.bucket_key)
    return Response(
        content=raw,
        media_type=row.content_type,
        headers={
            # `content_type` is the CLIENT-declared MIME type (the allowlist
            # checks it, nothing re-sniffs the bytes -- a deliberate scoping
            # decision, see the design doc's Extraction Pipeline section), and
            # `text/html` is on that allowlist. Caddy puts the API and the SSR
            # frontend on ONE origin, so serving stored bytes inline would let
            # an uploaded .html run as a same-origin document. Forced to a
            # download, and told not to sniff -- the same shape every other
            # file-serving endpoint here already uses (backup.py, audit.py,
            # capas.py).
            "Content-Disposition": "attachment",
            "X-Content-Type-Options": "nosniff",
        },
    )


@router.get("/files/{attachment_id}/status", response_model=FileAttachmentDTO)
async def file_status(
    attachment_id: uuid.UUID,
    request: Request,
    db: DbSession,
    actor: _Reader,
) -> FileAttachmentDTO:
    """A file's metadata without its bytes, under the download's own access
    rule: what an audio file's chip polls while it is transcribed."""
    return _attachment_dto(await _readable_attachment(request, db, actor, attachment_id))


_PNG_MAGIC = b"\x89PNG\r\n\x1a\n"


async def _is_card_preview(db: DbSession, row: m.FileAttachment) -> bool:
    """Whether oc8 rendered this image as the preview of a held call's file
    (`oc8.previews.card`): a PNG of a run, listed in `payload.previews` of a
    card that run raised. The cards are the ledger -- an image the agent
    wrote, whatever its name, is listed on none."""
    if row.owner_type != "agent_run" or row.content_type != "image/png":
        return False
    return await lists_preview(db, tenant_id=row.tenant_id, run_id=row.owner_id, file_id=row.id)


@router.get("/files/{attachment_id}/preview")
async def preview_image(
    attachment_id: uuid.UUID,
    request: Request,
    db: DbSession,
    actor: _Reader,
) -> Response:
    """A page image of a held call's file, inline, for its card. Only the
    images oc8's preview made (`_is_card_preview`), under the download's own
    access rule; anything else is the same 404 as a file this caller may not
    see."""
    row = await _readable_attachment(request, db, actor, attachment_id)
    if not await _is_card_preview(db, row):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "file not found")
    raw = await s3.get_object(row.bucket_key)
    if not raw.startswith(_PNG_MAGIC):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "file not found")
    return Response(
        content=raw,
        media_type="image/png",
        headers={
            "Content-Disposition": "inline",
            "X-Content-Type-Options": "nosniff",
            "Content-Security-Policy": "default-src 'none'; sandbox",
            "Cache-Control": "private, max-age=300",
        },
    )


@router.delete("/files/{attachment_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_file(
    attachment_id: uuid.UUID,
    request: Request,
    db: DbSession,
    actor: Annotated[HumanActor, Depends(require_departmental(perm(AGENT, VIEW)))],
) -> None:
    row = await _owned_attachment(request, db, actor, attachment_id)
    await delete_attachment_blobs(row)
    if row.owner_type == "chat_message":
        # Its text leaves the chat's own base with it (spec §5.4).
        await forget_chat_file(db, attachment=row, principal=actor.principal)
    else:
        await db.delete(row)
    await db.commit()

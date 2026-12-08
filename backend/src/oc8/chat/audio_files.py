"""An audio file uploaded to a chat, transcribed in the background (spec
2026-12-08 voice input, goal 5 and settled call 6).

The upload (`POST /chat/sessions/{id}/attachments`) stores the file like any
attachment, with `index_status = 'transcribing'` (`storage.attachments`), and
queues a job here (`enqueue_audio_transcription`); it answers at once. The
worker (`run_audio_transcription`, registered in `oc8.cli`'s worker beside the
channel voice job) then reads the file and transcribes it through
`speech.transcribe_incoming` -- origin "attachment": admission, the uploader's
daily minutes, `attachment.audio.transcribed` -- and sets the result on the
file and on every copy sharing it (`finish_transcription`):

- `'done'`, with the transcript as `extracted_text`: the turn reads it like a
  document's text (`chat.files_kb.audio_turn_text`);
- `'failed'`, with a status note as `extracted_text`
  (`storage.attachments.status_note`): shown on the file's chip, and handed to
  the turn only as a marked system note. Every reader goes through
  `storage.attachments.attachment_text`, which never returns it.

**Once.** Transcribing costs the uploader's minutes, so the job runs at most
once, the channel voice job's way (`runtime.job_record`): the record is
written before the stream entry, claimed before any work, flagged `done` once
the job ended; a reclaimed entry of a claimed job that never finished (its
worker died) marks the file failed (`told`) and does nothing else.

**The turn.** A message sent while a file is still transcribing waits for it
up to `TRANSCRIPT_WAIT_S` (`wait_for_transcripts`, before the turn takes any
lock), then goes with a note that the transcript is not ready.

**Sessions.** No database session is open while the provider transcribes
(`release_db`). Neither the audio nor the words are logged.
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from collections.abc import Sequence
from typing import Final

from sqlalchemy import func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm.attributes import set_committed_value

from oc8 import models as m
from oc8.config import get_settings
from oc8.db.session import tenant_session
from oc8.knowledge.ingest import MAX_DOCUMENT_LENGTH
from oc8.modelrouter.speech import (
    MAX_AUDIO_BYTES,
    AudioRefused,
    NoSpeech,
    SpeechAllowanceUsedUp,
    SpeechNotConfigured,
    SpeechUnavailable,
    TranscriptionInProgress,
    transcribe_incoming,
)
from oc8.runtime import job_record
from oc8.runtime.queue import RunMessage, RunQueue
from oc8.storage import s3
from oc8.storage.attachments import (
    TRANSCRIBED,
    TRANSCRIBING,
    TRANSCRIPTION_FAILED,
    status_note,
)
from oc8.tenants.activity import tenant_may_run

logger = logging.getLogger(__name__)

_STREAM: Final = "oc8:attachment-audio:stream"
_GROUP: Final = "audio"
#: How long a job's record lives: far beyond any transcription.
_KEEP_S: Final = 24 * 60 * 60
#: How long a sent message waits for a file still being transcribed.
TRANSCRIPT_WAIT_S: float = 20.0
_POLL_S: Final = 0.5

#: Why a file has no transcript: (code, sentence). The code lets the chip say
#: it in the person's language; the sentence is the fallback and what the
#: turn's system note says. Fixed: nothing from the provider is passed on.
NO_SPEECH: Final = ("no_speech", "No speech was recognised in this file.")
NO_MODEL: Final = ("no_model", "No speech model is set up, so audio files can't be transcribed.")
UNAVAILABLE: Final = ("unavailable", "Transcription isn't available right now.")
QUOTA: Final = (
    "quota",
    "This file is longer than the transcription minutes left for today; they renew at midnight.",
)
IN_PROGRESS: Final = (
    "in_progress",
    "Another transcription of yours was still running. Upload the file again.",
)
TOO_LARGE: Final = ("too_large", "This file is too large to transcribe.")
NOT_AUDIO: Final = ("not_audio", "This file isn't in an audio format that can be transcribed.")
FAILED: Final = ("failed", "Transcribing this file failed.")
NOT_QUEUED: Final = ("not_queued", "This file couldn't be queued for transcription.")

_queue: RunQueue | None = None


def get_audio_queue() -> RunQueue:
    global _queue
    if _queue is None:
        _queue = RunQueue(get_settings().redis_url, key=_STREAM, group=_GROUP)
    return _queue


def _job_key(job_id: str) -> str:
    return f"oc8:attachment-audio:job:{job_id}"


async def finish_transcription(
    db: AsyncSession, *, attachment_id: uuid.UUID, status: str, text: str
) -> None:
    """Set the result on a file still transcribing and on every copy sharing
    it (`storage.attachments.copy_attachment`). The original's row is locked
    first, the lock a copy reads its status under, so a copy made meanwhile is
    either updated here or sees the result. Flush-only."""
    await db.execute(
        select(m.FileAttachment.id).where(m.FileAttachment.id == attachment_id).with_for_update()
    )
    await db.execute(
        update(m.FileAttachment)
        .where(
            or_(
                m.FileAttachment.id == attachment_id,
                m.FileAttachment.indexed_from_id == attachment_id,
            ),
            m.FileAttachment.index_status == TRANSCRIBING,
        )
        .values(index_status=status, extracted_text=text)
        .execution_options(synchronize_session=False)
    )
    await db.flush()


def _note(reason: tuple[str, str]) -> str:
    return status_note(*reason)


async def enqueue_audio_transcription(
    db: AsyncSession, *, attachment: m.FileAttachment, member_id: uuid.UUID
) -> None:
    """Queue the transcription of an uploaded audio file, charged to
    `member_id` (the uploader). Does nothing for a file not waiting for one.

    Call after the file's row is committed: the worker may read the entry at
    once. When the queue cannot take it, the file is marked failed (and
    committed) -- an upload never fails for want of a transcript."""
    if attachment.index_status != TRANSCRIBING:
        return
    tenant_id = attachment.tenant_id
    key = _job_key(str(attachment.id))
    try:
        client = job_record.redis_client()
        try:
            await client.hset(
                key,
                mapping={
                    "tenant_id": str(tenant_id),
                    "attachment_id": str(attachment.id),
                    "member_id": str(member_id),
                },
            )
            await client.expire(key, _KEEP_S)
        finally:
            await client.aclose()
        await get_audio_queue().enqueue(run_id=attachment.id, tenant_id=tenant_id)
    except Exception as exc:
        logger.warning(
            "could not queue the transcription of file %s: %s", attachment.id, type(exc).__name__
        )
        note = _note(NOT_QUEUED)
        async with tenant_session(tenant_id) as own:
            await finish_transcription(
                own, attachment_id=attachment.id, status=TRANSCRIPTION_FAILED, text=note
            )
        # As stored, not as a change: the caller's session committed already.
        set_committed_value(attachment, "index_status", TRANSCRIPTION_FAILED)
        set_committed_value(attachment, "extracted_text", note)


async def run_audio_transcription(message: RunMessage) -> None:
    """The worker's handler for one file, and its recovery. At most once;
    whatever fails after the claim marks the file failed. A cancelled job
    (a deploy) stays undone, so its reclaim marks the file failed."""
    job_id = message["run_id"]
    record = await job_record.claim(_job_key(job_id))
    if record is None:
        if message.get("redelivered"):
            await _fail_abandoned(job_id)
        else:
            logger.info("audio file job %s was already taken or has expired", job_id)
        return
    tenant_id = uuid.UUID(record["tenant_id"])
    attachment_id = uuid.UUID(record["attachment_id"])
    try:
        await _transcribe(tenant_id, attachment_id, uuid.UUID(record["member_id"]))
    except Exception as exc:
        # Only the type: a provider's error text can quote the audio's words.
        logger.warning("audio file job %s failed: %s", job_id, type(exc).__name__)
        await _fail(tenant_id, attachment_id, FAILED)
    # After the job or its recorded failure only -- never in a `finally`.
    await _mark_done(job_id)


async def _mark_done(job_id: str) -> None:
    try:
        await job_record.mark(_job_key(job_id), "done")
    except Exception as exc:
        logger.warning("could not mark audio file job %s done: %s", job_id, type(exc).__name__)


async def _fail_abandoned(job_id: str) -> None:
    """A claimed job whose worker died before it was done: failed once."""
    key = _job_key(job_id)
    record = await job_record.read(key)
    if "tenant_id" not in record or "claimed" not in record or "done" in record:
        return
    if not await job_record.mark(key, "told"):
        return
    logger.warning("audio file job %s was abandoned by its worker; the file is failed", job_id)
    try:
        await _fail(uuid.UUID(record["tenant_id"]), uuid.UUID(record["attachment_id"]), FAILED)
    finally:
        await _mark_done(job_id)


async def _fail(tenant_id: uuid.UUID, attachment_id: uuid.UUID, reason: tuple[str, str]) -> None:
    async with tenant_session(tenant_id) as db:
        await finish_transcription(
            db, attachment_id=attachment_id, status=TRANSCRIPTION_FAILED, text=_note(reason)
        )


async def _transcribe(tenant_id: uuid.UUID, attachment_id: uuid.UUID, member_id: uuid.UUID) -> None:
    from oc8.chat.files_kb import chat_of_file

    if not await tenant_may_run(tenant_id):
        logger.info("audio file job skipped: organisation %s is not active", tenant_id)
        await _fail(tenant_id, attachment_id, UNAVAILABLE)
        return
    async with tenant_session(tenant_id) as db:
        row = await db.get(m.FileAttachment, attachment_id)
        if row is None:
            # Deleted before its turn came; a copy sharing it is told so.
            await finish_transcription(
                db, attachment_id=attachment_id, status=TRANSCRIPTION_FAILED, text=_note(FAILED)
            )
            return
        if row.index_status != TRANSCRIBING:
            return
        session = await chat_of_file(db, row)
        agent = await db.get(m.Agent, session.agent_id) if session is not None else None
        bucket_key, mime = row.bucket_key, row.content_type
        session_id = session.id if session is not None else None
        agent_id = agent.id if agent is not None else None
        department_id = agent.department_id if agent is not None else None

    audio = await s3.get_object(bucket_key)
    reason: tuple[str, str] | None = None
    transcript = ""
    async with tenant_session(tenant_id) as db:
        try:
            result = await transcribe_incoming(
                db,
                tenant_id=tenant_id,
                member_id=member_id,
                audio=audio,
                mime=mime,
                origin="attachment",
                agent_id=agent_id,
                department_id=department_id,
                audit_resource={
                    "attachment_id": str(attachment_id),
                    # The key `GET /audit?chat_session_id=` reads.
                    "chat_session_id": str(session_id) if session_id else None,
                },
                release_db=True,
            )
            transcript = result.text.strip()
            if not transcript:
                reason = NO_SPEECH
        except NoSpeech:
            # Charged and audited: the event commits with the note below.
            reason = NO_SPEECH
        except SpeechNotConfigured:
            reason = NO_MODEL
        except TranscriptionInProgress:
            reason = IN_PROGRESS
        except SpeechAllowanceUsedUp:
            reason = QUOTA
        except AudioRefused:
            reason = TOO_LARGE if len(audio) > MAX_AUDIO_BYTES else NOT_AUDIO
        except SpeechUnavailable:
            reason = UNAVAILABLE
        del audio
        if reason is not None:
            await finish_transcription(
                db, attachment_id=attachment_id, status=TRANSCRIPTION_FAILED, text=_note(reason)
            )
        else:
            await finish_transcription(
                db,
                attachment_id=attachment_id,
                status=TRANSCRIBED,
                text=transcript[:MAX_DOCUMENT_LENGTH],
            )


async def wait_for_transcripts(
    db: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    owner_id: uuid.UUID,
    attachment_ids: Sequence[uuid.UUID],
) -> None:
    """Wait, up to `TRANSCRIPT_WAIT_S`, until none of these files of
    `owner_id` is still being transcribed. Plain reads, each its own snapshot
    (read committed), so call it before the turn takes any lock: the job's
    write must not wait on the turn that waits on it."""
    if not attachment_ids:
        return
    loop = asyncio.get_running_loop()
    deadline = loop.time() + TRANSCRIPT_WAIT_S
    while True:
        pending = (
            await db.execute(
                select(func.count())
                .select_from(m.FileAttachment)
                .where(
                    m.FileAttachment.tenant_id == tenant_id,
                    m.FileAttachment.owner_id == owner_id,
                    m.FileAttachment.id.in_(list(attachment_ids)),
                    m.FileAttachment.index_status == TRANSCRIBING,
                )
            )
        ).scalar_one()
        remaining = deadline - loop.time()
        if not pending or remaining <= 0:
            return
        await asyncio.sleep(min(_POLL_S, remaining))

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
worker died) marks the file failed (`told`) and does nothing else. When the
member's other transcription is still running (`TranscriptionInProgress`)
the job is released -- its claim dropped, its tries counted, `not_before`
set `RETRY_DELAY_S` ahead -- and queued again at once; up to `MAX_TRIES`
tries, then the file is failed. No worker sleeps the delay: a consumer that
takes the job before `not_before` queues it again after a short back-off
(`_BOUNCE_S`) and takes the next one, so other files go on meanwhile.

**Never stuck.** An entry whose record is gone (TTL, Redis data loss) fails
its file; a file with no entry at all (a crash between the upload's commit
and its enqueue) is failed by the worker's housekeeping once it has been
transcribing for `STALE_AFTER` (`fail_all_stale_transcriptions`).

**Secrets.** The tenant Assistant is secret-blind, as for typed text: a
transcript in its chat that carries a credential value is never stored
(`finish_transcription` stores the `SECRET` note instead), so no later reader
-- a regenerated turn, `read_chat_file`, a pinned file -- can find it. The
send keeps its own refusal too.

**The turn.** A message sent while a file is still transcribing waits for it
up to `TRANSCRIPT_WAIT_S` (`wait_for_transcripts`, before the turn takes any
lock, with the send's transaction ended and each poll a short session of its
own), then goes with a note that the transcript is not ready.

**Sessions.** No database session is open while the provider transcribes
(`release_db`). Neither the audio nor the words are logged.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import logging
import time
import uuid
from collections.abc import Sequence
from typing import Final

from sqlalchemy import func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm.attributes import set_committed_value

from oc8 import models as m
from oc8.config import get_settings
from oc8.copilot.redaction import carries_secret_value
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
    FAILED,
    IN_PROGRESS,
    NO_MODEL,
    NO_SPEECH,
    NOT_AUDIO,
    NOT_QUEUED,
    QUOTA,
    SECRET,
    TOO_LARGE,
    TRANSCRIBED,
    TRANSCRIBING,
    TRANSCRIPTION_FAILED,
    UNAVAILABLE,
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

#: A member's other transcription still running: tried again this much later,
#: up to `MAX_TRIES` tries in all, before the file is failed.
RETRY_DELAY_S: float = 30.0
MAX_TRIES: Final = 3
#: The most a consumer waits before queuing a job that is not due yet again:
#: keeps a lone retried job from spinning, never holds a worker for long.
_BOUNCE_S: float = 1.0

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
    either updated here or sees the result. Flush-only.

    A transcript in the tenant Assistant's chat that carries a credential
    value is stored as the `SECRET` note instead, on the original and every
    copy: the gate typed text meets at send (`chat.service.send_message`),
    applied before anything is persisted."""
    await db.execute(
        select(m.FileAttachment.id).where(m.FileAttachment.id == attachment_id).with_for_update()
    )
    if (
        status == TRANSCRIBED
        and carries_secret_value(text)
        and await _in_assistant_chat(db, attachment_id)
    ):
        status, text = TRANSCRIPTION_FAILED, status_note(*SECRET)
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


async def _in_assistant_chat(db: AsyncSession, attachment_id: uuid.UUID) -> bool:
    """Whether the file (or, with the original gone, a copy sharing it)
    belongs to the tenant Assistant's chat -- the scope of the typed-text
    secret gate."""
    from oc8.chat.files_kb import chat_of_file

    row = (
        await db.execute(
            select(m.FileAttachment)
            .where(
                or_(
                    m.FileAttachment.id == attachment_id,
                    m.FileAttachment.indexed_from_id == attachment_id,
                )
            )
            .order_by((m.FileAttachment.id == attachment_id).desc())
            .limit(1)
        )
    ).scalar_one_or_none()
    session = await chat_of_file(db, row) if row is not None else None
    agent = await db.get(m.Agent, session.agent_id) if session is not None else None
    return agent is not None and agent.is_tenant_assistant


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
    if await _bounced(job_id):
        return
    record = await job_record.claim(_job_key(job_id))
    if record is None:
        if "tenant_id" not in await job_record.read(_job_key(job_id)):
            await _fail_expired(message)
        elif message.get("redelivered"):
            await _fail_abandoned(job_id)
        else:
            logger.info("audio file job %s was already taken", job_id)
        return
    tenant_id = uuid.UUID(record["tenant_id"])
    attachment_id = uuid.UUID(record["attachment_id"])
    tries = int(record.get("tries") or 0) + 1
    try:
        again = await _transcribe(
            tenant_id, attachment_id, uuid.UUID(record["member_id"]), last_try=tries >= MAX_TRIES
        )
    except Exception as exc:
        # Only the type: a provider's error text can quote the audio's words.
        logger.warning("audio file job %s failed: %s", job_id, type(exc).__name__)
        await _fail(tenant_id, attachment_id, FAILED)
    else:
        if again:
            await _try_again(job_id, tenant_id, attachment_id, tries)
            return
    # After the job or its recorded failure only -- never in a `finally`.
    await _mark_done(job_id)


async def _sleep(seconds: float) -> None:
    await asyncio.sleep(seconds)


async def _try_again(
    job_id: str, tenant_id: uuid.UUID, attachment_id: uuid.UUID, tries: int
) -> None:
    """The member's other transcription is still running: the job is
    released (its claim dropped, its tries counted, `not_before` set
    `RETRY_DELAY_S` ahead) and queued again at once. Nothing waits here."""
    key = _job_key(job_id)
    try:
        client = job_record.redis_client()
        try:
            await client.hset(
                key,
                mapping={"tries": str(tries), "not_before": str(time.time() + RETRY_DELAY_S)},
            )
            await client.hdel(key, "claimed")
        finally:
            await client.aclose()
        await get_audio_queue().enqueue(run_id=attachment_id, tenant_id=tenant_id)
    except Exception as exc:
        logger.warning("could not queue audio file job %s again: %s", job_id, type(exc).__name__)
        await _fail(tenant_id, attachment_id, NOT_QUEUED)
        await _mark_done(job_id)


async def _bounced(job_id: str) -> bool:
    """A released job taken before its `not_before`: queued again after a
    short back-off, and True. The entry in hand is acknowledged when this
    returns; a worker that dies meanwhile leaves it to be redelivered, and
    the job is unclaimed, so that redelivery bounces or runs it."""
    record = await job_record.read(_job_key(job_id))
    due = float(record.get("not_before") or 0)
    remaining = due - time.time()
    if "claimed" in record or remaining <= 0:
        return False
    await _sleep(min(_BOUNCE_S, remaining))
    tenant_id = uuid.UUID(record["tenant_id"])
    try:
        await get_audio_queue().enqueue(run_id=uuid.UUID(job_id), tenant_id=tenant_id)
    except Exception as exc:
        logger.warning("could not queue audio file job %s again: %s", job_id, type(exc).__name__)
        await _fail(tenant_id, uuid.UUID(record["attachment_id"]), NOT_QUEUED)
        await _mark_done(job_id)
    return True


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


async def _fail_expired(message: RunMessage) -> None:
    """The job's record is gone (its TTL ran out, or Redis lost it): nothing
    is left to charge or claim, so the file is failed rather than left
    transcribing for ever. A file that already has its result is untouched
    (`finish_transcription` only sets a file still transcribing). The entry
    names the file (`run_id`) and its organisation."""
    job_id = message["run_id"]
    logger.warning("audio file job %s has no record left; the file is failed", job_id)
    await _fail(uuid.UUID(message["tenant_id"]), uuid.UUID(job_id), FAILED)


#: A file transcribing for longer than this has no job left that will finish
#: it: the retries of a busy member take minutes, a transcription far less.
STALE_AFTER: Final = dt.timedelta(hours=1)


async def fail_stale_transcriptions(db: AsyncSession, *, tenant_id: uuid.UUID) -> int:
    """Fail this organisation's files transcribing for over `STALE_AFTER`,
    and every copy sharing one (a copy is younger than its original). Covers
    what no job can: a crash between the upload's commit and its enqueue, a
    stream entry Redis lost. Returns the rows failed. Flush-only."""
    cutoff = dt.datetime.now(dt.UTC) - STALE_AFTER
    stale = select(m.FileAttachment.id).where(
        m.FileAttachment.tenant_id == tenant_id,
        m.FileAttachment.index_status == TRANSCRIBING,
        m.FileAttachment.created_at < cutoff,
    )
    result = await db.execute(
        update(m.FileAttachment)
        .where(
            m.FileAttachment.tenant_id == tenant_id,
            m.FileAttachment.index_status == TRANSCRIBING,
            or_(
                m.FileAttachment.created_at < cutoff,
                m.FileAttachment.indexed_from_id.in_(stale.scalar_subquery()),
            ),
        )
        .values(index_status=TRANSCRIPTION_FAILED, extracted_text=_note(FAILED))
        .execution_options(synchronize_session=False)
    )
    await db.flush()
    return int(getattr(result, "rowcount", 0) or 0)


async def fail_all_stale_transcriptions() -> int:
    """`fail_stale_transcriptions` in every organisation: one tick of the
    worker's housekeeping timer. Never raises."""
    from oc8.triggers.scheduler import list_active_tenant_ids

    try:
        tenants = await list_active_tenant_ids()
    except Exception:
        logger.warning("audio files: could not list tenants; skipping the sweep", exc_info=True)
        return 0
    failed = 0
    for tenant_id in tenants:
        try:
            async with tenant_session(tenant_id) as db:
                failed += await fail_stale_transcriptions(db, tenant_id=tenant_id)
        except Exception:
            logger.warning("audio files: sweep failed for tenant %s", tenant_id, exc_info=True)
    if failed:
        logger.warning("audio files: %d file(s) stuck transcribing were failed", failed)
    return failed


async def _fail(tenant_id: uuid.UUID, attachment_id: uuid.UUID, reason: tuple[str, str]) -> None:
    async with tenant_session(tenant_id) as db:
        await finish_transcription(
            db, attachment_id=attachment_id, status=TRANSCRIPTION_FAILED, text=_note(reason)
        )


async def _transcribe(
    tenant_id: uuid.UUID, attachment_id: uuid.UUID, member_id: uuid.UUID, *, last_try: bool
) -> bool:
    """Transcribe the file and set its result. True when it should be tried
    again later: the member's other transcription was still running and this
    was not the `last_try`."""
    from oc8.chat.files_kb import chat_of_file

    if not await tenant_may_run(tenant_id):
        logger.info("audio file job skipped: organisation %s is not active", tenant_id)
        await _fail(tenant_id, attachment_id, UNAVAILABLE)
        return False
    async with tenant_session(tenant_id) as db:
        row = await db.get(m.FileAttachment, attachment_id)
        if row is None:
            # Deleted before its turn came; a copy sharing it is told so.
            await finish_transcription(
                db, attachment_id=attachment_id, status=TRANSCRIPTION_FAILED, text=_note(FAILED)
            )
            return False
        if row.index_status != TRANSCRIBING:
            return False
        session = await chat_of_file(db, row)
        agent = await db.get(m.Agent, session.agent_id) if session is not None else None
        bucket_key, mime = row.bucket_key, row.content_type
        session_id = session.id if session is not None else None
        agent_id = agent.id if agent is not None else None
        department_id = agent.department_id if agent is not None else None

    try:
        audio = await s3.get_object(bucket_key)
    except s3.ObjectNotFound:
        # Its bytes went with a delete that raced this job.
        await _fail(tenant_id, attachment_id, FAILED)
        return False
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
            if not last_try:
                # Nothing was reserved or audited: the file waits for its turn.
                return True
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
    return False


async def transcripts_pending(
    db: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    owner_id: uuid.UUID,
    attachment_ids: Sequence[uuid.UUID],
) -> bool:
    """Whether any of these files of `owner_id` is still being transcribed."""
    if not attachment_ids:
        return False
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
    return bool(pending)


async def wait_for_transcripts(
    *,
    tenant_id: uuid.UUID,
    owner_id: uuid.UUID,
    attachment_ids: Sequence[uuid.UUID],
) -> None:
    """Wait, up to `TRANSCRIPT_WAIT_S`, until none of these files of
    `owner_id` is still being transcribed. Each poll is a short read of its
    own session: the caller ends its transaction first, so no pooled
    connection is held while waiting, and no lock the job must wait on."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + TRANSCRIPT_WAIT_S
    while True:
        async with tenant_session(tenant_id) as db:
            pending = await transcripts_pending(
                db, tenant_id=tenant_id, owner_id=owner_id, attachment_ids=attachment_ids
            )
        remaining = deadline - loop.time()
        if not pending or remaining <= 0:
            return
        await _sleep(min(_POLL_S, remaining))

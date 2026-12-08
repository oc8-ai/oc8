"""A linked member's voice message on a channel, turned into a typed message in
the background (spec 2026-12-08 voice input, settled calls 1, 2 and 5).

The webhook and the poller only authorize the sender and queue a job here
(`enqueue_channel_voice`, from `dispatch.bind_from_free_text`); they never
download or transcribe, so a platform gets its answer at once. The worker
(`run_channel_voice`, registered in `oc8.cli`'s worker beside the run and
ingestion streams) then:

1. authorizes the sender again (the binding may have been revoked meanwhile)
   and fetches the audio through the channel's optional `fetch_audio` --
   never for a stranger;
2. transcribes it through `speech.transcribe_incoming` (origin "channel":
   admission, the member's daily minutes, `channel.audio.transcribed`);
3. passes the transcript through the Assistant's inbound secret gate;
4. echoes "🎤 <text>" to the sender, ungated by the channel ceiling -- the
   sender's own words, on the channel they came from;
5. goes on exactly like typed text (`dispatch.continue_free_text`).

Every refusal is told on the channel in one fixed sentence. Neither the audio
nor the words are logged; the audio is never stored.

**Once.** A platform retries a webhook it got no quick answer to, so the same
message can arrive twice. The job is keyed by `idempotency_key` -- held in
Redis with SET NX for a day, scoped to the tenant (each tenant has its own
bot, and two bots' message ids collide) -- so a retry queues nothing. The job
record is written before its stream entry (the `chat/files_kb.py` rule:
the record must exist when a worker reads the entry), and a worker claims
it with HSETNX before doing anything, so a redelivered entry runs nothing:
at most once, since a transcription costs the member's minutes.

**Sessions.** No database session is open while the audio downloads or the
provider transcribes: the authorization's session closes before the fetch,
and the transcription's is released for the call (`release_db`).
"""

from __future__ import annotations

import contextlib
import logging
import uuid
from typing import Any, Final

import redis.asyncio as redis

from oc8.channels.dispatch import authorized_member, continue_free_text, tell_sender
from oc8.channels.notice import ChannelAudioRef, ChannelAudioTooLarge, ChannelFreeText
from oc8.channels.registry import channels_for_tenant
from oc8.config import get_settings
from oc8.db.session import tenant_session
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
from oc8.runtime.queue import RunMessage, RunQueue
from oc8.tenants.activity import tenant_may_run

logger = logging.getLogger(__name__)

_VOICE_STREAM: Final = "oc8:channel-voice:stream"
_VOICE_GROUP: Final = "voice"
#: How long a voice message's key and job record live: far beyond any
#: platform's retries, short enough to clean up after itself.
_KEEP_S: Final = 24 * 60 * 60
_REDIS_TIMEOUT_S: Final = 5.0

#: What the sender is told. Fixed sentences: nothing from the provider or the
#: platform is passed on.
NO_SPEECH_MODEL: Final = (
    "Voice messages can't be transcribed here: no speech model is set up. Please type your message."
)
UNAVAILABLE: Final = "Voice messages can't be transcribed right now. Please type your message."
QUOTA_USED_UP: Final = (
    "Your voice minutes for today are used up; they renew at midnight. Please type your message."
)
IN_PROGRESS: Final = (
    "Another voice message of yours is still being transcribed. "
    "Send this one again when it is done."
)
NO_SPEECH: Final = "I couldn't hear any speech in that voice message."
_MAX_MB: Final = MAX_AUDIO_BYTES // (1024 * 1024)
TOO_LARGE: Final = f"That voice message is too large to transcribe (at most {_MAX_MB} MB)."
NOT_AUDIO: Final = "That voice message is not in an audio format I can transcribe."
NOT_FETCHED: Final = "I couldn't download that voice message. Please send it again."
NOT_QUEUED: Final = "I couldn't take that voice message right now. Please send it again."
FAILED: Final = "Transcribing that voice message failed. Please try again or type your message."
#: The echo of an accepted transcript, cut to fit every platform's message
#: (Telegram takes 4,096 characters).
ECHO_PREFIX: Final = "🎤 "
ECHO_MAX_CHARS: Final = 4_000

_queue: RunQueue | None = None


def get_voice_queue() -> RunQueue:
    global _queue
    if _queue is None:
        _queue = RunQueue(get_settings().redis_url, key=_VOICE_STREAM, group=_VOICE_GROUP)
    return _queue


def idempotency_key(channel: str, external_message_id: str) -> str:
    """One voice message: a retried delivery carries the same key."""
    return f"channel-voice:{channel}:{external_message_id}"


def _dedupe_key(tenant_id: uuid.UUID, channel: str, external_message_id: str) -> str:
    return f"oc8:{tenant_id}:{idempotency_key(channel, external_message_id)}"


def _job_key(job_id: str) -> str:
    return f"oc8:channel-voice:job:{job_id}"


def _redis() -> redis.Redis:
    return redis.from_url(
        get_settings().redis_url,
        decode_responses=True,
        socket_timeout=_REDIS_TIMEOUT_S,
        socket_connect_timeout=_REDIS_TIMEOUT_S,
    )


async def enqueue_channel_voice(
    *,
    tenant_id: uuid.UUID,
    channel: str,
    external_id: str,
    external_message_id: str | None,
    ref: ChannelAudioRef,
) -> bool:
    """Queue the voice message of an authorized sender, once. Returns False
    when this message was queued before (a platform retry).

    The record is written before the stream entry; when the entry cannot be
    written both keys are removed again and the error raised, so the
    platform's retry can queue it."""
    # A channel that names no message id: the file reference is the next
    # best thing a retry repeats.
    if not external_message_id:
        logger.warning(
            "voice message on %s carries no external_message_id; de-duplicated by its file", channel
        )
    message_id = external_message_id or ref.file_id
    job_id = str(uuid.uuid4())
    dedupe = _dedupe_key(tenant_id, channel, message_id)
    client = _redis()
    try:
        if not await client.set(dedupe, job_id, nx=True, ex=_KEEP_S):
            logger.info("voice message on %s already queued; a retry is ignored", channel)
            return False
        job = _job_key(job_id)
        try:
            await client.hset(
                job,
                mapping={
                    "tenant_id": str(tenant_id),
                    "channel": channel,
                    "external_id": external_id,
                    "external_message_id": message_id,
                    "file_id": ref.file_id,
                    "mime": ref.mime,
                    "duration_s": "" if ref.duration_s is None else str(ref.duration_s),
                    "size": "" if ref.size is None else str(ref.size),
                },
            )
            await client.expire(job, _KEEP_S)
            await get_voice_queue().enqueue(run_id=uuid.UUID(job_id), tenant_id=tenant_id)
        except Exception:
            await client.delete(job, dedupe)
            raise
    finally:
        await client.aclose()
    return True


async def _claim(job_id: str) -> dict[str, str] | None:
    """The job's record, if this worker is the first to claim it."""
    client = _redis()
    try:
        job = _job_key(job_id)
        claimed = await client.hsetnx(job, "claimed", "1")
        record = {str(k): str(v) for k, v in (await client.hgetall(job)).items()}
        if "tenant_id" not in record:
            # Expired: the claim just made a record of its own; drop it.
            await client.delete(job)
            return None
        return record if claimed else None
    finally:
        await client.aclose()


def _ref(record: dict[str, str]) -> ChannelAudioRef:
    duration = record.get("duration_s") or ""
    size = record.get("size") or ""
    return ChannelAudioRef(
        file_id=record["file_id"],
        mime=record["mime"],
        duration_s=float(duration) if duration else None,
        size=int(size) if size else None,
    )


async def _mark(job_id: str, field: str) -> bool:
    """Set a flag on the job's record once; True if this call set it."""
    client = _redis()
    try:
        return bool(await client.hsetnx(_job_key(job_id), field, "1"))
    finally:
        await client.aclose()


async def _record(job_id: str) -> dict[str, str]:
    client = _redis()
    try:
        return {str(k): str(v) for k, v in (await client.hgetall(_job_key(job_id))).items()}
    finally:
        await client.aclose()


async def _channel(tenant_id: uuid.UUID, channel: str) -> Any:
    async with tenant_session(tenant_id) as db:
        return (await channels_for_tenant(db, tenant_id=tenant_id)).get(channel)


async def run_channel_voice(message: RunMessage) -> None:
    """The worker's handler for one voice job, and its recovery.

    At most once: a job already claimed never transcribes again. Never in
    silence either: whatever fails after the claim is told (`FAILED`), and
    the record is marked `done` once the job ended or its failure was told.
    Not on cancellation (a deploy, SIGTERM): that job stays undone, and the
    reclaimed entry, like that of a worker that died, tells the sender
    `FAILED` once (`told`) and does nothing else."""
    job_id = message["run_id"]
    record = await _claim(job_id)
    if record is None:
        if message.get("redelivered"):
            await _tell_abandoned(job_id)
        else:
            logger.info("voice job %s was already taken or has expired", job_id)
        return
    tenant_id = uuid.UUID(record["tenant_id"])
    channel, external_id = record["channel"], record["external_id"]
    seen: dict[str, Any] = {}
    try:
        seen["impl"] = await _channel(tenant_id, channel)
        if not await tenant_may_run(tenant_id):
            logger.info("voice job skipped: organisation %s is not active", tenant_id)
            if seen["impl"] is not None:
                await tell_sender(seen["impl"], external_id, UNAVAILABLE)
        else:
            await _transcribe_and_continue(
                tenant_id=tenant_id,
                channel=channel,
                external_id=external_id,
                external_message_id=record["external_message_id"],
                ref=_ref(record),
                impl=seen["impl"],
            )
    except Exception as exc:
        # Only the type: an exception's text can carry the transcript or a URL.
        logger.warning("voice job on %s failed: %s", channel, type(exc).__name__)
        impl = seen.get("impl")
        if impl is None:
            with contextlib.suppress(Exception):
                impl = await _channel(tenant_id, channel)
        if impl is not None:
            await tell_sender(impl, external_id, FAILED)
    # After the job or its told failure only -- never in a `finally`: a
    # cancelled job must stay undone, so its reclaim tells the sender.
    await _mark_done(job_id)


async def _mark_done(job_id: str) -> None:
    try:
        await _mark(job_id, "done")
    except Exception as exc:
        # Left undone, a reclaim would tell the sender a failure that wasn't.
        logger.warning("could not mark voice job %s done: %s", job_id, type(exc).__name__)


async def _tell_abandoned(job_id: str) -> None:
    """A claimed job whose worker died before it was done: told once."""
    record = await _record(job_id)
    if "tenant_id" not in record or "claimed" not in record or "done" in record:
        return
    if not await _mark(job_id, "told"):
        return
    logger.warning("voice job %s was abandoned by its worker; the sender is told", job_id)
    try:
        impl = await _channel(uuid.UUID(record["tenant_id"]), record["channel"])
        if impl is not None:
            await tell_sender(impl, record["external_id"], FAILED)
    finally:
        await _mark_done(job_id)


async def _transcribe_and_continue(
    *,
    tenant_id: uuid.UUID,
    channel: str,
    external_id: str,
    external_message_id: str,
    ref: ChannelAudioRef,
    impl: Any,
) -> None:
    from oc8.agent.assistant import get_or_create_assistant
    from oc8.copilot.redaction import carries_secret_value
    from oc8.runtime.clarification import SECRET_REFUSAL

    fetch = getattr(impl, "fetch_audio", None) if impl is not None else None
    if fetch is None:
        logger.info("voice job dropped: channel %s cannot fetch audio any more", channel)
        return
    async with tenant_session(tenant_id) as db:
        member = await authorized_member(
            db, impl, tenant_id=tenant_id, channel=channel, external_id=external_id
        )
        if member is None:
            return
        member_id = member.id
        assistant = await get_or_create_assistant(db, tenant_id=tenant_id)
        agent_id, department_id = assistant.id, assistant.department_id

    if ref.size is not None and ref.size > MAX_AUDIO_BYTES:
        await tell_sender(impl, external_id, TOO_LARGE)
        return
    try:
        audio: bytes = await fetch(ref, config={"max_bytes": str(MAX_AUDIO_BYTES)})
    except ChannelAudioTooLarge:
        await tell_sender(impl, external_id, TOO_LARGE)
        return
    except Exception as exc:
        # Only the type: a platform's download URL can carry its bot token.
        logger.warning("could not fetch a voice message on %s: %s", channel, type(exc).__name__)
        await tell_sender(impl, external_id, NOT_FETCHED)
        return

    refusal: str | None = None
    transcript = ""
    async with tenant_session(tenant_id) as db:
        try:
            result = await transcribe_incoming(
                db,
                tenant_id=tenant_id,
                member_id=member_id,
                audio=audio,
                mime=ref.mime,
                origin="channel",
                # Stated by the sender's app: a hint for the reservation only.
                duration_s=ref.duration_s,
                agent_id=agent_id,
                department_id=department_id,
                audit_resource={"channel": channel},
                release_db=True,
            )
            transcript = result.text.strip()
        except NoSpeech:
            # Charged and audited: the session commits its event on the way out.
            refusal = NO_SPEECH
        except SpeechNotConfigured:
            refusal = NO_SPEECH_MODEL
        except TranscriptionInProgress:
            refusal = IN_PROGRESS
        except SpeechAllowanceUsedUp:
            refusal = QUOTA_USED_UP
        except AudioRefused:
            refusal = TOO_LARGE if len(audio) > MAX_AUDIO_BYTES else NOT_AUDIO
        except SpeechUnavailable:
            refusal = UNAVAILABLE
        except Exception as exc:
            # Only the type: a provider's error text can quote the audio's words.
            logger.warning(
                "transcribing a voice message on %s failed: %s", channel, type(exc).__name__
            )
            refusal = FAILED
    del audio
    if refusal is not None:
        await tell_sender(impl, external_id, refusal)
        return
    # The same gate typed text meets at every door to the Assistant: refused
    # outright, and never echoed.
    if carries_secret_value(transcript):
        await tell_sender(impl, external_id, SECRET_REFUSAL)
        return
    await tell_sender(impl, external_id, ECHO_PREFIX + _cut(transcript))
    async with tenant_session(tenant_id) as db:
        # Asked again, quietly: the binding or the permission may have gone
        # while the audio was transcribed, and the echo was already sent.
        member = await authorized_member(
            db, impl, tenant_id=tenant_id, channel=channel, external_id=external_id, quiet=True
        )
        if member is None or member.id != member_id:
            return
        await continue_free_text(
            db,
            impl,
            tenant_id=tenant_id,
            channel=channel,
            member=member,
            text=ChannelFreeText(
                text=transcript,
                external_id=external_id,
                external_message_id=external_message_id,
            ),
        )


def _cut(transcript: str) -> str:
    if len(transcript) <= ECHO_MAX_CHARS:
        return transcript
    return transcript[:ECHO_MAX_CHARS] + "…"

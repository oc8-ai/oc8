"""A linked member's voice message on a channel becomes a typed message
(spec 2026-12-08 voice input, settled calls 1, 2, 5 and 7).

The webhook and the poll loop only enqueue (`process_inbound` is the one
entrypoint both call); the `channel_voice` job fetches the audio, transcribes
it through `speech.transcribe_incoming`, passes the secret gate, echoes
"🎤 <text>" ungated, then goes on exactly like typed text. Strangers never
cause a download, and a platform retry never transcribes twice.

`VoiceChannel` is a plain class like `FakeChannel` (a real sync
`parse_inbound`), with `fetch_audio` and `say` mocked.
"""

from __future__ import annotations

import uuid
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy import select

from oc8 import models as m
from oc8.channels.binding import issue_code
from oc8.channels.dispatch import REFUSED, process_inbound
from oc8.channels.notice import ChannelAudioRef, ChannelFreeText
from oc8.modelrouter.speech import MAX_AUDIO_BYTES
from oc8.runtime.clarification import SECRET_REFUSAL
from tests.channels.linking import redeem_code
from tests.channels.test_free_text_end_to_end import CHANNEL, FakeChannel, _grant_copilot_manage
from tests.conftest import AppSessionFactory
from tests.modelrouter.test_speech import (  # noqa: F401  (autouse key and Redis fixtures)
    _FakeAudioServer,
    _kek,
    _limited_tenant,
    _redis,
)

pytestmark = pytest.mark.asyncio

_SENDER = "4242"
_WORDS = "Bitte den Termin auf Montag legen"
_OGG = b"OggS" + b"\0" * 4_000


class VoiceChannel(FakeChannel):
    """`FakeChannel` that also hears voice messages and can fetch them."""

    def __init__(self, *, audio: bytes = _OGG, max_classification: str = "internal") -> None:
        super().__init__(max_classification=max_classification)
        self.fetch_audio: AsyncMock = AsyncMock(return_value=audio)

    def parse_inbound(self, update: dict[str, Any]) -> Any:
        message = update.get("message")
        voice = message.get("voice") if isinstance(message, dict) else None
        if not isinstance(voice, dict):
            return super().parse_inbound(update)
        return ChannelFreeText(
            text="",
            external_id=str(message["from"]["id"]),
            external_message_id=str(message["message_id"]),
            direct=True,
            audio_ref=ChannelAudioRef(
                file_id=str(voice["file_id"]),
                mime="audio/ogg",
                duration_s=voice.get("duration"),
                size=voice.get("file_size"),
            ),
        )


class DeafChannel(VoiceChannel):
    """A third-party channel that parses voice but has no `fetch_audio`."""

    def __init__(self) -> None:
        FakeChannel.__init__(self)


def _voice(message_id: int = 1, *, sender: str = _SENDER, size: int | None = None) -> dict:
    voice: dict[str, Any] = {"file_id": f"file-{message_id}", "duration": 2}
    if size is not None:
        voice["file_size"] = size
    return {"message": {"message_id": message_id, "from": {"id": int(sender)}, "voice": voice}}


async def _speech_tenant(app_session: AppSessionFactory, **limits: int) -> uuid.UUID:
    tenant = uuid.uuid4()
    await _limited_tenant(app_session, tenant, **limits)
    return tenant


async def _bound_member(
    app_session: AppSessionFactory,
    tenant: uuid.UUID,
    *,
    sender: str = _SENDER,
    permitted: bool = True,
) -> uuid.UUID:
    async with app_session(tenant) as db:
        member = m.OrgMember(
            tenant_id=tenant,
            subject=f"voice-{sender}",
            all_departments=True,
            subject_uuid=uuid.uuid4(),
        )
        db.add(member)
        await db.flush()
        row = await issue_code(
            db, tenant_id=tenant, user_id=uuid.uuid4(), channel=CHANNEL, member_id=member.id
        )
        code, member_id = row.code, member.id
        await db.commit()
    async with app_session(tenant) as db:
        await redeem_code(db, tenant_id=tenant, channel=CHANNEL, code=str(code), external_id=sender)
        await db.commit()
    if permitted:
        async with app_session(tenant) as db:
            reloaded = await db.get(m.OrgMember, member_id)
            assert reloaded is not None
            await _grant_copilot_manage(db, tenant_id=tenant, member=reloaded)
    return member_id


@pytest.fixture
def channel_of(monkeypatch: pytest.MonkeyPatch) -> Any:
    """Point the job's channel lookup at the test's fake channel."""

    def install(impl: Any) -> None:
        async def channels(_db: Any, *, tenant_id: uuid.UUID) -> dict[str, Any]:
            return {CHANNEL: impl}

        monkeypatch.setattr("oc8.channels.voice_job.channels_for_tenant", channels)

    return install


async def _inbound(app_session: AppSessionFactory, tenant: uuid.UUID, impl: Any, update: dict):
    async with app_session(tenant) as db:
        await process_inbound(db, impl, tenant_id=tenant, channel=CHANNEL, update=update)


async def _queued() -> list[Any]:
    """Every voice job on the stream, taken off it (acked)."""
    from oc8.channels.voice_job import get_voice_queue

    queue = get_voice_queue()
    taken = []
    while (message := await queue.dequeue(timeout=0.05)) is not None:
        await queue.ack(message["entry_id"])
        taken.append(message)
    return taken


async def _run_jobs() -> int:
    from oc8.channels.voice_job import run_channel_voice

    messages = await _queued()
    for message in messages:
        await run_channel_voice(message)
    return len(messages)


def _said(impl: Any) -> list[str]:
    return [call.args[1] for call in impl.say.await_args_list]


async def _runs(app_session: AppSessionFactory, tenant: uuid.UUID) -> list[m.AgentRun]:
    async with app_session(tenant) as db:
        return list(
            (await db.execute(select(m.AgentRun).where(m.AgentRun.tenant_id == tenant)))
            .scalars()
            .all()
        )


async def _user_messages(app_session: AppSessionFactory, tenant: uuid.UUID) -> list[str]:
    async with app_session(tenant) as db:
        return [
            msg.content
            for msg in (
                await db.execute(
                    select(m.ChatMessage).where(
                        m.ChatMessage.tenant_id == tenant, m.ChatMessage.role == "user"
                    )
                )
            ).scalars()
        ]


async def _audit(app_session: AppSessionFactory, tenant: uuid.UUID, action: str) -> list[Any]:
    async with app_session(tenant) as db:
        return list(
            (
                await db.execute(
                    select(m.AuditEvent).where(
                        m.AuditEvent.tenant_id == tenant, m.AuditEvent.action == action
                    )
                )
            )
            .scalars()
            .all()
        )


# ------------------------------------------------------------ who may speak


async def test_stranger_voice_is_never_fetched(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch, channel_of: Any
) -> None:
    """No binding at all: silence, as for typed text. Linked without the
    permission: the usual refusal. Neither downloads, queues or transcribes."""
    server = _FakeAudioServer(transcript={"text": _WORDS}).install(monkeypatch)
    tenant = await _speech_tenant(app_session)
    await _bound_member(app_session, tenant, sender="5151", permitted=False)
    impl = VoiceChannel()
    channel_of(impl)

    await _inbound(app_session, tenant, impl, _voice(1, sender="9999"))
    await _inbound(app_session, tenant, impl, _voice(2, sender="5151"))

    assert await _run_jobs() == 0
    impl.fetch_audio.assert_not_awaited()
    assert server.requests == []
    assert _said(impl) == [REFUSED]


async def test_channel_without_fetch_audio_ignores_voice(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch, channel_of: Any
) -> None:
    """A channel that cannot fetch audio (a third-party capa written before
    voice) is unaffected: the voice message is dropped, typed text still works."""
    server = _FakeAudioServer(transcript={"text": _WORDS}).install(monkeypatch)
    tenant = await _speech_tenant(app_session)
    await _bound_member(app_session, tenant)
    impl = DeafChannel()
    channel_of(impl)

    await _inbound(app_session, tenant, impl, _voice(1))

    assert await _run_jobs() == 0
    assert server.requests == []
    impl.say.assert_not_awaited()
    assert await _runs(app_session, tenant) == []


# ---------------------------------------------------------- off the webhook


async def test_the_inbound_path_only_enqueues(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch, channel_of: Any
) -> None:
    """The webhook and the poller return at once: no download and no
    transcription inside the request, one job on the stream."""
    server = _FakeAudioServer(transcript={"text": _WORDS}).install(monkeypatch)
    tenant = await _speech_tenant(app_session)
    await _bound_member(app_session, tenant)
    impl = VoiceChannel()
    channel_of(impl)

    await _inbound(app_session, tenant, impl, _voice(1))

    impl.fetch_audio.assert_not_awaited()
    assert server.requests == []
    impl.say.assert_not_awaited()
    queued = await _queued()
    assert len(queued) == 1
    assert queued[0]["tenant_id"] == str(tenant)


async def test_retried_voice_update_transcribes_once(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch, channel_of: Any
) -> None:
    """The platform retries the same update (its message id) while the first
    is queued: one job, one transcription, one turn."""
    server = _FakeAudioServer(transcript={"text": _WORDS, "duration": 2.0}).install(monkeypatch)
    tenant = await _speech_tenant(app_session)
    await _bound_member(app_session, tenant)
    impl = VoiceChannel()
    channel_of(impl)

    await _inbound(app_session, tenant, impl, _voice(7))
    await _inbound(app_session, tenant, impl, _voice(7))
    assert await _run_jobs() == 1
    # Retried again after the job ran: still nothing new.
    await _inbound(app_session, tenant, impl, _voice(7))
    assert await _run_jobs() == 0

    impl.fetch_audio.assert_awaited_once()
    assert len(server.requests) == 1
    assert await _user_messages(app_session, tenant) == [_WORDS]
    assert len(await _runs(app_session, tenant)) == 1


async def test_a_redelivered_job_runs_once(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch, channel_of: Any
) -> None:
    """The stream hands the same entry out twice (a reclaim after a stall):
    the second run finds the job claimed and does nothing."""
    from oc8.channels.voice_job import run_channel_voice

    server = _FakeAudioServer(transcript={"text": _WORDS, "duration": 2.0}).install(monkeypatch)
    tenant = await _speech_tenant(app_session)
    await _bound_member(app_session, tenant)
    impl = VoiceChannel()
    channel_of(impl)

    await _inbound(app_session, tenant, impl, _voice(3))
    (message,) = await _queued()
    await run_channel_voice(message)
    await run_channel_voice({**message, "redelivered": True})

    impl.fetch_audio.assert_awaited_once()
    assert len(server.requests) == 1
    assert len(await _runs(app_session, tenant)) == 1


# --------------------------------------------------------------- the turn


async def test_voice_is_echoed_then_answered_like_typed_text(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch, channel_of: Any
) -> None:
    """The echo is the sender's own words on their own channel: sent even when
    the channel's ceiling withholds the Assistant's replies. The transcript is
    then the user turn; the audit names the channel, never the words."""
    server = _FakeAudioServer(transcript={"text": _WORDS, "duration": 2.0}).install(monkeypatch)
    tenant = await _speech_tenant(app_session)
    member_id = await _bound_member(app_session, tenant)
    impl = VoiceChannel(max_classification="public")
    channel_of(impl)

    await _inbound(app_session, tenant, impl, _voice(1))
    assert await _run_jobs() == 1

    impl.fetch_audio.assert_awaited_once()
    ref = impl.fetch_audio.await_args.args[0]
    assert ref.file_id == "file-1"
    assert impl.fetch_audio.await_args.kwargs["config"]["max_bytes"] == str(MAX_AUDIO_BYTES)
    assert len(server.requests) == 1
    from oc8.channels.dispatch import _CONTENT_WITHHELD

    assert _said(impl) == [f"🎤 {_WORDS}", _CONTENT_WITHHELD]
    assert await _user_messages(app_session, tenant) == [_WORDS]
    (run,) = await _runs(app_session, tenant)
    assert run.context["chat_channel"] == CHANNEL
    assert run.context["chat_channel_external_id"] == _SENDER
    (event,) = await _audit(app_session, tenant, "channel.audio.transcribed")
    assert event.actor_id == member_id
    assert event.resource["channel"] == CHANNEL
    assert _WORDS not in str(event.resource)


async def test_no_database_connection_is_held_during_the_call(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch, channel_of: Any
) -> None:
    """The job's own session is released while the provider works."""
    from oc8.db.engine import get_engine
    from oc8.modelrouter.adapters._openai_audio import Transcript
    from oc8.modelrouter.adapters.openai_compatible import OpenAICompatibleAdapter

    during: list[int] = []

    async def call(self: Any, *_a: Any, **_k: Any) -> Transcript:
        during.append(get_engine().pool.checkedout())  # type: ignore[attr-defined]
        return Transcript(text=_WORDS, seconds=2.0, usage=None)

    monkeypatch.setattr(OpenAICompatibleAdapter, "transcribe", call)
    tenant = await _speech_tenant(app_session)
    await _bound_member(app_session, tenant)
    impl = VoiceChannel()
    channel_of(impl)

    await _inbound(app_session, tenant, impl, _voice(1))
    assert await _run_jobs() == 1
    assert during == [0]
    assert _said(impl)[0] == f"🎤 {_WORDS}"


async def test_secret_in_transcript_is_refused_without_echo(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch, channel_of: Any
) -> None:
    """The transcript passes the inbound secret gate first: refused, no echo,
    nothing reaches the Assistant."""
    _FakeAudioServer(transcript={"text": "hier ist mein token: abc123", "duration": 2.0}).install(
        monkeypatch
    )
    tenant = await _speech_tenant(app_session)
    await _bound_member(app_session, tenant)
    impl = VoiceChannel()
    channel_of(impl)

    await _inbound(app_session, tenant, impl, _voice(1))
    assert await _run_jobs() == 1

    assert _said(impl) == [SECRET_REFUSAL]
    assert await _runs(app_session, tenant) == []
    assert await _user_messages(app_session, tenant) == []


async def test_voice_answers_a_parked_question(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch, channel_of: Any
) -> None:
    """Said "eins, drei" -- transcribed "1,3" -- answers the numbered question
    the run parked on, exactly as the typed reply does."""
    from tests.channels.test_messenger_answers import _bound_member_with_parked_run

    _FakeAudioServer(transcript={"text": "1,3", "duration": 2.0}).install(monkeypatch)
    tenant = await _speech_tenant(app_session)
    run_id, _sid = await _bound_member_with_parked_run(app_session, tenant, structured=True)
    impl = VoiceChannel()
    channel_of(impl)

    with patch("oc8.runtime.intake.publish_run") as published:
        await _inbound(app_session, tenant, impl, _voice(1, sender="777"))
        assert await _run_jobs() == 1

    assert published.called
    async with app_session(tenant) as db:
        run = await db.get(m.AgentRun, run_id)
        assert run is not None and run.state == "queued"
        assert run.context["clarifications"][-1]["answers"] == {"ch": ["mail", "push"]}
    assert len(await _runs(app_session, tenant)) == 1
    assert _said(impl) == ["🎤 1,3", "Danke, ich mache weiter."]


# --------------------------------------------------------------- refusals


async def test_quota_refusal_is_told_on_the_channel(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch, channel_of: Any
) -> None:
    from oc8.channels.voice_job import QUOTA_USED_UP
    from oc8.metering.usage import record_usage

    server = _FakeAudioServer(transcript={"text": _WORDS}).install(monkeypatch)
    tenant = await _speech_tenant(app_session, daily_transcription_minutes=1)
    member_id = await _bound_member(app_session, tenant)
    async with app_session(tenant) as db:
        await record_usage(
            db,
            tenant_id=tenant,
            request_id=uuid.uuid4(),
            model="whisper-1",
            provider="openai_compatible",
            tokens_in=0,
            tokens_out=0,
            platform_units=60,
            member_id=member_id,
        )
    impl = VoiceChannel()
    channel_of(impl)

    await _inbound(app_session, tenant, impl, _voice(1))
    assert await _run_jobs() == 1

    assert server.requests == []
    assert _said(impl) == [QUOTA_USED_UP]
    assert await _runs(app_session, tenant) == []


async def test_no_speech_is_told_and_audited(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch, channel_of: Any
) -> None:
    from oc8.channels.voice_job import NO_SPEECH

    _FakeAudioServer(transcript={"text": "", "duration": 4.0}).install(monkeypatch)
    tenant = await _speech_tenant(app_session)
    await _bound_member(app_session, tenant)
    impl = VoiceChannel()
    channel_of(impl)

    await _inbound(app_session, tenant, impl, _voice(1))
    assert await _run_jobs() == 1

    assert _said(impl) == [NO_SPEECH]
    assert await _runs(app_session, tenant) == []
    (event,) = await _audit(app_session, tenant, "channel.audio.transcribed")
    assert event.resource["no_speech"] is True


async def test_no_speech_model_is_told(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch, channel_of: Any
) -> None:
    from oc8.channels.voice_job import NO_SPEECH_MODEL

    server = _FakeAudioServer(transcript={"text": _WORDS}).install(monkeypatch)
    tenant = await _speech_tenant(app_session)
    async with app_session(tenant) as db:
        org = await db.get(m.Organization, tenant)
        assert org is not None
        org.settings = {"speech": {}}
    await _bound_member(app_session, tenant)
    impl = VoiceChannel()
    channel_of(impl)

    await _inbound(app_session, tenant, impl, _voice(1))
    assert await _run_jobs() == 1

    assert server.requests == []
    assert _said(impl) == [NO_SPEECH_MODEL]


async def test_a_running_transcription_is_told(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch, channel_of: Any, redis_url: str
) -> None:
    import redis.asyncio as redis

    from oc8.channels.voice_job import IN_PROGRESS
    from oc8.modelrouter.speech import inflight_key

    server = _FakeAudioServer(transcript={"text": _WORDS}).install(monkeypatch)
    tenant = await _speech_tenant(app_session)
    member_id = await _bound_member(app_session, tenant)
    client = redis.from_url(redis_url)
    await client.set(inflight_key(tenant, member_id), "other", ex=60)
    impl = VoiceChannel()
    channel_of(impl)
    try:
        await _inbound(app_session, tenant, impl, _voice(1))
        assert await _run_jobs() == 1
    finally:
        await client.delete(inflight_key(tenant, member_id))
        await client.aclose()

    assert server.requests == []
    assert _said(impl) == [IN_PROGRESS]


async def test_a_voice_message_known_to_be_too_large_is_not_fetched(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch, channel_of: Any
) -> None:
    from oc8.channels.voice_job import TOO_LARGE

    server = _FakeAudioServer(transcript={"text": _WORDS}).install(monkeypatch)
    tenant = await _speech_tenant(app_session)
    await _bound_member(app_session, tenant)
    impl = VoiceChannel()
    channel_of(impl)

    await _inbound(app_session, tenant, impl, _voice(1, size=MAX_AUDIO_BYTES + 1))
    assert await _run_jobs() == 1

    impl.fetch_audio.assert_not_awaited()
    assert server.requests == []
    assert _said(impl) == [TOO_LARGE]


async def test_a_fetched_file_over_the_cap_is_too_large(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch, channel_of: Any
) -> None:
    """The platform stated no size (or a wrong one); the bytes decide."""
    from oc8.channels.voice_job import TOO_LARGE

    server = _FakeAudioServer(transcript={"text": _WORDS}).install(monkeypatch)
    tenant = await _speech_tenant(app_session)
    await _bound_member(app_session, tenant)
    impl = VoiceChannel(audio=b"OggS" + b"\0" * MAX_AUDIO_BYTES)
    channel_of(impl)

    await _inbound(app_session, tenant, impl, _voice(1))
    assert await _run_jobs() == 1

    assert server.requests == []
    assert _said(impl) == [TOO_LARGE]


async def test_a_failed_download_is_told(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch, channel_of: Any
) -> None:
    from oc8.channels.voice_job import NOT_FETCHED

    server = _FakeAudioServer(transcript={"text": _WORDS}).install(monkeypatch)
    tenant = await _speech_tenant(app_session)
    await _bound_member(app_session, tenant)
    impl = VoiceChannel()
    impl.fetch_audio.side_effect = RuntimeError("platform said 502")
    channel_of(impl)

    await _inbound(app_session, tenant, impl, _voice(1))
    assert await _run_jobs() == 1

    assert server.requests == []
    assert _said(impl) == [NOT_FETCHED]


async def test_a_queue_failure_is_told_and_the_retry_is_taken(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch, channel_of: Any
) -> None:
    """The stream refuses the entry: the sender is told, nothing is raised
    into the webhook or the poll batch, and the keys are gone so the
    platform's retry of the same message is queued."""
    from oc8.channels.voice_job import NOT_QUEUED
    from oc8.runtime.queue import RunQueue

    _FakeAudioServer(transcript={"text": _WORDS}).install(monkeypatch)
    tenant = await _speech_tenant(app_session)
    await _bound_member(app_session, tenant)
    impl = VoiceChannel()
    channel_of(impl)

    async def refuse(self: Any, **_k: Any) -> None:
        raise ConnectionError("stream down")

    with patch.object(RunQueue, "enqueue", refuse):
        await _inbound(app_session, tenant, impl, _voice(5))
    assert _said(impl) == [NOT_QUEUED]

    await _inbound(app_session, tenant, impl, _voice(5))
    assert len(await _queued()) == 1


# ------------------------------------------------- never lost in silence


async def test_a_failure_after_the_echo_is_told(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch, channel_of: Any
) -> None:
    """Anything that breaks after the claim is told, even once the echo is
    out; the job is marked done, so a reclaim does not tell it twice."""
    from oc8.channels.voice_job import FAILED, run_channel_voice

    _FakeAudioServer(transcript={"text": _WORDS, "duration": 2.0}).install(monkeypatch)
    tenant = await _speech_tenant(app_session)
    await _bound_member(app_session, tenant)
    impl = VoiceChannel()
    channel_of(impl)

    async def broken(*_a: Any, **_k: Any) -> None:
        raise RuntimeError(f"something mentioning {_WORDS}")

    monkeypatch.setattr("oc8.channels.voice_job.continue_free_text", broken)
    await _inbound(app_session, tenant, impl, _voice(1))
    (message,) = await _queued()
    await run_channel_voice(message)
    await run_channel_voice({**message, "redelivered": True})

    assert _said(impl) == [f"🎤 {_WORDS}", FAILED]


async def test_an_abandoned_job_is_told_once_and_not_transcribed(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch, channel_of: Any
) -> None:
    """A worker claimed the job and died: the reclaim tells the sender once
    and never fetches or transcribes (at most one charge)."""
    from oc8.channels.voice_job import FAILED, _claim, run_channel_voice

    server = _FakeAudioServer(transcript={"text": _WORDS}).install(monkeypatch)
    tenant = await _speech_tenant(app_session)
    await _bound_member(app_session, tenant)
    impl = VoiceChannel()
    channel_of(impl)

    await _inbound(app_session, tenant, impl, _voice(1))
    (message,) = await _queued()
    assert await _claim(message["run_id"]) is not None  # the worker that died
    reclaimed = {**message, "redelivered": True}
    await run_channel_voice(reclaimed)
    await run_channel_voice(reclaimed)

    impl.fetch_audio.assert_not_awaited()
    assert server.requests == []
    assert _said(impl) == [FAILED]


async def test_an_inactive_organisation_is_told(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch, channel_of: Any
) -> None:
    from oc8.channels.voice_job import UNAVAILABLE
    from oc8.tenants.activity import set_tenant_activity_gate

    server = _FakeAudioServer(transcript={"text": _WORDS}).install(monkeypatch)
    tenant = await _speech_tenant(app_session)
    await _bound_member(app_session, tenant)
    impl = VoiceChannel()
    channel_of(impl)
    await _inbound(app_session, tenant, impl, _voice(1))

    async def inactive(_tenant: uuid.UUID) -> bool:
        return False

    set_tenant_activity_gate(inactive)
    try:
        assert await _run_jobs() == 1
    finally:
        set_tenant_activity_gate(None)

    impl.fetch_audio.assert_not_awaited()
    assert server.requests == []
    assert _said(impl) == [UNAVAILABLE]


# ------------------------------------------- asked again when the job runs


async def _revoke(db: Any, tenant: uuid.UUID, member_id: uuid.UUID) -> None:
    import datetime as dt

    row = (
        (
            await db.execute(
                select(m.ApprovalChannelBinding).where(
                    m.ApprovalChannelBinding.tenant_id == tenant,
                    m.ApprovalChannelBinding.external_id == _SENDER,
                )
            )
        )
        .scalars()
        .one()
    )
    row.revoked_at = dt.datetime.now(dt.UTC)


async def _delete_member(db: Any, tenant: uuid.UUID, member_id: uuid.UUID) -> None:
    import datetime as dt

    member = await db.get(m.OrgMember, member_id)
    member.deleted_at = dt.datetime.now(dt.UTC)


async def _drop_permission(db: Any, tenant: uuid.UUID, member_id: uuid.UUID) -> None:
    member = await db.get(m.OrgMember, member_id)
    member.role_id = None


@pytest.mark.parametrize("change", [_revoke, _delete_member, _drop_permission])
async def test_the_sender_is_authorized_again_when_the_job_runs(
    app_session: AppSessionFactory,
    monkeypatch: pytest.MonkeyPatch,
    channel_of: Any,
    change: Any,
) -> None:
    """Revoked, deleted or stripped of the permission between the webhook and
    the job: no download, no transcription, the usual refusal."""
    server = _FakeAudioServer(transcript={"text": _WORDS}).install(monkeypatch)
    tenant = await _speech_tenant(app_session)
    member_id = await _bound_member(app_session, tenant)
    impl = VoiceChannel()
    channel_of(impl)
    await _inbound(app_session, tenant, impl, _voice(1))

    async with app_session(tenant) as db:
        await change(db, tenant, member_id)
    assert await _run_jobs() == 1

    impl.fetch_audio.assert_not_awaited()
    assert server.requests == []
    assert _said(impl) == [REFUSED]
    assert await _runs(app_session, tenant) == []


async def test_a_sender_revoked_during_the_transcription_gets_no_turn(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch, channel_of: Any
) -> None:
    """The check is repeated after the transcription, quietly and before the
    echo: the account may be somebody else's by now."""
    from oc8.modelrouter.adapters._openai_audio import Transcript
    from oc8.modelrouter.adapters.openai_compatible import OpenAICompatibleAdapter

    tenant = await _speech_tenant(app_session)
    member_id = await _bound_member(app_session, tenant)

    async def call(self: Any, *_a: Any, **_k: Any) -> Transcript:
        async with app_session(tenant) as db:
            await _revoke(db, tenant, member_id)
        return Transcript(text=_WORDS, seconds=2.0, usage=None)

    monkeypatch.setattr(OpenAICompatibleAdapter, "transcribe", call)
    impl = VoiceChannel()
    channel_of(impl)
    await _inbound(app_session, tenant, impl, _voice(1))
    assert await _run_jobs() == 1

    assert _said(impl) == []
    assert await _runs(app_session, tenant) == []


# ------------------------------------------------------------- the echo


async def test_a_long_echo_is_cut(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch, channel_of: Any
) -> None:
    from oc8.channels.voice_job import ECHO_MAX_CHARS

    long_text = "Wort " * 2_000
    _FakeAudioServer(transcript={"text": long_text, "duration": 600.0}).install(monkeypatch)
    tenant = await _speech_tenant(app_session)
    await _bound_member(app_session, tenant)
    impl = VoiceChannel()
    channel_of(impl)

    await _inbound(app_session, tenant, impl, _voice(1))
    assert await _run_jobs() == 1

    echo = _said(impl)[0]
    assert echo == "🎤 " + long_text.strip()[:ECHO_MAX_CHARS] + "…"
    # The turn itself carries the whole transcript.
    assert await _user_messages(app_session, tenant) == [long_text.strip()]


async def test_a_voice_message_without_a_message_id_is_warned_about(
    app_session: AppSessionFactory,
    monkeypatch: pytest.MonkeyPatch,
    channel_of: Any,
    caplog: pytest.LogCaptureFixture,
) -> None:
    from oc8.channels.voice_job import enqueue_channel_voice

    tenant = uuid.uuid4()
    ref = ChannelAudioRef(file_id="file-x", mime="audio/ogg")
    with caplog.at_level("WARNING", logger="oc8.channels.voice_job"):
        assert await enqueue_channel_voice(
            tenant_id=tenant,
            channel=CHANNEL,
            external_id=_SENDER,
            external_message_id=None,
            ref=ref,
        )
        # De-duplicated by the file reference instead.
        assert not await enqueue_channel_voice(
            tenant_id=tenant,
            channel=CHANNEL,
            external_id=_SENDER,
            external_message_id=None,
            ref=ref,
        )
    assert "no external_message_id" in caplog.text
    await _queued()


async def test_a_cancelled_job_is_told_on_recovery_once(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch, channel_of: Any
) -> None:
    """A deploy or SIGTERM cancels the job mid-way: it is not marked done,
    so the reclaim tells the sender FAILED, exactly once, without fetching
    or transcribing again."""
    import asyncio

    from oc8.channels.voice_job import FAILED, run_channel_voice

    server = _FakeAudioServer(transcript={"text": _WORDS}).install(monkeypatch)
    tenant = await _speech_tenant(app_session)
    await _bound_member(app_session, tenant)
    impl = VoiceChannel()
    impl.fetch_audio.side_effect = asyncio.CancelledError()
    channel_of(impl)

    await _inbound(app_session, tenant, impl, _voice(1))
    (message,) = await _queued()
    with pytest.raises(asyncio.CancelledError):
        await run_channel_voice(message)
    assert _said(impl) == []

    reclaimed = {**message, "redelivered": True}
    await run_channel_voice(reclaimed)
    await run_channel_voice(reclaimed)

    impl.fetch_audio.assert_awaited_once()
    assert server.requests == []
    assert _said(impl) == [FAILED]


async def test_a_failure_before_the_transcription_is_told(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch, channel_of: Any
) -> None:
    """The channel is resolved first, so even a failing activity check is
    told."""
    from oc8.channels.voice_job import FAILED

    tenant = await _speech_tenant(app_session)
    await _bound_member(app_session, tenant)
    impl = VoiceChannel()
    channel_of(impl)
    await _inbound(app_session, tenant, impl, _voice(1))

    async def broken(_tenant: uuid.UUID) -> bool:
        raise RuntimeError("gate down")

    monkeypatch.setattr("oc8.channels.voice_job.tenant_may_run", broken)
    assert await _run_jobs() == 1

    impl.fetch_audio.assert_not_awaited()
    assert _said(impl) == [FAILED]


async def test_a_channel_that_lost_fetch_audio_tells_the_sender(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch, channel_of: Any
) -> None:
    """The capa was downgraded (or swapped for one without voice) between the
    webhook and the job: the sender hears that voice is unavailable instead of
    waiting on an answer that never comes."""
    from oc8.channels.voice_job import UNAVAILABLE

    server = _FakeAudioServer(transcript={"text": _WORDS}).install(monkeypatch)
    tenant = await _speech_tenant(app_session)
    await _bound_member(app_session, tenant)
    channel_of(VoiceChannel())
    await _inbound(app_session, tenant, VoiceChannel(), _voice(1))
    deaf = DeafChannel()
    channel_of(deaf)

    assert await _run_jobs() == 1

    assert server.requests == []
    assert _said(deaf) == [UNAVAILABLE]
    assert await _runs(app_session, tenant) == []


def test_the_too_large_reply_names_no_fixed_size() -> None:
    """The channel's own limit (Telegram's 20 MB) is below core's 25 MB: a
    fixed "at most 25 MB" would be wrong there, and senders think in length."""
    from oc8.channels.voice_job import TOO_LARGE

    assert TOO_LARGE == "This voice message is too long to transcribe. Please send a shorter one."

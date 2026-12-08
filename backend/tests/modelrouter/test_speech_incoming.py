"""One transcription seam for every audio source (spec 2026-12-08 voice input).

Chat dictation, a channel's voice message and an uploaded audio file all go
through `transcribe_incoming`: the same admission and daily minutes, a
reservation from the recording's stated duration (else its size at 16 kbit/s,
never below the platform's duration), and a settlement to the duration
Whisper reports: a credit on the reservation's day when shorter, a charge now
when longer. One transcription per member at a time. Silence is refused as
`NoSpeech`; each origin writes its own audit event without the words.
"""

from __future__ import annotations

import math
import uuid
from typing import Any

import pytest
from sqlalchemy import select

from oc8 import models as m
from oc8.modelrouter.adapters.openai import OpenAIAdapter
from oc8.modelrouter.adapters.openai_compatible import OpenAICompatibleAdapter
from oc8.modelrouter.audio_duration import stated_seconds
from oc8.modelrouter.speech import (
    AUDIO_TYPES,
    MAX_AUDIO_BYTES,
    AudioRefused,
    NoSpeech,
    SpeechAllowanceUsedUp,
    TranscriptionInProgress,
    estimate_seconds,
    transcribe_incoming,
    unreported_charge,
)
from tests.conftest import AppSessionFactory
from tests.modelrouter.test_audio_duration import (
    MPEG_GUID,
    flac,
    mp3_xing,
    mp4,
    ogg_opus,
    wav,
    webm,
)
from tests.modelrouter.test_speech import (  # noqa: F401  (autouse key and Redis fixtures)
    _AUDIO,
    _FakeAudioServer,
    _kek,
    _limited_tenant,
    _redis,
    _usage,
)

pytestmark = pytest.mark.asyncio

_WORDS = "Bitte den Termin auf Montag legen"
_MB = 1024 * 1024


async def _events(app_session: AppSessionFactory, tenant: uuid.UUID) -> list[m.AuditEvent]:
    async with app_session(tenant) as db:
        return list(
            (await db.execute(select(m.AuditEvent).where(m.AuditEvent.tenant_id == tenant)))
            .scalars()
            .all()
        )


_OGG = b"OggS"
_WEBM = b"\x1aE\xdf\xa3"


def _audio(magic: bytes, size: int) -> bytes:
    return magic + b"\0" * (size - len(magic))


# ---------------------------------------------------------------- estimate


async def test_the_estimate_is_the_stated_duration_else_16_kbit() -> None:
    # A header that holds together states the length.
    small = mp4(180, pad=1_000)
    assert estimate_seconds(len(small), "audio/mp4", None, data=small) == pytest.approx(180.0)
    assert estimate_seconds(0, "audio/flac", None, data=flac(42)) == pytest.approx(42.0)
    # No stated duration (a browser's webm, bare bytes): the size at 16 kbit/s.
    assert estimate_seconds(2_000 * 30, "audio/webm", None, data=_audio(_WEBM, 60_000)) == (
        pytest.approx(30.0)
    )
    assert estimate_seconds(2_000 * 30, "audio/ogg", None, data=None) == pytest.approx(30.0)
    # A platform duration never lowers it; it may raise it.
    assert estimate_seconds(2_000 * 30, "audio/ogg", 1.0) == pytest.approx(30.0)
    assert estimate_seconds(2_000 * 30, "audio/ogg", 45.0) == pytest.approx(45.0)
    for useless in (0.0, -3.0, float("nan"), float("inf")):
        assert estimate_seconds(2_000 * 30, "audio/ogg", useless) == pytest.approx(30.0)


async def test_a_stated_duration_never_falls_below_the_formats_highest_bitrate() -> None:
    """A header claiming 1 s for 320 KB is not believed below what that many
    bytes can really play at the format's highest plausible bitrate."""
    cases = [
        ("audio/ogg", ogg_opus(1, pad=320_000), 32_000),
        ("audio/webm", webm(1.0, pad=320_000), 32_000),
        ("audio/mp4", mp4(1, pad=400_000), 40_000),
        ("audio/mpeg", mp3_xing(38, pad=400_000), 40_000),
        ("audio/flac", flac(1, pad=2_000_000), 200_000),
        # WAV at a fixed 768 000 B/s, never the file's own byte rate.
        ("audio/wav", wav(1, pad_to=7_680_000), 768_000),
    ]
    for mime, data, ceiling in cases:
        assert estimate_seconds(len(data), mime, None, data=data) == pytest.approx(
            len(data) / ceiling
        ), mime


async def test_an_extensible_wav_with_a_codec_and_a_forged_rate_is_not_believed() -> None:
    """WAVE_FORMAT_EXTENSIBLE carrying a compressed SubFormat, whose byte
    rate is forged huge to state a tiny length: the header is refused, so the
    estimate is the size at 16 kbit/s -- and even a believed WAV header is
    floored at the fixed 768 000 B/s, not at the file's own rate."""
    huge = 48_000 * 4_000
    forged = wav(
        0.001,
        tag=0xFFFE,
        sample_rate=48_000,
        subformat=MPEG_GUID,
        byte_rate=huge,
        block_align=4_000,
        pad_to=600_000,
    )
    assert stated_seconds("audio/wav", forged) is None
    assert estimate_seconds(len(forged), "audio/wav", None, data=forged) == pytest.approx(
        len(forged) / 2_000
    )
    # Even PCM with a large, self-consistent byte rate is floored at 768 000 B/s.
    loud = wav(0.01, sample_rate=96_000, channels=8, bits=32, pad_to=7_680_000)
    assert estimate_seconds(len(loud), "audio/wav", None, data=loud) >= len(loud) / 768_000


async def test_the_reported_duration_cap_sits_at_the_lowest_plausible_bitrate() -> None:
    from oc8.modelrouter.speech import MAX_REPORTED_SECONDS

    # 6 kbit/s Opus: the full 25 MB holds about 9.7 hours; no real file reaches it.
    assert MAX_REPORTED_SECONDS == pytest.approx(MAX_AUDIO_BYTES / 750)
    assert MAX_REPORTED_SECONDS > MAX_AUDIO_BYTES / 2_000


async def test_a_forged_wav_falls_back_to_16_kbit() -> None:
    """An RIFF/WAVE with an MP3 format tag and a byte rate that claims a tiny
    length: the header is not believed."""
    forged = wav(30, tag=0x55, byte_rate=1_000_000)
    assert estimate_seconds(len(forged), "audio/wav", None, data=forged) == pytest.approx(
        len(forged) / 2_000
    )
    declared_mp3 = wav(30)
    assert estimate_seconds(
        len(declared_mp3), "audio/mpeg", None, data=declared_mp3
    ) == pytest.approx(len(declared_mp3) / 2_000)


async def test_without_a_provider_duration_nothing_lowers_the_charge() -> None:
    small = mp4(10, pad=16_000 * 30)
    # The header says 10 s, the bytes at 16 kbit/s say 240: 240.
    assert unreported_charge(len(small), "audio/mp4", None, data=small) == -(-len(small) // 2_000)
    # A header or platform duration above the size estimate raises it.
    long = mp4(600, pad=1_000)
    assert unreported_charge(len(long), "audio/mp4", None, data=long) == 600
    assert unreported_charge(2_000 * 30, "audio/ogg", 45.0) == 45


# ---------------------------------------------------------------- metering


async def test_meters_by_reported_duration_not_size(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A 20 MB m4a of three minutes, under the default 60 minutes a day:
    admitted by the duration its header states (floored at 320 kbit/s, ~9
    minutes), and charged three minutes -- not refused as ~175 minutes at
    16 kbit/s."""
    server = _FakeAudioServer(transcript={"text": _WORDS, "duration": 180.0}).install(monkeypatch)
    tenant, member = uuid.uuid4(), uuid.uuid4()
    await _limited_tenant(app_session, tenant, daily_transcription_minutes=60)
    audio = mp4(180, pad=20 * _MB)
    async with app_session(tenant) as db:
        result = await transcribe_incoming(
            db,
            tenant_id=tenant,
            member_id=member,
            audio=audio,
            mime="audio/x-m4a",
            origin="attachment",
        )
    assert result.text == _WORDS
    assert result.seconds == pytest.approx(180.0)
    # Reserved by the larger of the stated 180 s and the size at 320 kbit/s.
    assert result.reserved_seconds == math.ceil(len(audio) / 40_000)
    assert len(server.requests) == 1
    async with app_session(tenant) as db:
        rows = await _usage(db, tenant)
    assert sum(r.platform_units for r in rows) == 180
    assert {r.member_id for r in rows} == {member}


async def test_a_voice_note_that_claims_one_second_is_counted_by_its_bytes(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The platform's duration is the sender's claim: a 20 MB voice note
    declaring 1 s is reserved and charged by its bytes at 16 kbit/s."""
    _FakeAudioServer(transcript={"text": _WORDS}).install(monkeypatch)
    tenant = uuid.uuid4()
    await _limited_tenant(app_session, tenant, daily_transcription_minutes=200)
    size = 20 * _MB
    async with app_session(tenant) as db:
        result = await transcribe_incoming(
            db,
            tenant_id=tenant,
            member_id=uuid.uuid4(),
            audio=_audio(_OGG, size),
            mime="audio/ogg",
            origin="channel",
            duration_s=1.0,
        )
    by_bytes = -(-size // 2_000)
    assert result.reserved_seconds == by_bytes
    async with app_session(tenant) as db:
        rows = await _usage(db, tenant)
    assert [r.platform_units for r in rows] == [by_bytes]


async def test_without_a_reported_duration_a_longer_platform_duration_is_the_charge(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    _FakeAudioServer(transcript={"text": _WORDS}).install(monkeypatch)
    tenant = uuid.uuid4()
    await _limited_tenant(app_session, tenant, daily_transcription_minutes=60)
    async with app_session(tenant) as db:
        result = await transcribe_incoming(
            db,
            tenant_id=tenant,
            member_id=uuid.uuid4(),
            audio=_audio(_OGG, 2_000 * 30),
            mime="audio/ogg",
            origin="channel",
            duration_s=45.0,
        )
    assert result.reserved_seconds == 45
    async with app_session(tenant) as db:
        rows = await _usage(db, tenant)
    assert [r.platform_units for r in rows] == [45]


async def test_without_a_reported_duration_a_short_header_cannot_lower_the_charge(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Reserved by the header (floored at the format's highest bitrate),
    charged the size at 16 kbit/s."""
    _FakeAudioServer(transcript={"text": _WORDS}).install(monkeypatch)
    tenant = uuid.uuid4()
    await _limited_tenant(app_session, tenant, daily_transcription_minutes=60)
    audio = mp4(10, pad=16_000 * 30)
    async with app_session(tenant) as db:
        result = await transcribe_incoming(
            db,
            tenant_id=tenant,
            member_id=uuid.uuid4(),
            audio=audio,
            mime="audio/mp4",
            origin="attachment",
        )
    # The stated 10 s, raised to the size at 320 kbit/s.
    assert result.reserved_seconds == math.ceil(len(audio) / 40_000)
    async with app_session(tenant) as db:
        rows = await _usage(db, tenant)
    assert sum(r.platform_units for r in rows) == -(-len(audio) // 2_000)


async def test_a_longer_reported_duration_is_charged_beyond_the_reservation(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    _FakeAudioServer(transcript={"text": _WORDS, "duration": 95.2}).install(monkeypatch)
    tenant = uuid.uuid4()
    await _limited_tenant(app_session, tenant)
    async with app_session(tenant) as db:
        await transcribe_incoming(
            db,
            tenant_id=tenant,
            member_id=uuid.uuid4(),
            audio=ogg_opus(30),
            mime="audio/ogg",
            origin="channel",
        )
    async with app_session(tenant) as db:
        rows = await _usage(db, tenant)
    assert sorted(r.platform_units for r in rows) == [30, 66]


@pytest.mark.parametrize("bogus", [float("nan"), float("inf"), 1e12])
async def test_an_absurd_reported_duration_is_not_believed(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch, bogus: float
) -> None:
    """Not finite: as if none was reported. Absurdly long: capped at the
    largest upload at 16 kbit/s."""
    from oc8.modelrouter.adapters._openai_audio import Transcript
    from oc8.modelrouter.speech import MAX_REPORTED_SECONDS

    async def fake(self: Any, *_a: Any, **_k: Any) -> Transcript:
        return Transcript(text=_WORDS, seconds=bogus, usage=None)

    monkeypatch.setattr(OpenAICompatibleAdapter, "transcribe", fake)
    tenant = uuid.uuid4()
    await _limited_tenant(app_session, tenant)
    async with app_session(tenant) as db:
        result = await transcribe_incoming(
            db,
            tenant_id=tenant,
            member_id=uuid.uuid4(),
            audio=_audio(_OGG, 2_000 * 30),
            mime="audio/ogg",
            origin="channel",
        )
    async with app_session(tenant) as db:
        rows = await _usage(db, tenant)
    if bogus == 1e12:
        assert result.seconds == pytest.approx(MAX_REPORTED_SECONDS)
        assert sum(r.platform_units for r in rows) == math.ceil(MAX_REPORTED_SECONDS)
    else:
        assert result.seconds == 0.0
        assert sum(r.platform_units for r in rows) == 30


async def test_a_second_transcription_while_one_runs_is_refused(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One transcription per member at a time: while the first is with
    Whisper, a second is refused before anything is reserved or sent."""
    import asyncio

    from oc8.modelrouter.adapters._openai_audio import Transcript

    started, release = asyncio.Event(), asyncio.Event()
    calls: list[int] = []

    async def slow(self: Any, *_a: Any, **_k: Any) -> Transcript:
        calls.append(1)
        started.set()
        await release.wait()
        return Transcript(text=_WORDS, seconds=10.0, usage=None)

    monkeypatch.setattr(OpenAICompatibleAdapter, "transcribe", slow)
    tenant, member, other = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    await _limited_tenant(app_session, tenant)

    async def one(who: uuid.UUID) -> None:
        async with app_session(tenant) as db:
            await transcribe_incoming(
                db,
                tenant_id=tenant,
                member_id=who,
                audio=_audio(_OGG, 2_000 * 10),
                mime="audio/ogg",
                origin="channel",
            )

    first = asyncio.ensure_future(one(member))
    await started.wait()
    with pytest.raises(TranscriptionInProgress, match="already running"):
        await one(member)
    # Another member is not held up.
    started.clear()
    second = asyncio.ensure_future(one(other))
    await started.wait()
    release.set()
    await asyncio.gather(first, second)
    assert len(calls) == 2
    async with app_session(tenant) as db:
        rows = await _usage(db, tenant)
    assert sorted(r.platform_units for r in rows) == [10, 10]
    # The slot is free again once the call is done.
    await one(member)


async def test_the_daily_minutes_still_bound_every_origin(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    server = _FakeAudioServer().install(monkeypatch)
    tenant = uuid.uuid4()
    await _limited_tenant(app_session, tenant, daily_transcription_minutes=1)
    async with app_session(tenant) as db:
        with pytest.raises(SpeechAllowanceUsedUp):
            await transcribe_incoming(
                db,
                tenant_id=tenant,
                member_id=uuid.uuid4(),
                audio=_AUDIO,
                mime="audio/ogg",
                origin="channel",
                duration_s=61.0,
            )
    assert server.requests == []


async def _redis_client(url: str) -> Any:
    import redis.asyncio as redis

    return redis.from_url(url, decode_responses=True)


async def test_a_provider_past_the_deadline_is_a_timeout_and_keeps_the_reservation(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch, redis_url: str
) -> None:
    """The whole call, format retry included, ends well inside the slot's
    TTL; a timeout is a provider error and charges the reservation."""
    import asyncio

    import httpx

    from oc8.modelrouter import speech
    from oc8.modelrouter.speech import inflight_key

    async def hangs(self: Any, *_a: Any, **_k: Any) -> Any:
        await asyncio.sleep(60)

    monkeypatch.setattr(speech, "PROVIDER_DEADLINE_S", 0.2)
    monkeypatch.setattr(OpenAICompatibleAdapter, "transcribe", hangs)
    assert speech.INFLIGHT_TTL_S - 30 > 0
    tenant, member = uuid.uuid4(), uuid.uuid4()
    await _limited_tenant(app_session, tenant)
    async with app_session(tenant) as db:
        with pytest.raises(httpx.TimeoutException):
            await transcribe_incoming(
                db,
                tenant_id=tenant,
                member_id=member,
                audio=_audio(_OGG, 2_000 * 30),
                mime="audio/ogg",
                origin="channel",
            )
    async with app_session(tenant) as db:
        rows = await _usage(db, tenant)
    assert [r.platform_units for r in rows] == [30]
    client = await _redis_client(redis_url)
    try:
        assert await client.exists(inflight_key(tenant, member)) == 0
    finally:
        await client.aclose()


async def test_the_deadline_sits_inside_the_slot() -> None:
    from oc8.modelrouter.speech import INFLIGHT_TTL_S, PROVIDER_DEADLINE_S

    assert PROVIDER_DEADLINE_S == INFLIGHT_TTL_S - 30


async def test_a_cancelled_call_keeps_its_reservation_and_frees_the_slot(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch, redis_url: str
) -> None:
    """The caller went away mid-call: the provider may have done the work,
    so the reservation is the charge -- nothing settled, nothing refunded."""
    import asyncio

    from oc8.modelrouter.speech import inflight_key

    started = asyncio.Event()

    async def slow(self: Any, *_a: Any, **_k: Any) -> Any:
        started.set()
        await asyncio.sleep(60)

    monkeypatch.setattr(OpenAICompatibleAdapter, "transcribe", slow)
    tenant, member = uuid.uuid4(), uuid.uuid4()
    await _limited_tenant(app_session, tenant)

    async def go() -> None:
        async with app_session(tenant) as db:
            await transcribe_incoming(
                db,
                tenant_id=tenant,
                member_id=member,
                audio=_audio(_OGG, 2_000 * 30),
                mime="audio/ogg",
                origin="channel",
            )

    task = asyncio.ensure_future(go())
    await started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    async with app_session(tenant) as db:
        rows = await _usage(db, tenant)
    assert [r.platform_units for r in rows] == [30]
    client = await _redis_client(redis_url)
    try:
        assert await client.exists(inflight_key(tenant, member)) == 0
    finally:
        await client.aclose()


async def test_an_expired_slot_does_not_block(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch, redis_url: str
) -> None:
    """A slot left by a crashed call expires; the member is not locked out."""
    import asyncio

    from oc8.modelrouter.speech import inflight_key

    _FakeAudioServer(transcript={"text": _WORDS, "duration": 3.0}).install(monkeypatch)
    tenant, member = uuid.uuid4(), uuid.uuid4()
    await _limited_tenant(app_session, tenant)
    client = await _redis_client(redis_url)
    try:
        await client.set(inflight_key(tenant, member), "crashed-call")

        async def go() -> None:
            async with app_session(tenant) as db:
                await transcribe_incoming(
                    db,
                    tenant_id=tenant,
                    member_id=member,
                    audio=_AUDIO,
                    mime="audio/ogg",
                    origin="channel",
                )

        with pytest.raises(TranscriptionInProgress):
            await go()
        # The crashed call's slot then runs out (its TTL, shortened here).
        await client.pexpire(inflight_key(tenant, member), 50)
        await asyncio.sleep(0.2)
        await go()
        assert await client.exists(inflight_key(tenant, member)) == 0
    finally:
        await client.aclose()


async def test_the_slot_has_a_ttl_and_is_freed_after_a_failed_call(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch, redis_url: str
) -> None:
    from oc8.modelrouter.speech import INFLIGHT_TTL_S, inflight_key

    tenant, member = uuid.uuid4(), uuid.uuid4()
    client = await _redis_client(redis_url)
    seen: list[int] = []

    async def boom(self: Any, *_a: Any, **_k: Any) -> Any:
        seen.append(await client.ttl(inflight_key(tenant, member)))
        raise RuntimeError("provider crashed")

    monkeypatch.setattr(OpenAICompatibleAdapter, "transcribe", boom)
    await _limited_tenant(app_session, tenant)
    try:
        async with app_session(tenant) as db:
            with pytest.raises(RuntimeError):
                await transcribe_incoming(
                    db,
                    tenant_id=tenant,
                    member_id=member,
                    audio=_AUDIO,
                    mime="audio/ogg",
                    origin="channel",
                )
        [ttl] = seen
        assert 0 < ttl <= INFLIGHT_TTL_S
        assert await client.exists(inflight_key(tenant, member)) == 0
    finally:
        await client.aclose()


async def test_a_call_that_outlived_its_slot_does_not_free_the_next_ones(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch, redis_url: str
) -> None:
    """Released by compare-and-delete: if the slot expired and another call
    took it, finishing the first call leaves the second call's slot alone."""
    from oc8.modelrouter.adapters._openai_audio import Transcript
    from oc8.modelrouter.speech import inflight_key

    tenant, member = uuid.uuid4(), uuid.uuid4()
    client = await _redis_client(redis_url)

    async def outlived(self: Any, *_a: Any, **_k: Any) -> Transcript:
        await client.set(inflight_key(tenant, member), "the-next-call", ex=60)
        return Transcript(text=_WORDS, seconds=2.0, usage=None)

    monkeypatch.setattr(OpenAICompatibleAdapter, "transcribe", outlived)
    await _limited_tenant(app_session, tenant)
    try:
        async with app_session(tenant) as db:
            await transcribe_incoming(
                db,
                tenant_id=tenant,
                member_id=member,
                audio=_AUDIO,
                mime="audio/ogg",
                origin="channel",
            )
        assert await client.get(inflight_key(tenant, member)) == "the-next-call"
    finally:
        await client.aclose()


async def test_no_database_connection_is_held_during_the_call(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """While the provider works, the slot lives in Redis: no session of the
    speech module's own is open (only the caller's)."""
    from oc8.db import session as session_mod
    from oc8.modelrouter.adapters._openai_audio import Transcript

    open_sessions = {"n": 0}
    real = session_mod.tenant_session

    @__import__("contextlib").asynccontextmanager
    async def counting(tenant_id: Any) -> Any:
        open_sessions["n"] += 1
        try:
            async with real(tenant_id) as s:
                yield s
        finally:
            open_sessions["n"] -= 1

    during: list[int] = []

    async def call(self: Any, *_a: Any, **_k: Any) -> Transcript:
        during.append(open_sessions["n"])
        return Transcript(text=_WORDS, seconds=2.0, usage=None)

    monkeypatch.setattr(session_mod, "tenant_session", counting)
    monkeypatch.setattr(OpenAICompatibleAdapter, "transcribe", call)
    tenant = uuid.uuid4()
    await _limited_tenant(app_session, tenant)
    async with app_session(tenant) as db:
        await transcribe_incoming(
            db,
            tenant_id=tenant,
            member_id=uuid.uuid4(),
            audio=_AUDIO,
            mime="audio/ogg",
            origin="channel",
        )
    assert during == [0]


# ---------------------------------------------------------------- silence


@pytest.mark.parametrize(
    ("transcript", "charged"),
    [
        ({"text": "", "duration": 12.0}, 12),
        ({"text": "   ", "duration": 1.0}, 1),
        ({"text": "ä", "duration": 5.0}, 5),
    ],
)
async def test_silence_is_refused(
    app_session: AppSessionFactory,
    monkeypatch: pytest.MonkeyPatch,
    transcript: dict[str, Any],
    charged: int,
) -> None:
    """No words, or a single character from audio longer than three seconds
    (Whisper's hallucination on noise): refused, and the call still counts
    the duration Whisper reported."""
    _FakeAudioServer(transcript=transcript).install(monkeypatch)
    tenant = uuid.uuid4()
    await _limited_tenant(app_session, tenant)
    async with app_session(tenant) as db:
        with pytest.raises(NoSpeech):
            await transcribe_incoming(
                db,
                tenant_id=tenant,
                member_id=uuid.uuid4(),
                audio=_AUDIO,
                mime="audio/ogg",
                origin="channel",
            )
    async with app_session(tenant) as db:
        rows = await _usage(db, tenant)
    assert sum(r.platform_units for r in rows) == charged


async def test_a_short_answer_to_a_short_clip_is_speech(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    _FakeAudioServer(transcript={"text": "Ja", "duration": 1.0}).install(monkeypatch)
    tenant = uuid.uuid4()
    await _limited_tenant(app_session, tenant)
    async with app_session(tenant) as db:
        result = await transcribe_incoming(
            db,
            tenant_id=tenant,
            member_id=uuid.uuid4(),
            audio=_AUDIO,
            mime="audio/ogg",
            origin="channel",
        )
    assert result.text == "Ja"


# ------------------------------------------------------------ what is taken


async def test_the_cap_is_the_attachment_cap() -> None:
    from oc8.storage.attachments import MAX_ATTACHMENT_BYTES

    assert MAX_AUDIO_BYTES == MAX_ATTACHMENT_BYTES == 25 * _MB


async def test_audio_over_25_mb_is_refused_before_anything(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    server = _FakeAudioServer().install(monkeypatch)
    tenant = uuid.uuid4()
    await _limited_tenant(app_session, tenant)
    async with app_session(tenant) as db:
        with pytest.raises(AudioRefused):
            await transcribe_incoming(
                db,
                tenant_id=tenant,
                member_id=uuid.uuid4(),
                audio=b"\0" * (MAX_AUDIO_BYTES + 1),
                mime="audio/mp4",
                origin="attachment",
            )
    assert server.requests == []
    async with app_session(tenant) as db:
        assert await _usage(db, tenant) == []


async def test_what_is_not_audio_is_refused(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    server = _FakeAudioServer().install(monkeypatch)
    tenant = uuid.uuid4()
    await _limited_tenant(app_session, tenant)
    async with app_session(tenant) as db:
        with pytest.raises(AudioRefused):
            await transcribe_incoming(
                db,
                tenant_id=tenant,
                member_id=uuid.uuid4(),
                audio=_AUDIO,
                mime="text/html",
                origin="attachment",
            )
    assert server.requests == []


async def test_the_audio_types_cover_what_phones_and_whisper_use() -> None:
    expected = {
        "audio/webm",
        "audio/ogg",
        "audio/mpeg",
        "audio/mp4",
        "audio/x-m4a",
        "audio/m4a",
        "audio/wav",
        "audio/x-wav",
        "audio/flac",
        "audio/x-flac",
        # WhatsApp's audio files besides its ogg voice notes.
        "audio/aac",
        "audio/amr",
    }
    assert expected <= AUDIO_TYPES


@pytest.mark.parametrize("mime", ["audio/aac", "audio/amr"])
async def test_a_format_without_a_header_reader_is_estimated_at_16_kbit(mime: str) -> None:
    """No stated-duration reader and no bitrate ceiling: the conservative
    2,000 B/s, whatever the bytes claim."""
    assert estimate_seconds(2_000 * 30, mime, None, data=b"\xff\xf1" + b"\0" * 100) == (
        pytest.approx(30.0)
    )


@pytest.mark.parametrize(
    ("mime", "filename"),
    [
        ("audio/flac", b'filename="audio.flac"'),
        ("audio/x-flac", b'filename="audio.flac"'),
        ("audio/x-m4a", b'filename="audio.m4a"'),
        ("audio/m4a", b'filename="audio.m4a"'),
        ("audio/mp4", b'filename="audio.mp4"'),
        ("audio/x-wav", b'filename="audio.wav"'),
        ("audio/mpeg", b'filename="audio.mp3"'),
        ("audio/ogg", b'filename="audio.ogg"'),
        ("audio/aac", b'filename="audio.aac"'),
        ("audio/amr", b'filename="audio.amr"'),
    ],
)
async def test_the_file_name_tells_whisper_the_format(
    monkeypatch: pytest.MonkeyPatch, mime: str, filename: bytes
) -> None:
    server = _FakeAudioServer().install(monkeypatch)
    adapter = OpenAICompatibleAdapter("https://llm.example/v1", "k")
    await adapter.transcribe(_AUDIO, model="whisper-1", content_type=mime, language=None)
    [request] = server.requests
    assert filename in request.content


async def test_a_mime_with_parameters_is_taken_by_its_type(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """WhatsApp sends `audio/ogg; codecs=opus`."""
    server = _FakeAudioServer(transcript={"text": _WORDS, "duration": 2.0}).install(monkeypatch)
    tenant = uuid.uuid4()
    await _limited_tenant(app_session, tenant)
    async with app_session(tenant) as db:
        await transcribe_incoming(
            db,
            tenant_id=tenant,
            member_id=uuid.uuid4(),
            audio=_AUDIO,
            mime="Audio/OGG; codecs=opus",
            origin="channel",
        )
    [request] = server.requests
    assert b'filename="audio.ogg"' in request.content
    assert b"Content-Type: audio/ogg\r\n" in request.content


# ---------------------------------------------------------------- VAD


async def test_vad_is_asked_only_where_the_server_takes_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The platform's Whisper (speaches) takes `vad_filter`; OpenAI and other
    compatible servers are not sent a field they may refuse."""
    server = _FakeAudioServer().install(monkeypatch)
    with_vad = OpenAICompatibleAdapter(
        "https://whisper.example/v1", transcription_fields={"vad_filter": "true"}
    )
    plain = OpenAICompatibleAdapter("https://llm.example/v1", "k")
    openai = OpenAIAdapter("sk-openai")
    for adapter in (with_vad, plain, openai):
        await adapter.transcribe(_AUDIO, model="whisper-1", content_type="audio/ogg", language=None)
    vad, no_vad, no_vad_openai = server.requests
    assert b'name="vad_filter"\r\n\r\ntrue' in vad.content
    assert b'name="response_format"\r\n\r\nverbose_json' in vad.content
    assert b"vad_filter" not in no_vad.content
    assert b"vad_filter" not in no_vad_openai.content


async def test_extra_fields_never_override_the_ones_the_seam_sets(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    server = _FakeAudioServer().install(monkeypatch)
    adapter = OpenAICompatibleAdapter(
        "https://whisper.example/v1",
        transcription_fields={"model": "other", "response_format": "text", "vad_filter": "true"},
    )
    await adapter.transcribe(_AUDIO, model="whisper-1", content_type="audio/ogg", language=None)
    [request] = server.requests
    assert b'name="model"\r\n\r\nwhisper-1' in request.content
    assert b'name="response_format"\r\n\r\nverbose_json' in request.content
    assert b"other" not in request.content


# ---------------------------------------------------------------- audit


@pytest.mark.parametrize("origin", ["chat", "channel", "attachment"])
async def test_each_origin_writes_its_own_audit_event_without_the_words(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch, origin: str
) -> None:
    _FakeAudioServer(transcript={"text": _WORDS, "duration": 4.0}).install(monkeypatch)
    tenant, member, agent = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    await _limited_tenant(app_session, tenant)
    async with app_session(tenant) as db:
        await transcribe_incoming(
            db,
            tenant_id=tenant,
            member_id=member,
            audio=_AUDIO,
            mime="audio/ogg",
            origin=origin,  # type: ignore[arg-type]
            agent_id=agent,
            audit_resource={"channel": "telegram"},
        )
    [event] = [e for e in await _events(app_session, tenant) if e.action.endswith(".transcribed")]
    assert event.action == f"{origin}.audio.transcribed"
    assert event.actor_id == member
    assert event.resource["agent_id"] == str(agent)
    assert event.resource["channel"] == "telegram"
    assert event.resource["seconds"] == pytest.approx(4.0)
    assert event.resource["model"] == "whisper-1"
    assert _WORDS not in str(event.resource)


async def test_a_duration_far_above_the_reservation_is_audited_per_origin(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    _FakeAudioServer(transcript={"text": _WORDS, "duration": 50.0}).install(monkeypatch)
    tenant = uuid.uuid4()
    await _limited_tenant(app_session, tenant)
    async with app_session(tenant) as db:
        await transcribe_incoming(
            db,
            tenant_id=tenant,
            member_id=uuid.uuid4(),
            audio=_AUDIO,
            mime="audio/ogg",
            origin="channel",
        )
    actions = {e.action for e in await _events(app_session, tenant)}
    assert "channel.audio.allowance_overshoot" in actions


async def test_unknown_origin_is_a_programming_error(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    server = _FakeAudioServer().install(monkeypatch)
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        with pytest.raises(ValueError, match="origin"):
            await transcribe_incoming(
                db,
                tenant_id=tenant,
                member_id=uuid.uuid4(),
                audio=_AUDIO,
                mime="audio/ogg",
                origin="email",  # type: ignore[arg-type]
            )
    assert server.requests == []


# ---------------------------------------------------------------- settlement


async def test_a_settlement_after_midnight_counts_on_the_reservations_day(
    app_session: AppSessionFactory,
) -> None:
    """Reserved at 23:59:59, settled after midnight: the credit is booked at
    the reservation's timestamp, so the new day's use is not lowered (a
    negative row today would be a quota bypass)."""
    import datetime as dt
    from zoneinfo import ZoneInfo

    from oc8.metering.usage import record_usage
    from oc8.modelrouter import speech
    from oc8.triggers.zones import organisation_timezone

    tenant, member = uuid.uuid4(), uuid.uuid4()
    await _limited_tenant(app_session, tenant)
    async with app_session(tenant) as db:
        zone = await organisation_timezone(db, tenant)
        local = dt.datetime.now(tz=dt.UTC).astimezone(ZoneInfo(zone))
        midnight = local.replace(hour=0, minute=0, second=0, microsecond=0)
        reserved_at = (midnight - dt.timedelta(seconds=1)).astimezone(dt.UTC)
        await record_usage(
            db,
            tenant_id=tenant,
            request_id=uuid.uuid4(),
            model="whisper-1",
            provider="openai_compatible",
            tokens_in=0,
            tokens_out=0,
            platform_units=30,
            member_id=member,
            ts=reserved_at,
        )
    await speech._settle(
        tenant_id=tenant,
        provider="openai_compatible",
        model="whisper-1",
        usage=None,
        units=-20,
        reserved_at=reserved_at,
        member_id=member,
        agent_id=None,
        department_id=None,
    )
    async with app_session(tenant) as db:
        today = await speech.used_today(
            db, tenant_id=tenant, member_id=member, capability=speech.SPEECH_TO_TEXT
        )
        rows = await _usage(db, tenant)
    assert today == 0
    assert sorted(r.platform_units for r in rows) == [-20, 30]
    assert {r.ts for r in rows} == {reserved_at}


async def test_only_a_credit_is_back_dated(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A credit lands on its reservation's timestamp; a charge beyond the
    reservation is booked when it is made, never back-dated."""
    duration = {"seconds": 10.0}

    async def fake(self: Any, *_a: Any, **_k: Any) -> Any:
        from oc8.modelrouter.adapters._openai_audio import Transcript

        return Transcript(text=_WORDS, seconds=duration["seconds"], usage=None)

    monkeypatch.setattr(OpenAICompatibleAdapter, "transcribe", fake)
    tenant = uuid.uuid4()
    await _limited_tenant(app_session, tenant)
    for seconds in (10.0, 95.0):
        duration["seconds"] = seconds
        async with app_session(tenant) as db:
            await transcribe_incoming(
                db,
                tenant_id=tenant,
                member_id=uuid.uuid4(),
                audio=ogg_opus(30),
                mime="audio/ogg",
                origin="channel",
            )
    async with app_session(tenant) as db:
        rows = await _usage(db, tenant)
    by_member: dict[uuid.UUID | None, list[m.TokenUsageRecord]] = {}
    for r in rows:
        by_member.setdefault(r.member_id, []).append(r)
    shorter, longer = sorted(by_member.values(), key=lambda rs: sum(r.platform_units for r in rs))
    reservation, credit = sorted(shorter, key=lambda r: r.platform_units, reverse=True)
    assert (reservation.platform_units, credit.platform_units) == (30, -20)
    assert credit.ts == reservation.ts
    reservation, charge = sorted(longer, key=lambda r: r.ts)
    assert (reservation.platform_units, charge.platform_units) == (30, 65)
    assert charge.ts > reservation.ts


async def test_a_credit_leaves_the_token_budgets_and_the_day_correct(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Budgets and provider limits sum tokens, which a settlement only ever
    adds, and books now; the credit lowers platform units alone, on the
    reservation's day, and never below zero."""
    from oc8.metering.budget import current_month_tokens
    from oc8.metering.provider_budget import provider_month_tokens
    from oc8.modelrouter import speech

    _FakeAudioServer(
        transcript={
            "text": _WORDS,
            "duration": 10.0,
            "usage": {"type": "tokens", "input_tokens": 40, "output_tokens": 3},
        }
    ).install(monkeypatch)
    tenant, member = uuid.uuid4(), uuid.uuid4()
    await _limited_tenant(app_session, tenant)
    async with app_session(tenant) as db:
        await transcribe_incoming(
            db,
            tenant_id=tenant,
            member_id=member,
            audio=ogg_opus(30),
            mime="audio/ogg",
            origin="channel",
        )
    async with app_session(tenant) as db:
        rows = await _usage(db, tenant)
        assert await current_month_tokens(db, tenant_id=tenant, department_id=None) == 43
        assert await provider_month_tokens(db, tenant_id=tenant, provider="openai_compatible") == 43
        assert (
            await speech.used_today(
                db, tenant_id=tenant, member_id=member, capability=speech.SPEECH_TO_TEXT
            )
            == 10
        )
    reservation, credit, tokens = sorted(rows, key=lambda r: (r.ts, -r.platform_units))
    assert (reservation.platform_units, credit.platform_units, tokens.platform_units) == (
        30,
        -20,
        0,
    )
    assert credit.ts == reservation.ts and (credit.tokens_in, credit.tokens_out) == (0, 0)
    assert tokens.ts > reservation.ts and (tokens.tokens_in, tokens.tokens_out) == (40, 3)


async def test_a_failed_charge_is_logged_as_an_error_and_the_reservation_stands(
    app_session: AppSessionFactory,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    import logging

    from oc8.metering import usage as usage_mod

    real = usage_mod.record_usage

    async def failing(session: Any, **kwargs: Any) -> None:
        if kwargs.get("ts") is None and kwargs.get("platform_units", 0) > 0:
            raise RuntimeError("database went away")
        await real(session, **kwargs)

    monkeypatch.setattr(usage_mod, "record_usage", failing)
    _FakeAudioServer(transcript={"text": _WORDS, "duration": 95.0}).install(monkeypatch)
    tenant = uuid.uuid4()
    await _limited_tenant(app_session, tenant)
    with caplog.at_level(logging.ERROR, logger="oc8.modelrouter.speech"):
        async with app_session(tenant) as db:
            result = await transcribe_incoming(
                db,
                tenant_id=tenant,
                member_id=uuid.uuid4(),
                audio=ogg_opus(30),
                mime="audio/ogg",
                origin="channel",
            )
    assert result.text == _WORDS
    assert any(
        r.levelno == logging.ERROR and "could not settle" in r.getMessage() for r in caplog.records
    )
    async with app_session(tenant) as db:
        rows = await _usage(db, tenant)
    assert [r.platform_units for r in rows] == [30]

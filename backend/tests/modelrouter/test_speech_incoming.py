"""One transcription seam for every audio source (spec 2026-12-08 voice input).

Chat dictation, a channel's voice message and an uploaded audio file all go
through `transcribe_incoming`: the same admission and daily minutes, a
reservation from the platform's duration or a format-aware size estimate, and
a final charge by the duration Whisper reports. Nothing is refunded. Silence
is refused as `NoSpeech`; each origin writes its own audit event without the
words.
"""

from __future__ import annotations

import struct
import uuid
from typing import Any

import pytest
from sqlalchemy import select

from oc8 import models as m
from oc8.modelrouter.adapters.openai import OpenAIAdapter
from oc8.modelrouter.adapters.openai_compatible import OpenAICompatibleAdapter
from oc8.modelrouter.speech import (
    AUDIO_TYPES,
    MAX_AUDIO_BYTES,
    AudioRefused,
    NoSpeech,
    SpeechAllowanceUsedUp,
    estimate_seconds,
    transcribe_incoming,
)
from tests.conftest import AppSessionFactory
from tests.modelrouter.test_speech import (  # noqa: F401  (the autouse key fixture)
    _AUDIO,
    _FakeAudioServer,
    _kek,
    _limited_tenant,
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


def _wav_header(*, byte_rate: int) -> bytes:
    """A canonical 44-byte RIFF/WAVE header with the given byte rate."""
    fmt = struct.pack("<HHIIHH", 1, 1, byte_rate // 2, byte_rate, 2, 16)
    return (
        b"RIFF"
        + struct.pack("<I", 36)
        + b"WAVE"
        + b"fmt "
        + struct.pack("<I", len(fmt))
        + fmt
        + b"data"
        + struct.pack("<I", 0)
    )


_OGG = b"OggS"
_WEBM = b"\x1aE\xdf\xa3"
_MP3 = b"ID3\x04"
_M4A = b"\0\0\0\x20ftypM4A "
_FLAC = b"fLaC"


def _audio(magic: bytes, size: int) -> bytes:
    return magic + b"\0" * (size - len(magic))


# ---------------------------------------------------------------- estimate


async def test_the_estimate_follows_the_format_the_bytes_prove() -> None:
    # The platform's own duration wins over any size.
    assert estimate_seconds(20 * _MB, "audio/mp4", 180.0) == pytest.approx(180.0)
    # Opus in ogg at 32 kbit/s; webm at the 16 kbit/s the chat records at.
    assert estimate_seconds(4_000 * 30, "audio/ogg", None, header=_OGG) == pytest.approx(30.0)
    assert estimate_seconds(2_000 * 30, "audio/webm", None, header=_WEBM) == pytest.approx(30.0)
    # mp3 / m4a / mp4 at 128 kbit/s.
    assert estimate_seconds(16_000 * 30, "audio/mpeg", None, header=_MP3) == pytest.approx(30.0)
    frame_sync = b"\xff\xfb\x90\x00"
    assert estimate_seconds(16_000 * 30, "audio/mpeg", None, header=frame_sync) == pytest.approx(
        30.0
    )
    for mime in ("audio/mp4", "audio/x-m4a", "audio/m4a"):
        assert estimate_seconds(16_000 * 30, mime, None, header=_M4A) == pytest.approx(30.0), mime
    # flac at 700 kbit/s.
    assert estimate_seconds(87_500 * 30, "audio/flac", None, header=_FLAC) == pytest.approx(30.0)
    # wav by the byte rate its RIFF header states.
    header = _wav_header(byte_rate=32_000)
    assert estimate_seconds(32_000 * 30, "audio/wav", None, header=header) == pytest.approx(30.0)
    assert estimate_seconds(
        64_000 * 30, "audio/x-wav", None, header=_wav_header(byte_rate=64_000)
    ) == pytest.approx(30.0)
    # A missing or useless platform duration falls back to the size.
    assert estimate_seconds(4_000 * 30, "audio/ogg", 0.0, header=_OGG) == pytest.approx(30.0)


async def test_a_declared_type_the_bytes_do_not_match_counts_at_16_kbit() -> None:
    """A client cannot buy a cheaper reservation by declaring a high-bitrate
    type: a WAV declared as audio/mpeg, or bytes with no header at all."""
    wav = _wav_header(byte_rate=32_000)
    assert estimate_seconds(16_000 * 30, "audio/mpeg", None, header=wav) == pytest.approx(240.0)
    assert estimate_seconds(16_000 * 30, "audio/mp4", None, header=b"\0" * 64) == pytest.approx(
        240.0
    )
    assert estimate_seconds(87_500 * 30, "audio/flac", None, header=_OGG) == pytest.approx(
        87_500 * 30 / 2_000
    )
    assert estimate_seconds(2_000 * 30, "audio/x-unknown", None, header=_OGG) == pytest.approx(30.0)


async def test_a_forged_wav_byte_rate_is_not_believed() -> None:
    for bad in (_wav_header(byte_rate=1_000), _wav_header(byte_rate=10**9), b"RIFF", b""):
        assert estimate_seconds(32_000 * 30, "audio/wav", None, header=bad) == pytest.approx(
            32_000 * 30 / 2_000
        ), bad
    # The edges of the range are believed.
    for rate in (2_000, 200_000):
        assert estimate_seconds(
            rate * 30, "audio/wav", None, header=_wav_header(byte_rate=rate)
        ) == pytest.approx(30.0)


# ---------------------------------------------------------------- metering


async def test_meters_by_reported_duration_not_size(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A 20 MB m4a of three minutes, under the default 60 minutes a day:
    admitted, and charged three minutes -- not refused as ~175 minutes (the
    old 16 kbit/s rule), nor charged its ~22-minute size estimate."""
    server = _FakeAudioServer(transcript={"text": _WORDS, "duration": 180.0}).install(monkeypatch)
    tenant, member = uuid.uuid4(), uuid.uuid4()
    await _limited_tenant(app_session, tenant, daily_transcription_minutes=60)
    size = 20 * _MB
    async with app_session(tenant) as db:
        result = await transcribe_incoming(
            db,
            tenant_id=tenant,
            member_id=member,
            audio=_audio(_M4A, size),
            mime="audio/x-m4a",
            origin="attachment",
        )
    assert result.text == _WORDS
    assert result.seconds == pytest.approx(180.0)
    # Reserved at 128 kbit/s, then settled to the reported three minutes.
    assert result.reserved_seconds == -(-size // 16_000)
    assert len(server.requests) == 1
    async with app_session(tenant) as db:
        rows = await _usage(db, tenant)
    assert sum(r.platform_units for r in rows) == 180
    assert {r.member_id for r in rows} == {member}


async def test_a_platform_duration_is_the_reservation(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    _FakeAudioServer(transcript={"text": _WORDS, "duration": 180.0}).install(monkeypatch)
    tenant = uuid.uuid4()
    await _limited_tenant(app_session, tenant, daily_transcription_minutes=60)
    async with app_session(tenant) as db:
        result = await transcribe_incoming(
            db,
            tenant_id=tenant,
            member_id=uuid.uuid4(),
            audio=b"\0" * (20 * _MB),
            mime="audio/ogg",
            origin="channel",
            duration_s=180.0,
        )
    assert result.reserved_seconds == 180
    async with app_session(tenant) as db:
        rows = await _usage(db, tenant)
    assert [r.platform_units for r in rows] == [180]


async def test_without_a_reported_duration_the_charge_is_the_size_at_16_kbit(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No duration from the provider: the reservation is kept when it already
    is the conservative size, and raised to it when the format estimate was
    lower -- a declared format never lowers what is charged."""
    _FakeAudioServer(transcript={"text": _WORDS}).install(monkeypatch)
    tenant = uuid.uuid4()
    await _limited_tenant(app_session, tenant, daily_transcription_minutes=60)
    async with app_session(tenant) as db:
        webm = await transcribe_incoming(
            db,
            tenant_id=tenant,
            member_id=uuid.uuid4(),
            audio=_audio(_WEBM, 2_000 * 30),
            mime="audio/webm",
            origin="chat",
        )
        m4a = await transcribe_incoming(
            db,
            tenant_id=tenant,
            member_id=uuid.uuid4(),
            audio=_audio(_M4A, 16_000 * 30),
            mime="audio/mp4",
            origin="attachment",
        )
    assert (webm.reserved_seconds, m4a.reserved_seconds) == (30, 30)
    async with app_session(tenant) as db:
        rows = await _usage(db, tenant)
    by_member: dict[uuid.UUID | None, int] = {}
    for r in rows:
        by_member[r.member_id] = by_member.get(r.member_id, 0) + r.platform_units
    assert sorted(by_member.values()) == [30, 240]


async def test_without_a_reported_duration_a_platform_duration_is_the_charge(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The platform's duration comes from its server, not the client: when the
    provider reports none, it is the charge, not the size at 16 kbit/s."""
    _FakeAudioServer(transcript={"text": _WORDS}).install(monkeypatch)
    tenant = uuid.uuid4()
    await _limited_tenant(app_session, tenant, daily_transcription_minutes=60)
    async with app_session(tenant) as db:
        await transcribe_incoming(
            db,
            tenant_id=tenant,
            member_id=uuid.uuid4(),
            audio=_audio(_OGG, 4_000 * 30),
            mime="audio/ogg",
            origin="channel",
            duration_s=30.0,
        )
    async with app_session(tenant) as db:
        rows = await _usage(db, tenant)
    assert [r.platform_units for r in rows] == [30]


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
            audio=_audio(_OGG, 4_000 * 30),
            mime="audio/ogg",
            origin="channel",
        )
    async with app_session(tenant) as db:
        rows = await _usage(db, tenant)
    assert sorted(r.platform_units for r in rows) == [30, 66]


async def test_concurrent_settles_stay_consistent(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Four 30-second reservations against a one-minute day, each really 10 s:
    every settlement is booked exactly once, the day ends at the real
    seconds, never below zero, and what was refused never reached Whisper."""
    import asyncio

    server = _FakeAudioServer(transcript={"text": _WORDS, "duration": 10.0}).install(monkeypatch)
    tenant, member = uuid.uuid4(), uuid.uuid4()
    await _limited_tenant(app_session, tenant, daily_transcription_minutes=1)

    async def one() -> str:
        async with app_session(tenant) as db:
            try:
                await transcribe_incoming(
                    db,
                    tenant_id=tenant,
                    member_id=member,
                    audio=_audio(_OGG, 4_000 * 30),
                    mime="audio/ogg",
                    origin="channel",
                )
            except SpeechAllowanceUsedUp:
                return "refused"
            return "ok"

    outcomes = await asyncio.gather(*(one() for _ in range(4)))
    passed = outcomes.count("ok")
    assert passed >= 2
    assert len(server.requests) == passed
    async with app_session(tenant) as db:
        rows = await _usage(db, tenant)
    # One reservation and one credit per transcription, nothing else.
    assert sorted(r.platform_units for r in rows) == [-20] * passed + [30] * passed
    assert sum(r.platform_units for r in rows) == 10 * passed <= 60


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


# ---------------------------------------------------------------- silence


@pytest.mark.parametrize(
    "transcript",
    [
        {"text": "", "duration": 12.0},
        {"text": "   ", "duration": 1.0},
        {"text": "ä", "duration": 5.0},
    ],
)
async def test_silence_is_refused(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch, transcript: dict[str, Any]
) -> None:
    """No words, or a single character from audio longer than three seconds
    (Whisper's hallucination on noise): refused, and the call still counts."""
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
    assert sum(r.platform_units for r in rows) >= 1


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
    }
    assert expected <= AUDIO_TYPES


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


async def test_a_settlement_is_booked_at_its_reservations_timestamp(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    _FakeAudioServer(transcript={"text": _WORDS, "duration": 10.0}).install(monkeypatch)
    tenant = uuid.uuid4()
    await _limited_tenant(app_session, tenant)
    async with app_session(tenant) as db:
        await transcribe_incoming(
            db,
            tenant_id=tenant,
            member_id=uuid.uuid4(),
            audio=_audio(_OGG, 4_000 * 30),
            mime="audio/ogg",
            origin="channel",
        )
    async with app_session(tenant) as db:
        rows = await _usage(db, tenant)
    assert sorted(r.platform_units for r in rows) == [-20, 30]
    assert len({r.ts for r in rows}) == 1


async def test_a_credit_leaves_the_token_budgets_and_the_day_correct(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Budgets and provider limits sum tokens, which a settlement only ever
    adds; the credit lowers platform units alone, and never below zero."""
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
            audio=_audio(_OGG, 4_000 * 30),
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
    assert all(r.tokens_in >= 0 and r.tokens_out >= 0 for r in rows)
    assert sum(r.platform_units for r in rows) == 10

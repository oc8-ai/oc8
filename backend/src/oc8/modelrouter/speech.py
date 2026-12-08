"""Speech models: dictation (speech to text) and reading answers aloud (text to
speech), through the model router (spec 2026-11-27 §5.4, §9).

A model config declares what it is for in `params["capability"]`: absent or
`chat` is a chat model, `speech_to_text` / `text_to_speech` a speech model. A
speech model is never a chat model -- not offered to a chat, never the
Copilot's model, an agent's model or an auto tier -- and only a provider whose
adapter speaks OpenAI's audio endpoints can be one. The tenant picks one of
each in `Organization.settings["speech"]`.

A call goes to exactly the picked model: no fallback to another provider or a
local default, since the person asked for that model to hear or speak. Before
it leaves, the same checks a cloud embedding passes apply (entitlement, strict
BYOK, a key, the provider's monthly limit, the hard budget), and a restricted
text only reaches a local model. Usage rows name the person, the provider the
router resolved (a plugin provider's own name, not its adapter's) and the
model, with the audio seconds (rounded up) or the characters as platform units
-- also when the provider bills tokens, since the per-member daily allowance
counts them. Rows are append-only: a call first reserves its estimate as a
usage row (`_reserve`). Reading aloud is never refunded. Dictation is the one
exception: it is settled to the duration the provider reports (`_settle`), by
appending the difference -- a charge when longer, a credit when shorter -- and
credited back in full when the provider refuses the audio with a 4xx.
Audio is never stored.

Every audio source -- chat dictation, a channel's voice message, an uploaded
audio file -- goes through `transcribe_incoming`. The reservation is the
duration the recording's own header states (`audio_duration`) when it holds
together, else the size at 16 kbit/s, and never less than a duration the
platform reports. The charge is the duration Whisper reports
(`verbose_json`); a provider that reports none is charged the largest of the
size at 16 kbit/s, the header's and the platform's duration, so no claim made
with the audio can lower what is charged. One transcription per member runs
at a time (`TranscriptionInProgress`), so a header claiming too little can
overshoot the day by at most one recording -- charged when Whisper reports
it, and audited (`<origin>.audio.allowance_overshoot`,
`OVERSHOOT_FACTOR`).

Speech costs show 0 until pricing reads platform units, so the budgets that
sum tokens do not see it; what bounds the spend is the per-member daily
allowance (`_reserve`): minutes of dictation and characters read
aloud per member per day on the organisation's clock, set per tenant in the
speech settings (0 switches the feature off for members).
"""

from __future__ import annotations

import asyncio
import contextlib
import datetime as dt
import io
import logging
import math
import re
import secrets
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator, Mapping
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Final, Literal, Protocol
from zoneinfo import ZoneInfo

import httpx
from sqlalchemy import ColumnElement, func, select
from sqlalchemy import text as sql_text
from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m
from oc8.config import get_settings
from oc8.modelrouter.adapters._openai_audio import AUDIO_EXTENSIONS, Transcript
from oc8.modelrouter.audio_duration import plausible_floor_seconds, stated_seconds
from oc8.modelrouter.keys import resolve_model_base_url, resolve_model_key
from oc8.modelrouter.registry import resolve_provider
from oc8.modelrouter.router import ClassificationViolation
from oc8.modelrouter.types import Usage

if TYPE_CHECKING:
    from oc8.auth.principal import Principal

logger = logging.getLogger(__name__)

CAPABILITY_KEY: Final = "capability"
CHAT: Final = "chat"
SPEECH_TO_TEXT: Final = "speech_to_text"
TEXT_TO_SPEECH: Final = "text_to_speech"
#: A decision model (`oc8.decide`): answers typed questions, never chats. Like
#: a speech model it is never a chat, Copilot, agent or auto-tier model.
DECISION: Final = "decision"
CAPABILITIES: Final = (CHAT, SPEECH_TO_TEXT, TEXT_TO_SPEECH, DECISION)
SPEECH_CAPABILITIES: Final = frozenset({SPEECH_TO_TEXT, TEXT_TO_SPEECH})
#: Every capability whose model cannot answer a chat.
NON_CHAT_CAPABILITIES: Final = SPEECH_CAPABILITIES | {DECISION}

#: Where the tenant's two picks live in `Organization.settings`.
SETTINGS_KEY: Final = "speech"
SETTING_FOR: Final = {
    SPEECH_TO_TEXT: "speech_to_text_model_id",
    TEXT_TO_SPEECH: "text_to_speech_model_id",
}

#: OpenAI's `/audio/speech` takes at most 4096 characters per call.
SPEECH_PIECE_CHARS: Final = 4000
#: The most one answer may be read aloud at once (after markdown is stripped).
MAX_SPOKEN_CHARS: Final = 20_000

#: Per member per day, overridable per tenant in `settings["speech"]`.
DAILY_LIMIT_FOR: Final = {
    SPEECH_TO_TEXT: "daily_transcription_minutes",
    TEXT_TO_SPEECH: "daily_read_aloud_characters",
}
DEFAULT_DAILY_LIMIT: Final = {SPEECH_TO_TEXT: 60, TEXT_TO_SPEECH: 200_000}
#: The setting's unit -> the platform units a usage row holds (seconds, characters).
_UNITS_PER: Final = {SPEECH_TO_TEXT: 60, TEXT_TO_SPEECH: 1}

#: 16 kbit/s (the rate the chat records at, recorder.ts
#: `RECORDING_BITS_PER_SECOND`): a recording whose header states no usable
#: duration is reserved at it, and no charge is ever below it. Low, so it
#: counts long.
CONSERVATIVE_BYTES_PER_SECOND: Final = 2_000
#: A reported duration this many times the reservation is audited.
OVERSHOOT_FACTOR: Final = 10

#: The audio types a transcription takes (media type without parameters).
AUDIO_TYPES: Final = frozenset(AUDIO_EXTENSIONS)
#: The most audio one transcription takes: the attachment cap
#: (`oc8.storage.attachments.MAX_ATTACHMENT_BYTES`) and Whisper's own 25 MB.
MAX_AUDIO_BYTES: Final = 25 * 1024 * 1024
#: The lowest plausible bitrate of real speech audio: 6 kbit/s Opus.
LOWEST_BYTES_PER_SECOND: Final = 750
#: The longest duration a provider may report for one call: the largest
#: upload at the lowest plausible bitrate, so no real file reaches it. Above
#: it is capped; not a finite number, ignored.
MAX_REPORTED_SECONDS: Final = MAX_AUDIO_BYTES / LOWEST_BYTES_PER_SECOND
#: Where a transcription comes from; names its audit events
#: (`<origin>.audio.transcribed`).
Origin = Literal["chat", "channel", "attachment"]
ORIGINS: Final = frozenset({"chat", "channel", "attachment"})
#: A transcript shorter than this from audio longer than `_SHORT_CLIP_SECONDS`
#: is Whisper hearing words in noise, not speech.
_MIN_SPEECH_CHARS: Final = 2
_SHORT_CLIP_SECONDS: Final = 3.0


def capability_of(cfg: m.ModelConfig | None) -> str:
    raw = (cfg.params or {}).get(CAPABILITY_KEY) if cfg is not None else None
    return raw if raw in CAPABILITIES else CHAT


def is_speech_model(cfg: m.ModelConfig | None) -> bool:
    return capability_of(cfg) in SPEECH_CAPABILITIES


def is_decision_model(cfg: m.ModelConfig | None) -> bool:
    return capability_of(cfg) == DECISION


def not_a_chat_model(cfg: m.ModelConfig | None) -> bool:
    """A speech or decision model: never a chat, Copilot, agent or auto-tier
    model. ``None`` is not refused here; callers handle a missing model."""
    return capability_of(cfg) in NON_CHAT_CAPABILITIES


def chat_capable() -> ColumnElement[bool]:
    """SQL twin of `not not_a_chat_model(cfg)`, for the queries that list the
    models a chat or the Copilot may run on."""
    return func.coalesce(m.ModelConfig.params[CAPABILITY_KEY].astext, CHAT).notin_(
        tuple(NON_CHAT_CAPABILITIES)
    )


def speaks_openai_audio(adapter: object) -> bool:
    """Whether a provider's adapter can transcribe and speak. A plugin
    provider built on the OpenAI-compatible adapter can; Anthropic, Ollama
    and the ChatGPT subscription cannot."""
    return callable(getattr(adapter, "transcribe", None)) and callable(
        getattr(adapter, "open_speech", None)
    )


class _SpeechAdapter(Protocol):
    async def transcribe(
        self, audio: bytes | io.BytesIO, *, model: str, content_type: str, language: str | None
    ) -> Transcript: ...

    async def open_speech(
        self, text: str, *, model: str, extra: dict[str, Any] | None
    ) -> AsyncIterator[bytes]: ...


class SpeechUnavailable(RuntimeError):
    """The speech model cannot be called right now; the message says why."""


class SpeechNotConfigured(SpeechUnavailable):
    """The tenant has picked no speech model of this kind (or the pick is no
    longer a speech model of that kind)."""


class SpeechAllowanceUsedUp(RuntimeError):
    """The member's daily allowance for this kind of speech is used up (or
    the tenant switched it off for members)."""


class TranscriptionInProgress(SpeechAllowanceUsedUp):
    """The member already has a transcription running; one at a time, so a
    recording that claims less than it holds overshoots the day at most once."""


class NoSpeech(RuntimeError):
    """Whisper heard no words: silence or noise. The call still counts."""


class AudioRefused(ValueError):
    """Not audio a transcription takes: an unknown type, or over
    `MAX_AUDIO_BYTES`. Refused before any reservation or call."""


class NotAChatModel(RuntimeError):
    """A completion was asked of a speech or decision model. Raised by the
    router's fallback layer before any call, whatever path pinned the model."""


def refuse_speech_model(cfg: m.ModelConfig) -> None:
    if not_a_chat_model(cfg):
        raise NotAChatModel(
            f"model {cfg.provider}/{cfg.model} is a {capability_of(cfg).replace('_', '-')} "
            "model and cannot answer a chat"
        )


@dataclass(frozen=True)
class SpeechText:
    text: str
    seconds: float
    provider: str
    model: str
    usage: Usage | None
    #: The seconds reserved for the call (`estimate_seconds`, rounded up).
    reserved_seconds: int = 0

    @property
    def overshoots(self) -> bool:
        """The provider reported far more audio than the upload's size
        suggested: very low-bitrate or mostly silent audio (audited)."""
        return self.seconds > OVERSHOOT_FACTOR * self.reserved_seconds


@dataclass
class SpeechAudio:
    chunks: AsyncIterator[bytes]
    provider: str
    model: str
    characters: int
    media_type: str = "audio/mpeg"
    #: Closes the provider stream that is open, if any. Idempotent; the route
    #: calls it after the response, on an error and on a client disconnect.
    _close: Callable[[], Awaitable[None]] | None = field(default=None, repr=False)

    async def aclose(self) -> None:
        if self._close is not None:
            await self._close()


async def configured_speech_model(
    db: AsyncSession, *, tenant_id: uuid.UUID, capability: str
) -> m.ModelConfig | None:
    """The tenant's pick for `capability`, read live: None when nothing is
    picked, the model is gone, or it no longer has that capability."""
    organization = await db.get(m.Organization, tenant_id)
    picks = (organization.settings or {}).get(SETTINGS_KEY) if organization else None
    raw = picks.get(SETTING_FOR[capability]) if isinstance(picks, dict) else None
    if not raw:
        return None
    try:
        cfg = await db.get(m.ModelConfig, uuid.UUID(str(raw)))
    except ValueError:
        return None
    if cfg is None or cfg.tenant_id != tenant_id or capability_of(cfg) != capability:
        return None
    return cfg


async def _model_for(db: AsyncSession, *, tenant_id: uuid.UUID, capability: str) -> m.ModelConfig:
    cfg = await configured_speech_model(db, tenant_id=tenant_id, capability=capability)
    if cfg is None:
        raise SpeechNotConfigured(f"no {capability.replace('_', '-')} model is configured")
    return cfg


def daily_limit(organization: m.Organization | None, capability: str) -> int:
    """The tenant's per-member daily allowance in the setting's unit
    (minutes / characters); the default when unset."""
    picks = (organization.settings or {}).get(SETTINGS_KEY) if organization else None
    raw = picks.get(DAILY_LIMIT_FOR[capability]) if isinstance(picks, dict) else None
    if isinstance(raw, int) and not isinstance(raw, bool) and raw >= 0:
        return raw
    return DEFAULT_DAILY_LIMIT[capability]


async def used_today(
    db: AsyncSession, *, tenant_id: uuid.UUID, member_id: uuid.UUID, capability: str
) -> int:
    """Platform units (seconds / characters) the member used today on the
    organisation's clock, on the tenant's speech models of `capability`.
    Filters tenant + `ts` first, the shape `ix_token_usage_record_tenant_ts`
    serves."""
    from oc8.triggers.zones import organisation_timezone

    zone = await organisation_timezone(db, tenant_id)
    local = dt.datetime.now(tz=dt.UTC).astimezone(ZoneInfo(zone))
    midnight = local.replace(hour=0, minute=0, second=0, microsecond=0).astimezone(dt.UTC)
    names = select(m.ModelConfig.model).where(
        m.ModelConfig.tenant_id == tenant_id,
        m.ModelConfig.params[CAPABILITY_KEY].astext == capability,
    )
    rec = m.TokenUsageRecord
    total = await db.scalar(
        select(func.coalesce(func.sum(rec.platform_units), 0)).where(
            rec.tenant_id == tenant_id,
            rec.ts >= midnight,
            rec.member_id == member_id,
            rec.model.in_(names.scalar_subquery()),
        )
    )
    return int(total or 0)


def _lock_key(tenant_id: uuid.UUID, member_id: uuid.UUID, capability: str) -> str:
    """The advisory-lock key for one member's allowance of one kind, hashed in
    SQL with `hashtextextended(key, 0)` like the repo's other locks."""
    return f"speech:{tenant_id}:{member_id}:{capability}"


async def _reserve(
    *,
    tenant_id: uuid.UUID,
    member_id: uuid.UUID | None,
    capability: str,
    limit: int,
    units: int,
    provider: str,
    model: str,
    agent_id: uuid.UUID | None,
    department_id: uuid.UUID | None,
) -> dt.datetime:
    """Reserve `units` of the member's day BEFORE the provider is called;
    returns the reservation row's timestamp, which its settlement reuses.

    One short transaction of its own: a per-member advisory lock, today's use
    (every earlier reservation included), the refusal (`SpeechAllowanceUsedUp`)
    when `used + units` passes `limit`, and the reservation itself -- the usage
    row, since usage rows are append-only (migration 0001). Committing releases
    the lock, so neither the lock nor a transaction spans the provider call,
    and a parallel request sees this reservation. A failed call keeps its
    reservation; reading aloud is never refunded. The one exception is
    dictation, settled to the provider's reported duration (`_settle`), or
    credited back in full when the provider refuses the audio (a 4xx). A
    call made for nobody has no member allowance; its usage row is still
    written."""
    from oc8.db.session import tenant_session
    from oc8.metering.usage import record_usage

    what = "dictation" if capability == SPEECH_TO_TEXT else "reading aloud"
    unit = "seconds" if capability == SPEECH_TO_TEXT else "characters"
    async with tenant_session(tenant_id) as own:
        if member_id is not None:
            if limit == 0:
                raise SpeechAllowanceUsedUp(
                    f"{what} is switched off for members of this organization"
                )
            await own.execute(
                select(
                    func.pg_advisory_xact_lock(
                        func.hashtextextended(_lock_key(tenant_id, member_id, capability), 0)
                    )
                )
            )
            used = await used_today(
                own, tenant_id=tenant_id, member_id=member_id, capability=capability
            )
            if used >= limit:
                raise SpeechAllowanceUsedUp(
                    f"today's allowance for {what} is used up; it renews at midnight"
                )
            if used + units > limit:
                raise SpeechAllowanceUsedUp(
                    f"this would pass today's allowance for {what}: "
                    f"{limit - used} of {limit} {unit} are left"
                )
        reserved_at: dt.datetime = (await own.execute(select(func.now()))).scalar_one()
        await record_usage(
            own,
            tenant_id=tenant_id,
            request_id=uuid.uuid4(),
            model=model,
            provider=provider,
            tokens_in=0,
            tokens_out=0,
            platform_units=units,
            agent_id=agent_id,
            department_id=department_id,
            member_id=member_id,
            ts=reserved_at,
        )
    return reserved_at


async def _limit(db: AsyncSession, *, tenant_id: uuid.UUID, capability: str) -> int:
    """The member allowance in platform units (seconds / characters)."""
    organization = await db.get(m.Organization, tenant_id)
    return daily_limit(organization, capability) * _UNITS_PER[capability]


async def _admit(
    db: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    cfg: m.ModelConfig,
    department_id: uuid.UUID | None,
) -> tuple[str, _SpeechAdapter]:
    """Every check a cloud embedding passes before content leaves, then the
    model's own adapter. Returns (resolved provider, adapter)."""
    from oc8.metering.budget import check_budget
    from oc8.metering.provider_budget import check_provider_budget

    settings = get_settings()
    label = f"{cfg.provider}/{cfg.model}"
    entry = await resolve_provider(db, tenant_id=tenant_id, name=cfg.provider)
    if entry is None:
        raise SpeechUnavailable(f"speech model {label!r}: provider is not enabled for this tenant")
    canonical = entry.canonical
    api_key = await resolve_model_key(
        db, tenant_id=tenant_id, provider=canonical, credential_id=cfg.credential_id
    )
    # The platform's own server (`platform_hosted`) needs no tenant key.
    if settings.require_tenant_model_key and not api_key and not entry.platform_hosted:
        raise SpeechUnavailable(
            f"speech model {label!r} requires a per-tenant API key "
            f"(credential type '{canonical}_api_key'); none is configured"
        )
    if not entry.available(settings, api_key):
        raise SpeechUnavailable(f"speech model {label!r} has no API key configured")
    if (await check_provider_budget(db, tenant_id=tenant_id, provider=canonical)).exhausted:
        raise SpeechUnavailable(f"speech model {label!r}: the provider's monthly limit is used up")
    if (await check_budget(db, tenant_id=tenant_id, department_id=department_id)).hard_exceeded:
        raise SpeechUnavailable(f"speech model {label!r}: the hard token budget is exceeded")
    base_url = (cfg.params or {}).get("base_url") or await resolve_model_base_url(
        db, tenant_id=tenant_id, provider=canonical, credential_id=cfg.credential_id
    )
    adapter = entry.factory(settings, base_url, api_key)
    if not speaks_openai_audio(adapter):
        raise SpeechUnavailable(f"speech model {label!r}: the provider has no audio endpoints")
    return canonical, adapter  # type: ignore[return-value]


async def _settle(
    *,
    tenant_id: uuid.UUID,
    provider: str,
    model: str,
    usage: Usage | None,
    units: int,
    reserved_at: dt.datetime,
    member_id: uuid.UUID | None,
    agent_id: uuid.UUID | None,
    department_id: uuid.UUID | None,
) -> None:
    """Settle a dictation's reservation to what it really took (`units`: the
    charged seconds minus the reserved ones).

    A credit (negative units, a recording shorter than its estimate) is booked
    at the reservation's timestamp, so it counts on the reservation's day: a
    call reserved before midnight and settled after it cannot lower the next
    day's use, and since the charge is at least 1 second a credit never
    exceeds its own reservation, so no day goes negative. A positive charge
    and the provider's tokens are booked now, never back-dated into a day or
    month already closed; a credit with tokens is therefore two rows.

    Committed on a session of its own under the same per-member lock as
    `_reserve`, so it is ordered with every reservation and stands even when
    the caller's transaction is rolled back. A failed write never fails the
    person's dictation, but is logged as an error: the reservation stands,
    the rest of the charge is lost."""
    from oc8.db.session import tenant_session
    from oc8.metering.usage import record_usage

    rows: list[tuple[int, Usage | None, dt.datetime | None]] = []
    if units < 0:
        rows.append((units, None, reserved_at))
        if usage is not None:
            rows.append((0, usage, None))
    elif units > 0 or usage is not None:
        rows.append((units, usage, None))
    if not rows:
        return
    try:
        async with tenant_session(tenant_id) as own:
            if member_id is not None:
                await own.execute(
                    select(
                        func.pg_advisory_xact_lock(
                            func.hashtextextended(
                                _lock_key(tenant_id, member_id, SPEECH_TO_TEXT), 0
                            )
                        )
                    )
                )
            for row_units, row_usage, ts in rows:
                await record_usage(
                    own,
                    tenant_id=tenant_id,
                    request_id=uuid.uuid4(),
                    model=model,
                    provider=provider,
                    tokens_in=row_usage.tokens_in if row_usage else 0,
                    tokens_out=row_usage.tokens_out if row_usage else 0,
                    # Always: the daily allowance counts these, tokens or not.
                    platform_units=row_units,
                    agent_id=agent_id,
                    department_id=department_id,
                    member_id=member_id,
                    ts=ts,
                )
    except Exception:
        logger.error(
            "could not settle speech usage for provider %s model %s "
            "(%s seconds against the reservation, tokens: %s); the reservation stands",
            provider,
            model,
            units,
            "yes" if usage is not None else "no",
            exc_info=True,
        )


def _size(audio: bytes | io.BytesIO) -> int:
    return len(audio) if isinstance(audio, bytes) else audio.getbuffer().nbytes


def _media_type(mime: str) -> str:
    """`Audio/OGG; codecs=opus` -> `audio/ogg`."""
    return mime.split(";", 1)[0].strip().lower()


def conservative_seconds(size: int) -> int:
    """The size at 16 kbit/s, rounded up (at least 1): the floor of every
    charge when the provider reports no duration."""
    return max(1, math.ceil(size / CONSERVATIVE_BYTES_PER_SECOND))


def _valid_seconds(value: float | None) -> float | None:
    """A duration worth believing: finite and positive, capped at
    `MAX_REPORTED_SECONDS`; None otherwise."""
    if value is None or not math.isfinite(value) or value <= 0:
        return None
    return min(float(value), MAX_REPORTED_SECONDS)


def estimate_seconds(
    size: int, mime: str, duration_s: float | None, *, data: bytes | memoryview | None = None
) -> float:
    """How long a recording is before Whisper says, for the reservation: the
    duration its header states when that holds together
    (`audio_duration.stated_seconds`), but never less than its size at the
    format's highest plausible bitrate (`plausible_floor_seconds`); else the
    size at 16 kbit/s -- and never less than a duration the platform reports
    (which the sender may set)."""
    kind = _media_type(mime)
    stated = stated_seconds(kind, data) if data is not None else None
    if stated is not None and data is not None:
        floor = plausible_floor_seconds(kind, size, data)
        base = max(stated, floor) if floor is not None else stated
    else:
        base = size / CONSERVATIVE_BYTES_PER_SECOND
    platform = _valid_seconds(duration_s)
    return max(base, platform) if platform is not None else base


def unreported_charge(
    size: int, mime: str, duration_s: float | None, *, data: bytes | memoryview | None = None
) -> int:
    """The charge when the provider reports no duration: the largest of the
    size at 16 kbit/s, the header's and the platform's duration, so nothing
    claimed with the audio can lower it."""
    stated = stated_seconds(_media_type(mime), data) if data is not None else None
    claims = [math.ceil(c) for c in (stated, _valid_seconds(duration_s)) if c is not None]
    return max([conservative_seconds(size), *claims])


@contextlib.contextmanager
def _view(audio: bytes | io.BytesIO) -> Iterator[bytes | memoryview]:
    """The audio's bytes without a copy; a BytesIO's view is released after."""
    if isinstance(audio, bytes):
        yield audio
        return
    with audio.getbuffer() as view:
        yield view


#: How long a member's transcription slot lives at most: the provider's read
#: timeout (300 s) plus the reservation and settlement. A crashed worker
#: never locks the member out for longer.
INFLIGHT_TTL_S: Final = 330
_INFLIGHT_PREFIX: Final = "speech:inflight"
#: The hard limit on one provider call, the format retry included: well
#: inside the slot's TTL, so the slot never expires while a call runs.
PROVIDER_DEADLINE_S: Final = INFLIGHT_TTL_S - 30
#: A hung Redis refuses the transcription instead of stalling it.
_REDIS_TIMEOUT_S: Final = 5.0
#: Deletes the key only if it still holds this call's token, so a call that
#: outlived its TTL never frees a slot another call has since taken.
_RELEASE: Final = (
    "if redis.call('get', KEYS[1]) == ARGV[1] then return redis.call('del', KEYS[1]) end return 0"
)


def inflight_key(tenant_id: uuid.UUID, member_id: uuid.UUID) -> str:
    return f"{_INFLIGHT_PREFIX}:{tenant_id}:{member_id}"


@contextlib.asynccontextmanager
async def _one_at_a_time(tenant_id: uuid.UUID, member_id: uuid.UUID | None) -> AsyncIterator[None]:
    """Hold the member's transcription slot for the reservation, the call and
    the settlement: a Redis key set with NX and a TTL (`INFLIGHT_TTL_S`), so
    no database connection is held while the provider works, and released by
    compare-and-delete on this call's token. A second request meanwhile is
    refused (`TranscriptionInProgress`); a slot left by a crash expires. When
    Redis cannot be reached the transcription is refused, not run unguarded."""
    if member_id is None:
        yield
        return
    import redis.asyncio as redis
    from redis.exceptions import RedisError

    key = inflight_key(tenant_id, member_id)
    token = secrets.token_hex(16)
    client = redis.from_url(
        get_settings().redis_url,
        decode_responses=True,
        socket_timeout=_REDIS_TIMEOUT_S,
        socket_connect_timeout=_REDIS_TIMEOUT_S,
    )
    try:
        try:
            got = await client.set(key, token, nx=True, ex=INFLIGHT_TTL_S)
        except RedisError as exc:
            raise SpeechUnavailable("transcription is not available right now") from exc
        if not got:
            raise TranscriptionInProgress(
                "a transcription is already running for you; try again when it is done"
            )
        try:
            yield
        finally:
            try:
                await client.eval(_RELEASE, 1, key, token)
            except RedisError:
                # The TTL frees the slot.
                logger.warning("could not release the transcription slot %s", key)
    finally:
        await client.aclose()


async def transcribe(
    db: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    audio: bytes | io.BytesIO,
    content_type: str,
    language: str | None,
    member_id: uuid.UUID | None = None,
    agent_id: uuid.UUID | None = None,
    department_id: uuid.UUID | None = None,
    duration_s: float | None = None,
    release_db: bool = False,
) -> SpeechText:
    """The person's own words, as text. Dictation is like typing, so it is
    allowed whatever the chat holds; only the text comes back. Callers go
    through `transcribe_incoming`, which also refuses what is not audio,
    audits and refuses silence.

    Reserved before the call: `estimate_seconds` (the header's stated
    duration, else the size at 16 kbit/s; never below the platform's). Settled
    after it to the charge: the duration the provider reports (finite, capped
    at `MAX_REPORTED_SECONDS`), rounded up; without one, `unreported_charge`.
    One call per member at a time (`TranscriptionInProgress`).

    `release_db`: `db` holds nothing but these reads (a background job's own
    session), so its transaction is committed before the call -- no
    connection is held while the provider works -- and its tenant is bound
    again afterwards, for the caller's audit."""
    cfg = await _model_for(db, tenant_id=tenant_id, capability=SPEECH_TO_TEXT)
    provider, adapter = await _admit(db, tenant_id=tenant_id, cfg=cfg, department_id=department_id)
    size = _size(audio)
    with _view(audio) as data:
        estimate = estimate_seconds(size, content_type, duration_s, data=data)
        fallback = unreported_charge(size, content_type, duration_s, data=data)
    reserved = max(1, math.ceil(estimate))
    limit = await _limit(db, tenant_id=tenant_id, capability=SPEECH_TO_TEXT)
    if release_db:
        await db.commit()
    try:
        result, reported = await _call(
            tenant_id=tenant_id,
            member_id=member_id,
            agent_id=agent_id,
            department_id=department_id,
            provider=provider,
            adapter=adapter,
            model=cfg.model,
            audio=audio,
            content_type=content_type,
            language=language,
            limit=limit,
            reserved=reserved,
            fallback=fallback,
        )
    finally:
        if release_db:
            await db.execute(
                sql_text("SELECT set_config('app.tenant_id', :tid, true)"), {"tid": str(tenant_id)}
            )
    return SpeechText(
        text=result.text,
        seconds=reported,
        provider=provider,
        model=cfg.model,
        usage=result.usage,
        reserved_seconds=reserved,
    )


async def _call(
    *,
    tenant_id: uuid.UUID,
    member_id: uuid.UUID | None,
    agent_id: uuid.UUID | None,
    department_id: uuid.UUID | None,
    provider: str,
    adapter: _SpeechAdapter,
    model: str,
    audio: bytes | io.BytesIO,
    content_type: str,
    language: str | None,
    limit: int,
    reserved: int,
    fallback: int,
) -> tuple[Transcript, float]:
    """The member's slot, the reservation, the provider call and the
    settlement; returns the transcript and its valid reported seconds. Uses
    sessions of its own only."""
    async with _one_at_a_time(tenant_id, member_id):
        reserved_at = await _reserve(
            tenant_id=tenant_id,
            member_id=member_id,
            capability=SPEECH_TO_TEXT,
            limit=limit,
            units=reserved,
            provider=provider,
            model=model,
            agent_id=agent_id,
            department_id=department_id,
        )
        # A timeout, a cancellation or a 5xx keeps the reservation as the
        # charge: the provider may have done the work, so nothing is settled
        # or refunded. A 4xx is the provider refusing the audio (a format it
        # does not take): no work was done, so the reservation is credited
        # back in full, at its own timestamp like any credit.
        try:
            async with asyncio.timeout(PROVIDER_DEADLINE_S):
                result = await adapter.transcribe(
                    audio, model=model, content_type=content_type, language=language
                )
        except TimeoutError as exc:
            raise httpx.ReadTimeout(
                f"the speech provider took longer than {PROVIDER_DEADLINE_S} seconds"
            ) from exc
        except httpx.HTTPStatusError as exc:
            if 400 <= exc.response.status_code < 500:
                await _settle(
                    tenant_id=tenant_id,
                    provider=provider,
                    model=model,
                    usage=None,
                    units=-reserved,
                    reserved_at=reserved_at,
                    member_id=member_id,
                    agent_id=agent_id,
                    department_id=department_id,
                )
            raise
        reported = _valid_seconds(result.seconds) or 0.0
        charged = max(1, math.ceil(reported)) if reported else fallback
        await _settle(
            tenant_id=tenant_id,
            provider=provider,
            model=model,
            usage=result.usage,
            units=charged - reserved,
            reserved_at=reserved_at,
            member_id=member_id,
            agent_id=agent_id,
            department_id=department_id,
        )
    return result, reported


def _is_silence(result: SpeechText) -> bool:
    words = result.text.strip()
    length = result.seconds or float(result.reserved_seconds)
    return not words or (len(words) < _MIN_SPEECH_CHARS and length > _SHORT_CLIP_SECONDS)


async def transcribe_incoming(
    db: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    member_id: uuid.UUID | None,
    audio: bytes | io.BytesIO,
    mime: str,
    origin: Origin,
    duration_s: float | None = None,
    agent_id: uuid.UUID | None = None,
    department_id: uuid.UUID | None = None,
    language: str | None = None,
    audit_resource: Mapping[str, Any] | None = None,
    principal: Principal | None = None,
    release_db: bool = False,
) -> SpeechText:
    """The one way audio becomes text, whatever it came from: chat dictation,
    a channel's voice message, an uploaded audio file. Core knows only the
    bytes, their type, who and where from.

    Refuses what is not audio or is over `MAX_AUDIO_BYTES` (`AudioRefused`)
    before anything is reserved; then `transcribe` (admission, the member's
    daily minutes, the reservation, the call, the charge beyond it). Stages
    `<origin>.audio.transcribed` -- duration, model and size, never the words
    -- on `db`, plus `<origin>.audio.allowance_overshoot` when the reported
    duration is far above the reservation; the caller commits. A transcript
    with no words (`NoSpeech`) is audited and charged too; the caller should
    still commit `db` for its event. `audit_resource` adds the caller's own
    keys (a chat session, a channel) to both events. `release_db` as for
    `transcribe`."""
    if origin not in ORIGINS:
        raise ValueError(f"unknown transcription origin {origin!r}")
    content_type = _media_type(mime)
    if content_type not in AUDIO_TYPES:
        raise AudioRefused(f"expected audio ({', '.join(sorted(AUDIO_TYPES))})")
    size = _size(audio)
    if size > MAX_AUDIO_BYTES:
        raise AudioRefused(f"audio may be at most {MAX_AUDIO_BYTES // (1024 * 1024)} MB")
    if isinstance(audio, io.BytesIO):
        audio.seek(0)
    result = await transcribe(
        db,
        tenant_id=tenant_id,
        audio=audio,
        content_type=content_type,
        language=language,
        member_id=member_id,
        agent_id=agent_id,
        department_id=department_id,
        duration_s=duration_s,
        release_db=release_db,
    )
    silence = _is_silence(result)
    from oc8.audit import append_event

    common: dict[str, Any] = {
        **(audit_resource or {}),
        # Names the subject, so the audit read treats a personal agent's
        # event as personal (PR #187).
        "agent_id": str(agent_id) if agent_id else None,
        "department_id": str(department_id) if department_id else None,
        "model": result.model,
    }
    actor_type = "operator" if member_id is not None else "system"
    await append_event(
        db,
        tenant_id=tenant_id,
        actor_type=actor_type,
        actor_id=member_id,
        category=origin,
        action=f"{origin}.audio.transcribed",
        resource={
            **common,
            "provider": result.provider,
            "seconds": result.seconds,
            "reserved_seconds": result.reserved_seconds,
            "bytes": size,
            "no_speech": silence,
        },
        principal=principal,
    )
    if result.overshoots:
        # Very low-bitrate or mostly silent audio held far more time than it
        # reserved. Charged (the reported seconds beyond the reservation), and
        # shown to an admin.
        await append_event(
            db,
            tenant_id=tenant_id,
            actor_type=actor_type,
            actor_id=member_id,
            category=origin,
            action=f"{origin}.audio.allowance_overshoot",
            resource={
                **common,
                "reserved_seconds": result.reserved_seconds,
                "reported_seconds": result.seconds,
            },
            principal=principal,
        )
    if silence:
        raise NoSpeech("no speech was recognised")
    return result


_SENTENCE_END = re.compile(r"(?<=[.!?;:])\s+|\n+")


def split_for_speech(text: str, *, limit: int = SPEECH_PIECE_CHARS) -> list[str]:
    """`text` in pieces of at most `limit` characters, cut after a sentence
    where one fits, else at a space, else hard."""
    text = text.strip()
    if len(text) <= limit:
        return [text] if text else []
    pieces: list[str] = []
    current = ""
    for sentence in _SENTENCE_END.split(text):
        sentence = sentence.strip()
        while len(sentence) > limit:
            cut = sentence.rfind(" ", 0, limit)
            cut = cut if cut > 0 else limit
            if current:
                pieces.append(current)
                current = ""
            pieces.append(sentence[:cut].strip())
            sentence = sentence[cut:].strip()
        if not sentence:
            continue
        if current and len(current) + 1 + len(sentence) > limit:
            pieces.append(current)
            current = sentence
        else:
            current = f"{current} {sentence}" if current else sentence
    if current:
        pieces.append(current)
    return pieces


async def _aclose(stream: AsyncIterator[bytes]) -> None:
    close = getattr(stream, "aclose", None)
    if close is not None:
        await close()


async def synthesize(
    db: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    text: str,
    restricted: bool = False,
    member_id: uuid.UUID | None = None,
    agent_id: uuid.UUID | None = None,
    department_id: uuid.UUID | None = None,
    on_error: Callable[[Exception], Awaitable[None]] | None = None,
) -> SpeechAudio:
    """`text` read aloud, as an MP3 stream. A restricted text only reaches a
    local model (the chat's `ClassificationViolation`, raised before any call).

    Its characters are reserved from the member's day before the first call
    and are its usage: rows are append-only, so stopping early refunds
    nothing. The first piece is requested here, so a refusal raises while the
    caller can still answer with an error; the rest follow as the stream is
    read. A later piece that fails ends the stream cleanly (the audio so far
    stays playable) and is handed to `on_error`."""
    cfg = await _model_for(db, tenant_id=tenant_id, capability=TEXT_TO_SPEECH)
    if restricted and cfg.locality != "local":
        raise ClassificationViolation(
            "this answer is restricted and may only be read aloud by a local speech model"
        )
    pieces = split_for_speech(text)
    if not pieces:
        raise ValueError("there is no text to read aloud")
    characters = sum(len(p) for p in pieces)
    provider, adapter = await _admit(db, tenant_id=tenant_id, cfg=cfg, department_id=department_id)
    await _reserve(
        tenant_id=tenant_id,
        member_id=member_id,
        capability=TEXT_TO_SPEECH,
        limit=await _limit(db, tenant_id=tenant_id, capability=TEXT_TO_SPEECH),
        units=characters,
        provider=provider,
        model=cfg.model,
        agent_id=agent_id,
        department_id=department_id,
    )
    extra = (cfg.params or {}).get("extra")
    extra = extra if isinstance(extra, dict) else None
    first = await adapter.open_speech(pieces[0], model=cfg.model, extra=extra)
    open_streams: list[AsyncIterator[bytes]] = [first]

    async def close() -> None:
        while open_streams:
            await _aclose(open_streams.pop())

    async def chunks() -> AsyncIterator[bytes]:
        try:
            async for chunk in first:
                yield chunk
            await close()
            for piece in pieces[1:]:
                stream = await adapter.open_speech(piece, model=cfg.model, extra=extra)
                open_streams.append(stream)
                async for chunk in stream:
                    yield chunk
                await close()
        except Exception as exc:
            logger.warning(
                "reading aloud with %s/%s stopped: %s", provider, cfg.model, type(exc).__name__
            )
            if on_error is not None:
                await on_error(exc)
        finally:
            await close()

    return SpeechAudio(
        chunks=chunks(),
        provider=provider,
        model=cfg.model,
        characters=characters,
        _close=close,
    )


# Markdown as a listener should hear it. Line by line and character by
# character on purpose: no regex here may backtrack on an answer's text.

_FENCES: Final = ("```", "~~~")
_RULE_CHARS: Final = frozenset("|-: \t")


def _without_links(line: str) -> str:
    """`[text](url)` and `![alt](url)` as their text, in one pass: every
    search starts where the last one ended, and a missing `]` or `)` ends
    the search for the line."""
    out: list[str] = []
    i, n = 0, len(line)
    while i < n:
        start = line.find("[", i)
        if start == -1:
            out.append(line[i:])
            break
        bang = start > i and line[start - 1] == "!"
        out.append(line[i : start - 1 if bang else start])
        close = line.find("]", start + 1)
        if close == -1:
            out.append(line[start:])
            break
        if close + 1 < n and line[close + 1] == "(":
            end = line.find(")", close + 2)
            if end == -1:
                out.append(line[start:])
                break
            out.append(line[start + 1 : close])
            i = end + 1
        else:
            out.append(line[start : close + 1])
            i = close + 1
    return "".join(out)


def _without_markers(line: str) -> str:
    """`*` and backticks dropped; `_` dropped where it opens or closes a word
    (`_kursiv_`), kept inside one (`snake_case`)."""
    out: list[str] = []
    n = len(line)
    for i, c in enumerate(line):
        if c in "*`":
            continue
        if c == "_":
            before = line[i - 1] if i > 0 else " "
            after = line[i + 1] if i + 1 < n else " "
            if not (before.isalnum() and after.isalnum()):
                continue
        out.append(c)
    return "".join(out)


def _without_line_marker(line: str) -> str:
    """A quote's `>`s, then a heading's `#`s, then a list bullet."""
    k, n = 0, len(line)
    if k < n and line[k] == ">":
        while k < n and line[k] in "> \t":
            k += 1
    hashes = k
    while hashes < n and line[hashes] == "#":
        hashes += 1
    if 1 <= hashes - k <= 6 and hashes < n and line[hashes] in " \t":
        k = hashes + 1
    if line[k : k + 2] in ("- ", "* ", "+ "):
        k += 2
    return line[k:].strip()


def speakable(text: str) -> str:
    """Markdown as the words a listener should hear: fenced code dropped,
    table rows as their cells (rule lines dropped), links and images as their
    text, and the `#`, `*`, `_`, `>`, backtick and list markers gone.
    Linear in the text's length."""
    lines: list[str] = []
    fence: str | None = None
    for raw in text.splitlines():
        stripped = raw.strip()
        if fence is not None:
            if stripped.startswith(fence):
                fence = None
            continue
        if stripped.startswith(_FENCES):
            fence = stripped[:3]
            continue
        if stripped and "-" in stripped and set(stripped) <= _RULE_CHARS:
            continue
        if stripped.startswith("|") and stripped.count("|") >= 2:
            cells = (_without_markers(_without_links(c)).strip() for c in stripped.split("|"))
            line = ", ".join(c for c in cells if c)
        else:
            line = _without_markers(_without_links(_without_line_marker(stripped)))
        if line or (lines and lines[-1]):
            lines.append(line)
    return "\n".join(lines).strip()

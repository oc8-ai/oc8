"""Pushed event sources: an outside system that cannot be polled calls a
capa's webhook, and core starts the agents that listen on the login the call
was signed for -- the same way a polled event does (`oc8.events.sources`).

A capa declares the event in its manifest (`[[plugin.triggers]]` with
`webhook = true`) and contributes a source for it from its `event_sources`
entry point with `contrib.add_webhook_source(event_type, verify, parse,
credential_type=...)`. Core code and tests can register one directly with
`register_webhook_source`. A trigger on the event is saved exactly like a
polled one (`oc8.triggers.service`): it listens on the credential the agent is
fixed to for the capa's tools.

The outside system calls `POST /api/v1/events/{capa}/webhook/{tenant_id}`
(`oc8.api.v1.events`). No oc8 token protects it; everything rests on the
capa's own check:

* the body is capped (`MAX_BODY_BYTES`), and each sender address is held to
  `UNVERIFIED_RATE_PER_MINUTE` calls to one organisation's path before
  anything is read from the database (`within_sender_rate`);
* an unknown organisation, one that may not run, and a capa it has not
  installed and enabled all answer the same 404 (`WebhookNotFound`);
* the capa's `verify(headers, body, credential)` is tried with each of the
  organisation's credentials of the source's type, and the first that
  verifies is the login the call is for. None verifying, or a verifier that
  raises or hangs, is a 401 (`WebhookUnverified`) and nothing is parsed;
* only a verified call counts against the organisation's budget,
  `RATE_PER_MINUTE` per login it verified with (`within_login_rate`): a
  forger who knows the path can exhaust its own address's allowance, never
  the budget of the system that really signs;
* a verified call is answered at once; its events are parsed and fired after
  the answer (`deliver`).

Firing: each event is claimed for 24 hours by `(tenant, capa, login, event
type, delivery id)` in Redis, so a sender's retry starts nothing; each agent
listening on the login gets at most one run per event, from the first of its
triggers (oldest first) that is ready -- its login is still the agent's fixed
one, its owner's confirmation holds, its settings fit (`sources._ready`) --
and whose settings `match` the event. The run's idempotency key makes that
hold even when the claim is lost (Redis restarted). Core never reads an
event's payload: it is stored on the run, and its summary goes into the task
inside the block that marks it as data from outside
(`oc8.triggers.scheduler.fire_trigger`), as for a polled event.

Process-wide registration, tenant-scoped use, the same split as
`oc8.capas.contributions`: a source is only ever used for a tenant that has
its capa enabled and whose manifest declares the event as a webhook.
"""

from __future__ import annotations

import hashlib
import inspect
import logging
import uuid
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, Final

import redis.asyncio as redis
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert

from oc8 import models as m
from oc8.config import get_settings
from oc8.db.session import tenant_session
from oc8.events.sources import (
    MAX_EVENTS_PER_TICK,
    LoginTarget,
    Match,
    Merge,
    PolledEvent,
    PolledEventSpec,
)
from oc8.tenants.activity import TenantInactive

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

logger = logging.getLogger(__name__)

#: The largest body a webhook call may carry; larger is refused with 413.
MAX_BODY_BYTES: Final = 256 * 1024
#: Verified calls one login of an organisation may take per minute; more are
#: refused with 429. Read at call time, so a test can lower it.
RATE_PER_MINUTE: int = 600
#: Calls, verified or not, one sender address may make to one organisation's
#: webhook path per minute, checked before verifying; more are refused with
#: 429. Read at call time, so a test can lower it.
UNVERIFIED_RATE_PER_MINUTE: int = 300
#: How long a delivered event's id is remembered, so a retry starts nothing.
DEDUPE_SECONDS: Final = 24 * 3600
#: Seconds a capa's verify or parse may take before it counts as failed.
CALL_TIMEOUT_SECONDS: float = 10.0
#: The `interval` handed to `sources._ready`: where it would schedule the
#: next poll after a pending confirmation. A pushed event is never polled, so
#: for it that only means "not this one"; the poll tick parks such a trigger
#: just as long (`sources._PUSHED_RECHECK_SECONDS`).
_RECHECK_SECONDS: Final = 86400.0

_RATE_PREFIX: Final = "oc8:events:webhook:rate:"
_SEEN_PREFIX: Final = "oc8:events:webhook:seen:"


#: `(headers, body, credential) -> bool`, sync or async: whether the call was
#: signed for the login whose fields (secrets resolved) are `credential`.
Verify = Callable[[Mapping[str, str], bytes, dict[str, str]], "bool | Awaitable[bool]"]
#: `(body, credential) -> [PolledEvent]`, sync or async: the events of a
#: verified body.
Parse = Callable[[bytes, dict[str, str]], "list[PolledEvent] | Awaitable[list[PolledEvent]]"]


@dataclass(frozen=True)
class WebhookSource:
    verify: Verify
    parse: Parse
    #: The credential type a call is verified with, and a trigger listens on.
    credential_type: str
    #: As `RegisteredPoller`: with `match`, each event goes to the first of an
    #: agent's triggers whose settings want it. `merge` is never called for a
    #: pushed event; it is kept so a source and a poller declare alike.
    merge: Merge | None = None
    match: Match | None = None
    #: `(config) -> str | None`: why a trigger's settings are refused as a
    #: whole, asked when a trigger is saved (`triggers.service`).
    check: Callable[[dict[str, Any]], str | None] | None = None

    @property
    def shared(self) -> bool:
        return self.merge is not None and self.match is not None


class WebhookNotFound(Exception):
    """No such organisation, or it may not run, or the capa is not enabled
    there, or it serves no webhook event: all alike from outside."""


class WebhookUnverified(Exception):
    """No login of the organisation verified the call."""


_SOURCES: dict[tuple[str, str], WebhookSource] = {}


def register_webhook_source(
    source: str,
    event_type: str,
    verify: Verify,
    parse: Parse,
    *,
    credential_type: str,
    merge: Merge | None = None,
    match: Match | None = None,
    check: Callable[[dict[str, Any]], str | None] | None = None,
) -> None:
    if not source or not event_type:
        raise ValueError("a webhook source needs a source and an event type")
    if not credential_type:
        raise ValueError("a webhook source needs the credential type it verifies with")
    if (merge is None) != (match is None):
        raise ValueError("a webhook source that matches settings needs both merge and match")
    _SOURCES[(source, event_type)] = WebhookSource(
        verify, parse, credential_type, merge, match, check
    )


def _sources_of(source: str) -> dict[str, WebhookSource]:
    """Event type -> webhook source of the capa `source`: those registered
    directly, else what the capa contributes (loaded from disk on first use).
    Says nothing about whether a tenant may use them."""
    direct = {etype: found for (src, etype), found in _SOURCES.items() if src == source}
    if direct:
        return direct
    from oc8.capas.contributions import webhook_sources_for
    from oc8.capas.discovery import find_plugin
    from oc8.capas.loader import load_plugin

    discovered = find_plugin(source)
    if discovered is None or not load_plugin(discovered):
        return {}
    return webhook_sources_for(source)


def get_webhook_source(source: str, event_type: str) -> WebhookSource | None:
    """The webhook source for `(source, event_type)`, as `get_poller` finds
    a poller."""
    return _sources_of(source).get(event_type)


# --- the call -------------------------------------------------------------


def _client() -> redis.Redis:
    return redis.from_url(get_settings().redis_url, decode_responses=True)


async def _within(key: str, limit: int) -> bool:
    """Count one call under `key` in this minute; False once it is over
    `limit`.

    Redis unreachable lets the call through, on purpose: a limiter that is
    down must not take the organisation's events down with it. What still
    holds without it: the capa's signature guards the door, and the run's
    idempotency key (`pushed_event_key`) keeps an event from starting a
    second run."""
    window = int(datetime.now(tz=UTC).timestamp()) // 60
    full = f"{key}:{window}"
    client = _client()
    try:
        count = int(await client.incr(full))
        if count == 1:
            await client.expire(full, 120)
    except Exception as exc:
        logger.warning(
            "webhook rate limit unavailable (%s); letting the call through", type(exc).__name__
        )
        return True
    finally:
        await client.aclose()
    return count <= limit


async def within_sender_rate(tenant_id: uuid.UUID, sender: str) -> bool:
    """Before verifying: the call from address `sender` to the organisation's
    path is within `UNVERIFIED_RATE_PER_MINUTE`. Keyed by the organisation
    too, so one busy sender (a platform's shared egress) for one organisation
    does not hold back another's."""
    digest = hashlib.sha256(sender.encode()).hexdigest()[:32]
    return await _within(f"{_RATE_PREFIX}ip:{tenant_id}:{digest}", UNVERIFIED_RATE_PER_MINUTE)


async def within_login_rate(delivery: Delivery) -> bool:
    """After verifying: every login the call verified with is within
    `RATE_PER_MINUTE`. Only verified calls are counted here."""
    within = True
    for credential_id in dict.fromkeys(v.credential_id for v in delivery.verified):
        key = f"{_RATE_PREFIX}login:{delivery.tenant_id}:{credential_id}"
        if not await _within(key, RATE_PER_MINUTE):
            within = False
    return within


async def _call(fn: Callable[..., Any], *args: Any) -> Any:
    import asyncio

    result = fn(*args)
    if inspect.isawaitable(result):
        return await asyncio.wait_for(result, timeout=CALL_TIMEOUT_SECONDS)
    return result


async def _verifies(
    source: WebhookSource, headers: Mapping[str, str], body: bytes, fields: dict[str, str]
) -> bool:
    """The capa's verdict, failing closed: anything but a plain True -- an
    error, a timeout, a truthy non-bool -- is False. What it raised is never
    logged beyond its class: it may quote the login's secrets."""
    try:
        return (await _call(source.verify, headers, body, dict(fields))) is True
    except Exception as exc:
        logger.warning("a webhook verifier failed (%s); refusing the call", type(exc).__name__)
        return False


@dataclass(frozen=True)
class Verified:
    spec: PolledEventSpec
    source: WebhookSource
    credential_id: uuid.UUID
    fields: dict[str, str] = field(repr=False)


@dataclass(frozen=True)
class Delivery:
    tenant_id: uuid.UUID
    capa: str
    body: bytes = field(repr=False)
    verified: tuple[Verified, ...]


async def _tenant_known(tenant_id: uuid.UUID) -> bool:
    async with tenant_session(None) as db:
        found = await db.scalar(select(m.Organization.id).where(m.Organization.id == tenant_id))
        return found is not None


async def _capa_enabled(db: AsyncSession, capa: str) -> bool:
    found = await db.scalar(
        select(m.CapaInstallation.id)
        .join(m.Capa, m.Capa.id == m.CapaInstallation.capa_id)
        .where(m.Capa.name == capa, m.CapaInstallation.status == "enabled")
        .limit(1)
    )
    return found is not None


async def accept(
    capa: str, tenant_id: uuid.UUID, headers: Mapping[str, str], body: bytes
) -> Delivery:
    """Resolve the organisation, its enabled capa and the login the call was
    signed for, for each webhook event the capa serves. Raises
    `WebhookNotFound` or `WebhookUnverified`; parses nothing."""
    from oc8.events.sources import _credential_fields, polled_event_spec
    from oc8.tenants.activity import tenant_may_run

    if not await _tenant_known(tenant_id) or not await tenant_may_run(tenant_id):
        raise WebhookNotFound
    async with tenant_session(tenant_id) as db:
        if not await _capa_enabled(db, capa):
            raise WebhookNotFound
        specs: list[tuple[PolledEventSpec, WebhookSource]] = []
        for event_type in sorted(_sources_of(capa)):
            spec = await polled_event_spec(db, capa, event_type)
            if spec is not None and spec.webhook and isinstance(spec.registered, WebhookSource):
                specs.append((spec, spec.registered))
        if not specs:
            raise WebhookNotFound
        fields_of: dict[uuid.UUID, dict[str, str] | None] = {}
        verified: list[Verified] = []
        for spec, source in specs:
            credentials = (
                (
                    await db.execute(
                        select(m.Credential)
                        .where(m.Credential.credential_type == source.credential_type)
                        .order_by(m.Credential.created_at, m.Credential.id)
                    )
                )
                .scalars()
                .all()
            )
            for credential in credentials:
                if credential.id not in fields_of:
                    try:
                        fields_of[credential.id], _secrets = await _credential_fields(
                            db, tenant_id, credential.id, owner=credential.owner_member_id
                        )
                    except Exception as exc:
                        logger.warning(
                            "webhook login %s unreadable (%s)", credential.id, type(exc).__name__
                        )
                        fields_of[credential.id] = None
                fields = fields_of[credential.id]
                if fields is not None and await _verifies(source, headers, body, fields):
                    verified.append(Verified(spec, source, credential.id, fields))
                    break
    if not verified:
        raise WebhookUnverified
    return Delivery(tenant_id=tenant_id, capa=capa, body=body, verified=tuple(verified))


# --- after the answer -------------------------------------------------------


def _seen_key(tenant_id: uuid.UUID, verified: Verified, delivery_id: str) -> str:
    # Hashed: the id is the sender's, of any length and alphabet.
    digest = hashlib.sha256(delivery_id.encode()).hexdigest()
    return (
        f"{_SEEN_PREFIX}{tenant_id}:{verified.spec.source}:{verified.credential_id}:"
        f"{verified.spec.event_type}:{digest}"
    )


async def _claim(key: str) -> bool:
    """True when `key` was not claimed in the last `DEDUPE_SECONDS`, and
    claims it. Redis unreachable claims nothing and answers True: the run's
    idempotency key still keeps an event from firing twice."""
    client = _client()
    try:
        return bool(await client.set(key, "1", nx=True, ex=DEDUPE_SECONDS))
    except Exception as exc:
        logger.warning("webhook dedupe unavailable (%s)", type(exc).__name__)
        return True
    finally:
        await client.aclose()


async def _release(key: str) -> None:
    """Forget a claim whose event could not be fired, so a retry may."""
    client = _client()
    try:
        await client.delete(key)
    except Exception as exc:
        logger.warning("webhook dedupe release failed (%s)", type(exc).__name__)
    finally:
        await client.aclose()


def pushed_event_key(
    source: str, delivery_id: str, agent_id: uuid.UUID, target: LoginTarget
) -> str:
    """The idempotency key of a pushed event fired for an agent: one run per
    agent, login and event, whichever of the agent's triggers wants it."""
    return f"{source}:{delivery_id}:agent:{agent_id}:{target.kind}:{target.id}:pushed"


async def _cursor_row(db: AsyncSession, trigger: m.Trigger) -> m.EventSourceCursor:
    await db.execute(
        insert(m.EventSourceCursor)
        .values(id=uuid.uuid4(), tenant_id=trigger.tenant_id, trigger_id=trigger.id, failures=0)
        .on_conflict_do_nothing(index_elements=["trigger_id"])
    )
    row = await db.scalar(
        select(m.EventSourceCursor).where(m.EventSourceCursor.trigger_id == trigger.id)
    )
    assert row is not None
    return row


async def _choose(
    tenant_id: uuid.UUID, verified: Verified, trigger_ids: list[uuid.UUID], event: PolledEvent
) -> uuid.UUID | None:
    """The first of one agent's triggers that is ready and wants `event`."""
    from oc8.events.sources import _agent_retired, _ready

    match = verified.source.match
    async with tenant_session(tenant_id) as db:
        now = datetime.now(tz=UTC)
        for trigger_id in trigger_ids:
            trigger = await db.get(m.Trigger, trigger_id)
            if trigger is None or not trigger.enabled:
                continue
            if await _agent_retired(db, trigger):
                return None
            cursor_row = await _cursor_row(db, trigger)
            ready = await _ready(db, trigger, cursor_row, verified.spec, now, _RECHECK_SECONDS)
            if ready is None:
                continue
            cursor_row.last_ok_at = now
            config = ready[2]
            if match is None:
                return trigger.id
            try:
                if match(config, event.payload):
                    return trigger.id
            except Exception as exc:
                logger.warning(
                    "webhook trigger %s: match failed (%s)", trigger.id, type(exc).__name__
                )
    return None


async def _dispatch(tenant_id: uuid.UUID, verified: Verified, event: PolledEvent) -> int:
    """Fire `event` once for each agent listening on the verified login.
    Returns how many runs it started."""
    from oc8.events.sources import _already_fired, _event_label, _fire

    spec = verified.spec
    target = LoginTarget("credential", verified.credential_id)
    async with tenant_session(tenant_id) as db:
        rows = (
            await db.execute(
                select(m.Trigger.id, m.Trigger.agent_id)
                .where(
                    m.Trigger.kind == "event",
                    m.Trigger.enabled.is_(True),
                    m.Trigger.event_source == spec.source,
                    m.Trigger.event_type == spec.event_type,
                    m.Trigger.event_target_credential_id == verified.credential_id,
                )
                .order_by(m.Trigger.created_at, m.Trigger.id)
            )
        ).all()
        label = await _event_label(db, spec, target) if rows else ""
    by_agent: dict[uuid.UUID, list[uuid.UUID]] = {}
    for trigger_id, agent_id in rows:
        by_agent.setdefault(agent_id, []).append(trigger_id)
    started = 0
    for agent_id, trigger_ids in by_agent.items():
        chosen = await _choose(tenant_id, verified, trigger_ids, event)
        if chosen is None:
            continue
        key = pushed_event_key(spec.source, event.delivery_id, agent_id, target)
        if await _already_fired(tenant_id, key):
            continue
        if await _fire(tenant_id, chosen, key, event, label):
            started += 1
    return started


async def _events_of(verified: Verified, body: bytes) -> list[PolledEvent]:
    try:
        parsed = await _call(verified.source.parse, body, dict(verified.fields))
    except Exception as exc:
        logger.warning(
            "webhook %s/%s: parse failed (%s)",
            verified.spec.source,
            verified.spec.event_type,
            type(exc).__name__,
        )
        return []
    if not isinstance(parsed, list):
        return []
    return [e for e in parsed if isinstance(e, PolledEvent) and e.delivery_id][:MAX_EVENTS_PER_TICK]


async def deliver(delivery: Delivery) -> int:
    """Parse the verified call's events and fire each one not seen before.
    Runs after the call was answered; never raises. Returns how many runs it
    started."""
    started = 0
    for verified in delivery.verified:
        for event in await _events_of(verified, delivery.body):
            key = _seen_key(delivery.tenant_id, verified, event.delivery_id)
            if not await _claim(key):
                continue
            try:
                started += await _dispatch(delivery.tenant_id, verified, event)
            except TenantInactive:
                await _release(key)
                logger.info("webhook skipped: organisation %s is not active", delivery.tenant_id)
                return started
            except Exception:
                await _release(key)
                logger.exception(
                    "webhook %s/%s failed to fire for tenant %s",
                    verified.spec.source,
                    verified.spec.event_type,
                    delivery.tenant_id,
                )
    return started

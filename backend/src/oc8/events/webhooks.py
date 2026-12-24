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
capa's own check, in this order:

* each sender address (`oc8.api.deps.client_address`) is held to
  `UNVERIFIED_RATE_PER_MINUTE` calls to one organisation's path, before the
  body is even read (`within_sender_rate`); then the body is capped
  (`MAX_BODY_BYTES`);
* an organisation that failed more than `FAILED_VERIFY_PER_MINUTE`
  verifications in a minute is locked for `LOCKOUT_SECONDS`
  (`record_failure`): while it is, a call its sources cannot route (below)
  is refused before anything is read from the database (`refused_by_lockout`).
  A call the platform really signed carries its routing value and still
  goes through, so forged traffic from many addresses cannot silence it;
* an unknown organisation, one that may not run, and a capa it has not
  installed and enabled all answer the same 404 (`WebhookNotFound`); an
  enabled capa whose manifest declares a webhook event this process has no
  source for answers 503 (`WebhookUnavailable`), so the sender retries;
* only the organisation's own logins are candidates, never a person's. A
  source that names a `routing_field` (a plain, non-secret field of its
  login type, such as an app id) and a `route(headers, body)` that reads its
  value from the call without trusting it narrows the candidates to the one
  login with that value -- unique per organisation, enforced when a login is
  saved (`credentials.service`). At most `MAX_CANDIDATES` are tried; their
  fields are read in a session that is closed before any of them is
  verified;
* the capa's `verify(headers, body, credential)` is tried with every
  candidate. None verifying, or a verifier that raises or hangs past
  `CALL_TIMEOUT_SECONDS`, is a 401 (`WebhookUnverified`) and nothing is
  parsed; more than one verifying is refused as ambiguous (409,
  `WebhookAmbiguous`) rather than guessed;
* only a verified call counts against the organisation's budget,
  `RATE_PER_MINUTE` per login it verified with (`within_login_rate`);
* the events are taken in before the call is answered (`deliver`): parsed,
  claimed, and each run queued and committed. The run itself is executed by
  a worker later. When taking an event in fails, its claim is released and
  the call answered 500, so the sender's retry delivers it.

Some platforms (Meta) register a callback only after a `GET` on the same path
answers their subscription check. A source that declares a
`handshake(query, credential)` answers it (`handshake_challenge`): the same
sender limit and lockout, the same 404 for an unknown organisation or capa --
and for a source without a handshake -- the same organisation-only logins
(at most `MAX_CANDIDATES`), and only an `echoable_challenge` is ever echoed.

Process-wide registration, tenant-scoped use, the same split as
`oc8.capas.contributions`: a source is only ever used for a tenant that has
its capa enabled and whose manifest declares the event as a webhook.
"""

from __future__ import annotations

import asyncio
import hashlib
import inspect
import logging
import re
import uuid
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, Final

import redis.asyncio as redis
from sqlalchemy import func, select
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
#: Failed verifications one organisation may see per minute, from all
#: addresses together, before it is locked (`record_failure`).
FAILED_VERIFY_PER_MINUTE: int = 300
#: How long such a lock lasts.
LOCKOUT_SECONDS: int = 60
#: The most logins one call is verified against.
MAX_CANDIDATES: int = 5
#: The most events one call is taken in for; the rest are dropped, logged.
MAX_EVENTS_PER_CALL: int = MAX_EVENTS_PER_TICK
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
_FAIL_PREFIX: Final = "oc8:events:webhook:failed:"
_LOCK_PREFIX: Final = "oc8:events:webhook:locked:"


#: `(headers, body, credential) -> bool`, sync or async: whether the call was
#: signed for the login whose fields (secrets resolved) are `credential`.
Verify = Callable[[Mapping[str, str], bytes, dict[str, str]], "bool | Awaitable[bool]"]
#: `(body, credential) -> [PolledEvent]`, sync or async: the events of a
#: verified body.
Parse = Callable[[bytes, dict[str, str]], "list[PolledEvent] | Awaitable[list[PolledEvent]]"]
#: `(headers, body) -> str | None`, sync and quick: the routing value the call
#: claims (unverified), None when it names none.
Route = Callable[[Mapping[str, str], bytes], "str | None"]
#: `(query, credential) -> str | None`, sync or async: the challenge to echo
#: when the query string is a subscription check the login whose fields
#: (secrets resolved) are `credential` agrees to, None otherwise.
Handshake = Callable[[Mapping[str, str], Mapping[str, Any]], "str | Awaitable[str | None] | None"]

#: The most of a handshake's challenge that is ever echoed, and what it may
#: be made of (`echoable_challenge`).
MAX_CHALLENGE_CHARS: Final = 128
_CHALLENGE: Final = re.compile(rf"[A-Za-z0-9_-]{{1,{MAX_CHALLENGE_CHARS}}}")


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
    #: A plain field of `credential_type` whose value tells the organisation's
    #: logins apart (an app id), and `route(headers, body) -> str | None`,
    #: which reads the value a call claims to be for without verifying
    #: anything. With both, only the login with that value is verified.
    routing_field: str = ""
    route: Route | None = None
    #: Answers a platform's `GET` subscription check (Meta's `hub.*`) for one
    #: of the organisation's logins (`handshake_challenge`); None: the source
    #: has none, and such a check is not found.
    handshake: Handshake | None = None

    @property
    def shared(self) -> bool:
        return self.merge is not None and self.match is not None


class WebhookNotFound(Exception):
    """No such organisation, or it may not run, or the capa is not enabled
    there, or it serves no webhook event: all alike from outside."""


class WebhookUnavailable(Exception):
    """The capa is enabled and declares a webhook event, but this process has
    no source for it (it failed to load, or a rolling deploy)."""


class WebhookUnverified(Exception):
    """No login of the organisation verified the call."""


class WebhookAmbiguous(Exception):
    """More than one of the organisation's logins verified the call."""


class WebhookThrottled(Exception):
    """The organisation is locked after too many failed verifications, and
    the call carries nothing its sources could route by."""


class WebhookIntakeFailed(Exception):
    """An event could not be taken in; its claim was released."""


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
    routing_field: str = "",
    route: Route | None = None,
    handshake: Handshake | None = None,
) -> None:
    if not source or not event_type:
        raise ValueError("a webhook source needs a source and an event type")
    _SOURCES[(source, event_type)] = make_source(
        verify,
        parse,
        credential_type=credential_type,
        merge=merge,
        match=match,
        check=check,
        routing_field=routing_field,
        route=route,
        handshake=handshake,
    )


def make_source(
    verify: Verify,
    parse: Parse,
    *,
    credential_type: str,
    merge: Merge | None = None,
    match: Match | None = None,
    check: Callable[[dict[str, Any]], str | None] | None = None,
    routing_field: str = "",
    route: Route | None = None,
    handshake: Handshake | None = None,
) -> WebhookSource:
    """A checked `WebhookSource`: what `register_webhook_source` and
    `contrib.add_webhook_source` both build."""
    if not credential_type:
        raise ValueError("a webhook source needs the credential type it verifies with")
    if not callable(verify) or not callable(parse):
        raise ValueError("a webhook source's verify and parse must be callable")
    if (merge is None) != (match is None):
        raise ValueError("a webhook source that matches settings needs both merge and match")
    if check is not None and not callable(check):
        raise ValueError("a webhook source's check must be callable")
    if bool(routing_field) != (route is not None):
        raise ValueError("a webhook source that routes needs both routing_field and route")
    if route is not None and not callable(route):
        raise ValueError("a webhook source's route must be callable")
    if handshake is not None and not callable(handshake):
        raise ValueError("a webhook source's handshake must be callable")
    return WebhookSource(
        verify, parse, credential_type, merge, match, check, routing_field, route, handshake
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


def _loaded_sources_of(source: str) -> dict[str, WebhookSource]:
    """Like `_sources_of`, but never finds or loads a capa from disk: only
    what is registered or already loaded. For checks that run before anyone
    looked at whether the organisation has the capa at all."""
    direct = {etype: found for (src, etype), found in _SOURCES.items() if src == source}
    if direct:
        return direct
    from oc8.capas.contributions import webhook_sources_for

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
    """Before reading the body: the call from address `sender` to the
    organisation's path is within `UNVERIFIED_RATE_PER_MINUTE`. Keyed by the
    organisation too, so one busy sender (a platform's shared egress) for one
    organisation does not hold back another's."""
    return await _within(_sender_key(tenant_id, sender), UNVERIFIED_RATE_PER_MINUTE)


def _sender_key(tenant_id: uuid.UUID, sender: str) -> str:
    digest = hashlib.sha256(sender.encode()).hexdigest()[:32]
    return f"{_RATE_PREFIX}ip:{tenant_id}:{digest}"


async def release_sender_rate(tenant_id: uuid.UUID, sender: str) -> None:
    """A call from `sender` verified: give its slot under
    `UNVERIFIED_RATE_PER_MINUTE` back. That limit is for calls nobody has
    vouched for; a platform's shared egress (all of Microsoft's Teams
    traffic, say) must not be throttled by its real volume, which the
    per-login `RATE_PER_MINUTE` bounds instead. Best effort: Redis down
    releases nothing, and a call that straddled the minute leaves the new
    window alone."""
    window = int(datetime.now(tz=UTC).timestamp()) // 60
    full = f"{_sender_key(tenant_id, sender)}:{window}"
    client = _client()
    try:
        if int(await client.get(full) or 0) > 0:
            await client.decr(full)
    except Exception as exc:
        logger.warning("webhook rate limit unavailable (%s)", type(exc).__name__)
    finally:
        await client.aclose()


async def within_login_rate(delivery: Delivery) -> bool:
    """After verifying: every login the call verified with is within
    `RATE_PER_MINUTE`. Only verified calls are counted here."""
    within = True
    for credential_id in dict.fromkeys(v.credential_id for v in delivery.verified):
        key = f"{_RATE_PREFIX}login:{delivery.tenant_id}:{credential_id}"
        if not await _within(key, RATE_PER_MINUTE):
            within = False
    return within


async def record_failure(tenant_id: uuid.UUID) -> None:
    """Count a failed verification for the organisation; past
    `FAILED_VERIFY_PER_MINUTE` in a minute, lock it for `LOCKOUT_SECONDS`.
    Redis unreachable records nothing (see `_within`)."""
    if await _within(f"{_FAIL_PREFIX}{tenant_id}", FAILED_VERIFY_PER_MINUTE):
        return
    client = _client()
    try:
        await client.set(f"{_LOCK_PREFIX}{tenant_id}", "1", ex=LOCKOUT_SECONDS)
        logger.warning("webhooks of organisation %s locked: too many failed calls", tenant_id)
    except Exception as exc:
        logger.warning("webhook lockout unavailable (%s)", type(exc).__name__)
    finally:
        await client.aclose()


async def _locked(tenant_id: uuid.UUID) -> bool:
    client = _client()
    try:
        return bool(await client.exists(f"{_LOCK_PREFIX}{tenant_id}"))
    except Exception as exc:
        logger.warning("webhook lockout unavailable (%s)", type(exc).__name__)
        return False
    finally:
        await client.aclose()


async def organisation_locked(tenant_id: uuid.UUID) -> bool:
    """Whether the organisation is locked after too many failed
    verifications (`record_failure`). For a path with nothing to route by --
    an approval channel's handshake -- that alone refuses the call."""
    return await _locked(tenant_id)


def _route_of(source: WebhookSource, headers: Mapping[str, str], body: bytes) -> str | None:
    """The routing value the call claims for `source`, unverified; None when
    the source does not route or the call names none."""
    if source.route is None:
        return None
    try:
        value = source.route(headers, body)
    except Exception as exc:
        logger.warning("a webhook router failed (%s)", type(exc).__name__)
        return None
    return value if isinstance(value, str) and value else None


async def refused_by_lockout(
    capa: str, tenant_id: uuid.UUID, headers: Mapping[str, str], body: bytes
) -> bool:
    """While the organisation is locked: whether this call is refused before
    the database is read -- every source of the capa routes, and the call
    names a routing value for none of them.

    The trade-off: a source that does not route cannot tell a likely-real
    call from a forged one without verifying, so the lock never refuses its
    calls (refusing them would let forged traffic silence the real sender);
    it stays held only to the per-address limit. And a forger who copies a
    real routing value (an app id is not a secret) still gets verified, once
    per call, within its address's limit."""
    if not await _locked(tenant_id):
        return False
    # Only what is already loaded: nothing here has checked that the
    # organisation enabled the capa, so an unknown name must not make core
    # find or load anything from disk. A capa not loaded yet is left to
    # `accept`, which checks the organisation first.
    sources = list(_loaded_sources_of(capa).values())
    if not sources or any(s.route is None for s in sources):
        return False
    return all(_route_of(s, headers, body) is None for s in sources)


async def _call(fn: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
    """Call a capa's function, never longer than `CALL_TIMEOUT_SECONDS` and
    never blocking the event loop: a coroutine function is awaited, a plain
    one runs in a thread. (A thread that outlives its timeout is left to
    finish; its result is dropped.)"""
    if inspect.iscoroutinefunction(fn):
        return await asyncio.wait_for(fn(*args, **kwargs), timeout=CALL_TIMEOUT_SECONDS)
    result = await asyncio.wait_for(
        asyncio.to_thread(fn, *args, **kwargs), timeout=CALL_TIMEOUT_SECONDS
    )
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
        return (await _call(source.verify, dict(headers), body, dict(fields))) is True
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


@dataclass(frozen=True)
class _Candidates:
    spec: PolledEventSpec
    source: WebhookSource
    #: `(credential id, its fields with secrets resolved)`, oldest first.
    logins: tuple[tuple[uuid.UUID, dict[str, str]], ...] = field(repr=False)


async def _tenant_known(tenant_id: uuid.UUID) -> bool:
    async with tenant_session(None) as db:
        found = await db.scalar(select(m.Organization.id).where(m.Organization.id == tenant_id))
        return found is not None


async def _declared_webhook_events(db: AsyncSession, capa: str) -> list[str] | None:
    """The webhook event types the tenant's enabled version of `capa`
    declares; None when the capa is not installed and enabled."""
    from oc8.capas.manifest import ManifestError, TriggerDecl, parse_manifest

    raw = await db.scalar(
        select(m.CapaVersion.manifest)
        .join(m.Capa, m.Capa.id == m.CapaVersion.capa_id)
        .join(m.CapaInstallation, m.CapaInstallation.capa_id == m.Capa.id)
        .where(
            m.Capa.name == capa,
            m.CapaInstallation.status == "enabled",
            m.CapaVersion.id == m.CapaInstallation.version_id,
        )
        .limit(1)
    )
    if raw is None:
        return None
    try:
        manifest = parse_manifest(raw)
    except ManifestError:
        return []
    return sorted({d.type for d in manifest.triggers if isinstance(d, TriggerDecl) and d.webhook})


async def _candidates(
    db: AsyncSession,
    tenant_id: uuid.UUID,
    spec: PolledEventSpec,
    source: WebhookSource,
    headers: Mapping[str, str],
    body: bytes,
    *,
    routed: bool = True,
) -> _Candidates:
    """The organisation's own logins `source` may verify the call against,
    narrowed by its routing value (unless not `routed`: a handshake names
    none), at most `MAX_CANDIDATES`, their fields read here (in the open
    session) so verifying needs no session."""
    from oc8.events.sources import _credential_fields

    stmt = select(m.Credential.id).where(
        m.Credential.credential_type == source.credential_type,
        m.Credential.owner_member_id.is_(None),
    )
    if routed and source.routing_field:
        value = _route_of(source, headers, body)
        if value is None:
            return _Candidates(spec, source, ())
        # Case aside: an id typed in another case is the same login (the
        # candidate is verified anyway).
        stmt = stmt.where(
            func.lower(m.Credential.field_values[source.routing_field].astext) == value.lower()
        )
    ids = list(
        (
            await db.execute(
                stmt.order_by(m.Credential.created_at, m.Credential.id).limit(MAX_CANDIDATES + 1)
            )
        )
        .scalars()
        .all()
    )
    if len(ids) > MAX_CANDIDATES:
        logger.warning(
            "webhook %s/%s of organisation %s: more than %d logins could verify a call; "
            "only the oldest %d are tried -- declare a routing field",
            spec.source,
            spec.event_type,
            tenant_id,
            MAX_CANDIDATES,
            MAX_CANDIDATES,
        )
        ids = ids[:MAX_CANDIDATES]
    logins: list[tuple[uuid.UUID, dict[str, str]]] = []
    for credential_id in ids:
        try:
            fields, _secrets = await _credential_fields(db, tenant_id, credential_id)
        except Exception as exc:
            logger.warning("webhook login %s unreadable (%s)", credential_id, type(exc).__name__)
            continue
        logins.append((credential_id, fields))
    return _Candidates(spec, source, tuple(logins))


async def accept(
    capa: str, tenant_id: uuid.UUID, headers: Mapping[str, str], body: bytes
) -> Delivery:
    """Resolve the organisation, its enabled capa and the one login the call
    was signed for, for each webhook event the capa serves. Raises
    `WebhookNotFound`, `WebhookUnavailable`, `WebhookUnverified` or
    `WebhookAmbiguous`; parses nothing. A call that verifies for no event
    counts as a failed verification (`record_failure`)."""
    from oc8.events.sources import polled_event_spec
    from oc8.tenants.activity import tenant_may_run

    if not await _tenant_known(tenant_id) or not await tenant_may_run(tenant_id):
        raise WebhookNotFound
    async with tenant_session(tenant_id) as db:
        declared = await _declared_webhook_events(db, capa)
        if not declared:
            raise WebhookNotFound
        found: list[_Candidates] = []
        missing = False
        for event_type in declared:
            spec = await polled_event_spec(db, capa, event_type)
            if spec is None or not spec.webhook:
                continue
            if not isinstance(spec.registered, WebhookSource):
                missing = True
                continue
            found.append(await _candidates(db, tenant_id, spec, spec.registered, headers, body))
        if not found:
            if missing:
                logger.warning(
                    "webhook %s for %s: no source loaded in this process", capa, tenant_id
                )
                raise WebhookUnavailable
            raise WebhookNotFound
    # The session is closed: verifying may wait on a far key server.
    verified: list[Verified] = []
    for candidates in found:
        hits = [
            (credential_id, fields)
            for credential_id, fields in candidates.logins
            if await _verifies(candidates.source, headers, body, fields)
        ]
        if len(hits) > 1:
            logger.error(
                "webhook %s/%s of organisation %s: %d logins verify the same call; refused. "
                "Remove the duplicate login, or give the source a routing field.",
                candidates.spec.source,
                candidates.spec.event_type,
                tenant_id,
                len(hits),
            )
            raise WebhookAmbiguous
        if hits:
            verified.append(Verified(candidates.spec, candidates.source, hits[0][0], hits[0][1]))
    if not verified:
        await record_failure(tenant_id)
        raise WebhookUnverified
    return Delivery(tenant_id=tenant_id, capa=capa, body=body, verified=tuple(verified))


def echoable_challenge(value: object) -> str | None:
    """`value` when it may be echoed as a handshake's answer -- 1 to
    `MAX_CHALLENGE_CHARS` of `[A-Za-z0-9_-]`, so the answer can carry no markup
    and nothing the sender did not choose to be harmless -- else None."""
    return value if isinstance(value, str) and _CHALLENGE.fullmatch(value) else None


async def ask_handshake(fn: Callable[..., Any], *args: Any) -> str | None:
    """A capa's or channel's handshake answer, failing closed like
    `_verifies`: an error, a timeout or anything but an echoable challenge
    (`echoable_challenge`) is None. What it raised is logged by class only."""
    try:
        answer = await _call(fn, *args)
    except Exception as exc:
        logger.warning("a webhook handshake failed (%s); refusing it", type(exc).__name__)
        return None
    return echoable_challenge(answer)


async def handshake_challenge(capa: str, tenant_id: uuid.UUID, query: Mapping[str, str]) -> str:
    """The challenge to answer a platform's `GET` subscription check on
    `capa`'s webhook path with (Meta's `hub.mode`/`hub.verify_token`/
    `hub.challenge`).

    The organisation and its enabled capa are resolved as in `accept`; then
    each webhook source of the capa that has a `handshake` is asked with the
    organisation's own logins of its type (never a person's, at most
    `MAX_CANDIDATES`, oldest first -- a check names no routing value), and the
    first echoable challenge wins. Raises `WebhookNotFound` (also when no
    source has a handshake), `WebhookUnavailable`, or `WebhookUnverified` when
    no login agrees -- which counts as a failed verification
    (`record_failure`)."""
    from oc8.events.sources import polled_event_spec
    from oc8.tenants.activity import tenant_may_run

    if not await _tenant_known(tenant_id) or not await tenant_may_run(tenant_id):
        raise WebhookNotFound
    async with tenant_session(tenant_id) as db:
        declared = await _declared_webhook_events(db, capa)
        if not declared:
            raise WebhookNotFound
        found: list[_Candidates] = []
        missing = False
        for event_type in declared:
            spec = await polled_event_spec(db, capa, event_type)
            if spec is None or not spec.webhook:
                continue
            if not isinstance(spec.registered, WebhookSource):
                missing = True
                continue
            if spec.registered.handshake is None:
                continue
            found.append(
                await _candidates(db, tenant_id, spec, spec.registered, {}, b"", routed=False)
            )
        if not found:
            if missing:
                raise WebhookUnavailable
            raise WebhookNotFound
    # The session is closed, as in `accept`.
    asked = dict(query)
    for candidates in found:
        handshake = candidates.source.handshake
        assert handshake is not None
        for _credential_id, fields in candidates.logins:
            answer = await ask_handshake(handshake, dict(asked), dict(fields))
            if answer is not None:
                return answer
    await record_failure(tenant_id)
    raise WebhookUnverified


async def routing_fields_for(
    db: AsyncSession, tenant_id: uuid.UUID, credential_type: str
) -> set[str]:
    """The routing fields the webhook sources of the organisation's enabled
    capas (and those registered directly) declare for `credential_type`:
    the fields whose value must be unique among its own logins of that type
    (`credentials.service`)."""
    from oc8.capas.contributions import webhook_sources_for
    from oc8.capas.discovery import find_plugin
    from oc8.capas.loader import load_plugin
    from oc8.knowledge.connectors.registry import enabled_plugin_names

    fields = {
        s.routing_field
        for s in _SOURCES.values()
        if s.credential_type == credential_type and s.routing_field
    }
    for name in await enabled_plugin_names(db, tenant_id):
        discovered = find_plugin(name)
        if discovered is None or not load_plugin(discovered):
            continue
        fields.update(
            s.routing_field
            for s in webhook_sources_for(name).values()
            if s.credential_type == credential_type and s.routing_field
        )
    return fields


# --- taking the events in ---------------------------------------------------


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
    source: str,
    delivery_id: str,
    agent_id: uuid.UUID,
    target: LoginTarget,
    *,
    flow_id: uuid.UUID | None = None,
) -> str:
    """The idempotency key of a pushed event fired for an agent: one run per
    agent, login and event, whichever of the agent's triggers wants it. With
    `flow_id`, for a flow listening through the agent: one run per flow,
    login and event, never the agent's own key (`sources.event_key`)."""
    if flow_id is not None:
        return f"{source}:{delivery_id}:flow:{flow_id}:{target.kind}:{target.id}:pushed"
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
) -> list[uuid.UUID]:
    """Every one of one agent's triggers that is ready and wants `event`,
    oldest first: the first takes it, unless its precondition skips it and
    hands it on. Empty for an agent that was retired."""
    from oc8.events.sources import _agent_retired, _ready

    match = verified.source.match
    wanting: list[uuid.UUID] = []
    async with tenant_session(tenant_id) as db:
        now = datetime.now(tz=UTC)
        for trigger_id in trigger_ids:
            trigger = await db.get(m.Trigger, trigger_id)
            if trigger is None or not trigger.enabled:
                continue
            if await _agent_retired(db, trigger):
                return []
            cursor_row = await _cursor_row(db, trigger)
            ready = await _ready(db, trigger, cursor_row, verified.spec, now, _RECHECK_SECONDS)
            if ready is None:
                continue
            cursor_row.last_ok_at = now
            config = ready[2]
            if match is None:
                wanting.append(trigger.id)
                continue
            try:
                if match(config, event.payload):
                    wanting.append(trigger.id)
            except Exception as exc:
                logger.warning(
                    "webhook trigger %s: match failed (%s)", trigger.id, type(exc).__name__
                )
    return wanting


async def _record_skips(tenant_id: uuid.UUID, trigger_ids: list[uuid.UUID], key: str) -> None:
    """The preconditions of `trigger_ids` skipped the event under `key`:
    handled, shown on each trigger, and never asked about again on a
    redelivery. Each cursor row is read locked, so two deliveries at once
    cannot lose one another's key."""
    from oc8.events.sources import record_condition_skip

    async with tenant_session(tenant_id) as db:
        for trigger_id in trigger_ids:
            trigger = await db.get(m.Trigger, trigger_id)
            if trigger is None:
                continue
            await _cursor_row(db, trigger)
            row = await db.scalar(
                select(m.EventSourceCursor)
                .where(m.EventSourceCursor.trigger_id == trigger_id)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
            if row is not None:
                record_condition_skip(row, key, datetime.now(tz=UTC))


async def _dispatch(
    tenant_id: uuid.UUID, verified: Verified, event: PolledEvent, *, deadline: float | None = None
) -> int:
    """Fire `event` once for each agent listening on the verified login: the
    agent's first trigger that wants it, or the next when a precondition
    skips it. A flow listening through an agent fires once of its own, the
    same way among the flow's triggers; a paused agent holds only its own
    triggers, never a flow's, which runs stages of its own. The
    preconditions are judged at once until `deadline` (loop time; else
    `OC8_DECISION_PUSH_BUDGET_S` from now), after which the rest fire
    unscreened. Returns how many runs it started."""
    from oc8.agents.pause import note_paused_skip, paused_agent_ids
    from oc8.events.sources import Fired, _deadline, _event_label, _fire, _routes, _survey

    spec = verified.spec
    target = LoginTarget("credential", verified.credential_id)
    async with tenant_session(tenant_id) as db:
        found = (
            await db.execute(
                select(m.Trigger.id, m.Trigger.agent_id, m.Trigger.flow_id)
                .where(
                    m.Trigger.kind == "event",
                    m.Trigger.enabled.is_(True),
                    m.Trigger.event_source == spec.source,
                    m.Trigger.event_type == spec.event_type,
                    m.Trigger.event_target_credential_id == verified.credential_id,
                    # Only a trigger with a listening agent is fired here.
                    m.Trigger.agent_id.is_not(None),
                )
                .order_by(m.Trigger.created_at, m.Trigger.id)
            )
        ).all()
        rows = [(trigger_id, agent_id, flow_id) for trigger_id, agent_id, flow_id in found]
        label = await _event_label(db, spec, target) if rows else ""
        # A paused agent's own triggers are left out before anything is
        # judged: the event is dropped for it, not kept for after the resume.
        paused = await paused_agent_ids(db, [agent_id for _t, agent_id, _f in rows])
        if paused:
            for trigger_id, agent_id, flow_id in rows:
                if (
                    flow_id is None
                    and agent_id in paused
                    and (held := await db.get(m.Trigger, trigger_id))
                ):
                    note_paused_skip(held)
            rows = [(t, a, f) for t, a, f in rows if f is not None or a not in paused]
    by_target: dict[tuple[uuid.UUID, uuid.UUID | None], list[uuid.UUID]] = {}
    for trigger_id, agent_id, flow_id in rows:
        by_target.setdefault((agent_id, flow_id), []).append(trigger_id)
    wanted: list[tuple[str, list[uuid.UUID], PolledEvent]] = []
    for (agent_id, flow_id), trigger_ids in by_target.items():
        wanting = await _choose(tenant_id, verified, trigger_ids, event)
        if wanting:
            key = pushed_event_key(
                spec.source, event.delivery_id, agent_id, target, flow_id=flow_id
            )
            wanted.append((key, wanting, event))
    if not wanted:
        return 0
    if deadline is None:
        deadline = _deadline(get_settings().decision_push_budget_s)
    routes = await _routes(
        tenant_id,
        await _survey(tenant_id, wanted),
        [event] * len(wanted),
        [key for key, _wanting, _event in wanted],
        deadline,
    )
    started = 0
    for (key, _wanting, _event), route in zip(wanted, routes, strict=True):
        if route is None:
            continue  # handled before
        if route.skipped:
            await _record_skips(tenant_id, route.skipped, key)
        if route.chosen is None:
            continue
        fired = await _fire(
            tenant_id,
            route.chosen,
            key,
            event,
            label,
            screen=False,
            login_id=verified.credential_id,
            conversation_login_id=verified.credential_id if event.conversation else None,
        )
        if fired is Fired.STARTED:
            started += 1
    return started


def _takes_tenant(fn: Callable[..., Any]) -> bool:
    try:
        return "tenant_id" in inspect.signature(fn).parameters
    except (TypeError, ValueError):
        return False


async def _events_of(
    verified: Verified, body: bytes, tenant_id: uuid.UUID | None = None
) -> list[PolledEvent]:
    """The verified body's events, at most `MAX_EVENTS_PER_CALL`. A body the
    capa cannot parse has none: a retry would not parse either. A `parse`
    that declares a `tenant_id` keyword is told the organisation, so state it
    keeps is kept per organisation."""
    extra = {"tenant_id": tenant_id} if tenant_id and _takes_tenant(verified.source.parse) else {}
    try:
        parsed = await _call(verified.source.parse, body, dict(verified.fields), **extra)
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
    events = [e for e in parsed if isinstance(e, PolledEvent) and e.delivery_id]
    if len(events) > MAX_EVENTS_PER_CALL:
        logger.warning(
            "webhook %s/%s: %d events in one call, %d dropped (at most %d are taken in)",
            verified.spec.source,
            verified.spec.event_type,
            len(events),
            len(events) - MAX_EVENTS_PER_CALL,
            MAX_EVENTS_PER_CALL,
        )
    return events[:MAX_EVENTS_PER_CALL]


async def _log_inbound(tenant_id: uuid.UUID, verified: Verified, event: PolledEvent) -> None:
    """A message of a conversation goes into the conversation log before it
    is dispatched, committed on its own: it stays logged when the dispatch
    fails, and the sender's retry finds it there (idempotent on its
    `external_id`). Logged whether or not a trigger wants it, so a later run
    sees the whole conversation."""
    if event.conversation is None:
        return
    from oc8.conversations.log import record

    async with tenant_session(tenant_id) as db:
        await record(
            db,
            tenant_id=tenant_id,
            source=verified.spec.source,
            login_id=verified.credential_id,
            ref=event.conversation,
            direction="in",
        )


async def deliver(delivery: Delivery) -> int:
    """Take the verified call's events in before it is answered: parse them,
    claim each one not seen before, and queue its runs (committed; a worker
    executes them later). Returns how many runs it queued.

    Raises `WebhookIntakeFailed` when an event could not be taken in, after
    releasing that event's claim, so the sender's retry delivers it; the
    events taken in before it stay claimed and are not repeated."""
    started = 0
    # One screening budget for the whole call: the sender waits for it.
    deadline = asyncio.get_running_loop().time() + get_settings().decision_push_budget_s
    for verified in delivery.verified:
        for event in await _events_of(verified, delivery.body, delivery.tenant_id):
            key = _seen_key(delivery.tenant_id, verified, event.delivery_id)
            if not await _claim(key):
                continue
            try:
                await _log_inbound(delivery.tenant_id, verified, event)
                started += await _dispatch(delivery.tenant_id, verified, event, deadline=deadline)
            except Exception as exc:
                await _release(key)
                logger.exception(
                    "webhook %s/%s failed to take an event in for tenant %s",
                    verified.spec.source,
                    verified.spec.event_type,
                    delivery.tenant_id,
                )
                raise WebhookIntakeFailed from exc
            except BaseException:
                # Cancelled mid-intake (a cancel re-raised as it came): the
                # claim must not hold the event back from the sender's retry
                # for a day. A failed release never hides the cancel.
                try:
                    await asyncio.shield(_release(key))
                except BaseException as exc:
                    logger.warning(
                        "webhook claim release failed after a cancel (%s)", type(exc).__name__
                    )
                raise
    return started

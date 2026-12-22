"""Keep a bridge's session open instead of rebuilding it for every tool call.

Measured on the live system, taking one session apart:

    process spawn   0.011s
    initialize()    2.976s     <- all of it
    list_tools()    0.021s
    call on an open session   0.626s, then 0.062s, 0.049s

So the cost is not starting the bridge -- that is eleven milliseconds -- it is
the MCP handshake, which for a bridge like Odoo's includes authenticating
against the far system. Paying it per call turned a 50ms query into ~1.7s, and
a run making ten calls into seventeen seconds of waiting for nothing.

**What the pool is keyed by.** A session is started with an environment
(a login, a token, a password) and then acts as whoever that environment
names, for as long as it lives. So a session is kept per `PoolKey`:

* the connection;
* the identity -- the person the call acts for, the agent's department and
  the access right (a member may hold a read account and a modify account
  on one connection). Two people, even with byte-identical environments,
  never share a session;
* a fingerprint of everything the session was started with, secrets
  included. Only the digest is kept, and it is never logged. A rotated
  secret, a refreshed token or an edited connection is a new fingerprint:
  the call that brings it opens a new session and closes the old ones of
  the same connection and identity -- idle ones at once, busy ones as soon
  as their call returns.

**Why it needs a lifetime, a cap and a sweep** (spec D1). Keyed by
connection alone, the number of sessions was bounded by configuration and
none of that earned its keep. Keyed by identity, it grows with members x
connections, so:

* **up to `per_key` sessions per key**, each serving up to its connection's
  `concurrent_calls` at once (the capa declares it; 1 unless the bridge was
  checked to be safe with more). A call takes a free slot of a live session
  -- or of one still opening -- before another session is opened. Calls
  beyond the key's capacity wait, first come first served. The capacity is
  read on every acquire (`_capacity`);
* **an adaptive limit per key family** (`AdaptiveLimit`): the calls one
  (connection, identity) may have in flight across its sessions. It starts
  at `mcp_limit_initial`, grows by one per round of successful calls up to
  `mcp_limit_max`, and halves -- at most once a second, never below one --
  when the far system throttles: a 429 or 503, a `Retry-After` (which also
  holds new calls of the family until it passes), a rate-limit message, a
  timeout, or a call far slower than the family's average. It grows only
  while calls fill it. The sweep forgets it once the family has no session
  left -- so a limit a timeout lowered is forgotten too, once the family's
  last session is gone;
* **retries of rate-limited reads** -- a read the far system rate-limited
  is sent again at most twice, after its `Retry-After` or a short backoff. A
  write never is (the far system may have acted): the model is told it was
  throttled (`McpThrottled`). A timeout lowers the limit but is never
  retried, read or write: it already took the whole deadline. All the
  waiting one call does for Retry-After and backoff is bounded by
  `MAX_HOLD_S`; past it the call fails as throttled, so a read is never
  sent long after its access was decided;
* **an idle timeout** -- a session nobody used for `mcp_session_idle_s` is
  closed, by the next call of its key or by the sweep;
* **a cap** -- above `mcp_sessions_max`, the least recently used idle
  sessions are closed. A busy session is never closed under its call, so a
  burst may overshoot until its calls return; nothing ever waits on the cap;
* **a sweep** -- on every open, and from a light background task while the
  pool holds anything;
* **a ping after `PING_AFTER_IDLE_S`** -- a session used moments ago is known
  to answer; one idle longer is pinged before reuse and replaced when it
  does not answer;
* **rebuild on failure** -- a call that raised below the tool level, or was
  cancelled, may have left the pipe unusable: its session is closed rather
  than handed back;
* **a maximum age** -- a session is rebuilt after `MAX_AGE`, used or not.
"""

from __future__ import annotations

import asyncio
import contextvars
import dataclasses
import datetime as dt
import logging
import math
import random
import re
import time
import uuid
from collections import deque
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass, field
from email.utils import parsedate_to_datetime
from typing import Any, Literal

from oc8.agent import mcp_warm
from oc8.agent.http_tools import HttpLogin
from oc8.agent.mcp_client import (
    MCP_REQUEST_TIMEOUT_SECONDS,
    HttpToolSession,
    McpSession,
    McpToolError,
    open_tool_session,
)
from oc8.agent.run_files import RunFiles, bind_run_files
from oc8.observability import (
    record_mcp_limit,
    record_mcp_retry,
    record_mcp_session_open,
    record_mcp_session_reuse,
    record_mcp_throttled,
)

logger = logging.getLogger(__name__)

#: How long a session may be reused before it is rebuilt, used or not. Not a
#: health measure -- a dead session is caught by its next call raising, or by
#: the ping. It bounds how stale the far system's view of us can get.
MAX_AGE = dt.timedelta(minutes=30)
#: A session idle longer than this is pinged before it is reused. One used
#: moments ago is known to answer: pinging it would add a round trip to a
#: ~50 ms call.
PING_AFTER_IDLE_S = 30.0
#: The longest the background sweep sleeps between two runs.
SWEEP_EVERY_S = 60.0


@dataclass(frozen=True)
class SessionIdentity:
    """Who a session acts as, beyond its environment: the person a call acts
    for, the agent's department and the access right the environment was
    resolved for. Two identities never share a session, even when their
    environments are byte-identical."""

    on_behalf_of: uuid.UUID | None = None
    department_id: uuid.UUID | None = None
    #: A member may hold a read account and a modify account on one
    #: connection. Both are current, so they must not evict each other.
    right: Literal["read", "modify"] | None = None
    #: The saved login or OAuth connection the environment was resolved
    #: from, if any. No part of equality (the fingerprint covers its secret):
    #: kept so deleting the login closes every session started with it
    #: (`close_login`), whoever they act for and whoever owns it.
    login: uuid.UUID | None = field(default=None, compare=False)


#: No person, no department: a shared account.
NOBODY = SessionIdentity()


@dataclass(frozen=True)
class PoolKey:
    """What a pooled session is kept under. `fingerprint` is a digest of the
    whole launch, secrets included; it is never logged or shown."""

    connection_id: uuid.UUID
    identity: SessionIdentity
    fingerprint: str = field(repr=False)
    #: The tenant the connection belongs to, for the per-tenant cap. Implied
    #: by the connection, so it takes no part in equality.
    tenant_id: uuid.UUID | None = field(default=None, compare=False)

    def sibling_of(self, other: PoolKey) -> bool:
        """Same connection and identity, another environment: `other` is stale
        once this one is opened."""
        return (
            self.connection_id == other.connection_id
            and self.identity == other.identity
            and self.fingerprint != other.fingerprint
        )


def pool_key(
    connection_id: uuid.UUID,
    identity: SessionIdentity,
    *,
    command: str,
    args: list[str],
    env: dict[str, str],
    transport: str,
    server_url: str,
    headers: dict[str, str] | None,
    http_tools: list[dict[str, Any]] | None,
    login: HttpLogin | None,
    tenant_id: uuid.UUID | None = None,
) -> PoolKey:
    """The key a session launched with these arguments is pooled under. Every
    argument goes into the fingerprint, the login's secret too (its `repr`
    hides it, so it is read field by field)."""
    digest = mcp_warm.fingerprint(
        command=command,
        args=list(args),
        env=dict(env),
        transport=transport,
        server_url=server_url,
        headers=dict(headers) if headers is not None else None,
        http_tools=http_tools,
        login=dataclasses.asdict(login) if login is not None else None,
    )
    return PoolKey(
        connection_id=connection_id, identity=identity, fingerprint=digest, tenant_id=tenant_id
    )


@dataclass
class CallTiming:
    """Where one call's time went: getting a session, and the call on it.
    `session` says how the session was got, None until the call has one (a
    session that failed to open was never "opened"). `limit_at_start`: the family's
    adaptive limit when the call took its slot; `throttled`: the far system
    throttled it (an attempt of it); `retries`: how often it was sent again."""

    session_ms: int = 0
    call_ms: int = 0
    session: Literal["reused", "opened", "waited"] | None = None
    limit_at_start: int = 0
    throttled: bool = False
    retries: int = 0


# ------------------------------------------------------------ throttling

#: The longest a `Retry-After` holds a family's calls back.
MAX_RETRY_AFTER_S = 60.0
#: Error text that says the far system is limiting us. Only an error's own
#: text is read -- never a successful result -- and it is never logged.
#: "429" counts only as a status (next to "status", "HTTP", "error" or "too
#: many"), and a quota only as a rate quota: "Record 429 does not exist" or
#: "Storage quota exceeded" is an ordinary tool error, not a throttle.
_RATE_LIMIT_TEXT = re.compile(
    r"rate[ -]?limit|too many requests|throttl|try again later"
    r"|\b(?:status|http|error)(?:/\d(?:\.\d)?)?(?:[\s:=#-]*code)?[\s:=#-]*429\b"
    r"|\b429\b[\s:-]*too many"
    r"|\brate[ -]?quota",
    re.IGNORECASE,
)
_THROTTLE_STATUS = frozenset({429, 503})
#: JSON-RPC's request timeout (the MCP SDK's `REQUEST_TIMEOUT`).
_MCP_REQUEST_TIMEOUT = -32001


@dataclass(frozen=True)
class Throttle:
    """The far system throttled a call. `kind="timeout"`: it did not answer
    in time -- for a write, it may still have acted."""

    kind: Literal["rate_limit", "timeout"]
    retry_after_s: float | None = None


def retry_after_seconds(value: object) -> float | None:
    """A `Retry-After` value -- seconds, or an HTTP date -- as seconds from
    now, capped at `MAX_RETRY_AFTER_S`. None when it says nothing usable."""
    if value is None:
        return None
    text = str(value).strip()
    try:
        seconds = float(text)
    except ValueError:
        try:
            when = parsedate_to_datetime(text)
        except (TypeError, ValueError, IndexError):
            return None
        if when.tzinfo is None:
            when = when.replace(tzinfo=dt.UTC)
        seconds = (when - dt.datetime.now(tz=dt.UTC)).total_seconds()
    if seconds != seconds:  # NaN
        return None
    return min(max(seconds, 0.0), MAX_RETRY_AFTER_S)


def _timed_out(exc: BaseException) -> bool:
    if isinstance(exc, TimeoutError):
        return True
    error = getattr(exc, "error", None)
    if getattr(exc, "code", None) == _MCP_REQUEST_TIMEOUT:
        return True
    if getattr(error, "code", None) == _MCP_REQUEST_TIMEOUT:
        return True
    # HttpToolError's own wording for its deadline.
    return getattr(exc, "kind", None) == "unreachable" and "did not answer within" in str(exc)


def _status_and_retry_after(exc: BaseException) -> tuple[int | None, float | None]:
    status = getattr(exc, "status", None)
    raw = getattr(exc, "retry_after", None)
    response = getattr(exc, "response", None)
    if response is not None:
        status = getattr(response, "status_code", status)
        headers = getattr(response, "headers", None)
        if raw is None and headers is not None:
            with suppress(Exception):
                raw = headers.get("retry-after")
    return (status if isinstance(status, int) else None), retry_after_seconds(raw)


def throttle_signal(exc: BaseException) -> Throttle | None:
    """Whether a failed call says the far system is throttling us. Reads the
    exception's type, status, `Retry-After` and own text -- never a secret,
    never a successful result -- and logs nothing."""
    from oc8.agent.elicitation import ElicitationNeeded

    if isinstance(exc, ElicitationNeeded):
        return None
    if _timed_out(exc):
        return Throttle("timeout")
    status, retry_after = _status_and_retry_after(exc)
    if status in _THROTTLE_STATUS or retry_after is not None:
        return Throttle("rate_limit", retry_after)
    if _RATE_LIMIT_TEXT.search(str(exc)):
        return Throttle("rate_limit")
    return None


#: The most one call waits, in all, for Retry-After holds and backoff: as
#: long as one request may take.
MAX_HOLD_S = MCP_REQUEST_TIMEOUT_SECONDS


class _HeldTooLong(Exception):
    """A call would wait past `MAX_HOLD_S` for its family's Retry-After."""

    def __init__(self, retry_after_s: float) -> None:
        super().__init__("held too long")
        self.retry_after_s = retry_after_s


#: How long a throttled read waits before each retry when the far system
#: sent no `Retry-After` (with jitter): two retries at most.
RETRY_BACKOFF_S = (0.5, 1.5)


class McpThrottled(McpToolError):
    """The far system throttled a call oc8 will not send again by itself: a
    write, or a read already retried twice. A tool error: the session is
    fine, and the model reads what to do."""

    def __init__(self, system: str, retry_after_s: float | None, detail: str = "") -> None:
        wait_s = max(1, math.ceil(retry_after_s or RETRY_BACKOFF_S[-1]))
        who = system or "the far system"
        message = f"Throttled by {who}: try again later (retry after {wait_s}s)."
        if detail:
            message += f" It said: {detail[:300]}"
        super().__init__(message)
        self.retry_after_s = retry_after_s


def counts_as_read(
    *,
    account_right: str | None,
    call_right: str | None,
    annotations: Mapping[str, Any] | None,
    classified: bool = False,
) -> bool:
    """Whether a call may be retried when throttled: the account it runs
    under can only read, the connection classifies the tool as a read, or
    -- only for a tool the connection does not classify (`classified`
    False, `authz.pdp.classifies`) -- the tool itself declares
    `readOnlyHint: true`. The far server's hint never overrules the
    connection's own classification. Everything else is a write, which is
    never sent twice by oc8."""
    if account_right == "read" or call_right == "read":
        return True
    if classified:
        return False
    return isinstance(annotations, Mapping) and annotations.get("readOnlyHint") is True


def _backoff_s(attempt: int) -> float:
    base = RETRY_BACKOFF_S[min(attempt, len(RETRY_BACKOFF_S) - 1)]
    return base * random.uniform(0.85, 1.15)


class AdaptiveLimit:
    """How many calls one key family may have in flight (AIMD).

    Grows by one after each round of `value` successful calls, up to
    `maximum`; halves (never below one) on a throttle, at most once per
    `DECREASE_WINDOW_S`, so one burst of throttled calls counts once. A call
    slower than `SPIKE_FACTOR` times the family's average latency (an EWMA
    over at least `MIN_SAMPLES` calls) is congestion too, at most once per
    `value` calls. A `Retry-After` holds every new call back until it
    passes (`blocked_for`)."""

    DECREASE_WINDOW_S = 1.0
    EWMA_ALPHA = 0.2
    SPIKE_FACTOR = 3.0
    MIN_SAMPLES = 5

    def __init__(
        self, *, initial: int, maximum: int, clock: Callable[[], float] = time.monotonic
    ) -> None:
        self.maximum = max(1, maximum)
        self.value = min(max(1, initial), self.maximum)
        self._clock = clock
        self._successes = 0
        self._last_decrease: float | None = None
        self._ewma: float | None = None
        self._samples = 0
        self._since_spike = 0
        self._blocked_until = 0.0

    def succeeded(self, latency_s: float | None = None, *, window_full: bool = True) -> bool:
        """A call returned. True when its latency counted as congestion and
        lowered the limit. `window_full`: the family had as many calls in
        flight as the limit when this one started -- a limit never reached
        says nothing about a bigger one, so only then does it grow."""
        if latency_s is not None and self._spike(latency_s):
            return self.decrease()
        if not window_full:
            return False
        self._successes += 1
        if self._successes >= self.value:
            self._successes = 0
            self.value = min(self.maximum, self.value + 1)
        return False

    def throttled(self, retry_after_s: float | None = None) -> None:
        """The far system throttled a call."""
        self.decrease()
        if retry_after_s:
            until = self._clock() + min(retry_after_s, MAX_RETRY_AFTER_S)
            self._blocked_until = max(self._blocked_until, until)

    def decrease(self) -> bool:
        """Halve, unless it was halved less than a window ago."""
        now = self._clock()
        if self._last_decrease is not None and now - self._last_decrease < self.DECREASE_WINDOW_S:
            return False
        self._last_decrease = now
        self.value = max(1, self.value // 2)
        self._successes = 0
        return True

    def blocked_for(self) -> float:
        """Seconds until a `Retry-After` lets new calls through."""
        return max(0.0, self._blocked_until - self._clock())

    def _spike(self, latency_s: float) -> bool:
        self._since_spike += 1
        spike = (
            self._ewma is not None
            and self._samples >= self.MIN_SAMPLES
            and latency_s > self.SPIKE_FACTOR * self._ewma
            and self._since_spike >= self.value
        )
        self._ewma = (
            latency_s
            if self._ewma is None
            else self.EWMA_ALPHA * latency_s + (1 - self.EWMA_ALPHA) * self._ewma
        )
        self._samples += 1
        if spike:
            self._since_spike = 0
        return spike


@dataclass(frozen=True)
class PoolLimits:
    #: Sessions one key may hold at once.
    per_key: int
    #: A session unused for longer is closed.
    idle: dt.timedelta
    #: The most sessions kept in this process.
    cap: int
    #: Where a key family's adaptive limit of calls in flight starts.
    limit_initial: int = 2
    #: The most calls in flight one key family may reach.
    limit_max: int = 16
    #: The most sessions one tenant may hold; None: no cap of its own.
    per_tenant: int | None = None


def _limits() -> PoolLimits:
    from oc8.config import get_settings

    settings = get_settings()
    return PoolLimits(
        per_key=settings.mcp_sessions_per_login,
        idle=dt.timedelta(seconds=settings.mcp_session_idle_s),
        cap=settings.mcp_sessions_max,
        limit_initial=settings.mcp_limit_initial,
        limit_max=settings.mcp_limit_max,
        per_tenant=settings.mcp_sessions_per_tenant,
    )


def _capacity(key: PoolKey) -> int:
    """How many calls `key` may have in flight right now: its family's
    adaptive limit, and no more than its sessions can serve at once. Read on
    every acquire."""
    lane = _LANES.get(key)
    per_session = lane.per_session if lane is not None else 1
    return min(_limit_of(key).value, _limits().per_key * per_session)


def _family(key: PoolKey) -> tuple[uuid.UUID, SessionIdentity]:
    return (key.connection_id, key.identity)


def _limit_of(key: PoolKey) -> AdaptiveLimit:
    """The adaptive limit of `key`'s family, made when first asked for."""
    family = _family(key)
    limit = _FAMILIES.get(family)
    if limit is None:
        limits = _limits()
        limit = AdaptiveLimit(
            initial=limits.limit_initial,
            maximum=limits.limit_max,
            clock=lambda: _monotonic(),
        )
        _FAMILIES[family] = limit
    return limit


class McpSessionFailed(RuntimeError):
    """A session could not be opened. A plain exception on purpose: the failure
    it replaces was a `CancelledError`, which is not an `Exception` and so
    escaped every handler between the pool and the request."""


#: Set on an exception raised while a session was being OPENED -- before any
#: tool call was sent. A usage limit gives a call's count back only for such a
#: failure; one that reached the tool keeps it, since the far system may have
#: acted before it failed (`oc8.agent.harness.stages.b_usage_limit`).
_NOT_REACHED = "_oc8_tool_not_reached"


def mark_not_reached(exc: BaseException) -> BaseException:
    """Mark `exc` as raised before the tool was reached, and return it."""
    try:
        setattr(exc, _NOT_REACHED, True)
    except (AttributeError, TypeError):  # an exception type that takes no attributes
        pass
    return exc


def never_reached_the_tool(exc: BaseException) -> bool:
    """True for a failure that happened before any tool call was sent."""
    return bool(getattr(exc, _NOT_REACHED, False))


def changed_nothing(exc: BaseException) -> bool:
    """True for a failure that provably left the far system as it was: the call
    was never sent, or the tool said so (`mcp_client.NOTHING_CHANGED_META`)."""
    return never_reached_the_tool(exc) or getattr(exc, "nothing_changed", False) is True


@dataclass
class _Live:
    session: McpSession | HttpToolSession
    opened_at: dt.datetime
    #: The task that entered the session and is the only one that may leave it.
    owner: asyncio.Task[None]
    #: Set to ask the owner to close.
    stop: asyncio.Event
    last_used: dt.datetime
    #: Calls running on it now, at most its lane's `per_session`. A busy
    #: session is never closed under a call.
    in_flight: int = 0
    #: Takes no new call, and is closed when its last call returns: its key
    #: went stale, its connection was closed, or a call on it failed below
    #: the tool level, while other calls were still running on it.
    retired: bool = False
    #: Being pinged: no other call joins it until it answered.
    pinging: bool = False

    @property
    def busy(self) -> bool:
        return self.in_flight > 0


@dataclass
class _Opening:
    """A session being opened. Calls may count on its free slots instead of
    opening one more: `ready` gets the session, or None when it failed."""

    ready: asyncio.Future[_Live | None]
    slots: int
    #: Calls counting on it, its opener included.
    claimed: int = 1


@dataclass
class _Lane:
    """The sessions of one key, and the slots its calls take."""

    loop: asyncio.AbstractEventLoop
    sessions: list[_Live] = field(default_factory=list)
    #: How many calls one session of this key serves at once (the
    #: connection's `concurrent_calls`), as its latest call declared it.
    per_session: int = 1
    opening: list[_Opening] = field(default_factory=list)
    #: Calls holding a slot of this key.
    in_use: int = 0
    #: Calls waiting for a slot, until they hold one.
    waiting: int = 0
    waiters: deque[asyncio.Future[None]] = field(default_factory=deque)


#: Per process. The gateway, the isolated step API and the in-process engine each
#: keep their own, which is correct: a session belongs to the process holding the
#: pipe, and sharing one across processes would need a broker nobody needs. No
#: lock: nothing below awaits while it reads or changes this.
_LANES: dict[PoolKey, _Lane] = {}
#: The background sweep of this process's event loop, while the pool holds
#: anything.
_REAPER: asyncio.Task[None] | None = None
#: Closes running in the background, off the calls' critical path
#: (`drain_closes` awaits them).
_CLOSING: set[asyncio.Task[None]] = set()
#: The fingerprint each (connection, identity) last opened a session with.
#: A session of another fingerprint is stale: one still opening when a newer
#: one arrived is retired as soon as it is opened.
_CURRENT: dict[tuple[uuid.UUID, SessionIdentity], str] = {}
#: The adaptive limit of each (connection, identity), for as long as it has
#: a session: learned across runs, forgotten with its last session.
_FAMILIES: dict[tuple[uuid.UUID, SessionIdentity], AdaptiveLimit] = {}
#: How the pool waits, and its clock for limits and Retry-After (seams for
#: tests).
_sleep = asyncio.sleep


def _monotonic() -> float:
    return time.monotonic()


async def _own(
    command: str,
    args: list[str],
    env: dict[str, str],
    ready: asyncio.Future[McpSession | HttpToolSession],
    stop: asyncio.Event,
    *,
    transport: str = "stdio",
    server_url: str = "",
    headers: dict[str, str] | None = None,
    http_tools: list[dict[str, Any]] | None = None,
    login: HttpLogin | None = None,
) -> None:
    """Hold one session open for its whole life, in ONE task.

    The reason this task exists is a bug that cost an agent everything it had.
    The session used to be entered with a bare `await session.__aenter__()` in
    whichever request happened to open it, and left later from a different one.
    That works right up until the far system fails: the MCP stdio client is
    built on an anyio task group, and its cancel scope belongs to the task that
    entered it. A failure cancels that scope -- which means it cancels the
    REQUEST that opened it, with a `CancelledError` that is not an `Exception`
    and therefore slips through every `except Exception` on the way out.

    Observed live 2026-07-30: an Odoo endpoint answered 404, and the agent lost
    not only Odoo but its memory, its knowledge and every skill -- the whole
    tools/list 500'd -- then reported "no tool is available to me", which reads
    like a misconfiguration and was not one.

    So the session is entered and left here, in a task of its own. When the far
    system fails, THIS task is cancelled and the caller sees a plain exception.
    """
    try:
        session_cm = open_tool_session(
            transport=transport,
            command=command,
            args=args,
            server_url=server_url,
            headers=headers,
            http_tools=http_tools,
            login=login,
            env=env,
        )
        async with await session_cm as session:
            ready.set_result(session)
            await stop.wait()
    except BaseException as exc:  # reported to the caller through `ready`
        if not ready.done():
            ready.set_exception(exc)


async def _start(
    connection_id: uuid.UUID,
    **kwargs: Any,
) -> _Live:
    """`_open`, with any failure marked as one that never reached a tool,
    and the handshake's time metered (by transport only)."""
    started = time.perf_counter()
    try:
        live = await _open(connection_id, **kwargs)
    except Exception as exc:
        mark_not_reached(exc)
        raise
    record_mcp_session_open(
        ms=(time.perf_counter() - started) * 1000,
        transport=str(kwargs.get("transport") or "stdio"),
    )
    return live


async def _open(
    connection_id: uuid.UUID,
    *,
    command: str,
    args: list[str],
    env: dict[str, str],
    stamp: dt.datetime,
    transport: str = "stdio",
    server_url: str = "",
    headers: dict[str, str] | None = None,
    http_tools: list[dict[str, Any]] | None = None,
    login: HttpLogin | None = None,
) -> _Live:
    """Open a session and return it, or raise what the far system raised. The
    caller decides whether it is pooled; it is owned by its own task either
    way (that is what `_own` is for and has nothing to do with pooling)."""
    loop = asyncio.get_running_loop()
    ready: asyncio.Future[McpSession | HttpToolSession] = loop.create_future()
    stop = asyncio.Event()
    # In a context of its own: the owner outlives the call that opened it and
    # must carry nothing of it (no run's files).
    owner = loop.create_task(
        _own(
            command,
            args,
            env,
            ready,
            stop,
            transport=transport,
            server_url=server_url,
            headers=headers,
            http_tools=http_tools,
            login=login,
        ),
        context=contextvars.Context(),
    )
    try:
        session = await ready
    except asyncio.CancelledError:
        stop.set()
        owner.cancel()
        # Whose cancellation was it? If the owner is already finished, the far
        # system took itself down and the caller must see a normal failure it can
        # handle -- a CancelledError would sail through every `except Exception`
        # between here and the request handler, which is the bug this whole file
        # was rewritten for. If the owner is still alive, WE are the ones being
        # cancelled and that must be honoured.
        if not owner.done():
            raise
        raise McpSessionFailed(f"connection {connection_id} closed while starting") from None
    except BaseException:
        stop.set()
        owner.cancel()
        raise
    return _Live(session=session, opened_at=stamp, owner=owner, stop=stop, last_used=stamp)


async def _close(entry: _Live, connection_id: uuid.UUID, why: str) -> None:
    """Ask the owner to let go, and wait for it. Never leaves the owner running:
    a session nobody closes is a subprocess nobody reaps."""
    entry.stop.set()
    try:
        await asyncio.wait_for(asyncio.shield(entry.owner), timeout=10)
    except Exception:  # a bridge that will not close cleanly is still gone
        entry.owner.cancel()
        logger.debug("closing session for %s (%s) raised", connection_id, why, exc_info=True)


async def _close_each(entries: list[tuple[PoolKey, _Live]], why: str) -> None:
    # Every owner is asked to stop before the first is awaited: a cancel
    # part-way through must not leave the rest open.
    for _key, entry in entries:
        entry.stop.set()
    for key, entry in entries:
        await _close(entry, key.connection_id, why)


def _close_soon(entries: list[tuple[PoolKey, _Live]], why: str) -> asyncio.Task[None] | None:
    """Close `entries` in a task of their own, in an empty context. Their
    owners are asked to stop at once; nothing a caller does (a cancel) can
    leave one of them open."""
    if not entries:
        return None
    for _key, entry in entries:
        entry.stop.set()
    task = asyncio.get_running_loop().create_task(
        _close_each(entries, why), context=contextvars.Context()
    )
    _CLOSING.add(task)
    task.add_done_callback(_CLOSING.discard)
    return task


async def _close_now(entries: list[tuple[PoolKey, _Live]], why: str) -> None:
    """Close `entries` and wait for it. A cancel stops the waiting, not the
    closing."""
    task = _close_soon(entries, why)
    if task is not None:
        await asyncio.shield(task)


async def drain_closes() -> None:
    """Wait until every background close of this event loop has finished.
    For tests and `close_all`."""
    current = asyncio.get_running_loop()
    while True:
        pending = [t for t in _CLOSING if not t.done() and t.get_loop() is current]
        if not pending:
            return
        await asyncio.wait(pending)


# ------------------------------------------------------------ bookkeeping
#
# Every function in this section is synchronous: the dicts and lists change
# with no await in between, and what is to be closed is returned to the
# caller, which closes it afterwards.


def _running_loop() -> asyncio.AbstractEventLoop | None:
    try:
        return asyncio.get_running_loop()
    except RuntimeError:
        return None


def _lanes_here() -> list[tuple[PoolKey, _Lane]]:
    """The lanes of the running event loop (all of them outside one)."""
    current = _running_loop()
    return [(k, lane) for k, lane in _LANES.items() if current is None or lane.loop is current]


def _drop_foreign_lanes() -> None:
    """Forget lanes left by an event loop other than this one (tests run one
    per test): their tasks cannot be awaited from here, only dropped."""
    current = _running_loop()
    for key, lane in list(_LANES.items()):
        if lane.loop is not current:
            _LANES.pop(key, None)


def _lane_for(key: PoolKey) -> _Lane:
    current = asyncio.get_running_loop()
    lane = _LANES.get(key)
    if lane is None or lane.loop is not current:
        lane = _Lane(loop=current)
        _LANES[key] = lane
    return lane


def _prune(key: PoolKey, lane: _Lane) -> None:
    """Forget a lane nobody holds, waits on or has a session in."""
    if lane.sessions or lane.in_use or lane.waiting:
        return
    if _LANES.get(key) is lane:
        _LANES.pop(key, None)
    group = (key.connection_id, key.identity)
    if not any((k.connection_id, k.identity) == group for k in _LANES):
        _CURRENT.pop(group, None)


def _stale(key: PoolKey) -> bool:
    """A newer environment was opened for `key`'s connection and identity."""
    current = _CURRENT.get((key.connection_id, key.identity))
    return current is not None and current != key.fingerprint


def _spent(live: _Live, stamp: dt.datetime, limits: PoolLimits) -> bool:
    return (
        live.retired
        or live.owner.done()
        or stamp - live.opened_at > MAX_AGE
        or stamp - live.last_used > limits.idle
    )


def _wake(key: PoolKey, lane: _Lane) -> None:
    """Hand the free slots to waiting calls, first come first served. The slot
    is taken for the waiter here, so a fresh caller cannot snatch it before
    the waiter runs."""
    while lane.waiters and lane.in_use < _capacity(key):
        waiter = lane.waiters.popleft()
        if not waiter.done():
            waiter.set_result(None)
            lane.in_use += 1


def _give_slot(key: PoolKey, lane: _Lane) -> None:
    """Give a slot back: to the next waiting call, else to the lane."""
    lane.in_use -= 1
    _wake(key, lane)
    _prune(key, lane)


def _detach_idle(key: PoolKey, lane: _Lane) -> list[tuple[PoolKey, _Live]]:
    """Take every idle session out of `lane` and retire the busy ones."""
    gone: list[tuple[PoolKey, _Live]] = []
    kept: list[_Live] = []
    for live in lane.sessions:
        if live.busy:
            live.retired = True
            kept.append(live)
        else:
            gone.append((key, live))
    lane.sessions = kept
    return gone


def _evict_siblings(key: PoolKey) -> list[tuple[PoolKey, _Live]]:
    """A new environment for `key`'s connection and identity makes the older
    ones stale: idle sessions go now, busy ones when their call returns."""
    gone: list[tuple[PoolKey, _Live]] = []
    for other, lane in _lanes_here():
        if key.sibling_of(other):
            gone += _detach_idle(other, lane)
            _prune(other, lane)
    return gone


def _over_cap() -> list[tuple[PoolKey, _Live]]:
    """The least recently used idle sessions above the cap -- each tenant's
    own first, then the process's -- taken out."""
    limits = _limits()
    gone: list[tuple[PoolKey, _Live]] = []
    if limits.per_tenant is not None:
        tenants = {key.tenant_id for key, _lane in _lanes_here() if key.tenant_id is not None}
        for tenant in tenants:
            gone += _trim(limits.per_tenant, lambda key, t=tenant: key.tenant_id == t)
    return gone + _trim(limits.cap, lambda key: True)


def _trim(cap: int, counts: Callable[[PoolKey], bool]) -> list[tuple[PoolKey, _Live]]:
    """Take the least recently used idle sessions of the keys `counts`
    selects out, until they hold no more than `cap`. A busy one never."""
    lanes = [(key, lane) for key, lane in _lanes_here() if counts(key)]
    total = sum(len(lane.sessions) for _key, lane in lanes)
    if total <= cap:
        return []
    idle = sorted(
        ((key, lane, live) for key, lane in lanes for live in lane.sessions if not live.busy),
        key=lambda item: item[2].last_used,
    )
    gone: list[tuple[PoolKey, _Live]] = []
    for key, lane, live in idle[: total - cap]:
        lane.sessions.remove(live)
        gone.append((key, live))
        _prune(key, lane)
    return gone


def _release(
    key: PoolKey, lane: _Lane, live: _Live, *, keep: bool, at: dt.datetime
) -> list[tuple[PoolKey, _Live]]:
    """A call is done with `live`. `keep=False`: the call may have left it
    unusable, so it takes no new call. Returns the session when it must be
    closed now -- never while another call still runs on it; that call
    closes it when it returns."""
    live.in_flight -= 1
    pooled = _LANES.get(key) is lane
    if not keep or not pooled or live.owner.done() or _stale(key):
        live.retired = True
    if not live.retired:
        live.last_used = max(live.last_used, at)
        return []
    if live.in_flight > 0:
        return []
    if live in lane.sessions:
        lane.sessions.remove(live)
    return [(key, live)]


def _check_in(
    key: PoolKey, lane: _Lane, live: _Live, *, keep: bool, at: dt.datetime
) -> list[tuple[PoolKey, _Live]]:
    """Hand a session back after its call and give up the call's slot.
    Returns the session itself when it must be closed instead."""
    gone = _release(key, lane, live, keep=keep, at=at)
    _give_slot(key, lane)
    return gone


# ------------------------------------------------------------ the lanes


async def _take_slot(key: PoolKey, lane: _Lane) -> bool:
    """Hold one of `key`'s slots; True when the call had to wait for it."""
    if not lane.waiters and lane.in_use < _capacity(key):
        lane.in_use += 1
        return False
    waiter: asyncio.Future[None] = lane.loop.create_future()
    lane.waiters.append(waiter)
    lane.waiting += 1
    try:
        await waiter  # `_wake` took the slot for us
    except asyncio.CancelledError:
        lane.waiting -= 1
        if waiter.done() and not waiter.cancelled():
            _give_slot(key, lane)  # handed a slot, then cancelled: pass it on
        else:
            with suppress(ValueError):
                lane.waiters.remove(waiter)
            _prune(key, lane)
        raise
    lane.waiting -= 1
    return True


def _sweep_detach(stamp: dt.datetime) -> list[tuple[PoolKey, _Live]]:
    """Take every idle, spent session out of its lane, and forget the limit
    of every family left without a session."""
    limits = _limits()
    _drop_foreign_lanes()
    gone: list[tuple[PoolKey, _Live]] = []
    for key, lane in _lanes_here():
        kept: list[_Live] = []
        for live in lane.sessions:
            if not live.busy and _spent(live, stamp, limits):
                gone.append((key, live))
            else:
                kept.append(live)
        lane.sessions = kept
        _prune(key, lane)
    _forget_families()
    return gone


def _forget_families() -> None:
    """Forget the adaptive limit of each family without a lane. Not sooner:
    a call that failed and dropped the family's only session must not reset
    what the failure taught it. Kept while a Retry-After holds."""
    held = {_family(key) for key in _LANES}
    for family, limit in list(_FAMILIES.items()):
        if family not in held and not limit.blocked_for():
            _FAMILIES.pop(family, None)


def _free_session(key: PoolKey, lane: _Lane, stamp: dt.datetime) -> _Live | None:
    """The least recently used session of `lane` with a free slot. Idle
    spent or stale sessions are taken out and closed in the background;
    busy ones are retired, to close when their calls return."""
    limits = _limits()
    stale: list[tuple[PoolKey, _Live]] = []
    found: _Live | None = None
    for live in sorted(lane.sessions, key=lambda entry: entry.last_used):
        if live.retired or live.pinging or live.in_flight >= lane.per_session:
            continue
        if _spent(live, stamp, limits) or _stale(key):
            if live.busy:
                live.retired = True
            else:
                stale.append((key, live))
        elif found is None:
            found = live
    for _key, live in stale:
        lane.sessions.remove(live)
    _close_soon(stale, "idle or aged")
    return found


async def _claim_opening(lane: _Lane) -> _Live | None:
    """Count on a free slot of a session still opening, and wait for it.
    None when there is none to count on, or the session did not open."""
    opening = next((o for o in lane.opening if o.claimed < o.slots), None)
    if opening is None:
        return None
    opening.claimed += 1
    try:
        # Shielded: a cancel of this call must not cancel the opener's future.
        live = await asyncio.shield(opening.ready)
    except asyncio.CancelledError:
        opening.claimed -= 1
        raise
    if (
        live is None
        or live.retired
        or live.owner.done()
        or live not in lane.sessions
        or live.in_flight >= lane.per_session
    ):
        return None
    live.in_flight += 1
    return live


async def _check_out(
    key: PoolKey,
    lane: _Lane,
    launch: dict[str, Any],
    stamp: dt.datetime,
    *,
    warm: bool = False,
) -> tuple[_Live, bool]:
    """A session for a call holding one of `key`'s slots: a free slot of a
    live session (the least recently used), else of one still opening, else
    a new session. True when it was opened. Closing what it finds stale runs
    in the background, off the call's critical path.

    `warm`: a warm-up opens the session and lets go of it as soon as it is
    open. It claims none of its slots while it opens, so a call that comes
    meanwhile waits for this session instead of opening another."""
    while True:
        found = _free_session(key, lane, stamp)
        if found is None:
            claimed = await _claim_opening(lane) if lane.opening else None
            if claimed is not None:
                claimed.last_used = max(claimed.last_used, stamp)
                return claimed, False
            if lane.opening and any(o.claimed < o.slots for o in lane.opening):
                continue
            break
        found.in_flight += 1
        if found.in_flight == 1 and (stamp - found.last_used).total_seconds() > PING_AFTER_IDLE_S:
            # Idle a while: is it still there? One in use is known to be.
            found.pinging = True
            try:
                alive = await mcp_warm.answers_ping(found.session, found.owner)
            except BaseException:
                found.pinging = False
                _close_soon(_release(key, lane, found, keep=False, at=stamp), "cancelled in a ping")
                raise
            found.pinging = False
            if not alive:
                _close_soon(_release(key, lane, found, keep=False, at=stamp), "no answer to a ping")
                continue
        found.last_used = max(found.last_used, stamp)
        return found, False

    _CURRENT[(key.connection_id, key.identity)] = key.fingerprint
    _close_soon(_evict_siblings(key), "a newer environment")
    opening = _Opening(
        ready=lane.loop.create_future(), slots=lane.per_session, claimed=0 if warm else 1
    )
    lane.opening.append(opening)
    try:
        live = await _start(key.connection_id, stamp=stamp, **launch)
    except BaseException:
        lane.opening.remove(opening)
        opening.ready.set_result(None)
        raise
    live.in_flight = 1
    lane.sessions.append(live)
    lane.opening.remove(opening)
    opening.ready.set_result(live)
    try:
        if _stale(key):
            # A newer environment arrived while this one was opening: it
            # serves this call and closes after it.
            live.retired = True
        _ensure_reaper()
        _close_soon(_sweep_detach(stamp), "swept")
        _close_soon(_over_cap(), "over the cap")
    except BaseException:
        _close_soon(_release(key, lane, live, keep=False, at=stamp), "cancelled while opening")
        raise
    return live, True


@asynccontextmanager
async def _lease(
    key: PoolKey,
    launch: dict[str, Any],
    *,
    now: dt.datetime | None,
    timing: CallTiming | None,
    concurrent_calls: int = 1,
    hold_until: float | None = None,
    warm: bool = False,
) -> AsyncIterator[tuple[_Live, bool]]:
    """A session of `key` for one use, and whether the family's window was
    full when the use started. Handed back afterwards, unless the use
    raised below the tool level or was cancelled -- that may have left the
    pipe unusable -- or the session was retired meanwhile.

    `warm`: the use is a warm-up (`_check_out`).

    `hold_until` (on `_monotonic`): the latest a Retry-After may hold the
    use; one holding longer raises `_HeldTooLong` instead."""
    started = time.perf_counter()
    _drop_foreign_lanes()
    # A `Retry-After` holds every new call of the family back until it passes.
    await _hold(key, hold_until)
    lane = _lane_for(key)
    lane.per_session = max(1, concurrent_calls)
    waited = await _take_slot(key, lane)
    try:
        # And a call that was queued when it came: woken by the throttled
        # call's check-in, it must still wait -- holding its slot, so the
        # queue keeps its order.
        await _hold(key, hold_until)
    except BaseException:
        _give_slot(key, lane)
        raise
    limit_at_start = _limit_of(key).value
    window_full = lane.in_use >= limit_at_start
    if not warm:
        # A warm-up is no call: it says nothing about the limit.
        record_mcp_limit(limit_at_start)
    # Stamped once the call holds a slot, not when it started waiting.
    stamp = now or dt.datetime.now(tz=dt.UTC)
    try:
        live, opened = await _check_out(key, lane, launch, stamp, warm=warm)
    except BaseException:
        _give_slot(key, lane)
        raise
    if not opened and not warm:
        record_mcp_session_reuse(transport=str(launch.get("transport") or "stdio"))
    if timing is not None:
        timing.session = "waited" if waited else "opened" if opened else "reused"
        # Summed over a call's attempts; the limit is the first attempt's.
        timing.session_ms += int((time.perf_counter() - started) * 1000)
        if not timing.limit_at_start:
            timing.limit_at_start = limit_at_start
    keep = True
    try:
        yield live, window_full
    except Exception as exc:
        # A failure the far system reported for this one call leaves the
        # session fine, and so does a rate limit: the pipe answered. Anything
        # else may have poisoned it: every later call would fail the same
        # way, and dropping it costs one handshake.
        signal = throttle_signal(exc)
        keep = mcp_warm._tool_level(exc) or (signal is not None and signal.kind == "rate_limit")
        raise
    except BaseException:
        keep = False
        raise
    finally:
        at = now or dt.datetime.now(tz=dt.UTC)
        own = _check_in(key, lane, live, keep=keep, at=at)
        _close_soon(_over_cap(), "over the cap")
        await _close_now(own, "returned")


async def _hold(key: PoolKey, hold_until: float | None) -> None:
    """Wait while a Retry-After holds `key`'s family; raise `_HeldTooLong`
    rather than wait past `hold_until`."""
    while (blocked_s := _limit_of(key).blocked_for()) > 0:
        if hold_until is not None and _monotonic() + blocked_s > hold_until:
            raise _HeldTooLong(blocked_s)
        await _sleep(blocked_s)


@asynccontextmanager
async def _single_use(
    key: PoolKey, launch: dict[str, Any], *, stamp: dt.datetime
) -> AsyncIterator[McpSession | HttpToolSession]:
    """A session for exactly one use, then closed. The pooled sessions of its
    own key are dropped first: they were started with an environment we have
    now decided not to trust. Other identities' sessions are not touched."""
    lane = _LANES.get(key)
    if lane is not None and lane.loop is _running_loop():
        stale = _detach_idle(key, lane)
        _prune(key, lane)
        await _close_now(stale, "environment expires")
    entry = await _start(key.connection_id, stamp=stamp, **launch)
    try:
        yield entry.session
    finally:
        await _close_now([(key, entry)], "single use")


async def _use[T](
    connection_id: uuid.UUID,
    identity: SessionIdentity,
    launch: dict[str, Any],
    use: Callable[[McpSession | HttpToolSession], Awaitable[T]],
    *,
    now: dt.datetime | None,
    reusable: bool,
    timing: CallTiming | None = None,
    concurrent_calls: int = 1,
    adaptive: bool = False,
    tenant_id: uuid.UUID | None = None,
    hold_until: float | None = None,
    warm: bool = False,
) -> T:
    """Run `use` on a session of the key. `adaptive`: the use is a tool
    call, whose outcome and latency feed the family's adaptive limit.
    `warm`: the use is a warm-up (`_check_out`)."""
    key = pool_key(connection_id, identity, tenant_id=tenant_id, **launch)
    if not reusable:
        started = time.perf_counter()
        stamp = now or dt.datetime.now(tz=dt.UTC)
        async with _single_use(key, launch, stamp=stamp) as session:
            if timing is not None:
                timing.session = "opened"
                timing.session_ms += int((time.perf_counter() - started) * 1000)
            return await _timed(use(session), timing)
    async with _lease(
        key,
        launch,
        now=now,
        timing=timing,
        concurrent_calls=concurrent_calls,
        hold_until=hold_until,
        warm=warm,
    ) as (live, window_full):
        if not adaptive:
            return await _timed(use(live.session), timing)
        started = time.perf_counter()
        try:
            result = await _timed(use(live.session), timing)
        except Exception as exc:
            signal = throttle_signal(exc)
            if signal is not None:
                # Before the slot is given back: a waiter is woken under the
                # lowered limit.
                _limit_of(key).throttled(signal.retry_after_s)
                record_mcp_throttled(signal.kind)
                if timing is not None:
                    timing.throttled = True
            raise
        if _limit_of(key).succeeded(time.perf_counter() - started, window_full=window_full):
            record_mcp_throttled("latency")
        return result


async def _timed[T](work: Awaitable[T], timing: CallTiming | None) -> T:
    started = time.perf_counter()
    try:
        return await work
    finally:
        if timing is not None:
            timing.call_ms += int((time.perf_counter() - started) * 1000)


def _launch(
    command: str,
    args: list[str],
    env: dict[str, str],
    *,
    transport: str = "stdio",
    server_url: str = "",
    headers: dict[str, str] | None = None,
    http_tools: list[dict[str, Any]] | None = None,
    login: HttpLogin | None = None,
) -> dict[str, Any]:
    return {
        "command": command,
        "args": args,
        "env": env,
        "transport": transport,
        "server_url": server_url,
        "headers": headers,
        "http_tools": http_tools,
        "login": login,
    }


# ------------------------------------------------------------ the sweep


async def sweep(now: dt.datetime | None = None) -> int:
    """Close every idle session that is spent (idle too long, aged, dead or
    retired) and return how many. A busy session is never touched."""
    gone = _sweep_detach(now or dt.datetime.now(tz=dt.UTC))
    await _close_now(gone, "swept")
    return len(gone)


def _sweep_every_s() -> float:
    return min(SWEEP_EVERY_S, _limits().idle.total_seconds() / 2)


def _ensure_reaper() -> None:
    """Start this event loop's background sweep unless it runs. In a context
    of its own: it must carry nothing of the call that happened to start it
    (no run's files)."""
    global _REAPER
    current = asyncio.get_running_loop()
    if _REAPER is not None and not _REAPER.done() and _REAPER.get_loop() is current:
        return
    _REAPER = current.create_task(_reap(), context=contextvars.Context())


async def _reap() -> None:
    """Sweep now and then, until the pool is empty."""
    global _REAPER
    try:
        while True:
            await asyncio.sleep(_sweep_every_s())
            try:
                await sweep()
            except Exception:
                logger.warning("sweeping the MCP session pool failed", exc_info=True)
            if not _lanes_here():
                return
    finally:
        if _REAPER is asyncio.current_task():
            _REAPER = None


# ------------------------------------------------------------ public


async def call(
    connection_id: uuid.UUID,
    *,
    command: str,
    args: list[str],
    env: dict[str, str],
    tool: str,
    arguments: dict[str, Any],
    transport: str = "stdio",
    server_url: str = "",
    headers: dict[str, str] | None = None,
    http_tools: list[dict[str, Any]] | None = None,
    login: HttpLogin | None = None,
    now: dt.datetime | None = None,
    reusable: bool = True,
    files: RunFiles | None = None,
    identity: SessionIdentity,
    timing: CallTiming | None = None,
    concurrent_calls: int = 1,
    read: bool = False,
    system: str = "",
    tenant_id: uuid.UUID | None = None,
) -> str:
    """Run one tool call on a session of this connection, identity and
    environment, reusing one where possible.

    `files` is the run the call belongs to: binary content it returns becomes
    that run's files, and file arguments resolve against them
    (oc8.agent.run_files). A session serves many runs, so this is bound per
    call, in the caller's task, never per session.

    Raises whatever the bridge raises, having first dropped the session when
    the failure was below the tool level, so the next caller starts a fresh
    one. Callers already turn an exception here into a readable tool error;
    hiding it would only lose the reason.

    `reusable=False` opens a session for this call alone and closes it after,
    dropping the pooled sessions of the same key first. `timing`, when given,
    is filled in with where the call's time went.

    `read`: the call only reads (`counts_as_read`). A rate-limited read is
    sent again at most twice; a rate-limited write raises `McpThrottled`
    naming `system`. A timed-out call raises as it is and is never sent
    twice, read or write.
    """
    launch = _launch(
        command,
        args,
        env,
        transport=transport,
        server_url=server_url,
        headers=headers,
        http_tools=http_tools,
        login=login,
    )

    async def run(session: McpSession | HttpToolSession) -> str:
        return await session.call(tool, arguments)

    # All the waiting this call does for Retry-After and backoff ends here.
    hold_until = _monotonic() + MAX_HOLD_S
    attempt = 0
    while True:
        try:
            with bind_run_files(files):
                return await _use(
                    connection_id,
                    identity,
                    launch,
                    run,
                    now=now,
                    reusable=reusable,
                    timing=timing,
                    concurrent_calls=concurrent_calls,
                    adaptive=True,
                    tenant_id=tenant_id,
                    hold_until=hold_until,
                )
        except _HeldTooLong as held:
            if timing is not None:
                timing.throttled = True
            # Held before it was sent: it never reached the tool.
            raise mark_not_reached(McpThrottled(system, held.retry_after_s)) from None
        except Exception as exc:
            signal = throttle_signal(exc)
            if signal is None:
                raise
            if timing is not None:
                timing.throttled = True
            if signal.kind == "timeout":
                # It lowered the limit, and is never sent again: for a write
                # the far system may have acted, and a read that took the
                # whole deadline would only take it twice more.
                raise
            wait_s = signal.retry_after_s
            if wait_s is None and attempt < len(RETRY_BACKOFF_S):
                wait_s = _backoff_s(attempt)
            if (
                not read
                or attempt >= len(RETRY_BACKOFF_S)
                or _monotonic() + (wait_s or 0.0) > hold_until
            ):
                # Its own words go to the model, never to a log.
                throttled = McpThrottled(system, signal.retry_after_s, str(exc))
                if never_reached_the_tool(exc):
                    mark_not_reached(throttled)
                throttled.nothing_changed = changed_nothing(exc)
                raise throttled from None
            attempt += 1
            if timing is not None:
                timing.retries += 1
            record_mcp_retry()
            if signal.retry_after_s is None and wait_s:
                await _sleep(wait_s)
            # Else the family is held until its Retry-After passed (`_lease`).


async def tools(
    connection_id: uuid.UUID,
    *,
    command: str,
    args: list[str],
    env: dict[str, str],
    transport: str = "stdio",
    server_url: str = "",
    headers: dict[str, str] | None = None,
    http_tools: list[dict[str, Any]] | None = None,
    login: HttpLogin | None = None,
    now: dt.datetime | None = None,
    reusable: bool = True,
    identity: SessionIdentity,
    concurrent_calls: int = 1,
    tenant_id: uuid.UUID | None = None,
) -> list[Any]:
    """The tools this connection offers, from a session of the same key a
    call would use. `reusable=False` as in `call`."""
    launch = _launch(
        command,
        args,
        env,
        transport=transport,
        server_url=server_url,
        headers=headers,
        http_tools=http_tools,
        login=login,
    )

    async def listing(session: McpSession | HttpToolSession) -> list[Any]:
        return list(session.tools)

    return await _use(
        connection_id,
        identity,
        launch,
        listing,
        now=now,
        reusable=reusable,
        concurrent_calls=concurrent_calls,
        tenant_id=tenant_id,
    )


def _listed_session(key: PoolKey) -> McpSession | HttpToolSession | None:
    """A live session of `key`, else of its connection and identity under
    another launch (a listing of names asks with fewer launch arguments than
    the call that opened it). Never opens one."""
    candidates: list[_Live] = []
    for other, lane in _lanes_here():
        if other == key or (
            other.connection_id == key.connection_id and other.identity == key.identity
        ):
            exact = other == key
            for live in lane.sessions:
                if not live.retired and not live.owner.done():
                    if exact:
                        return live.session
                    candidates.append(live)
    if not candidates:
        return None
    return max(candidates, key=lambda live: live.last_used).session


def warm_tools(
    connection_id: uuid.UUID,
    *,
    identity: SessionIdentity | None = None,
    now: dt.datetime | None = None,
) -> list[Any] | None:
    """The tools a connection listed, when this process holds a live session
    to it that has not aged out; None otherwise. Never opens one: a reader
    that only shows the listing must not start a server for it.

    `identity`: only a session of that identity counts -- a reader acting as
    one identity must never be handed another's listing. None: any identity.
    Without an identity it is used only by `guardrails/catalog.py`, in four
    functions (`action_catalog`, `tool_tiers`, `deletes_or_irreversible`,
    `tool_harm`), all of which can only make things stricter with it."""
    live = _warm_entries(connection_id, identity=identity, now=now)
    if not live:
        return None
    return list(max(live, key=lambda entry: entry.last_used).session.tools)


def warm_listings(connection_id: uuid.UUID, *, now: dt.datetime | None = None) -> list[list[Any]]:
    """The tool listing of every live session of a connection, of every
    identity. Never opens one. For a reader that may only REFUSE more with
    what it finds (a destructive hint any account reports): nothing in
    another identity's listing may allow anything or be handed out."""
    return [list(entry.session.tools) for entry in _warm_entries(connection_id, now=now)]


def _warm_entries(
    connection_id: uuid.UUID,
    *,
    identity: SessionIdentity | None = None,
    now: dt.datetime | None = None,
) -> list[_Live]:
    stamp = now or dt.datetime.now(tz=dt.UTC)
    return [
        entry
        for key, lane in _lanes_here()
        if key.connection_id == connection_id and (identity is None or key.identity == identity)
        for entry in lane.sessions
        if not entry.retired and not entry.owner.done() and stamp - entry.opened_at <= MAX_AGE
    ]


async def resources(
    connection_id: uuid.UUID,
    *,
    command: str,
    args: list[str],
    env: dict[str, str],
    transport: str = "stdio",
    server_url: str = "",
    headers: dict[str, str] | None = None,
    http_tools: list[dict[str, Any]] | None = None,
    login: HttpLogin | None = None,
    now: dt.datetime | None = None,
    reusable: bool = True,
    identity: SessionIdentity,
    concurrent_calls: int = 1,
    tenant_id: uuid.UUID | None = None,
) -> list[dict[str, str]]:
    """Resource names already collected when the session listed its tools."""
    launch = _launch(
        command,
        args,
        env,
        transport=transport,
        server_url=server_url,
        headers=headers,
        http_tools=http_tools,
        login=login,
    )
    if not reusable:
        stamp = now or dt.datetime.now(tz=dt.UTC)
        key = pool_key(connection_id, identity, **launch)
        async with _single_use(key, launch, stamp=stamp) as session:
            return list(getattr(session, "resources", []))
    listed = _listed_session(pool_key(connection_id, identity, **launch))
    if listed is None:
        return []
    return list(getattr(listed, "resources", []))


async def prompt_names(
    connection_id: uuid.UUID,
    *,
    command: str,
    args: list[str],
    env: dict[str, str],
    transport: str = "stdio",
    server_url: str = "",
    headers: dict[str, str] | None = None,
    http_tools: list[dict[str, Any]] | None = None,
    login: HttpLogin | None = None,
    now: dt.datetime | None = None,
    reusable: bool = True,
    identity: SessionIdentity,
    concurrent_calls: int = 1,
    tenant_id: uuid.UUID | None = None,
) -> list[str]:
    launch = _launch(
        command,
        args,
        env,
        transport=transport,
        server_url=server_url,
        headers=headers,
        http_tools=http_tools,
        login=login,
    )
    if not reusable:
        stamp = now or dt.datetime.now(tz=dt.UTC)
        key = pool_key(connection_id, identity, **launch)
        async with _single_use(key, launch, stamp=stamp) as session:
            return list(getattr(session, "prompt_names", []))
    listed = _listed_session(pool_key(connection_id, identity, **launch))
    if listed is None:
        return []
    return list(getattr(listed, "prompt_names", []))


async def read_resource(
    connection_id: uuid.UUID,
    *,
    command: str,
    args: list[str],
    env: dict[str, str],
    uri: str,
    transport: str = "stdio",
    server_url: str = "",
    headers: dict[str, str] | None = None,
    http_tools: list[dict[str, Any]] | None = None,
    login: HttpLogin | None = None,
    now: dt.datetime | None = None,
    reusable: bool = True,
    identity: SessionIdentity,
    concurrent_calls: int = 1,
    tenant_id: uuid.UUID | None = None,
) -> str:
    """The body of one resource, on the session a tool call of the same
    launch uses: every launch argument goes into the key, so a read that left
    one out would open another session and evict the call's."""
    launch = _launch(
        command,
        args,
        env,
        transport=transport,
        server_url=server_url,
        headers=headers,
        http_tools=http_tools,
        login=login,
    )

    async def read(session: McpSession | HttpToolSession) -> str:
        return await session.read_resource(uri)

    return await _use(
        connection_id,
        identity,
        launch,
        read,
        now=now,
        reusable=reusable,
        concurrent_calls=concurrent_calls,
        tenant_id=tenant_id,
    )


def live_count(connection_id: uuid.UUID | None = None) -> int:
    """How many sessions this process holds (of one connection), busy and
    retired ones included. For tests and warm-up."""
    return sum(
        len(lane.sessions)
        for key, lane in _lanes_here()
        if connection_id is None or key.connection_id == connection_id
    )


def worth_warming(key: PoolKey) -> bool:
    """Whether a warm-up of `key` would open a session nobody has yet, at
    nobody's cost. Not when:

    * a session of `key` is live or opening, or a call holds or waits for
      one of its slots -- that call opens or reuses the session itself;
    * a Retry-After holds its family -- the warm-up would only queue, and
      its handshake is load on the far system too;
    * its tenant or the process is at its session cap -- a warm-up never
      makes room by closing another's idle session;
    * another environment is current for its connection and identity
      (`_stale`) -- the warm-up cannot tell which is newer, and an older one
      must never evict a newer session nor revive a pre-rotation one; the
      next call opens what it needs itself."""
    if _stale(key):
        return False
    lane = _LANES.get(key)
    if lane is not None and lane.loop is _running_loop():
        if lane.sessions or lane.opening or lane.in_use or lane.waiting:
            return False
    family = _FAMILIES.get(_family(key))
    if family is not None and family.blocked_for() > 0:
        return False
    limits = _limits()
    held = [(other, len(here.sessions) + len(here.opening)) for other, here in _lanes_here()]
    if sum(count for _other, count in held) >= limits.cap:
        return False
    if limits.per_tenant is not None and key.tenant_id is not None:
        if sum(count for other, count in held if other.tenant_id == key.tenant_id) >= (
            limits.per_tenant
        ):
            return False
    return True


async def warm(
    connection_id: uuid.UUID,
    *,
    command: str,
    args: list[str],
    env: dict[str, str],
    transport: str = "stdio",
    server_url: str = "",
    headers: dict[str, str] | None = None,
    http_tools: list[dict[str, Any]] | None = None,
    login: HttpLogin | None = None,
    reusable: bool = True,
    identity: SessionIdentity,
    concurrent_calls: int = 1,
    tenant_id: uuid.UUID | None = None,
) -> bool:
    """Open a session of this launch ahead of its first call, under the key
    the call will use, and keep it. True when one was opened. Takes what
    `runtime_env.pool_launch` builds, as every entry point does.

    Nothing when the launch may not be kept, or when it would not pay
    (`worth_warming`). A warm-up is no call: it feeds nothing into the
    family's adaptive limit, a failure to open included, and it holds its
    slot only while the session opens. Raises what opening raised."""
    if not reusable:
        return False
    launch = _launch(
        command,
        args,
        env,
        transport=transport,
        server_url=server_url,
        headers=headers,
        http_tools=http_tools,
        login=login,
    )
    _drop_foreign_lanes()
    if not worth_warming(pool_key(connection_id, identity, tenant_id=tenant_id, **launch)):
        return False

    async def nothing(session: McpSession | HttpToolSession) -> None:
        return None

    await _use(
        connection_id,
        identity,
        launch,
        nothing,
        now=None,
        reusable=True,
        concurrent_calls=concurrent_calls,
        tenant_id=tenant_id,
        warm=True,
    )
    return True


def has_live(key: PoolKey) -> bool:
    """Whether `key` has a session that a call could still be given."""
    lane = _LANES.get(key)
    if lane is None or lane.loop is not _running_loop():
        return False
    return any(not live.retired and not live.owner.done() for live in lane.sessions)


async def close_all() -> None:
    """Give up every session and stop the sweep. For shutdown and for tests.
    A session in a call is closed when the call returns."""
    global _REAPER
    current = _running_loop()
    reaper, _REAPER = _REAPER, None
    if reaper is not None and not reaper.done() and reaper.get_loop() is current:
        reaper.cancel()
        with suppress(asyncio.CancelledError):
            await reaper
    gone: list[tuple[PoolKey, _Live]] = []
    for key, lane in list(_LANES.items()):
        _LANES.pop(key, None)
        if lane.loop is current:
            gone += _detach_idle(key, lane)
    _CURRENT.clear()
    _FAMILIES.clear()
    await _close_now(gone, "closing")
    if current is not None:
        await drain_closes()


async def close_identity(on_behalf_of: uuid.UUID, connection_id: uuid.UUID | None = None) -> None:
    """Close every session acting for this person (of one connection, or of
    all): their login or credential was deleted or revoked, and its secret
    must not linger in an idle bridge until the idle timeout. A session in a
    call is retired and closed when the call returns. Any next call of theirs
    is decided afresh and opens a new session if it is still allowed."""
    gone: list[tuple[PoolKey, _Live]] = []
    for key, lane in _lanes_here():
        if key.identity.on_behalf_of != on_behalf_of:
            continue
        if connection_id is not None and key.connection_id != connection_id:
            continue
        _LANES.pop(key, None)
        _CURRENT.pop((key.connection_id, key.identity), None)
        _FAMILIES.pop((key.connection_id, key.identity), None)
        gone += _detach_idle(key, lane)
    await _close_now(gone, "login revoked")


async def close_login(login: uuid.UUID) -> None:
    """Close every session started with this saved login or OAuth
    connection (`SessionIdentity.login`), of every connection and person:
    the login was deleted or revoked, and its secret must not linger in an
    idle bridge until the idle timeout -- an organisation login's too, and
    a person's login lent to another person's run. A session in a call is
    retired and closed when the call returns."""
    gone: list[tuple[PoolKey, _Live]] = []
    for key, lane in _lanes_here():
        if key.identity.login != login:
            continue
        _LANES.pop(key, None)
        _CURRENT.pop((key.connection_id, key.identity), None)
        _FAMILIES.pop((key.connection_id, key.identity), None)
        gone += _detach_idle(key, lane)
    await _close_now(gone, "login revoked")


async def close(connection_id: uuid.UUID) -> None:
    """Close every session of one connection, of every identity: its config
    changed. A session in a call is closed when the call returns. No-op when
    this process holds none."""
    gone: list[tuple[PoolKey, _Live]] = []
    for key, lane in _lanes_here():
        if key.connection_id == connection_id:
            _LANES.pop(key, None)
            _CURRENT.pop((key.connection_id, key.identity), None)
            _FAMILIES.pop((key.connection_id, key.identity), None)
            gone += _detach_idle(key, lane)
    await _close_now(gone, "closed")

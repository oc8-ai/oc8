"""Open a run's MCP sessions at once, early, and keep shared ones warm.

Before this, the in-process engine opened every connection of a run one after
the other, after the knowledge search and memory recall, and closed them all
at the end of the run. The MCP handshake is the expensive part (about 3 s for
Odoo, which authenticates against the far system during `initialize`, see
`mcp_pool`), so an agent with three connections waited the sum of three
handshakes before its first model call -- on every run.

Three changes, each small:

* **Concurrently.** Every session is entered in a task of its own, all at the
  same time: the run waits for the slowest handshake, not for their sum.
* **Early.** The handshakes start before the preamble (knowledge, memory) is
  built and finish while it is, so that time overlaps too.
* **Warm.** A reusable session (`McpLaunchEnv.reusable`, the same rule the
  isolated runtime's pool follows) is handed back after the run instead of
  closed, and the next run of that connection borrows it. The engine puts the
  identity (person, department, right) into the fingerprint, so a person's
  warm session is only ever lent to a later run acting as the same identity.

A borrowed session belongs to ONE run until it is given back -- no two runs
ever share a pipe, so nothing changes about concurrency between runs. An idle
session is pinged before it is lent again; one that does not answer, that is
older than `MAX_AGE`, idle longer than `IDLE_TTL`, or that failed below the
tool level during its last run is closed instead. The key includes a
fingerprint of everything the session was started with, so an edited
connection or a rotated secret starts a fresh one on its next run.

Every session is entered and left in its own task (`_hold`), for the reason
`mcp_pool._own` gives: the MCP client's cancel scope belongs to the task that
entered it, and a far system failing must not cancel the run.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import logging
import time
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

logger = logging.getLogger(__name__)

#: A warm session is rebuilt after this long, used or not: a rotated secret
#: or a changed far system takes effect without anything watching for it.
MAX_AGE = 30 * 60.0
#: An idle session is closed when nobody borrowed it for this long.
IDLE_TTL = 10 * 60.0
#: Idle sessions kept per connection; more are opened under load and closed
#: when they come back.
MAX_IDLE = 2
#: How long an idle session gets to answer a ping before it is replaced.
PING_TIMEOUT = 5.0
#: How long closing a session may take before its task is cancelled.
CLOSE_TIMEOUT = 10.0

Factory = Callable[[], Awaitable[Any]]


class SessionClosedWhileStarting(RuntimeError):
    """The far system took the session down while it was being opened. A plain
    exception on purpose, like `mcp_pool.McpSessionFailed`: a `CancelledError`
    would slip past every `except Exception` between here and the run."""


@dataclass
class Held:
    """One entered session and the task that owns it."""

    session: Any
    owner: asyncio.Task[None]
    stop: asyncio.Event
    opened_at: float = field(default_factory=time.monotonic)
    idle_since: float = field(default_factory=time.monotonic)
    loop: asyncio.AbstractEventLoop = field(default_factory=asyncio.get_running_loop)

    async def close(self) -> None:
        self.stop.set()
        try:
            await asyncio.wait_for(asyncio.shield(self.owner), timeout=CLOSE_TIMEOUT)
        except BaseException:  # a session that will not close cleanly is still gone
            self.owner.cancel()
            logger.debug("closing an MCP session raised", exc_info=True)


async def _own(factory: Factory, ready: asyncio.Future[Any], stop: asyncio.Event) -> None:
    try:
        async with await factory() as session:
            ready.set_result(session)
            await stop.wait()
    except BaseException as exc:  # reported to the opener through `ready`
        if not ready.done():
            ready.set_exception(exc)


async def hold(factory: Factory) -> Held:
    """Enter the session `factory` returns in a task of its own and return it
    entered, or raise what entering it raised."""
    loop = asyncio.get_running_loop()
    ready: asyncio.Future[Any] = loop.create_future()
    stop = asyncio.Event()
    owner = asyncio.create_task(_own(factory, ready, stop))
    try:
        session = await ready
    except asyncio.CancelledError:
        stop.set()
        owner.cancel()
        # Whose cancellation was it? A finished owner means the far system
        # went away; the run must see a normal failure. A live one means the
        # caller is being cancelled, and that is honoured.
        if not owner.done():
            raise
        raise SessionClosedWhileStarting("the MCP session closed while starting") from None
    except BaseException:
        stop.set()
        owner.cancel()
        raise
    return Held(session=session, owner=owner, stop=stop)


def fingerprint(**parts: Any) -> str:
    """A digest of everything a session was started with. Never logged or
    stored: it only tells two environments apart."""
    raw = json.dumps(parts, sort_keys=True, default=str)
    return hashlib.sha256(raw.encode()).hexdigest()


#: Idle warm sessions, per connection and per fingerprint. Per process, like
#: `mcp_pool._LANES`: a session belongs to the process holding its pipe. No
#: lock: nothing below awaits while it reads or changes this.
_IDLE: dict[tuple[uuid.UUID, str], list[Held]] = {}


def _expired(held: Held, now: float) -> bool:
    return held.owner.done() or now - held.opened_at > MAX_AGE or now - held.idle_since > IDLE_TTL


async def _take_idle(connection_id: uuid.UUID, fp: str) -> Held | None:
    """An idle session for this key, with every stale one closed on the way:
    expired ones, and those of this connection started with another
    environment (it was edited, or its secret rotated)."""
    now = time.monotonic()
    current = asyncio.get_running_loop()
    to_close: list[Held] = []
    found: Held | None = None
    for key in list(_IDLE):
        kept: list[Held] = []
        for held in _IDLE[key]:
            if held.loop is not current:
                # Left by an event loop that is gone (tests run one per
                # test): its task cannot be awaited from here, only dropped.
                continue
            stale = _expired(held, now) or (key[0] == connection_id and key[1] != fp)
            if stale:
                to_close.append(held)
            elif found is None and key == (connection_id, fp):
                found = held
            else:
                kept.append(held)
        if kept:
            _IDLE[key] = kept
        else:
            _IDLE.pop(key, None)
    for held in to_close:
        await held.close()
    return found


async def answers_ping(session: Any, owner: asyncio.Task[None]) -> bool:
    """Whether an idle session still answers, within `PING_TIMEOUT`. A
    session without `ping` counts as alive while its owner task runs."""
    ping = getattr(session, "ping", None)
    if ping is None:
        return not owner.done()
    try:
        await asyncio.wait_for(ping(), timeout=PING_TIMEOUT)
    except Exception:
        return False
    return not owner.done()


async def _alive(held: Held) -> bool:
    return await answers_ping(held.session, held.owner)


async def borrow(connection_id: uuid.UUID, fp: str, factory: Factory) -> Held:
    """A warm session for this connection and environment, or a new one."""
    while True:
        held = await _take_idle(connection_id, fp)
        if held is None:
            return await hold(factory)
        if await _alive(held):
            return held
        await held.close()


async def give_back(connection_id: uuid.UUID, fp: str, held: Held, *, broken: bool) -> None:
    """Return a borrowed session: kept for the next run unless it broke, aged
    out, or enough of its kind are already waiting."""
    now = time.monotonic()
    keep = not broken and not held.owner.done() and now - held.opened_at <= MAX_AGE
    if keep:
        waiting = _IDLE.setdefault((connection_id, fp), [])
        if len(waiting) < MAX_IDLE:
            held.idle_since = now
            waiting.append(held)
            return
    await held.close()


async def close_all() -> None:
    """Close every idle session. For shutdown and for tests."""
    current = asyncio.get_running_loop()
    idle = [held for group in _IDLE.values() for held in group if held.loop is current]
    _IDLE.clear()
    for held in idle:
        await held.close()


def _tool_level(exc: BaseException) -> bool:
    """A failure the far system reported for one call -- the session itself is
    fine and is kept. Anything else may have left the pipe unusable."""
    from oc8.agent.elicitation import ElicitationNeeded
    from oc8.agent.mcp_client import McpToolError

    return isinstance(exc, McpToolError | ElicitationNeeded)


class WarmLease:
    """An unentered session (`async with` like one) that borrows a warm
    session for its connection instead of opening a new one, and hands it
    back on exit. What `_open_mcp_session` returns for a shared account."""

    def __init__(self, connection_id: uuid.UUID, fp: str, factory: Factory) -> None:
        self._connection_id = connection_id
        self._fp = fp
        self._factory = factory
        self._held: Held | None = None
        self.broken = False

    async def __aenter__(self) -> WarmLease:
        self._held = await borrow(self._connection_id, self._fp, self._factory)
        return self

    async def __aexit__(self, *exc: Any) -> None:
        held, self._held = self._held, None
        if held is not None:
            await give_back(self._connection_id, self._fp, held, broken=self.broken)

    @property
    def session(self) -> Any:
        if self._held is None:
            raise RuntimeError("MCP session not started")
        return self._held.session

    @property
    def tools(self) -> list[Any]:
        return list(self.session.tools)

    @property
    def resources(self) -> list[dict[str, str]]:
        return list(getattr(self.session, "resources", []))

    @property
    def prompt_names(self) -> list[str]:
        return list(getattr(self.session, "prompt_names", []))

    async def call(self, name: str, arguments: dict[str, Any]) -> str:
        try:
            return str(await self.session.call(name, arguments))
        except Exception as exc:
            if not _tool_level(exc):
                self.broken = True
            raise

    async def read_resource(self, uri: str) -> str:
        try:
            return str(await self.session.read_resource(uri))
        except Exception as exc:
            if not _tool_level(exc):
                self.broken = True
            raise


@dataclass
class Opened:
    """One connection of a run after its session was opened: the entered
    session, or why it could not be."""

    conn: Any
    session: Any = None
    error: BaseException | None = None


async def _enter(cm: Any) -> Held:
    async def factory() -> Any:
        return cm

    return await hold(factory)


class StartupSessions:
    """A run's MCP sessions, opened concurrently in the background from the
    moment the run knows its connections, claimed when its loop starts.

    `prepared` holds, per connection in order, either an unentered session
    (what `_open_mcp_session` returned) or the exception resolving its
    environment raised -- that part reads the database and so runs before,
    one connection after the other. Entering (the handshake) is what runs
    concurrently."""

    def __init__(self, prepared: list[tuple[Any, Any, BaseException | None]]) -> None:
        self._prepared = prepared
        self._held: list[Held | None] = [None] * len(prepared)
        self._task: asyncio.Task[list[Opened]] | None = asyncio.create_task(self._open_all())

    async def _open_one(self, index: int, conn: Any, cm: Any) -> Opened:
        try:
            held = await _enter(cm)
        except Exception as exc:
            return Opened(conn=conn, error=exc)
        self._held[index] = held
        return Opened(conn=conn, session=held.session)

    async def _open_all(self) -> list[Opened]:
        jobs: list[Awaitable[Opened]] = []
        for index, (conn, cm, error) in enumerate(self._prepared):
            if error is not None:

                async def failed(conn: Any = conn, error: BaseException = error) -> Opened:
                    return Opened(conn=conn, error=error)

                jobs.append(failed())
            else:
                jobs.append(self._open_one(index, conn, cm))
        return list(await asyncio.gather(*jobs))

    async def claim(self) -> list[Opened]:
        """Every connection with its session or its failure, in order."""
        if self._task is None:
            raise RuntimeError("MCP sessions already closed")
        return await self._task

    async def aclose(self) -> None:
        """Leave every session: a warm one goes back to its pool, a private
        one is closed. Safe to call more than once and before `claim`."""
        task, self._task = self._task, None
        if task is not None and not task.done():
            task.cancel()
            with contextlib.suppress(BaseException):
                await task
        held, self._held = self._held, []
        for entry in held:
            if entry is not None:
                await entry.close()

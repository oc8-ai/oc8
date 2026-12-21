"""A bridge's session is reused, and dropped the moment it stops working.

Measured live: the process spawn behind a session is 11ms, `initialize()` is
2.976s, and a call on an already-open session is ~50ms. Paying the handshake per
call turned a 50ms query into 1.7s, and a ten-call run into seventeen seconds of
waiting for nothing.

The tests are mostly about the three things the cache must NOT get wrong, since
a wrong cache is worse than none.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import uuid
from typing import Any

import pytest

from oc8.agent import mcp_pool

pytestmark = pytest.mark.asyncio


class _FakeSession:
    """Stands in for a bridge. Counts handshakes, which is the thing that costs.

    A call sleeps for `arguments["delay"]` when given (else 10 ms), and the
    class keeps the most calls one session ever served at once. Opening takes
    `env["OPEN_DELAY"]` seconds; `ping_delay` and `close_delay` slow a ping
    and a close down."""

    opened = 0
    closed = 0
    max_inflight = 0

    def __init__(
        self,
        command: str,
        args: list[str],
        env: dict[str, str] | None = None,
        *,
        timeout_s: float | None = None,
        on_step: Any = None,
    ) -> None:
        self.command = command
        self.tools = ["a", "b"]
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.fail_next = False
        self.pings = 0
        self.ping_fails = False
        self.inflight = 0
        self.open_delay = float((env or {}).get("OPEN_DELAY", 0))
        self.ping_delay = 0.0
        self.close_delay = 0.0

    async def __aenter__(self) -> _FakeSession:
        if self.open_delay:
            await asyncio.sleep(self.open_delay)
        type(self).opened += 1
        return self

    async def __aexit__(self, *a: Any) -> None:
        if self.close_delay:
            await asyncio.sleep(self.close_delay)
        type(self).closed += 1

    async def ping(self) -> None:
        self.pings += 1
        if self.ping_delay:
            await asyncio.sleep(self.ping_delay)
        if self.ping_fails:
            raise RuntimeError("no pong")

    async def call(self, tool: str, arguments: dict[str, Any]) -> str:
        if self.fail_next:
            raise RuntimeError("bridge went away")
        self.calls.append((tool, arguments))
        self.inflight += 1
        type(self).max_inflight = max(type(self).max_inflight, self.inflight)
        try:
            await asyncio.sleep(float(arguments.get("delay", 0.01)))
        finally:
            self.inflight -= 1
        return f"ok:{tool}"


@pytest.fixture(autouse=True)
async def _clean(monkeypatch: pytest.MonkeyPatch) -> Any:
    monkeypatch.setattr("oc8.agent.mcp_client.McpSession", _FakeSession)
    _FakeSession.opened = 0
    _FakeSession.closed = 0
    _FakeSession.max_inflight = 0
    await mcp_pool.close_all()
    yield
    await mcp_pool.close_all()


async def _call(conn: uuid.UUID, tool: str = "t", **kw: Any) -> str:
    kw.setdefault("identity", mcp_pool.NOBODY)
    return await mcp_pool.call(conn, command="x", args=[], env={}, tool=tool, arguments={}, **kw)


def _only_session(conn: uuid.UUID) -> _FakeSession:
    """The one session the pool holds for `conn`; fails when there is not exactly one."""
    assert mcp_pool.live_count(conn) == 1
    (session,) = [
        live.session
        for key, lane in mcp_pool._LANES.items()
        if key.connection_id == conn
        for live in lane.sessions
    ]
    assert isinstance(session, _FakeSession)
    return session


async def test_the_handshake_is_paid_once_not_once_per_call() -> None:
    conn = uuid.uuid4()
    for _ in range(5):
        assert await _call(conn) == "ok:t"
    assert _FakeSession.opened == 1, "five calls, one handshake"


async def test_each_connection_gets_its_own() -> None:
    """Two systems are two pipes. Sharing one would send Odoo's call to Gitea."""
    a, b = uuid.uuid4(), uuid.uuid4()
    await _call(a)
    await _call(b)
    assert _FakeSession.opened == 2


async def test_a_broken_session_is_dropped_rather_than_kept() -> None:
    """A cached session belonging to a bridge that died would fail every call
    after it, for ever -- worse than having no cache at all."""
    conn = uuid.uuid4()
    await _call(conn)
    _only_session(conn).fail_next = True

    with pytest.raises(RuntimeError):
        await _call(conn)
    assert mcp_pool.live_count(conn) == 0, "the poisoned session is gone"
    assert _FakeSession.closed == 1

    assert await _call(conn) == "ok:t", "and the next call simply rebuilds"
    assert _FakeSession.opened == 2


async def test_a_session_is_rebuilt_once_it_is_old_enough() -> None:
    """Not a health check -- a dead session announces itself. This is what lets
    a rotated credential take effect without anything watching for it."""
    conn = uuid.uuid4()
    t0 = dt.datetime(2026, 1, 1, tzinfo=dt.UTC)
    await _call(conn, now=t0)
    await _call(conn, now=t0 + dt.timedelta(minutes=5))
    assert _FakeSession.opened == 1
    await _call(conn, now=t0 + mcp_pool.MAX_AGE + dt.timedelta(seconds=1))
    assert _FakeSession.opened == 2
    await mcp_pool.drain_closes()
    assert _FakeSession.closed == 1


async def test_calls_on_one_connection_do_not_overlap(monkeypatch: pytest.MonkeyPatch) -> None:
    """One stdio pipe cannot serve two calls halfway through each other. With
    one session per key, six calls queue on it and never overlap."""
    monkeypatch.setattr(
        mcp_pool,
        "_limits",
        lambda: mcp_pool.PoolLimits(per_key=1, idle=dt.timedelta(minutes=5), cap=4),
    )
    conn = uuid.uuid4()
    await _call(conn)
    session = _only_session(conn)

    overlaps = 0
    inflight = 0
    original = session.call

    async def watched(tool: str, arguments: dict[str, Any]) -> str:
        nonlocal overlaps, inflight
        inflight += 1
        if inflight > 1:
            overlaps += 1
        try:
            return await original(tool, arguments)
        finally:
            inflight -= 1

    session.call = watched  # type: ignore[method-assign]
    await asyncio.gather(*(_call(conn, tool=f"t{i}") for i in range(6)))
    assert overlaps == 0
    assert _FakeSession.opened == 1


async def test_listing_tools_uses_the_same_session() -> None:
    conn = uuid.uuid4()
    listed = await mcp_pool.tools(conn, command="x", args=[], env={}, identity=mcp_pool.NOBODY)
    assert listed == ["a", "b"]
    await _call(conn)
    assert _FakeSession.opened == 1


# ------------------------------------------------- an environment that expires


async def test_an_expiring_environment_is_never_reused() -> None:
    """`env` is applied when a session STARTS and never revisited.

    That is harmless for a password and wrong for a minted OAuth token, which
    may arrive with as little as a minute of life left: a pooled bridge would
    keep presenting an expired one for the rest of MAX_AGE, and nothing here
    could notice -- a far system answering 401 comes back as an error RESULT,
    not an exception, so the poisoned-session eviction never fires.
    """
    conn = uuid.uuid4()
    for _ in range(3):
        assert await _call(conn, reusable=False) == "ok:t"
    assert _FakeSession.opened == 3, "one handshake per call, on purpose"
    assert _FakeSession.closed == 3, "and nothing left running"
    assert mcp_pool.live_count(conn) == 0


async def test_single_use_drops_the_pooled_session_of_its_own_key() -> None:
    """The same connection can change its mind -- setting the plugin up against
    an OAuth app is what does it -- and the session started under the old
    arrangement for the same key must not survive that."""
    conn = uuid.uuid4()
    await _call(conn)
    assert mcp_pool.live_count(conn) == 1
    await _call(conn, reusable=False)
    assert mcp_pool.live_count(conn) == 0
    assert _FakeSession.closed == 2, "the cached one and the single-use one"


async def test_listing_tools_with_an_expiring_environment_is_not_pooled() -> None:
    conn = uuid.uuid4()
    listed = await mcp_pool.tools(
        conn, command="x", args=[], env={}, reusable=False, identity=mcp_pool.NOBODY
    )
    assert listed == ["a", "b"]
    assert mcp_pool.live_count(conn) == 0
    assert _FakeSession.closed == 1


async def test_close_drops_one_connection_and_the_next_call_handshakes_again() -> None:
    conn = uuid.uuid4()
    other = uuid.uuid4()
    await _call(conn)
    await _call(other)
    assert _FakeSession.opened == 2
    await mcp_pool.close(conn)
    await _call(conn)
    await _call(other)
    assert _FakeSession.opened == 3, "only the closed connection handshakes again"
    assert _FakeSession.closed >= 1


async def test_close_of_an_unknown_connection_is_a_no_op() -> None:
    await mcp_pool.close(uuid.uuid4())
    assert _FakeSession.closed == 0


async def test_a_call_is_bound_to_its_run_and_only_for_that_call(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A pooled session is shared between runs, so the run whose files a call
    keeps and resolves is bound per call (oc8.agent.run_files)."""
    from oc8.agent.run_files import RunFiles, current_run_files

    seen: list[RunFiles | None] = []

    async def recording_call(self: _FakeSession, tool: str, arguments: dict[str, Any]) -> str:
        seen.append(current_run_files())
        return "ok"

    monkeypatch.setattr(_FakeSession, "call", recording_call)
    conn = uuid.uuid4()
    files = RunFiles(tenant_id=uuid.uuid4(), run_id=uuid.uuid4(), agent_id=uuid.uuid4())
    await _call(conn, files=files)
    await _call(conn, reusable=False, files=files)
    await _call(conn)
    assert seen == [files, files, None]
    assert current_run_files() is None

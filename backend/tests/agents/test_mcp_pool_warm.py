"""`mcp_pool.warm`: a session opened ahead of its first call, under the key
the call will use -- unless that gains nothing or costs another session
(oc8.agent.mcp_warmup starts it on a run leg's first step, spec D3)."""

from __future__ import annotations

import asyncio
import datetime as dt
import uuid
from typing import Any

import pytest

from oc8.agent import mcp_pool
from tests.api.test_internal_agent_mcp_pool import _PooledSession

pytestmark = pytest.mark.asyncio


class _Bridge(_PooledSession):
    """A `_PooledSession` whose opening can be held at a gate, made to fail
    (naming its whole environment, secrets included), and which records the
    run files bound where it is opened."""

    gate: asyncio.Event | None = None
    entered: asyncio.Event | None = None
    fail = False
    files_seen: list[Any] = []

    async def __aenter__(self) -> _Bridge:
        from oc8.agent.run_files import current_run_files

        type(self).files_seen.append(current_run_files())
        if type(self).entered is not None:
            type(self).entered.set()
        if type(self).gate is not None:
            await type(self).gate.wait()
        if type(self).fail:
            raise RuntimeError(f"handshake refused for {self.env}")
        type(self).opened += 1
        return self


@pytest.fixture
async def bridge_pool(monkeypatch: pytest.MonkeyPatch) -> Any:
    """The real pool, its bridges `_Bridge`s."""
    monkeypatch.setattr("oc8.agent.mcp_client.McpSession", _Bridge)
    monkeypatch.setattr(
        mcp_pool,
        "_limits",
        lambda: mcp_pool.PoolLimits(per_key=2, idle=dt.timedelta(minutes=5), cap=8),
    )
    _Bridge.opened = 0
    _Bridge.closed = 0
    _Bridge.sessions = []
    _Bridge.gate = None
    _Bridge.entered = None
    _Bridge.fail = False
    _Bridge.files_seen = []
    await mcp_pool.close_all()
    yield mcp_pool
    await mcp_pool.close_all()


@pytest.fixture
def pool(bridge_pool: Any) -> Any:
    return bridge_pool


_ANNA = mcp_pool.SessionIdentity(uuid.uuid4(), uuid.uuid4(), "modify")


def _launch(env: dict[str, str] | None = None, **kw: Any) -> dict[str, Any]:
    return {
        "command": "x",
        "args": [],
        "env": dict(env or {}),
        "identity": _ANNA,
        "tenant_id": kw.pop("tenant_id", None),
        **kw,
    }


async def _call(conn: uuid.UUID, **launch: Any) -> str:
    return await mcp_pool.call(conn, tool="t", arguments={}, **launch)


async def test_a_call_that_comes_while_the_warm_up_opens_takes_its_session(pool: Any) -> None:
    """The first tool call usually comes while the handshake still runs: it
    waits for the warm session instead of opening another."""
    conn = uuid.uuid4()
    _Bridge.gate = asyncio.Event()
    _Bridge.entered = asyncio.Event()

    warming = asyncio.create_task(pool.warm(conn, **_launch()))
    await asyncio.wait_for(_Bridge.entered.wait(), timeout=5)
    calling = asyncio.create_task(_call(conn, **_launch()))
    await asyncio.sleep(0.01)
    _Bridge.gate.set()

    assert await warming is True
    assert await calling == "ok:t"
    assert _Bridge.opened == 1
    assert pool.live_count(conn) == 1


async def test_warm_skips_a_key_with_a_session_opening(pool: Any) -> None:
    conn = uuid.uuid4()
    _Bridge.gate = asyncio.Event()
    _Bridge.entered = asyncio.Event()

    calling = asyncio.create_task(_call(conn, **_launch()))
    await asyncio.wait_for(_Bridge.entered.wait(), timeout=5)
    assert await asyncio.wait_for(pool.warm(conn, **_launch()), timeout=1) is False
    _Bridge.gate.set()
    await calling

    assert _Bridge.opened == 1


async def test_warm_never_evicts_a_newer_environment(pool: Any) -> None:
    """A warm-up resolved before a secret rotated may arrive after a call
    opened the rotated session: it opens nothing, so the older environment
    neither evicts the newer session nor comes back to life."""
    conn = uuid.uuid4()
    assert await _call(conn, **_launch({"KEY": "new"})) == "ok:t"

    assert await pool.warm(conn, **_launch({"KEY": "old"})) is False
    assert _Bridge.opened == 1
    assert pool.live_count(conn) == 1
    [key] = list(pool._LANES)
    assert key.fingerprint == pool._CURRENT[(conn, _ANNA)]


async def test_warm_skips_a_launch_that_may_not_be_kept(pool: Any) -> None:
    assert await pool.warm(uuid.uuid4(), reusable=False, **_launch()) is False
    assert _Bridge.opened == 0


async def test_warm_gives_its_slot_back_once_opened(pool: Any) -> None:
    conn = uuid.uuid4()
    assert await pool.warm(conn, **_launch()) is True

    [(key, lane)] = list(pool._LANES.items())
    assert lane.in_use == 0 and lane.waiting == 0
    assert [live.in_flight for live in lane.sessions] == [0]
    assert key.identity == _ANNA


async def test_warm_never_evicts_a_session_to_stay_under_the_tenant_cap(
    pool: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    tenant = uuid.uuid4()
    monkeypatch.setattr(
        pool,
        "_limits",
        lambda: mcp_pool.PoolLimits(per_key=2, idle=dt.timedelta(minutes=5), cap=8, per_tenant=1),
    )
    busy_conn, warm_conn = uuid.uuid4(), uuid.uuid4()
    await _call(busy_conn, **_launch(tenant_id=tenant))

    assert await pool.warm(warm_conn, **_launch(tenant_id=tenant)) is False
    assert pool.live_count(busy_conn) == 1 and pool.live_count(warm_conn) == 0
    assert _Bridge.closed == 0
    # Another tenant still has room.
    assert await pool.warm(warm_conn, **_launch(tenant_id=uuid.uuid4())) is True


async def test_warm_never_evicts_a_session_to_stay_under_the_process_cap(
    pool: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        pool,
        "_limits",
        lambda: mcp_pool.PoolLimits(per_key=2, idle=dt.timedelta(minutes=5), cap=1),
    )
    first, second = uuid.uuid4(), uuid.uuid4()
    await _call(first, **_launch())

    assert await pool.warm(second, **_launch()) is False
    assert pool.live_count(first) == 1 and _Bridge.closed == 0


async def test_warm_waits_for_no_retry_after(pool: Any) -> None:
    """A family a Retry-After holds is not warmed: the warm-up would only
    sit in the queue, and its handshake is the far system's load too."""
    conn = uuid.uuid4()
    launch = _launch()
    key = pool.pool_key(
        conn,
        _ANNA,
        command="x",
        args=[],
        env={},
        transport="stdio",
        server_url="",
        headers=None,
        http_tools=None,
        login=None,
    )
    pool._limit_of(key).throttled(30.0)

    assert await asyncio.wait_for(pool.warm(conn, **launch), timeout=1) is False
    assert _Bridge.opened == 0

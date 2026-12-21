"""Sessions are pooled per identity: one person's calls reuse their sessions,
and no session ever serves another person, department or access right.

The key is (connection, identity, fingerprint of everything the session was
started with). Up to `per_key` sessions run side by side under one key; more
calls wait. Idle, aged and dead sessions are swept, the pool is capped, and a
new fingerprint (a rotated secret, an edited connection) retires the old one.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import logging
import uuid
from typing import Any

import pytest

from oc8.agent import mcp_pool
from tests.agents.test_mcp_pool import _FakeSession

pytestmark = pytest.mark.asyncio

NOBODY = mcp_pool.NOBODY
#: The pool's own reading of the settings, before any test patches it.
_REAL_LIMITS = mcp_pool._limits
T0 = dt.datetime(2026, 1, 1, tzinfo=dt.UTC)


@pytest.fixture(autouse=True)
async def _clean(monkeypatch: pytest.MonkeyPatch) -> Any:
    monkeypatch.setattr("oc8.agent.mcp_client.McpSession", _FakeSession)
    monkeypatch.setattr(
        mcp_pool,
        "_limits",
        lambda: mcp_pool.PoolLimits(per_key=2, idle=dt.timedelta(minutes=5), cap=4),
    )
    _FakeSession.opened = 0
    _FakeSession.closed = 0
    _FakeSession.max_inflight = 0
    await mcp_pool.close_all()
    yield
    await mcp_pool.close_all()


def launch(env: dict[str, str] | None = None) -> dict[str, Any]:
    """The launch arguments `_call` sends, for computing its pool key."""
    return {
        "command": "x",
        "args": [],
        "env": dict(env or {}),
        "transport": "stdio",
        "server_url": "",
        "headers": None,
        "http_tools": None,
        "login": None,
    }


SAME_LAUNCH = launch()


async def _call(
    conn: uuid.UUID,
    *,
    identity: mcp_pool.SessionIdentity,
    env: dict[str, str] | None = None,
    delay: float = 0.0,
    **kw: Any,
) -> str:
    return await mcp_pool.call(
        conn,
        command="x",
        args=[],
        env=dict(env or {}),
        tool="t",
        arguments={"delay": delay},
        identity=identity,
        **kw,
    )


def _only_live(conn: uuid.UUID) -> mcp_pool._Live:
    """The one session the pool holds for `conn`; fails when there is not exactly one."""
    found = [
        live
        for key, lane in mcp_pool._LANES.items()
        if key.connection_id == conn
        for live in lane.sessions
    ]
    assert len(found) == 1, f"expected one session for {conn}, found {len(found)}"
    return found[0]


def _only_session(conn: uuid.UUID) -> _FakeSession:
    session = _only_live(conn).session
    assert isinstance(session, _FakeSession)
    return session


def _people() -> tuple[mcp_pool.SessionIdentity, mcp_pool.SessionIdentity]:
    d = uuid.uuid4()
    return (
        mcp_pool.SessionIdentity(on_behalf_of=uuid.uuid4(), department_id=d),
        mcp_pool.SessionIdentity(on_behalf_of=uuid.uuid4(), department_id=d),
    )


# ------------------------------------------------------------------ the key


async def test_the_key_separates_people_and_departments_with_identical_env() -> None:
    conn = uuid.uuid4()
    m1, m2, d1, d2 = uuid.uuid4(), uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    a = mcp_pool.SessionIdentity(on_behalf_of=m1, department_id=d1)
    b = mcp_pool.SessionIdentity(on_behalf_of=m2, department_id=d1)
    c = mcp_pool.SessionIdentity(on_behalf_of=m1, department_id=d2)
    for ident in (a, b, c):
        await _call(conn, identity=ident)
    assert _FakeSession.opened == 3
    assert len({mcp_pool.pool_key(conn, i, **SAME_LAUNCH) for i in (a, b, c)}) == 3
    assert mcp_pool.live_count(conn) == 3, "and none evicted another"


async def test_a_secret_is_part_of_the_key_but_never_kept_in_it(
    caplog: pytest.LogCaptureFixture,
) -> None:
    conn = uuid.uuid4()
    caplog.set_level(logging.DEBUG)
    k1 = mcp_pool.pool_key(conn, NOBODY, **launch(env={"ODOO_PASSWORD": "s3cret-1"}))
    k2 = mcp_pool.pool_key(conn, NOBODY, **launch(env={"ODOO_PASSWORD": "s3cret-2"}))
    assert k1 != k2
    await _call(conn, identity=NOBODY, env={"ODOO_PASSWORD": "s3cret-1"})
    await _call(conn, identity=NOBODY, env={"ODOO_PASSWORD": "s3cret-2"})
    await mcp_pool.sweep()
    await mcp_pool.close(conn)
    for key in (k1, k2):
        assert "s3cret" not in repr(key)
        assert "s3cret" not in repr(vars(key))
        assert "s3cret" not in repr(vars(key.identity))
    assert "s3cret" not in caplog.text


async def test_a_login_secret_is_part_of_the_key() -> None:
    """`HttpLogin` hides its secret from `repr`; the key must still see it."""
    from oc8.agent.http_tools import HttpLogin

    conn = uuid.uuid4()
    k1 = mcp_pool.pool_key(
        conn, NOBODY, **{**SAME_LAUNCH, "login": HttpLogin(kind="api_key", secret="one")}
    )
    k2 = mcp_pool.pool_key(
        conn, NOBODY, **{**SAME_LAUNCH, "login": HttpLogin(kind="api_key", secret="two")}
    )
    assert k1 != k2


# ------------------------------------------------------------------- reuse


async def test_one_identity_reuses_its_session_across_calls() -> None:
    conn = uuid.uuid4()
    a, _b = _people()
    for _ in range(5):
        assert await _call(conn, identity=a) == "ok:t"
    assert _FakeSession.opened == 1


async def test_parallel_calls_on_one_key_open_up_to_n_sessions_and_then_wait() -> None:
    conn = uuid.uuid4()
    a, _b = _people()
    timings = [mcp_pool.CallTiming() for _ in range(3)]
    await asyncio.gather(*(_call(conn, identity=a, delay=0.05, timing=t) for t in timings))
    assert _FakeSession.opened == 2
    assert sorted(t.session for t in timings) == ["opened", "opened", "waited"]
    assert _FakeSession.max_inflight == 1, "a session still serves one call at a time"


async def test_a_second_call_reports_a_reused_session() -> None:
    conn = uuid.uuid4()
    a, _b = _people()
    await _call(conn, identity=a)
    t = mcp_pool.CallTiming()
    await _call(conn, identity=a, timing=t)
    assert t.session == "reused"
    assert t.call_ms >= 0 and t.session_ms >= 0


# ------------------------------------------------------- a new fingerprint


async def test_a_new_fingerprint_closes_its_idle_siblings_and_retires_busy_ones() -> None:
    conn = uuid.uuid4()
    a, _b = _people()
    await _call(conn, identity=a, env={"K": "old"})  # idle under the old fingerprint
    slow = asyncio.create_task(_call(conn, identity=a, env={"K": "old"}, delay=0.1))
    await asyncio.sleep(0.01)  # the slow call now holds the old session
    await _call(conn, identity=a, env={"K": "new"})
    assert _FakeSession.opened == 2, "the busy call reused the idle old session"
    assert mcp_pool.live_count(conn) == 2, "the new one, and the busy old one"
    assert not mcp_pool.has_live(mcp_pool.pool_key(conn, a, **launch(env={"K": "old"})))
    assert await slow == "ok:t", "the retired session finished its call"
    assert mcp_pool.live_count(conn) == 1, "and closed when it returned"
    assert _FakeSession.closed == 1
    result = await _call(conn, identity=a, env={"K": "new"})
    assert result == "ok:t"
    assert _FakeSession.opened == 2, "the new session is reused"


async def test_another_identity_is_not_evicted_by_a_new_fingerprint() -> None:
    conn = uuid.uuid4()
    a, b = _people()
    await _call(conn, identity=b, env={"K": "x"})
    await _call(conn, identity=a, env={"K": "y"})
    assert mcp_pool.live_count(conn) == 2
    await mcp_pool.drain_closes()
    assert _FakeSession.closed == 0


async def test_a_read_and_a_modify_account_of_one_member_never_evict_each_other() -> None:
    """Direct access can give one member a read account and a modify account:
    two environments, both current. Alternating them must not churn."""
    conn = uuid.uuid4()
    person, dept = uuid.uuid4(), uuid.uuid4()
    reader = mcp_pool.SessionIdentity(on_behalf_of=person, department_id=dept, right="read")
    writer = mcp_pool.SessionIdentity(on_behalf_of=person, department_id=dept, right="modify")
    for _ in range(3):
        assert await _call(conn, identity=reader, env={"LOGIN": "reader"}) == "ok:t"
        assert await _call(conn, identity=writer, env={"LOGIN": "writer"}) == "ok:t"
    assert _FakeSession.opened == 2
    await mcp_pool.drain_closes()
    assert _FakeSession.closed == 0
    assert mcp_pool.live_count(conn) == 2


async def test_single_use_evicts_only_its_own_key() -> None:
    conn = uuid.uuid4()
    a, b = _people()
    await _call(conn, identity=a, env={"K": "1"})
    await _call(conn, identity=b, env={"K": "1"})
    await _call(conn, identity=a, env={"K": "1"}, reusable=False)
    assert mcp_pool.live_count(conn) == 1, "b's stays"
    assert mcp_pool.has_live(mcp_pool.pool_key(conn, b, **launch(env={"K": "1"})))
    assert _FakeSession.closed == 2, "a's pooled one and the single use"


# ------------------------------------------------------- cap and idle time


async def test_the_cap_closes_the_least_recently_used_idle_session() -> None:
    conn = uuid.uuid4()
    people = [mcp_pool.SessionIdentity(on_behalf_of=uuid.uuid4()) for _ in range(5)]
    keys = [mcp_pool.pool_key(conn, p, **SAME_LAUNCH) for p in people]
    for i, person in enumerate(people):
        await _call(conn, identity=person, now=T0 + dt.timedelta(seconds=i))
    k1, k2, k3, k4, k5 = keys
    assert mcp_pool.live_count() == 4
    await mcp_pool.drain_closes()
    assert _FakeSession.closed == 1
    assert not mcp_pool.has_live(k1)
    assert all(mcp_pool.has_live(k) for k in (k2, k3, k4, k5))


async def test_a_busy_session_is_never_closed_by_the_cap_or_the_sweep(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        mcp_pool,
        "_limits",
        lambda: mcp_pool.PoolLimits(per_key=2, idle=dt.timedelta(minutes=5), cap=1),
    )
    conn = uuid.uuid4()
    a, b = _people()
    k1 = mcp_pool.pool_key(conn, a, **SAME_LAUNCH)
    first = asyncio.create_task(_call(conn, identity=a, delay=0.2))
    await asyncio.sleep(0.01)
    second = asyncio.create_task(_call(conn, identity=b, delay=0.1))
    await asyncio.sleep(0.01)
    assert _FakeSession.opened == 2, "over the cap, the second call opens anyway"
    swept = await mcp_pool.sweep(now=dt.datetime.now(tz=dt.UTC) + dt.timedelta(hours=1))
    assert swept == 0, "the sweep leaves busy sessions alone"
    await mcp_pool.drain_closes()
    assert _FakeSession.closed == 0, "and so does the cap"
    assert mcp_pool.has_live(k1)
    k1_call_result = await first
    assert k1_call_result == "ok:t"
    assert await second == "ok:t"
    assert mcp_pool.live_count() <= 1, "the cap holds once the calls returned"


async def test_sweep_closes_sessions_idle_longer_than_the_timeout() -> None:
    conn = uuid.uuid4()
    a, _b = _people()
    await _call(conn, identity=a, now=T0)
    assert await mcp_pool.sweep(now=T0 + dt.timedelta(minutes=4)) == 0
    assert await mcp_pool.sweep(now=T0 + dt.timedelta(minutes=5, seconds=1)) == 1
    assert mcp_pool.live_count(conn) == 0
    assert _FakeSession.closed == 1


async def test_an_idle_session_is_also_dropped_on_use() -> None:
    conn = uuid.uuid4()
    a, _b = _people()
    await _call(conn, identity=a, now=T0)
    await _call(conn, identity=a, now=T0 + dt.timedelta(minutes=6))
    assert _FakeSession.opened == 2
    await mcp_pool.drain_closes()
    assert _FakeSession.closed == 1


async def test_an_idle_session_that_does_not_answer_a_ping_is_replaced() -> None:
    conn = uuid.uuid4()
    a, _b = _people()
    await _call(conn, identity=a, now=T0)
    _only_session(conn).ping_fails = True
    assert await _call(conn, identity=a, now=T0 + dt.timedelta(seconds=31)) == "ok:t"
    assert _FakeSession.opened == 2
    await mcp_pool.drain_closes()
    assert _FakeSession.closed == 1
    assert _only_session(conn).pings == 0, "the new session needed no ping"


async def test_a_session_used_moments_ago_is_not_pinged() -> None:
    conn = uuid.uuid4()
    a, _b = _people()
    await _call(conn, identity=a, now=T0)
    await _call(conn, identity=a, now=T0 + dt.timedelta(seconds=5))
    assert _only_session(conn).pings == 0
    assert _FakeSession.opened == 1


# ------------------------------------------------------------ cleanup


async def test_a_cancelled_call_closes_its_session() -> None:
    conn = uuid.uuid4()
    a, _b = _people()
    task = asyncio.create_task(_call(conn, identity=a, delay=1.0))
    await asyncio.sleep(0.01)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert mcp_pool.live_count(conn) == 0
    assert _FakeSession.closed == 1


async def test_close_all_stops_the_reaper_and_leaves_no_owner_task() -> None:
    conn = uuid.uuid4()
    a, _b = _people()
    await _call(conn, identity=a)
    assert mcp_pool._REAPER is not None, "opening a session starts the reaper"
    await mcp_pool.close_all()
    assert mcp_pool.live_count() == 0
    assert mcp_pool._REAPER is None
    leftover = [
        t
        for t in asyncio.all_tasks()
        if not t.done() and t.get_coro().__name__ in ("_own", "_reap")  # type: ignore[union-attr]
    ]
    assert not leftover


async def test_close_of_a_connection_closes_every_identity_of_it() -> None:
    conn, other = uuid.uuid4(), uuid.uuid4()
    a, b = _people()
    await _call(conn, identity=a)
    await _call(conn, identity=b)
    await _call(other, identity=a)
    await mcp_pool.close(conn)
    assert mcp_pool.live_count(conn) == 0
    assert mcp_pool.live_count(other) == 1


async def test_close_of_a_connection_closes_a_busy_session_when_its_call_returns() -> None:
    conn = uuid.uuid4()
    a, _b = _people()
    slow = asyncio.create_task(_call(conn, identity=a, delay=0.1))
    await asyncio.sleep(0.01)
    await mcp_pool.close(conn)
    assert _FakeSession.closed == 0, "not under its call"
    assert await slow == "ok:t"
    assert mcp_pool.live_count(conn) == 0
    assert _FakeSession.closed == 1


async def test_close_identity_closes_only_that_persons_sessions() -> None:
    conn, other = uuid.uuid4(), uuid.uuid4()
    a, b = _people()
    await _call(conn, identity=a)
    await _call(other, identity=a)
    await _call(conn, identity=b)
    assert a.on_behalf_of is not None
    await mcp_pool.close_identity(a.on_behalf_of, conn)
    assert {k.identity for k in mcp_pool._LANES if k.connection_id == conn} == {b}
    assert mcp_pool.live_count(other) == 1, "another connection is kept"
    await mcp_pool.close_identity(a.on_behalf_of)
    assert mcp_pool.live_count(other) == 0
    assert mcp_pool.live_count(conn) == 1, "the other person's session is kept"
    assert _FakeSession.closed == 2


async def test_close_identity_closes_a_busy_session_when_its_call_returns() -> None:
    conn = uuid.uuid4()
    a, _b = _people()
    assert a.on_behalf_of is not None
    slow = asyncio.create_task(_call(conn, identity=a, delay=0.1))
    await asyncio.sleep(0.01)
    await mcp_pool.close_identity(a.on_behalf_of)
    assert _FakeSession.closed == 0, "not under its call"
    assert await slow == "ok:t"
    assert mcp_pool.live_count(conn) == 0
    assert _FakeSession.closed == 1


async def test_warm_tools_reads_any_live_session_of_the_connection() -> None:
    conn = uuid.uuid4()
    a, _b = _people()
    assert mcp_pool.warm_tools(conn) is None
    await _call(conn, identity=a)
    assert mcp_pool.warm_tools(conn) == ["a", "b"]
    assert _FakeSession.opened == 1


async def test_the_capacity_is_read_on_every_acquire(monkeypatch: pytest.MonkeyPatch) -> None:
    """The per-key limit sits behind a seam an adaptive limiter can replace."""
    conn = uuid.uuid4()
    a, _b = _people()
    monkeypatch.setattr(mcp_pool, "_capacity", lambda key: 1)
    await asyncio.gather(*(_call(conn, identity=a, delay=0.02) for _ in range(3)))
    assert _FakeSession.opened == 1
    monkeypatch.setattr(mcp_pool, "_capacity", lambda key: 3)
    await asyncio.gather(*(_call(conn, identity=a, delay=0.02) for _ in range(3)))
    assert _FakeSession.opened == 3


# ------------------------------------------------- cancellation and closing


def _owners_alive() -> list[asyncio.Task[Any]]:
    return [
        t
        for t in asyncio.all_tasks()
        if not t.done() and t.get_coro().__name__ == "_own"  # type: ignore[union-attr]
    ]


async def test_a_call_cancelled_during_a_slow_ping_closes_its_session() -> None:
    conn = uuid.uuid4()
    a, _b = _people()
    await _call(conn, identity=a, now=T0)
    _only_session(conn).ping_delay = 1.0
    task = asyncio.create_task(_call(conn, identity=a, now=T0 + dt.timedelta(seconds=31)))
    await asyncio.sleep(0.05)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    await mcp_pool.drain_closes()
    assert mcp_pool.live_count(conn) == 0
    assert _FakeSession.closed == 1
    assert not _owners_alive()


async def test_a_call_cancelled_right_after_its_session_opened_closes_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A cancel landing after the new session joined its lane, while the
    open path's sweep and cap run."""
    conn = uuid.uuid4()
    a, _b = _people()

    def cancelled_here() -> list[Any]:
        raise asyncio.CancelledError

    monkeypatch.setattr(mcp_pool, "_over_cap", cancelled_here)
    with pytest.raises(asyncio.CancelledError):
        await _call(conn, identity=a)
    monkeypatch.undo()
    monkeypatch.setattr("oc8.agent.mcp_client.McpSession", _FakeSession)
    await mcp_pool.drain_closes()
    assert _FakeSession.opened == 1
    assert _FakeSession.closed == 1
    assert mcp_pool.live_count(conn) == 0
    assert not _owners_alive()


async def test_a_call_cancelled_while_its_session_opens_leaves_no_owner() -> None:
    conn = uuid.uuid4()
    a, _b = _people()
    task = asyncio.create_task(_call(conn, identity=a, env={"OPEN_DELAY": "1.0"}))
    await asyncio.sleep(0.05)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    await mcp_pool.drain_closes()
    assert mcp_pool.live_count(conn) == 0
    assert not _owners_alive()
    assert not mcp_pool._LANES, "and its empty lane is forgotten"


async def test_an_old_session_still_opening_when_a_new_fingerprint_arrives_is_never_reused() -> (
    None
):
    conn = uuid.uuid4()
    a, _b = _people()
    old_env = {"K": "old", "OPEN_DELAY": "0.1"}
    old = asyncio.create_task(_call(conn, identity=a, env=old_env))
    await asyncio.sleep(0.02)  # the old session is still opening
    assert await _call(conn, identity=a, env={"K": "new"}) == "ok:t"
    assert await old == "ok:t", "the old call is still served"
    await mcp_pool.drain_closes()
    assert _FakeSession.opened == 2
    assert _FakeSession.closed == 1, "the old session closed when its call returned"
    assert mcp_pool.live_count(conn) == 1
    assert not mcp_pool.has_live(mcp_pool.pool_key(conn, a, **launch(env=old_env)))
    assert mcp_pool.has_live(mcp_pool.pool_key(conn, a, **launch(env={"K": "new"})))


async def test_a_cancel_during_the_first_close_still_closes_every_session() -> None:
    conn, other = uuid.uuid4(), uuid.uuid4()
    a, _b = _people()
    await _call(conn, identity=a, now=T0)
    await _call(other, identity=a, now=T0)
    _only_session(conn).close_delay = 0.2
    _only_session(other).close_delay = 0.2
    sweeping = asyncio.create_task(mcp_pool.sweep(now=T0 + dt.timedelta(minutes=10)))
    await asyncio.sleep(0.05)
    sweeping.cancel()
    with pytest.raises(asyncio.CancelledError):
        await sweeping
    await mcp_pool.drain_closes()
    assert _FakeSession.closed == 2
    assert mcp_pool.live_count() == 0
    assert not _owners_alive()


async def test_closing_stale_sessions_is_off_the_calls_critical_path() -> None:
    conn = uuid.uuid4()
    a, _b = _people()
    await _call(conn, identity=a, env={"K": "old"})
    _only_session(conn).close_delay = 0.5
    started = asyncio.get_running_loop().time()
    assert await _call(conn, identity=a, env={"K": "new"}) == "ok:t"
    assert asyncio.get_running_loop().time() - started < 0.3
    assert _FakeSession.closed == 0, "still closing in the background"
    await mcp_pool.drain_closes()
    assert _FakeSession.closed == 1


async def test_a_woken_waiter_keeps_its_slot_against_a_fresh_caller(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(mcp_pool, "_capacity", lambda key: 1)
    a, _b = _people()
    key = mcp_pool.pool_key(uuid.uuid4(), a, **SAME_LAUNCH)
    lane = mcp_pool._lane_for(key)
    assert await mcp_pool._take_slot(key, lane) is False
    waiter = asyncio.create_task(mcp_pool._take_slot(key, lane))
    await asyncio.sleep(0)
    assert lane.waiting == 1
    mcp_pool._give_slot(key, lane)  # the holder is done
    fresh = asyncio.create_task(mcp_pool._take_slot(key, lane))
    await asyncio.sleep(0)
    assert await waiter is True
    assert not fresh.done(), "the fresh caller queues behind the woken one"
    mcp_pool._give_slot(key, lane)
    assert await fresh is True
    mcp_pool._give_slot(key, lane)
    assert key not in mcp_pool._LANES


async def test_a_waiter_cancelled_after_it_was_handed_a_slot_frees_the_lane(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(mcp_pool, "_capacity", lambda key: 1)
    a, _b = _people()
    key = mcp_pool.pool_key(uuid.uuid4(), a, **SAME_LAUNCH)
    lane = mcp_pool._lane_for(key)
    assert await mcp_pool._take_slot(key, lane) is False
    waiter = asyncio.create_task(mcp_pool._take_slot(key, lane))
    await asyncio.sleep(0)
    mcp_pool._give_slot(key, lane)  # hands the slot to the waiter
    waiter.cancel()
    with pytest.raises(asyncio.CancelledError):
        await waiter
    assert lane.in_use == 0
    assert key not in mcp_pool._LANES, "a lane nobody holds is forgotten, so the reaper can stop"


async def test_a_call_that_waited_is_not_stamped_with_the_time_it_started_waiting(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(mcp_pool, "_capacity", lambda key: 1)
    conn = uuid.uuid4()
    a, _b = _people()
    first = asyncio.create_task(_call(conn, identity=a, delay=0.2))
    await asyncio.sleep(0.01)
    asked = dt.datetime.now(tz=dt.UTC)
    second = asyncio.create_task(_call(conn, identity=a, delay=0.2))
    await first
    await asyncio.sleep(0.05)  # the second call now holds the session
    assert _only_live(conn).last_used - asked >= dt.timedelta(seconds=0.15)
    await second


async def test_a_session_owner_carries_no_run_files() -> None:
    from oc8.agent.run_files import RunFiles, current_run_files

    conn = uuid.uuid4()
    a, _b = _people()
    files = RunFiles(tenant_id=uuid.uuid4(), run_id=uuid.uuid4(), agent_id=uuid.uuid4())
    await _call(conn, identity=a, files=files)
    owner = _only_live(conn).owner
    assert owner.get_context().run(current_run_files) is None
    assert mcp_pool._REAPER is not None
    assert mcp_pool._REAPER.get_context().run(current_run_files) is None


# ------------------------------------------- several calls on one session


def _limits(**kw: Any) -> Any:
    values: dict[str, Any] = {"per_key": 2, "idle": dt.timedelta(minutes=5), "cap": 4}
    values.update(kw)
    return lambda: mcp_pool.PoolLimits(**values)


async def test_one_session_serves_concurrent_calls_up_to_its_declared_limit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(mcp_pool, "_limits", _limits(limit_initial=3))
    conn = uuid.uuid4()
    a, _b = _people()
    results = await asyncio.gather(
        *(_call(conn, identity=a, delay=0.05, concurrent_calls=3) for _ in range(3))
    )
    assert results == ["ok:t"] * 3
    assert _FakeSession.opened == 1, "one session took all three"
    assert _FakeSession.max_inflight == 3, "and ran them at once"
    assert mcp_pool.live_count(conn) == 1


async def test_parallel_reads_next_to_a_warm_session_open_a_second_one(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """One warm session that serves one call at a time (Odoo's bridge), the
    adaptive limit at its start of two, five sessions allowed per login:
    three reads at once must not queue on the warm session. The second
    opens a session of its own; only the third waits for a slot."""
    monkeypatch.setattr(mcp_pool, "_limits", _limits(per_key=5, cap=64))
    conn = uuid.uuid4()
    a, _b = _people()
    await _call(conn, identity=a)
    assert _FakeSession.opened == 1
    timings = [mcp_pool.CallTiming() for _ in range(3)]
    await asyncio.gather(
        *(_call(conn, identity=a, delay=0.1, timing=t, read=True) for t in timings)
    )
    assert _FakeSession.opened == 2, "a second session opened next to the warm one"
    assert sorted(str(t.session) for t in timings) == ["opened", "reused", "waited"]
    assert _FakeSession.max_inflight == 1, "and no session ran two calls at once"


async def test_default_concurrent_calls_of_one_keeps_calls_serial(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(mcp_pool, "_limits", _limits(per_key=3, limit_initial=3))
    conn = uuid.uuid4()
    a, _b = _people()
    await asyncio.gather(*(_call(conn, identity=a, delay=0.05) for _ in range(3)))
    assert _FakeSession.opened == 3
    assert _FakeSession.max_inflight == 1, "a session still serves one call at a time"


async def test_a_new_session_opens_only_when_all_slots_are_busy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(mcp_pool, "_limits", _limits(limit_initial=4))
    conn = uuid.uuid4()
    a, _b = _people()
    first = asyncio.create_task(_call(conn, identity=a, delay=0.2, concurrent_calls=2))
    await asyncio.sleep(0.05)
    second = asyncio.create_task(_call(conn, identity=a, delay=0.2, concurrent_calls=2))
    await asyncio.sleep(0.05)
    assert _FakeSession.opened == 1, "the second call took the first session's free slot"
    assert _only_live(conn).in_flight == 2
    third = asyncio.create_task(_call(conn, identity=a, delay=0.2, concurrent_calls=2))
    await asyncio.sleep(0.05)
    assert _FakeSession.opened == 2, "both slots busy: a second session opened"
    assert await asyncio.gather(first, second, third) == ["ok:t"] * 3
    assert _FakeSession.max_inflight == 2


async def test_a_failed_call_on_a_shared_session_closes_it_after_the_others_return(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(mcp_pool, "_limits", _limits(limit_initial=4))
    conn = uuid.uuid4()
    a, _b = _people()
    slow = asyncio.create_task(_call(conn, identity=a, delay=0.2, concurrent_calls=2))
    await asyncio.sleep(0.05)
    doomed = asyncio.create_task(_call(conn, identity=a, delay=1.0, concurrent_calls=2))
    await asyncio.sleep(0.05)
    doomed.cancel()
    with pytest.raises(asyncio.CancelledError):
        await doomed
    await mcp_pool.drain_closes()
    assert _FakeSession.closed == 0, "never closed under the other call"
    assert await slow == "ok:t"
    await mcp_pool.drain_closes()
    assert _FakeSession.closed == 1, "closed once the last call returned"
    assert mcp_pool.live_count(conn) == 0


# ------------------------------------------------ the adaptive limit (AIMD)


class _Clock:
    """A monotonic clock a test moves by hand."""

    def __init__(self) -> None:
        self.now = 100.0

    def __call__(self) -> float:
        return self.now


async def test_limit_grows_additively_on_success_and_halves_on_429(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = _Clock()
    limit = mcp_pool.AdaptiveLimit(initial=2, maximum=16, clock=clock)
    limit.succeeded()
    assert limit.value == 2, "one success of two is not yet a round"
    limit.succeeded()
    assert limit.value == 3, "a round of `limit` successes adds one"
    for _ in range(3):
        limit.succeeded()
    assert limit.value == 4
    limit.throttled()
    assert limit.value == 2, "a throttle halves it"

    # The same through the pool: a 429 from the far system halves the
    # family's limit, a success grows it.
    from oc8.agent.mcp_client import McpToolError

    monkeypatch.setattr(mcp_pool, "_limits", _limits(per_key=4, limit_initial=4))
    conn = uuid.uuid4()
    a, _b = _people()
    await _call(conn, identity=a)
    key = mcp_pool.pool_key(conn, a, **SAME_LAUNCH)
    assert mcp_pool._limit_of(key).value == 4

    async def too_many(tool: str, arguments: dict[str, Any]) -> str:
        raise McpToolError("HTTP 429 Too Many Requests")

    _only_session(conn).call = too_many  # type: ignore[method-assign]
    with pytest.raises(RuntimeError):
        await _call(conn, identity=a)
    assert mcp_pool._limit_of(key).value == 2


async def test_limit_never_drops_below_one_and_never_exceeds_max() -> None:
    clock = _Clock()
    limit = mcp_pool.AdaptiveLimit(initial=2, maximum=3, clock=clock)
    for _ in range(50):
        limit.succeeded()
    assert limit.value == 3, "capped at the maximum"
    for _ in range(10):
        clock.now += 2.0  # each throttle in a window of its own
        limit.throttled()
    assert limit.value == 1, "never below one"
    assert mcp_pool.AdaptiveLimit(initial=40, maximum=16, clock=clock).value == 16
    assert mcp_pool.AdaptiveLimit(initial=0, maximum=16, clock=clock).value == 1


async def test_one_burst_of_throttles_decreases_once_per_window() -> None:
    clock = _Clock()
    limit = mcp_pool.AdaptiveLimit(initial=8, maximum=16, clock=clock)
    for _ in range(5):
        limit.throttled()
    assert limit.value == 4, "one burst halves it once"
    clock.now += 0.9
    limit.throttled()
    assert limit.value == 4, "still the same window"
    clock.now += 0.2
    limit.throttled()
    assert limit.value == 2, "a new window may halve it again"


async def test_a_latency_spike_counts_as_congestion_at_most_once_per_limit_calls() -> None:
    clock = _Clock()
    limit = mcp_pool.AdaptiveLimit(initial=4, maximum=16, clock=clock)
    for _ in range(5):
        limit.succeeded(latency_s=0.1)
    grown = limit.value
    assert limit.succeeded(latency_s=1.0) is True, "over 3x the average"
    assert limit.value == grown // 2
    clock.now += 5.0
    assert limit.succeeded(latency_s=5.0) is False, "not again before `limit` more calls"


async def test_retry_after_blocks_new_calls_until_the_deadline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from oc8.agent.http_tools import HttpToolError

    conn = uuid.uuid4()
    a, _b = _people()
    await _call(conn, identity=a)
    session = _only_session(conn)
    original = session.call

    async def slow_down(tool: str, arguments: dict[str, Any]) -> str:
        session.call = original  # type: ignore[method-assign]
        raise HttpToolError("http", "429: slow down", status=429, retry_after="1")

    session.call = slow_down  # type: ignore[method-assign]
    with pytest.raises(RuntimeError):
        await _call(conn, identity=a)
    started = asyncio.get_running_loop().time()
    assert await _call(conn, identity=a) == "ok:t"
    waited = asyncio.get_running_loop().time() - started
    assert waited >= 0.9, f"the next call waited for Retry-After (waited {waited:.2f}s)"
    assert waited < 2.0


async def test_retry_after_is_capped_and_read_as_seconds_or_a_date() -> None:
    from email.utils import format_datetime

    assert mcp_pool.retry_after_seconds("7") == 7.0
    assert mcp_pool.retry_after_seconds("3600") == 60.0, "capped at a minute"
    assert mcp_pool.retry_after_seconds("soon") is None
    later = dt.datetime.now(tz=dt.UTC) + dt.timedelta(seconds=30)
    from_date = mcp_pool.retry_after_seconds(format_datetime(later, usegmt=True))
    assert from_date is not None and 25 <= from_date <= 31


async def test_the_limit_of_a_family_is_forgotten_with_its_last_session() -> None:
    conn = uuid.uuid4()
    a, _b = _people()
    await _call(conn, identity=a, now=T0)
    key = mcp_pool.pool_key(conn, a, **SAME_LAUNCH)
    mcp_pool._limit_of(key).value = 7
    await _call(conn, identity=a, now=T0)
    assert mcp_pool._limit_of(key).value >= 7, "kept while the family has a session"
    assert await mcp_pool.sweep(now=T0 + dt.timedelta(hours=1)) == 1
    assert (conn, a) not in mcp_pool._FAMILIES
    assert mcp_pool._limit_of(key).value == 2, "a fresh family starts over"


async def test_a_call_records_the_limit_it_started_under() -> None:
    conn = uuid.uuid4()
    a, _b = _people()
    timing = mcp_pool.CallTiming()
    await _call(conn, identity=a, timing=timing)
    assert timing.limit_at_start == 2


# ------------------------------------------------------------- retries


class _Attempts:
    """Stands in for a session's `call`: fails with `errors` in turn, then
    answers. Counts every attempt."""

    def __init__(self, *errors: BaseException) -> None:
        self.errors = list(errors)
        self.count = 0

    async def __call__(self, tool: str, arguments: dict[str, Any]) -> str:
        self.count += 1
        if self.errors:
            raise self.errors.pop(0)
        return "ok:again"


@pytest.fixture
def waits(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    """Every wait of the pool, recorded instead of slept: it moves the
    pool's clock on by as much."""
    seen: list[float] = []
    clock = _Clock()

    async def no_sleep(seconds: float) -> None:
        seen.append(seconds)
        clock.now += seconds

    monkeypatch.setattr(mcp_pool, "_sleep", no_sleep)
    monkeypatch.setattr(mcp_pool, "_monotonic", clock)
    return seen


async def test_a_throttled_read_is_retried_at_most_twice(waits: list[float]) -> None:
    from oc8.agent.mcp_client import McpToolError

    conn = uuid.uuid4()
    a, _b = _people()
    await _call(conn, identity=a)
    attempts = _Attempts(*(McpToolError("Rate limit exceeded") for _ in range(5)))
    _only_session(conn).call = attempts  # type: ignore[method-assign]
    timing = mcp_pool.CallTiming()
    with pytest.raises(mcp_pool.McpThrottled):
        await _call(conn, identity=a, read=True, system="Odoo", timing=timing)
    assert attempts.count == 3, "the first try and two retries"
    assert timing.retries == 2 and timing.throttled is True
    assert len(waits) == 2
    assert 0.4 <= waits[0] <= 0.6 and 1.2 <= waits[1] <= 1.8, waits

    # One that recovers on its first retry answers, and says it was retried.
    attempts = _Attempts(McpToolError("429 Too Many Requests"))
    _only_session(conn).call = attempts  # type: ignore[method-assign]
    timing = mcp_pool.CallTiming()
    assert await _call(conn, identity=a, read=True, timing=timing) == "ok:again"
    assert attempts.count == 2
    assert timing.retries == 1


async def test_a_throttled_read_waits_for_retry_after_before_its_retry(
    waits: list[float],
) -> None:
    from oc8.agent.http_tools import HttpToolError

    conn = uuid.uuid4()
    a, _b = _people()
    await _call(conn, identity=a)
    attempts = _Attempts(HttpToolError("http", "429: busy", status=429, retry_after="4"))
    _only_session(conn).call = attempts  # type: ignore[method-assign]
    assert await _call(conn, identity=a, read=True) == "ok:again"
    assert waits == [4.0], "the retry waited for Retry-After, and only for it"


async def test_a_throttled_write_is_never_retried_and_says_so(waits: list[float]) -> None:
    from oc8.agent.mcp_client import McpToolError

    conn = uuid.uuid4()
    a, _b = _people()
    await _call(conn, identity=a)
    attempts = _Attempts(McpToolError("Too many requests, try again later"))
    _only_session(conn).call = attempts  # type: ignore[method-assign]
    timing = mcp_pool.CallTiming()
    with pytest.raises(mcp_pool.McpThrottled) as caught:
        await _call(conn, identity=a, system="Odoo", timing=timing)
    assert attempts.count == 1, "a write is sent once"
    assert str(caught.value).startswith("Throttled by Odoo: try again later (retry after ")
    assert timing.retries == 0 and timing.throttled is True
    assert waits == []
    assert isinstance(caught.value, McpToolError), "a tool error: the session is kept"
    assert mcp_pool.live_count(conn) == 1


async def test_a_timed_out_write_is_never_retried(waits: list[float]) -> None:
    conn = uuid.uuid4()
    a, _b = _people()
    await _call(conn, identity=a)
    attempts = _Attempts(TimeoutError("no answer"))
    _only_session(conn).call = attempts  # type: ignore[method-assign]
    with pytest.raises(TimeoutError):
        await _call(conn, identity=a)
    assert attempts.count == 1, "the far system may have acted: never sent again"
    assert waits == []
    key = mcp_pool.pool_key(conn, a, **SAME_LAUNCH)
    assert mcp_pool._limit_of(key).value == 1, "but it lowered the limit"

    # Nor a read: it already took the whole deadline once.
    await _call(conn, identity=a)
    attempts = _Attempts(TimeoutError("no answer"))
    _only_session(conn).call = attempts  # type: ignore[method-assign]
    with pytest.raises(TimeoutError):
        await _call(conn, identity=a, read=True)
    assert attempts.count == 1


async def test_a_plain_tool_error_is_neither_retried_nor_a_throttle(waits: list[float]) -> None:
    from oc8.agent.mcp_client import McpToolError

    conn = uuid.uuid4()
    a, _b = _people()
    await _call(conn, identity=a)
    attempts = _Attempts(McpToolError("Record 4290 does not exist"))
    _only_session(conn).call = attempts  # type: ignore[method-assign]
    timing = mcp_pool.CallTiming()
    with pytest.raises(McpToolError, match="Record 4290"):
        await _call(conn, identity=a, read=True, timing=timing)
    assert attempts.count == 1
    assert timing.throttled is False and waits == []


@pytest.mark.parametrize(
    ("text", "throttled"),
    [
        ("Record 429 does not exist", False),
        ("Storage quota exceeded", False),
        ("Invoice 429 is already paid", False),
        ("HTTP 429 Too Many Requests", True),
        ("rate limit exceeded", True),
        ("status 429", True),
        ("Error 429: slow down", True),
        ("HTTP/1.1 429", True),
        ("429 too many calls", True),
        ("Rate quota exceeded", True),
    ],
)
async def test_only_a_rate_limit_text_reads_as_a_throttle(text: str, throttled: bool) -> None:
    """An ordinary tool error that quotes the number 429 or a storage quota
    is no throttle: the limit stays, a read is not retried, and a write's
    error is not reworded."""
    from oc8.agent.mcp_client import McpToolError

    assert (mcp_pool.throttle_signal(McpToolError(text)) is not None) is throttled


async def test_what_counts_as_a_read() -> None:
    assert mcp_pool.counts_as_read(account_right="read", call_right="modify", annotations=None)
    assert mcp_pool.counts_as_read(account_right="modify", call_right="read", annotations=None)
    assert mcp_pool.counts_as_read(
        account_right="modify", call_right="modify", annotations={"readOnlyHint": True}
    )
    assert not mcp_pool.counts_as_read(
        account_right="modify", call_right="modify", annotations={"readOnlyHint": "yes"}
    )
    assert not mcp_pool.counts_as_read(account_right=None, call_right="modify", annotations={})


async def test_a_tool_the_connection_classifies_as_a_write_is_never_a_read_by_its_hint() -> None:
    """The far server's `readOnlyHint` never overrules the connection's own
    classification: a declared write is not retried. The hint decides only
    for a tool the connection does not classify."""
    from oc8.authz.pdp import classifies

    scopes = {"read": ["search_records"], "modify": ["create_record"]}
    hint = {"readOnlyHint": True}
    assert classifies("create_record", scopes) and classifies("search_records", scopes)
    assert not classifies("archive_record", scopes) and not classifies("x", None)
    assert not mcp_pool.counts_as_read(
        account_right="modify",
        call_right="modify",
        annotations=hint,
        classified=classifies("create_record", scopes),
    )
    assert mcp_pool.counts_as_read(
        account_right="modify",
        call_right="modify",
        annotations=hint,
        classified=classifies("archive_record", scopes),
    )


# ------------------------------------------------------- the tenant cap


async def test_tenant_cap_closes_only_that_tenants_idle_sessions(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(mcp_pool, "_limits", _limits(cap=10, per_tenant=2))
    conn_1, conn_2 = uuid.uuid4(), uuid.uuid4()
    tenant_1, tenant_2 = uuid.uuid4(), uuid.uuid4()
    ones = [mcp_pool.SessionIdentity(on_behalf_of=uuid.uuid4()) for _ in range(3)]
    twos = [mcp_pool.SessionIdentity(on_behalf_of=uuid.uuid4()) for _ in range(2)]
    stamp = 0
    for ident in twos:
        await _call(
            conn_2, identity=ident, tenant_id=tenant_2, now=T0 + dt.timedelta(seconds=stamp)
        )
        stamp += 1
    for ident in ones:
        await _call(
            conn_1, identity=ident, tenant_id=tenant_1, now=T0 + dt.timedelta(seconds=stamp)
        )
        stamp += 1
    await mcp_pool.drain_closes()
    assert _FakeSession.closed == 1, "one over tenant 1's cap"
    keys_1 = [mcp_pool.pool_key(conn_1, i, **SAME_LAUNCH) for i in ones]
    keys_2 = [mcp_pool.pool_key(conn_2, i, **SAME_LAUNCH) for i in twos]
    assert not mcp_pool.has_live(keys_1[0]), "tenant 1's least recently used one"
    assert all(mcp_pool.has_live(k) for k in keys_1[1:])
    assert all(mcp_pool.has_live(k) for k in keys_2), "tenant 2, at its cap, untouched"
    assert mcp_pool.live_count() == 4


async def test_without_a_tenant_cap_only_the_global_cap_applies(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(mcp_pool, "_limits", _limits(cap=10))
    conn, tenant = uuid.uuid4(), uuid.uuid4()
    for i in range(5):
        await _call(
            conn,
            identity=mcp_pool.SessionIdentity(on_behalf_of=uuid.uuid4()),
            tenant_id=tenant,
            now=T0 + dt.timedelta(seconds=i),
        )
    await mcp_pool.drain_closes()
    assert _FakeSession.closed == 0
    assert mcp_pool.live_count(conn) == 5


# ------------------------------------------------------- run isolation


async def test_a_pooled_call_runs_in_the_callers_task() -> None:
    from oc8.agent.run_files import RunFiles, current_run_files

    conn = uuid.uuid4()
    a, _b = _people()
    await _call(conn, identity=a)  # the session is open and idle
    seen: dict[str, Any] = {}

    async def record(tool: str, arguments: dict[str, Any]) -> str:
        seen["task"] = asyncio.current_task()
        seen["files"] = current_run_files()
        return "ok:t"

    _only_session(conn).call = record  # type: ignore[method-assign]
    files = RunFiles(tenant_id=uuid.uuid4(), run_id=uuid.uuid4(), agent_id=uuid.uuid4())
    caller = asyncio.current_task()
    await _call(conn, identity=a, files=files)
    assert seen["task"] is caller
    assert seen["files"] is files
    assert seen["task"] is not _only_live(conn).owner
    assert current_run_files() is None, "and the caller's binding ends with the call"


async def test_concurrent_calls_on_one_session_each_see_their_own_runs_files(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from oc8.agent.run_files import RunFiles, current_run_files

    monkeypatch.setattr(mcp_pool, "_limits", _limits(limit_initial=4))
    conn = uuid.uuid4()
    a, _b = _people()
    await _call(conn, identity=a, concurrent_calls=2)
    seen: dict[str, Any] = {}

    async def record(tool: str, arguments: dict[str, Any]) -> str:
        await asyncio.sleep(0.05)  # both calls are in flight here
        seen[arguments["who"]] = current_run_files()
        return "ok:t"

    _only_session(conn).call = record  # type: ignore[method-assign]
    run_a = RunFiles(tenant_id=uuid.uuid4(), run_id=uuid.uuid4(), agent_id=uuid.uuid4())
    run_b = RunFiles(tenant_id=uuid.uuid4(), run_id=uuid.uuid4(), agent_id=uuid.uuid4())

    async def one(who: str, files: RunFiles) -> str:
        return await mcp_pool.call(
            conn,
            command="x",
            args=[],
            env={},
            tool="t",
            arguments={"who": who},
            identity=a,
            files=files,
            concurrent_calls=2,
        )

    await asyncio.gather(one("a", run_a), one("b", run_b))
    assert _FakeSession.opened == 1
    assert seen == {"a": run_a, "b": run_b}


# ------------------------------------------------------- fix round 1


async def test_retry_after_also_holds_a_call_already_queued(
    waits: list[float], monkeypatch: pytest.MonkeyPatch
) -> None:
    from oc8.agent.http_tools import HttpToolError

    monkeypatch.setattr(mcp_pool, "_limits", _limits(per_key=1, limit_initial=1))
    conn = uuid.uuid4()
    a, _b = _people()
    await _call(conn, identity=a)
    release = asyncio.Event()
    sent_at: list[float] = []

    async def first_then_ok(tool: str, arguments: dict[str, Any]) -> str:
        if arguments.get("who") == "a":
            await release.wait()
            raise HttpToolError("http", "429: busy", status=429, retry_after="30")
        sent_at.append(mcp_pool._monotonic())
        return "ok:b"

    _only_session(conn).call = first_then_ok  # type: ignore[method-assign]
    started = mcp_pool._monotonic()

    async def one(who: str) -> str:
        return await mcp_pool.call(
            conn, command="x", args=[], env={}, tool="t", arguments={"who": who}, identity=a
        )

    first = asyncio.create_task(one("a"))
    await asyncio.sleep(0.01)
    second = asyncio.create_task(one("b"))
    await asyncio.sleep(0.01)
    key = mcp_pool.pool_key(conn, a, **SAME_LAUNCH)
    assert mcp_pool._LANES[key].waiting == 1, "b is queued behind a"
    release.set()
    with pytest.raises(mcp_pool.McpThrottled):
        await first
    assert await second == "ok:b"
    assert sent_at and sent_at[0] >= started + 30, "b was not sent before the deadline"
    assert waits == [30.0]


async def test_one_calls_holds_are_bounded_and_a_held_call_never_reached_the_tool(
    waits: list[float], monkeypatch: pytest.MonkeyPatch
) -> None:
    from oc8.agent.http_tools import HttpToolError

    monkeypatch.setattr(mcp_pool, "MAX_HOLD_S", 50.0)
    conn = uuid.uuid4()
    a, _b = _people()
    await _call(conn, identity=a)
    attempts = _Attempts(HttpToolError("http", "429: busy", status=429, retry_after="60"))
    _only_session(conn).call = attempts  # type: ignore[method-assign]
    with pytest.raises(mcp_pool.McpThrottled, match="retry after 60s"):
        await _call(conn, identity=a, read=True, system="Odoo")
    assert attempts.count == 1, "a retry 60 s out would pass the 50 s bound"
    assert waits == []

    # A new call while the family is held past its bound: refused unsent.
    attempts = _Attempts()
    _only_session(conn).call = attempts  # type: ignore[method-assign]
    with pytest.raises(mcp_pool.McpThrottled) as caught:
        await _call(conn, identity=a, read=True, system="Odoo")
    assert attempts.count == 0
    assert mcp_pool.never_reached_the_tool(caught.value)


async def test_a_throttled_call_that_never_reached_the_tool_stays_marked(
    waits: list[float],
) -> None:
    from oc8.agent.mcp_client import McpToolError

    conn = uuid.uuid4()
    a, _b = _people()
    await _call(conn, identity=a)

    async def refused_before_sending(tool: str, arguments: dict[str, Any]) -> str:
        raise mcp_pool.mark_not_reached(McpToolError("429 Too Many Requests"))

    _only_session(conn).call = refused_before_sending  # type: ignore[method-assign]
    with pytest.raises(mcp_pool.McpThrottled) as caught:
        await _call(conn, identity=a)
    assert mcp_pool.never_reached_the_tool(caught.value)


async def test_a_call_does_not_join_a_session_whose_ping_is_pending(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(mcp_pool, "_limits", _limits(limit_initial=4))
    conn = uuid.uuid4()
    a, _b = _people()
    await _call(conn, identity=a, now=T0, concurrent_calls=2)
    _only_session(conn).ping_delay = 0.2
    later = T0 + dt.timedelta(seconds=31)
    pinged = asyncio.create_task(_call(conn, identity=a, now=later, concurrent_calls=2))
    await asyncio.sleep(0.05)  # the first call is pinging the idle session
    joiner = asyncio.create_task(_call(conn, identity=a, now=later, concurrent_calls=2))
    await asyncio.sleep(0.05)
    assert _FakeSession.opened == 2, "the joiner opened its own session instead"
    assert await asyncio.gather(pinged, joiner) == ["ok:t", "ok:t"]


async def test_the_limit_grows_only_while_calls_fill_it() -> None:
    conn = uuid.uuid4()
    a, _b = _people()
    for _ in range(10):
        await _call(conn, identity=a)
    key = mcp_pool.pool_key(conn, a, **SAME_LAUNCH)
    assert mcp_pool._limit_of(key).value == 2, "one call at a time never fills two"
    limit = mcp_pool.AdaptiveLimit(initial=2, maximum=16)
    for _ in range(4):
        limit.succeeded(window_full=False)
    assert limit.value == 2


async def test_latency_reports_congestion_only_when_the_limit_was_lowered() -> None:
    clock = _Clock()
    limit = mcp_pool.AdaptiveLimit(initial=1, maximum=16, clock=clock)
    limit.throttled()  # a decrease just now: the window is closed
    for _ in range(6):
        limit.succeeded(latency_s=0.1, window_full=False)
    assert limit.succeeded(latency_s=5.0) is False, "a spike inside the window lowers nothing"


async def test_a_retried_calls_timing_adds_up_its_attempts(waits: list[float]) -> None:
    from oc8.agent.mcp_client import McpToolError

    conn = uuid.uuid4()
    a, _b = _people()
    await _call(conn, identity=a)
    calls = 0

    async def slow_then_ok(tool: str, arguments: dict[str, Any]) -> str:
        nonlocal calls
        calls += 1
        await asyncio.sleep(0.05)
        if calls == 1:
            raise McpToolError("rate limit")
        return "ok:again"

    _only_session(conn).call = slow_then_ok  # type: ignore[method-assign]
    key = mcp_pool.pool_key(conn, a, **SAME_LAUNCH)
    first_limit = mcp_pool._limit_of(key).value
    timing = mcp_pool.CallTiming()
    assert await _call(conn, identity=a, read=True, timing=timing) == "ok:again"
    assert timing.retries == 1
    assert timing.call_ms >= 90, "both attempts' call time, not the last one's"
    assert timing.limit_at_start == first_limit


async def test_queued_calls_keep_their_order_when_the_limit_drops_below_in_flight(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(mcp_pool, "_limits", _limits(per_key=3, limit_initial=3))
    conn = uuid.uuid4()
    a, _b = _people()
    started: list[str] = []
    original = _FakeSession.call

    async def record(self: _FakeSession, tool: str, arguments: dict[str, Any]) -> str:
        started.append(str(arguments.get("tag")))
        return await original(self, tool, arguments)

    monkeypatch.setattr(_FakeSession, "call", record)

    async def one(tag: str, delay: float) -> str:
        return await mcp_pool.call(
            conn,
            command="x",
            args=[],
            env={},
            tool="t",
            arguments={"tag": tag, "delay": delay},
            identity=a,
        )

    busy = [asyncio.create_task(one(f"busy{i}", 0.1)) for i in range(3)]
    await asyncio.sleep(0.02)
    queued = []
    for tag in ("w1", "w2", "w3"):
        queued.append(asyncio.create_task(one(tag, 0.01)))
        await asyncio.sleep(0.005)
    key = mcp_pool.pool_key(conn, a, **SAME_LAUNCH)
    mcp_pool._limit_of(key).throttled()  # 3 -> 1, below the three in flight
    assert mcp_pool._limit_of(key).value == 1
    await asyncio.gather(*busy, *queued)
    assert [t for t in started if t.startswith("w")] == ["w1", "w2", "w3"]


async def test_a_tool_error_on_a_shared_session_keeps_it_for_its_siblings(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from oc8.agent.mcp_client import McpToolError

    monkeypatch.setattr(mcp_pool, "_limits", _limits(limit_initial=4))
    conn = uuid.uuid4()
    a, _b = _people()
    await _call(conn, identity=a, concurrent_calls=2)

    async def maybe_fail(tool: str, arguments: dict[str, Any]) -> str:
        await asyncio.sleep(float(arguments.get("delay", 0.01)))
        if arguments.get("bad"):
            raise McpToolError("Record 7 does not exist")
        return "ok:t"

    _only_session(conn).call = maybe_fail  # type: ignore[method-assign]

    async def one(**arguments: Any) -> str:
        return await mcp_pool.call(
            conn,
            command="x",
            args=[],
            env={},
            tool="t",
            arguments=arguments,
            identity=a,
            concurrent_calls=2,
        )

    sibling = asyncio.create_task(one(delay=0.2))
    await asyncio.sleep(0.02)
    with pytest.raises(McpToolError):
        await one(bad=True, delay=0.01)
    assert await sibling == "ok:t"
    await mcp_pool.drain_closes()
    assert _FakeSession.closed == 0
    assert not _only_live(conn).retired
    assert await one() == "ok:t"
    assert _FakeSession.opened == 1


async def test_the_settings_reach_the_pool(monkeypatch: pytest.MonkeyPatch) -> None:
    from oc8.config import get_settings

    monkeypatch.setenv("OC8_MCP_SESSIONS_PER_LOGIN", "3")
    monkeypatch.setenv("OC8_MCP_SESSION_IDLE_S", "120")
    monkeypatch.setenv("OC8_MCP_SESSIONS_MAX", "40")
    monkeypatch.setenv("OC8_MCP_SESSIONS_PER_TENANT", "7")
    monkeypatch.setenv("OC8_MCP_LIMIT_INITIAL", "3")
    monkeypatch.setenv("OC8_MCP_LIMIT_MAX", "9")
    get_settings.cache_clear()
    try:
        limits = _REAL_LIMITS()
    finally:
        get_settings.cache_clear()
    assert limits == mcp_pool.PoolLimits(
        per_key=3,
        idle=dt.timedelta(seconds=120),
        cap=40,
        limit_initial=3,
        limit_max=9,
        per_tenant=7,
    )


async def test_the_tenant_cap_from_the_settings_bites(monkeypatch: pytest.MonkeyPatch) -> None:
    from oc8.config import get_settings

    monkeypatch.setenv("OC8_MCP_SESSIONS_PER_TENANT", "2")
    get_settings.cache_clear()
    monkeypatch.setattr(mcp_pool, "_limits", _REAL_LIMITS)
    try:
        conn_1, conn_2 = uuid.uuid4(), uuid.uuid4()
        tenant_1, tenant_2 = uuid.uuid4(), uuid.uuid4()
        ones = [mcp_pool.SessionIdentity(on_behalf_of=uuid.uuid4()) for _ in range(3)]
        twos = [mcp_pool.SessionIdentity(on_behalf_of=uuid.uuid4()) for _ in range(2)]
        stamp = 0
        for conn, tenant, idents in ((conn_2, tenant_2, twos), (conn_1, tenant_1, ones)):
            for ident in idents:
                now = T0 + dt.timedelta(seconds=stamp)
                await _call(conn, identity=ident, tenant_id=tenant, now=now)
                stamp += 1
        await mcp_pool.drain_closes()
        assert _FakeSession.closed == 1, "one over tenant 1's cap of two"
        keys_1 = [mcp_pool.pool_key(conn_1, i, **SAME_LAUNCH) for i in ones]
        assert not mcp_pool.has_live(keys_1[0])
        assert mcp_pool.live_count(conn_2) == 2
    finally:
        await mcp_pool.close_all()
        get_settings.cache_clear()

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

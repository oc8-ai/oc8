"""Where one tool call's time went: six phases that tile the call."""

from __future__ import annotations

from collections.abc import Callable, Iterator

import pytest

from oc8.agent.harness import call_phases
from oc8.agent.harness.call_phases import PHASES, PhaseClock
from oc8.agent.mcp_pool import CallTiming


@pytest.fixture
def fake_monotonic(monkeypatch: pytest.MonkeyPatch) -> Iterator[Callable[[float], None]]:
    now = [0.0]

    def advance(seconds: float) -> None:
        now[0] += seconds

    monkeypatch.setattr(call_phases, "_monotonic", lambda: now[0])
    yield advance


def test_marks_tile_the_span_with_no_gap(fake_monotonic: Callable[[float], None]) -> None:
    advance = fake_monotonic
    clock = PhaseClock(started=0.0)
    advance(0.010)
    clock.mark("prepare")
    advance(0.020)
    clock.mark("guards")
    advance(0.030)
    clock.split_pool(CallTiming(session_ms=5, call_ms=25, session="reused"))
    advance(0.004)
    clock.mark("after")
    assert clock.phases() == {
        "prepare": 10,
        "access": 0,
        "guards": 20,
        "session": 5,
        "call": 25,
        "after": 4,
    }
    assert clock.total_ms() == 64 and clock.session_use == "reused"


def test_every_phase_key_is_present_even_when_unused() -> None:
    assert set(PhaseClock(started=0.0).phases()) == set(PHASES)


def test_a_clock_starts_now_when_given_no_start(fake_monotonic: Callable[[float], None]) -> None:
    fake_monotonic(5.0)
    clock = PhaseClock()
    fake_monotonic(0.007)
    clock.mark("prepare")
    assert clock.phases()["prepare"] == 7
    assert clock.session_use is None


def test_the_pool_split_never_gives_the_session_more_than_the_span(
    fake_monotonic: Callable[[float], None],
) -> None:
    clock = PhaseClock(started=0.0)
    fake_monotonic(0.003)
    # The pool's own clock may round a hair over the span it ran in.
    clock.split_pool(CallTiming(session_ms=9, call_ms=0, session="opened"))
    assert clock.phases()["session"] == 3
    assert clock.phases()["call"] == 0
    assert clock.total_ms() == 3


def test_added_time_counts_without_moving_the_last_mark(
    fake_monotonic: Callable[[float], None],
) -> None:
    clock = PhaseClock(started=0.0)
    fake_monotonic(0.002)
    clock.mark("prepare")
    clock.add("access", 40)
    clock.add("session", 3)
    clock.add("call", 55)
    fake_monotonic(0.001)
    clock.mark("after")
    assert clock.phases() == {
        "prepare": 2,
        "access": 40,
        "guards": 0,
        "session": 3,
        "call": 55,
        "after": 1,
    }
    assert clock.total_ms() == 101


def test_an_unknown_phase_is_refused() -> None:
    clock = PhaseClock(started=0.0)
    with pytest.raises(ValueError):
        clock.mark("teatime")
    with pytest.raises(ValueError):
        clock.add("teatime", 1)


def test_pool_facts_say_how_the_call_got_its_session_and_what_throttled_it(
    fake_monotonic: Callable[[float], None],
) -> None:
    clock = PhaseClock(started=0.0)
    assert clock.pool_facts() == {}
    fake_monotonic(0.010)
    clock.split_pool(
        CallTiming(
            session_ms=2, call_ms=8, session="waited", limit_at_start=4, throttled=True, retries=2
        )
    )
    assert clock.pool_facts() == {
        "sessionUse": "waited",
        "limit": 4,
        "retries": 2,
        "throttled": True,
    }


def test_pool_facts_leave_out_what_did_not_happen(fake_monotonic: Callable[[float], None]) -> None:
    clock = PhaseClock(started=0.0)
    fake_monotonic(0.010)
    # A single-use session has no adaptive limit (0); nothing was throttled.
    clock.note_pool(CallTiming(session_ms=2, call_ms=8, session="opened"))
    assert clock.pool_facts() == {"sessionUse": "opened"}


def test_a_prefetched_reads_untimed_wait_goes_to_prepare(
    fake_monotonic: Callable[[float], None],
) -> None:
    """A prefetched read spent 200 ms from the prefetch's start to its end
    (`wall_ms`): its access share, session and call account for 120 ms; the
    pre-pass guards and its wait for a free slot are the rest. That rest is
    `prepare`, so the call's duration is its wall time, not less."""
    clock = PhaseClock(started=0.0)
    fake_monotonic(0.004)
    clock.mark("prepare")
    clock.add_prefetched(
        access_ms=40, timing=CallTiming(session_ms=10, call_ms=70, session="reused"), wall_ms=200
    )
    fake_monotonic(0.006)
    clock.mark("after")
    assert clock.phases() == {
        "prepare": 4 + 80,
        "access": 40,
        "guards": 0,
        "session": 10,
        "call": 70,
        "after": 6,
    }
    assert clock.total_ms() == 4 + 200 + 6
    assert clock.pool_facts() == {"sessionUse": "reused"}


def test_a_prefetched_read_never_takes_back_measured_time(
    fake_monotonic: Callable[[float], None],
) -> None:
    """The pool's clocks may round a hair over the wall: no negative rest."""
    clock = PhaseClock(started=0.0)
    clock.add_prefetched(
        access_ms=40, timing=CallTiming(session_ms=10, call_ms=70, session="reused"), wall_ms=115
    )
    assert clock.phases()["prepare"] == 0
    assert clock.total_ms() == 120


def test_no_session_use_when_the_pool_failed_before_a_session_existed(
    fake_monotonic: Callable[[float], None],
) -> None:
    """A call whose session never opened (the bridge failed to start) did
    not "open" one: its timing says nothing about how it got a session."""
    assert CallTiming().session is None
    clock = PhaseClock(started=0.0)
    fake_monotonic(0.010)
    clock.split_pool(CallTiming(session_ms=10))
    assert clock.session_use is None
    assert clock.pool_facts() == {"sessionUse": None}

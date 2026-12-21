"""Where one tool call's time went, in six phases that tile the call.

- `prepare`: the batch context, the live state and file pinning;
- `access`: the access decision and the launch environment (`run_mcp_env`);
- `guards`: the record read, the policy, approvals, gates and the usage hold;
- `session`: getting a session of the pool (reused, opened or waited for);
- `call`: the MCP request itself;
- `after`: the bookkeeping after it, up to where it is stored.

A clock is marked at the end of each phase: the time since the last mark
goes to the phase named, so the phases add up to the whole span with no gap.
Time measured elsewhere (a read prefetched for the batch) is `add`ed. Only
durations and the pool's own facts are kept here -- never arguments, output,
environment or headers.
"""

from __future__ import annotations

import time
from typing import TYPE_CHECKING, Any, Final

if TYPE_CHECKING:
    from oc8.agent.mcp_pool import CallTiming

PHASES: Final = ("prepare", "access", "guards", "session", "call", "after")


def _monotonic() -> float:
    return time.monotonic()


def _check(phase: str) -> None:
    if phase not in PHASES:
        raise ValueError(f"unknown phase {phase!r}")


class PhaseClock:
    """The phases of one tool call. `started` (on `time.monotonic`): when the
    call's span began, e.g. before the batch it opens was built; now when
    not given."""

    def __init__(self, *, started: float | None = None) -> None:
        self._last = _monotonic() if started is None else started
        self._ms: dict[str, float] = dict.fromkeys(PHASES, 0.0)
        self._timing: CallTiming | None = None

    @property
    def session_use(self) -> str | None:
        """How the call got its session: reused, opened or waited. None when
        no MCP call ran, or the pool failed before the call had a session."""
        return self._timing.session if self._timing is not None else None

    def mark(self, phase: str) -> None:
        """The time since the last mark belongs to `phase`."""
        _check(phase)
        now = _monotonic()
        self._ms[phase] += max(0.0, now - self._last) * 1000
        self._last = now

    def split_pool(self, timing: CallTiming) -> None:
        """The time since the last mark was the pool's: its `session_ms` is
        `session` (never more than the span), the rest is `call`."""
        now = _monotonic()
        span = max(0.0, now - self._last) * 1000
        session = min(float(timing.session_ms), span)
        self._ms["session"] += session
        self._ms["call"] += span - session
        self._last = now
        self.note_pool(timing)

    def note_pool(self, timing: CallTiming) -> None:
        """Keep how the call got its session and what throttled it."""
        self._timing = timing

    def add(self, phase: str, ms: int) -> None:
        """Time measured elsewhere (a prefetched read's): counted, the last
        mark stays where it is."""
        _check(phase)
        self._ms[phase] += max(0, ms)

    def add_prefetched(self, *, access_ms: int, timing: CallTiming, wall_ms: int) -> None:
        """A read prefetched for the batch, measured there: its share of the
        batch's access decision, its session and its call, and `wall_ms`,
        the time from the prefetch's start to the read's end. What those do
        not account for -- the pre-pass guards and its wait for a free slot
        -- is `prepare`, so the read's duration is its wall time."""
        measured = max(0, access_ms) + max(0, timing.session_ms) + max(0, timing.call_ms)
        self.add("access", access_ms)
        self.add("session", timing.session_ms)
        self.add("call", timing.call_ms)
        self.add("prepare", wall_ms - measured)
        self.note_pool(timing)

    def phases(self) -> dict[str, int]:
        return {phase: round(self._ms[phase]) for phase in PHASES}

    def total_ms(self) -> int:
        """The sum of the phases as `phases` reports them."""
        return sum(self.phases().values())

    def pool_facts(self) -> dict[str, Any]:
        """For the live log, when an MCP call ran: `sessionUse` (None when
        the pool failed before the call had a session), the adaptive `limit`
        it started under, and `retries`/`throttled` only when they
        happened."""
        timing = self._timing
        if timing is None:
            return {}
        facts: dict[str, Any] = {"sessionUse": timing.session}
        if timing.limit_at_start:
            facts["limit"] = timing.limit_at_start
        if timing.retries:
            facts["retries"] = timing.retries
        if timing.throttled:
            facts["throttled"] = True
        return facts

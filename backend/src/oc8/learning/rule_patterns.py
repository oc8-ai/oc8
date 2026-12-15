"""Find patterns in how people decide held calls, for rule suggestions.

Pure logic, no database and no I/O: the caller passes the signals of one
(agent, connection, tool, own action, tier) that count for the currently
published rules, and gets back at most one proposal. Nothing here applies
anything; a suggestion always needs the person's click.

Owner defaults:

* Pattern 1, "always approved": at least 5 approvals of plain holds in the
  last 30 days and no rejection in that window. Suggests running on its own.
* Pattern 2, "up to X": at least 3 approvals with a value in the last 90
  days. The bound is the highest approved value rounded down to two
  significant digits (1,940 -> 1,900) and lies strictly below the lowest
  rejected value. A rejection at or below the highest approved value is
  ambiguous and suggests nothing.
* If both fit, pattern 2 wins.
* A declined suggestion is not offered again; pattern 2 may come back only
  when its bound differs from every declined bound by at least a factor of 2.
"""

from __future__ import annotations

import datetime as dt
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from decimal import ROUND_FLOOR, Decimal
from typing import Any, Final, Literal

PATTERN1_MIN_APPROVALS: Final = 5
PATTERN1_WINDOW: Final = dt.timedelta(days=30)
PATTERN2_MIN_APPROVALS: Final = 3
PATTERN2_WINDOW: Final = dt.timedelta(days=90)
SIGNAL_RETENTION: Final = dt.timedelta(days=90)
REOFFER_FACTOR: Final = Decimal(2)
VALUE_EUR_FIELD: Final[Mapping[str, str]] = {"source": "capa", "key": "value_eur"}

Pattern = Literal["always", "up_to"]


@dataclass(frozen=True)
class Signal:
    decision: Literal["approved", "rejected"]
    hold: Literal["plain", "condition"]
    decided_by: uuid.UUID
    decided_at: dt.datetime
    value: Decimal | None = None
    value_field: Mapping[str, Any] | None = None
    rule_id: str | None = None
    #: The call's recipient domains, sorted, when its card read them clear;
    #: never an address (D1).
    domains: tuple[str, ...] | None = None
    #: The card's recipients could not be read clear.
    unclear: bool = False


@dataclass(frozen=True)
class RaiseTarget:
    rule_id: str
    rule_hash: str
    condition: int
    old_bound: Decimal
    field: Mapping[str, Any]


@dataclass(frozen=True)
class Evidence:
    approved: int
    rejected: int
    highest_approved: Decimal | None
    lowest_rejected: Decimal | None
    approvers: Mapping[str, int]


@dataclass(frozen=True)
class Proposal:
    pattern: Pattern
    bound: Decimal | None
    field: Mapping[str, Any] | None
    target: RaiseTarget | None
    evidence: Evidence


@dataclass(frozen=True)
class Declined:
    pattern: Pattern
    bound: Decimal | None


def round_down_2sig(value: Decimal) -> Decimal:
    """Floor a positive value to two significant digits (1,940 -> 1,900)."""
    if not value.is_finite() or value == 0:
        return value
    step = Decimal(1).scaleb(value.adjusted() - 1)
    return value.quantize(step, rounding=ROUND_FLOOR).normalize()


def _number(value: Decimal | float | int | None) -> Decimal | None:
    """The value as a Decimal; floats go through their shortest repr."""
    if value is None:
        return None
    if isinstance(value, Decimal):
        return value
    return Decimal(repr(value))


def _usable(value: Decimal | None) -> bool:
    return value is not None and value.is_finite() and value > 0


def _evidence(approved: Sequence[Signal], rejected: Sequence[Signal]) -> Evidence:
    approvers: dict[str, int] = {}
    for s in approved:
        approvers[str(s.decided_by)] = approvers.get(str(s.decided_by), 0) + 1
    highs = [v for s in approved if (v := _number(s.value)) is not None]
    lows = [v for s in rejected if (v := _number(s.value)) is not None]
    return Evidence(
        approved=len(approved),
        rejected=len(rejected),
        highest_approved=max(highs) if highs else None,
        lowest_rejected=min(lows) if lows else None,
        approvers=approvers,
    )


def _pattern2(
    signals: Sequence[Signal], now: dt.datetime, targets: Mapping[str, RaiseTarget]
) -> Proposal | Literal[False] | None:
    """A proposal, None for "ambiguous, suggest nothing", False for "no pattern 2"."""
    w2 = [s for s in signals if now - s.decided_at <= PATTERN2_WINDOW]
    valued = sorted(
        (s for s in w2 if _usable(_number(s.value))), key=lambda s: s.decided_at, reverse=True
    )
    if not valued:
        return False
    field = valued[0].value_field

    def counts(s: Signal) -> bool:
        num = _number(s.value)
        if num is None or not num.is_finite() or s.value_field != field:
            return False
        if s.decision == "approved" and num <= 0:
            return False  # no evidence for an upper bound; not a rejection either
        if s.hold == "plain":
            return field == VALUE_EUR_FIELD
        return s.rule_id is not None and s.rule_id in targets and targets[s.rule_id].field == field

    group = [s for s in w2 if counts(s)]
    approved = [s for s in group if s.decision == "approved"]
    if len(approved) < PATTERN2_MIN_APPROVALS:
        return False
    rejected = [s for s in group if s.decision == "rejected"]
    if any(s.decision == "rejected" and s not in group for s in w2):
        return None
    high = max(v for s in approved if (v := _number(s.value)) is not None)
    lows = [v for s in rejected if (v := _number(s.value)) is not None]
    if lows and min(lows) <= high:
        return None
    bound = round_down_2sig(high)
    if bound <= 0:
        return False
    conditions = sorted(
        (s for s in group if s.hold == "condition"), key=lambda s: s.decided_at, reverse=True
    )
    target = targets[conditions[0].rule_id] if conditions and conditions[0].rule_id else None
    if target is not None and bound <= target.old_bound:
        return False
    return Proposal("up_to", bound, field, target, _evidence(approved, rejected))


def find_pattern(
    signals: Sequence[Signal], *, now: dt.datetime, targets: Mapping[str, RaiseTarget]
) -> Proposal | None:
    """The one suggestion the signals support, or None. Pattern 2 wins over 1."""
    two = _pattern2(signals, now, targets)
    if two is None:
        return None
    if two is not False:
        return two
    if any(s.value is not None for s in signals):
        return None  # an action with values never gets "always"
    w1 = [s for s in signals if now - s.decided_at <= PATTERN1_WINDOW]
    approved = [s for s in w1 if s.decision == "approved" and s.hold == "plain"]
    if len(approved) >= PATTERN1_MIN_APPROVALS and not any(s.decision == "rejected" for s in w1):
        return Proposal("always", None, None, None, _evidence(approved, []))
    return None


def blocked(proposal: Proposal, declined: Sequence[Declined]) -> bool:
    """True when an earlier decline keeps this proposal from being offered."""
    if any(d.pattern == "always" for d in declined):
        return True
    if proposal.pattern == "always":
        return bool(declined)
    for d in declined:
        if d.bound is None or proposal.bound is None:
            return True
        if proposal.bound < d.bound * REOFFER_FACTOR and proposal.bound * REOFFER_FACTOR > d.bound:
            return True
    return False

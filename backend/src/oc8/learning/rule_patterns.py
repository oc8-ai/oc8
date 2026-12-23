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
* Pattern 3, "domains": let R be every recipient domain of a rejection in
  the last 30 days. A domain is proposed when it appears in at least 5
  approvals of plain holds in the last 30 days whose recipient domains all
  lie outside R; a domain in R is never proposed. A rejection in that window
  whose recipients were not read as a clear domain set (unclear, or none)
  blocks pattern 3 for the action (fail closed). Several domains may be
  proposed together when each reaches the threshold on its own. Free-mail
  and the tenant's internal domains (`DomainContext.excluded`) are never
  proposed. The proposal is the union of the learned rule's accepted
  domains minus R and the new ones (the never-proposed filters apply to
  new domains only), and is made only when there is at least one new
  domain. A signal carrying domains and `unclear` at once is malformed: it
  counts for no domain, and as a rejection it blocks (fail closed).
* Precedence: pattern 2 > pattern 3 > pattern 1. A recipient-bearing action
  (the catalog offers its recipients, or a signal carries a recipient term)
  never gets "always". On an irreversible-send tool (`domains_only`) only
  pattern 3 runs.
* A declined suggestion is not offered again; pattern 2 may come back only
  when its bound differs from every declined bound by at least a factor of 2.
  Declines count per pattern family: "always" and "up_to" block each other
  (ruling P1), while "domains" is independent of both. Declined domains, and
  domains removed at accept, are never proposed again
  (`DomainContext.declined`); `blocked` leaves a domains proposal alone.
"""

from __future__ import annotations

import datetime as dt
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from decimal import ROUND_FLOOR, Decimal
from typing import Any, Final, Literal

from oc8.guardrails.addresses import is_free_mail
from oc8.guardrails.recipients import MAX_DOMAINS

PATTERN1_MIN_APPROVALS: Final = 5
PATTERN1_WINDOW: Final = dt.timedelta(days=30)
PATTERN2_MIN_APPROVALS: Final = 3
PATTERN2_WINDOW: Final = dt.timedelta(days=90)
PATTERN3_MIN_APPROVALS: Final = 5
PATTERN3_WINDOW: Final = dt.timedelta(days=30)
SIGNAL_RETENTION: Final = dt.timedelta(days=90)
REOFFER_FACTOR: Final = Decimal(2)
VALUE_EUR_FIELD: Final[Mapping[str, str]] = {"source": "capa", "key": "value_eur"}

Pattern = Literal["always", "up_to", "domains"]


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
    #: The decided card.
    approval_id: uuid.UUID | None = None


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
    #: Pattern 3: each newly proposed domain and the approvals counted for it.
    domains: Mapping[str, int] = field(default_factory=dict)
    #: The cards of every decision that shaped the proposal: who may see it
    #: is decided by their runs (`rule_suggestions.visible_to`).
    approvals: tuple[uuid.UUID, ...] = ()


@dataclass(frozen=True)
class Proposal:
    pattern: Pattern
    bound: Decimal | None
    field: Mapping[str, Any] | None
    target: RaiseTarget | None
    evidence: Evidence
    #: Pattern 3: the whole proposed domain set, sorted.
    domains: tuple[str, ...] = ()
    #: Pattern 3: those of `domains` the learned rule already holds.
    accepted: tuple[str, ...] = ()


@dataclass(frozen=True)
class Declined:
    pattern: Pattern
    bound: Decimal | None


@dataclass(frozen=True)
class DomainContext:
    """What pattern 3 needs to know besides the signals."""

    #: The tenant's internal domains: never proposed.
    excluded: frozenset[str] = frozenset()
    #: Domains declined or removed at accept: never proposed again.
    declined: frozenset[str] = frozenset()
    #: The domains of the action's learned domains rule.
    accepted: frozenset[str] = frozenset()
    #: The catalog offers the tool's recipients: never "always".
    recipient_bearing: bool = False
    #: An irreversible-send tool (owner decision 4): patterns 1 and 2 never run.
    domains_only: bool = False


NO_DOMAINS: Final = DomainContext()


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


def _cards(signals: Sequence[Signal]) -> tuple[uuid.UUID, ...]:
    return tuple(sorted({s.approval_id for s in signals if s.approval_id is not None}))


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
        approvals=_cards([*approved, *rejected]),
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


def _pattern3(signals: Sequence[Signal], now: dt.datetime, ctx: DomainContext) -> Proposal | None:
    """The domains proposal, or None. Fails closed on a rejection whose
    recipients are not a clear domain set, and on a malformed signal that
    carries domains and `unclear` at once (it counts for no domain, and as a
    rejection it blocks), and when the union would list more than
    `MAX_DOMAINS` domains (no condition could hold it)."""
    w3 = [s for s in signals if now - s.decided_at <= PATTERN3_WINDOW]
    rejections = [s for s in w3 if s.decision == "rejected"]
    if any(s.domains is None or s.unclear for s in rejections):
        return None
    rejected = {d for s in rejections for d in s.domains or ()}
    approved = [
        s
        for s in w3
        if s.decision == "approved"
        and s.hold == "plain"
        and s.domains
        and not s.unclear
        and not rejected.intersection(s.domains)
    ]
    count: dict[str, int] = {}
    for s in approved:
        for d in set(s.domains or ()):
            count[d] = count.get(d, 0) + 1
    new = sorted(
        d
        for d, n in count.items()
        if n >= PATTERN3_MIN_APPROVALS
        and d not in ctx.excluded
        and not is_free_mail(d)
        and d not in ctx.declined
        and d not in ctx.accepted
    )
    if not new:
        return None
    # The union is accepted minus R plus new. The never-proposed filters
    # (internal, declined, free mail) apply to new domains only: an accepted
    # domain is the person's own choice, and dropping it would silently
    # narrow their rule on accept.
    kept = frozenset(ctx.accepted - rejected)
    union = kept | set(new)
    if len(union) > MAX_DOMAINS:
        return None  # one condition holds at most MAX_DOMAINS: never acceptable
    used = [s for s in approved if set(s.domains or ()).intersection(new)]
    evidence = _evidence(used, [])
    # A rejection that took a domain out of the rule shows in what is missing.
    narrowed = [s for s in rejections if ctx.accepted.intersection(s.domains or ())]
    return Proposal(
        "domains",
        None,
        None,
        None,
        Evidence(
            approved=evidence.approved,
            rejected=0,
            highest_approved=None,
            lowest_rejected=None,
            approvers=evidence.approvers,
            domains={d: count[d] for d in new},
            approvals=_cards([*used, *narrowed]),
        ),
        domains=tuple(sorted(union)),
        accepted=tuple(sorted(kept)),
    )


def find_pattern(
    signals: Sequence[Signal],
    *,
    now: dt.datetime,
    targets: Mapping[str, RaiseTarget],
    domains: DomainContext = NO_DOMAINS,
) -> Proposal | None:
    """The one suggestion the signals support, or None.

    Pattern 2 wins over 3, and 3 over 1. A recipient-bearing action never
    gets "always"; with `domains.domains_only` only pattern 3 runs."""
    if not domains.domains_only:
        two = _pattern2(signals, now, targets)
        if two is None:
            return None
        if two is not False:
            return two
    bearing = (
        domains.recipient_bearing
        or domains.domains_only
        or any(s.domains is not None or s.unclear for s in signals)
    )
    if bearing:
        return _pattern3(signals, now, domains)
    if any(s.value is not None for s in signals):
        return None  # an action with values never gets "always"
    w1 = [s for s in signals if now - s.decided_at <= PATTERN1_WINDOW]
    approved = [s for s in w1 if s.decision == "approved" and s.hold == "plain"]
    if len(approved) >= PATTERN1_MIN_APPROVALS and not any(s.decision == "rejected" for s in w1):
        return Proposal("always", None, None, None, _evidence(approved, []))
    return None


def blocked(proposal: Proposal, declined: Sequence[Declined]) -> bool:
    """True when an earlier decline keeps this proposal from being offered.

    Declines are per pattern family: "always" and "up_to" block each other
    (ruling P1); "domains" neither blocks nor is blocked by them. A domains
    proposal is never blocked here: its declined domains are left out in
    `find_pattern` (`DomainContext.declined`)."""
    if proposal.pattern == "domains":
        return False
    declined = [d for d in declined if d.pattern != "domains"]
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

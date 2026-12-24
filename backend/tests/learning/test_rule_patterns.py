"""Pattern logic for rule suggestions: pure, no database."""

from __future__ import annotations

import dataclasses
import datetime as dt
import uuid
from decimal import Decimal
from typing import Any

import pytest

from oc8.guardrails.recipients import MAX_DOMAINS
from oc8.learning.rule_patterns import (
    NO_DOMAINS,
    PATTERN3_MIN_APPROVALS,
    PATTERN3_WINDOW,
    VALUE_EUR_FIELD,
    Declined,
    DomainContext,
    Evidence,
    Proposal,
    RaiseTarget,
    Signal,
    blocked,
    find_pattern,
    round_down_2sig,
)

NOW = dt.datetime(2026, 12, 12, 12, 0, tzinfo=dt.UTC)
ME = uuid.uuid4()
ANNA = uuid.uuid4()
OTHER_FIELD = {"source": "capa", "key": "quantity"}


def _sig(
    decision: str = "approved",
    value: Any = None,
    *,
    days: float = 1,
    hold: str = "plain",
    by: uuid.UUID = ME,
    field: Any = "eur",
    rule_id: str | None = None,
) -> Signal:
    if value is not None and not isinstance(value, float | Decimal):
        value = Decimal(str(value))
    if field == "eur":
        field = VALUE_EUR_FIELD if value is not None else None
    return Signal(
        decision=decision,  # type: ignore[arg-type]
        hold=hold,  # type: ignore[arg-type]
        decided_by=by,
        decided_at=NOW - dt.timedelta(days=days),
        value=value,
        value_field=field,
        rule_id=rule_id,
    )


def _plain(n: int, *, days: float = 1) -> list[Signal]:
    return [_sig(days=days + i * 0.01) for i in range(n)]


def _valued(*values: Any, **kw: Any) -> list[Signal]:
    return [_sig(value=v, days=1 + i * 0.01, **kw) for i, v in enumerate(values)]


def _target(
    old: int = 500, field: Any = VALUE_EUR_FIELD, rule_id: str = "r1"
) -> dict[str, RaiseTarget]:
    return {
        rule_id: RaiseTarget(
            rule_id=rule_id, rule_hash="h", condition=0, old_bound=Decimal(old), field=field
        )
    }


def _find(signals: list[Signal], targets: dict[str, RaiseTarget] | None = None) -> Proposal | None:
    return find_pattern(signals, now=NOW, targets=targets or {})


def _up_to(bound: int) -> Proposal:
    ev = Evidence(
        approved=3, rejected=0, highest_approved=Decimal(bound), lowest_rejected=None, approvers={}
    )
    return Proposal(
        pattern="up_to", bound=Decimal(bound), field=VALUE_EUR_FIELD, target=None, evidence=ev
    )


def _always() -> Proposal:
    ev = Evidence(approved=5, rejected=0, highest_approved=None, lowest_rejected=None, approvers={})
    return Proposal(pattern="always", bound=None, field=None, target=None, evidence=ev)


@pytest.mark.parametrize(
    "value, expected",
    [
        ("1940", "1900"),
        ("1999.99", "1900"),
        ("85", "85"),
        ("9", "9"),
        ("105", "100"),
        ("12345.67", "12000"),
        ("0.123", "0.12"),
        ("1000000", "1000000"),
        ("0", "0"),
        ("1E+40", "1E+40"),
        ("98765432109876543210987654321098765", "98000000000000000000000000000000000"),
        ("10", "10"),
        ("99", "99"),
        ("100", "100"),
    ],
)
def test_round_down_two_significant_digits(value: str, expected: str) -> None:
    assert round_down_2sig(Decimal(value)) == Decimal(expected)


def test_five_approvals_in_30_days_suggest_always() -> None:
    p = _find(_plain(5))
    assert p is not None
    assert p.pattern == "always"
    assert p.bound is None and p.field is None and p.target is None
    assert p.evidence.approved == 5


def test_four_approvals_are_not_enough() -> None:
    assert _find(_plain(4)) is None


def test_an_approval_older_than_30_days_does_not_count() -> None:
    assert _find([*_plain(4), _sig(days=31)]) is None


def test_an_approval_at_exactly_30_days_counts() -> None:
    p = _find([*_plain(4), _sig(days=30)])
    assert p is not None and p.pattern == "always"


def test_one_rejection_in_the_window_blocks_always() -> None:
    assert _find([*_plain(5), _sig("rejected")]) is None


def test_a_rejection_older_than_the_window_does_not_block_always() -> None:
    p = _find([*_plain(5), _sig("rejected", days=31)])
    assert p is not None and p.pattern == "always"


def test_only_plain_holds_count_for_always() -> None:
    assert (
        _find([_sig(hold="condition", rule_id="r1", days=1 + i * 0.01) for i in range(5)]) is None
    )


def test_an_action_with_values_never_gets_always() -> None:
    assert _find([*_plain(5), *_valued(100, 200)]) is None


def test_three_values_suggest_up_to_the_rounded_highest() -> None:
    p = _find(_valued(1200, 1500, 1940))
    assert p is not None
    assert p.pattern == "up_to"
    assert p.bound == Decimal("1900")
    assert p.evidence.highest_approved == Decimal("1940")
    assert p.evidence.approved == 3
    assert p.field == VALUE_EUR_FIELD
    assert p.target is None


def test_two_values_are_not_enough() -> None:
    assert _find(_valued(1200, 1500)) is None


def test_the_window_of_pattern_2_is_90_days() -> None:
    old = [_sig(value=v, days=d) for v, d in [(1200, 90), (1500, 50), (1940, 10)]]
    p = _find(old)
    assert p is not None and p.evidence.approved == 3
    too_old = [_sig(value=v, days=d) for v, d in [(1200, 91), (1500, 50), (1940, 10)]]
    assert _find(too_old) is None


def test_bound_stays_below_the_lowest_rejection() -> None:
    p = _find(
        [*_valued(1200, 1500, 1940), _sig("rejected", 8500, days=2), _sig("rejected", 9000, days=3)]
    )
    assert p is not None
    assert p.bound == Decimal("1900")
    assert p.evidence.lowest_rejected == Decimal("8500")
    assert p.evidence.rejected == 2


def test_a_rejection_below_the_highest_approval_means_no_suggestion() -> None:
    assert _find([*_valued(1200, 1500, 1940), _sig("rejected", 1600)]) is None


def test_a_rejection_equal_to_the_highest_approval_means_no_suggestion() -> None:
    assert _find([*_valued(1200, 1500, 1940), _sig("rejected", 1940)]) is None


def test_a_rejection_just_above_the_highest_approval_is_fine() -> None:
    p = _find([*_valued(1200, 1500, 1940), _sig("rejected", "1940.01")])
    assert p is not None and p.bound == Decimal("1900")


def test_a_rejection_without_a_value_blocks_up_to() -> None:
    assert _find([*_valued(1200, 1500, 1940), _sig("rejected")]) is None


def test_a_rejection_on_another_field_blocks_up_to() -> None:
    assert _find([*_valued(1200, 1500, 1940), _sig("rejected", 9000, field=OTHER_FIELD)]) is None


def test_up_to_wins_over_always() -> None:
    p = _find(_valued(10, 20, 30, 40, 50, 60))
    assert p is not None and p.pattern == "up_to"
    assert p.bound == Decimal("60")


def test_condition_holds_raise_the_persons_bound() -> None:
    sigs = _valued(900, 1400, 1940, hold="condition", rule_id="r1")
    p = _find(sigs, _target(500))
    assert p is not None
    assert p.pattern == "up_to"
    assert p.bound == Decimal("1900")
    assert p.target is not None and p.target.rule_id == "r1"


def test_plain_and_condition_holds_are_counted_together() -> None:
    sigs = [*_valued(900, 1400), *_valued(1940, hold="condition", rule_id="r1", by=ANNA)]
    p = _find(sigs, _target(500))
    assert p is not None and p.target is not None and p.evidence.approved == 3


def test_no_raise_when_the_bound_would_not_go_up() -> None:
    assert _find(_valued(900, 1400, 1940, hold="condition", rule_id="r1"), _target(2000)) is None


def test_no_raise_when_the_bound_equals_the_old_one() -> None:
    assert _find(_valued(900, 1400, 1940, hold="condition", rule_id="r1"), _target(1900)) is None


def test_a_condition_hold_of_another_rule_does_not_count() -> None:
    assert _find(_valued(900, 1400, 1940, hold="condition", rule_id="r2"), _target(500)) is None


def test_a_condition_hold_on_another_field_does_not_count() -> None:
    sigs = _valued(900, 1400, 1940, hold="condition", rule_id="r1")
    assert _find(sigs, _target(500, field=OTHER_FIELD)) is None


def test_a_plain_hold_on_another_field_does_not_count() -> None:
    assert _find(_valued(900, 1400, 1940, field=OTHER_FIELD)) is None


def test_the_most_recent_valued_signal_picks_the_field() -> None:
    sigs = [
        _sig(value=10, days=5, field=OTHER_FIELD),
        _sig(value=20, days=4, field=OTHER_FIELD),
        _sig(value=30, days=3, field=OTHER_FIELD),
        *_valued(900, 1400, 1940),
    ]
    p = _find(sigs, {"x": RaiseTarget("x", "h", 0, Decimal(1), OTHER_FIELD)})
    assert p is not None and p.field == VALUE_EUR_FIELD and p.bound == Decimal("1900")


def test_approvers_are_counted() -> None:
    sigs = [
        _sig(value=100, by=ANNA, days=1),
        _sig(value=200, by=ANNA, days=2),
        _sig(value=300, by=ANNA, days=3),
        _sig(value=250, by=ME, days=4),
    ]
    p = _find(sigs)
    assert p is not None
    assert dict(p.evidence.approvers) == {str(ANNA): 3, str(ME): 1}


@pytest.mark.parametrize("value", ["0", "-5"])
def test_non_positive_values_suggest_nothing(value: str) -> None:
    assert _find(_valued(value, value, value)) is None


def test_non_positive_approvals_among_positive_ones_do_not_break_the_bound() -> None:
    p = _find(_valued(0, -5, 40, 70, 85))
    assert p is not None and p.bound == Decimal("85")


@pytest.mark.parametrize("value", ["NaN", "Infinity", "-Infinity"])
def test_non_finite_values_suggest_nothing(value: str) -> None:
    assert _find(_valued(value, value, value)) is None


def test_values_below_ten_keep_their_digit() -> None:
    p = _find(_valued(2, 5, 9))
    assert p is not None and p.bound == Decimal("9")


def test_very_large_values_round_to_two_digits() -> None:
    p = _find(_valued(10**30, 2 * 10**30, "1999999999999999999999999999999999"))
    assert p is not None and p.bound == Decimal("1900000000000000000000000000000000")


def test_float_values_are_treated_like_decimals() -> None:
    p = _find(_valued(1200.0, 1500.5, 1940.25))
    assert p is not None and p.bound == Decimal("1900")
    assert p.evidence.highest_approved == Decimal("1940.25")


def test_a_float_that_is_not_exact_does_not_lose_the_boundary() -> None:
    # 0.1 + 0.2 style noise must not push a rejection across the highest approval.
    sigs = [*_valued(0.5, 0.6, 0.7), _sig("rejected", 0.7)]
    assert _find(sigs) is None


def test_no_signals_suggest_nothing() -> None:
    assert _find([]) is None


def test_a_declined_always_never_comes_back() -> None:
    assert blocked(_always(), [Declined("always", None)]) is True
    assert blocked(_up_to(1900), [Declined("always", None)]) is True


def test_nothing_declined_blocks_nothing() -> None:
    assert blocked(_always(), []) is False
    assert blocked(_up_to(1900), []) is False


@pytest.mark.parametrize(
    "declined, new, offered",
    [
        (1900, 1900, False),
        (1900, 3700, False),
        (1900, 3800, True),
        (1900, 950, True),
        (1900, 951, False),
    ],
)
def test_a_declined_up_to_comes_back_only_at_a_factor_of_two(
    declined: int, new: int, offered: bool
) -> None:
    assert blocked(_up_to(new), [Declined("up_to", Decimal(declined))]) is not offered


def test_a_declined_up_to_blocks_always() -> None:
    assert blocked(_always(), [Declined("up_to", Decimal(1900))]) is True


def test_a_declined_up_to_without_a_bound_blocks_up_to() -> None:
    assert blocked(_up_to(1900), [Declined("up_to", None)]) is True


def test_every_declined_bound_must_be_far_enough() -> None:
    declined = [Declined("up_to", Decimal(1900)), Declined("up_to", Decimal(7000))]
    assert blocked(_up_to(3800), declined) is True
    assert blocked(_up_to(3800), declined[:1]) is False


def test_approvals_at_or_below_zero_do_not_count_toward_the_minimum() -> None:
    assert _find(_valued(0, -5, 85)) is None


@pytest.mark.parametrize("bad", ["Infinity", "NaN"])
def test_a_non_finite_approval_is_ignored(bad: str) -> None:
    assert _find(_valued(100, 200, bad)) is None
    p = _find(_valued(100, 200, 300, bad))
    assert p is not None and p.bound == Decimal("300") and p.evidence.approved == 3


def test_a_non_finite_rejection_suggests_nothing() -> None:
    assert _find([*_valued(100, 200, 300), _sig("rejected", "NaN")]) is None
    assert _find([*_valued(100, 200, 300), _sig("rejected", "Infinity")]) is None


# -- pattern 3: recipient domains ----------------------------------------------


def _s(
    decision: str,
    *domains: str,
    days: float = 1,
    hold: str = "plain",
    unclear: bool = False,
    by: uuid.UUID = ME,
) -> Signal:
    return Signal(
        decision=decision,  # type: ignore[arg-type]
        hold=hold,  # type: ignore[arg-type]
        decided_by=by,
        decided_at=NOW - dt.timedelta(days=days),
        domains=tuple(sorted(domains)) or None,
        unclear=unclear,
    )


def _to(n: int, *domains: str, days: float = 1, **kw: Any) -> list[Signal]:
    return [_s("approved", *domains, days=days + i * 0.01, **kw) for i in range(n)]


def _dom(signals: list[Signal], ctx: DomainContext = NO_DOMAINS) -> Proposal | None:
    return find_pattern(signals, now=NOW, targets={}, domains=ctx)


def _domains(*domains: str) -> Proposal:
    ev = Evidence(5, 0, None, None, {}, {d: 5 for d in domains})
    return Proposal("domains", None, None, None, ev, domains=domains)


def test_the_pattern_3_defaults() -> None:
    assert PATTERN3_MIN_APPROVALS == 5
    assert dt.timedelta(days=30) == PATTERN3_WINDOW


def test_five_approvals_to_a_domain_suggest_it() -> None:
    p = _dom(_to(5, "partner.de", by=ANNA))
    assert p is not None
    assert p.pattern == "domains"
    assert p.bound is None and p.field is None and p.target is None
    assert p.domains == ("partner.de",)
    assert p.accepted == ()
    assert dict(p.evidence.domains) == {"partner.de": 5}
    assert p.evidence.approved == 5 and p.evidence.rejected == 0
    assert dict(p.evidence.approvers) == {str(ANNA): 5}


def test_four_are_not_enough() -> None:
    assert _dom(_to(4, "partner.de")) is None


def test_a_domain_approval_older_than_30_days_does_not_count() -> None:
    assert _dom([*_to(4, "partner.de"), _s("approved", "partner.de", days=31)]) is None
    p = _dom([*_to(4, "partner.de"), _s("approved", "partner.de", days=30)])
    assert p is not None and p.domains == ("partner.de",)


def test_several_domains_each_on_their_own() -> None:
    p = _dom([*_to(5, "partner.de"), *_to(5, "kunde.de"), *_to(4, "other.de")])
    assert p is not None
    assert p.domains == ("kunde.de", "partner.de")
    assert dict(p.evidence.domains) == {"kunde.de": 5, "partner.de": 5}
    assert p.evidence.approved == 10


def test_a_mixed_approval_counts_for_each_of_its_domains() -> None:
    p = _dom(_to(5, "partner.de", "kunde.de"))
    assert p is not None
    assert p.domains == ("kunde.de", "partner.de")
    assert p.evidence.approved == 5


def test_a_rejection_excludes_its_domains() -> None:
    assert _dom([*_to(5, "partner.de"), _s("rejected", "partner.de", "evil.de")]) is None
    sigs = [*_to(3, "kunde.de"), *_to(2, "kunde.de", "evil.de"), _s("rejected", "evil.de")]
    assert _dom(sigs) is None


def test_a_rejection_outside_the_window_does_not_exclude() -> None:
    p = _dom([*_to(5, "partner.de"), _s("rejected", "partner.de", days=31)])
    assert p is not None and p.domains == ("partner.de",)


def test_an_approval_with_a_rejected_domain_counts_for_none() -> None:
    assert _dom([*_to(5, "kunde.de", "evil.de"), _s("rejected", "evil.de")]) is None


def test_an_unclear_rejection_blocks_pattern_3() -> None:
    assert _dom([*_to(5, "partner.de"), _s("rejected", unclear=True)]) is None


def test_a_rejection_without_recipients_blocks_pattern_3() -> None:
    assert _dom([*_to(5, "partner.de"), _s("rejected")]) is None


def test_unclear_approvals_do_not_count() -> None:
    assert _dom([*_to(4, "partner.de"), _s("approved", unclear=True)]) is None
    assert _dom(_to(5, unclear=True)) is None


def test_condition_holds_do_not_count_as_approvals() -> None:
    assert _dom(_to(5, "partner.de", hold="condition")) is None


def test_free_mail_and_internal_domains_are_never_proposed() -> None:
    sigs = [*_to(5, "gmail.com"), *_to(5, "firma.de")]
    assert _dom(sigs, DomainContext(excluded=frozenset({"firma.de"}))) is None


def test_declined_domains_are_never_proposed_again() -> None:
    ctx = DomainContext(declined=frozenset({"partner.de"}))
    assert _dom(_to(5, "partner.de"), ctx) is None
    p = _dom([*_to(5, "partner.de"), *_to(5, "kunde.de")], ctx)
    assert p is not None and p.domains == ("kunde.de",)


def test_the_union_keeps_the_accepted_domains() -> None:
    p = _dom(_to(5, "kunde.de"), DomainContext(accepted=frozenset({"partner.de"})))
    assert p is not None
    assert p.domains == ("kunde.de", "partner.de")
    assert p.accepted == ("partner.de",)
    assert dict(p.evidence.domains) == {"kunde.de": 5}


def test_no_suggestion_without_a_new_domain() -> None:
    ctx = DomainContext(accepted=frozenset({"partner.de"}))
    assert _dom(_to(5, "partner.de"), ctx) is None
    assert _dom([], ctx) is None


def test_no_suggestion_when_the_union_would_exceed_the_domain_cap() -> None:
    accepted = frozenset(f"a{i}.de" for i in range(MAX_DOMAINS - 1))
    ctx = DomainContext(accepted=accepted)
    p = _dom(_to(5, "kunde.de"), ctx)
    assert p is not None and len(p.domains) == MAX_DOMAINS
    assert _dom(_to(5, "kunde.de", "partner.de"), ctx) is None


def test_an_accepted_domain_with_a_rejection_leaves_the_union() -> None:
    ctx = DomainContext(accepted=frozenset({"partner.de"}))
    p = _dom([_s("rejected", "partner.de", "evil.de"), *_to(5, "kunde.de")], ctx)
    assert p is not None
    assert p.domains == ("kunde.de",)
    assert p.accepted == ()


def test_up_to_wins_over_domains() -> None:
    p = _dom([*_valued(100, 200, 300), *_to(5, "partner.de")])
    assert p is not None and p.pattern == "up_to"


def test_domains_win_over_always() -> None:
    p = _dom(_to(5, "partner.de"))
    assert p is not None and p.pattern == "domains"


def test_a_recipient_bearing_action_never_gets_always() -> None:
    assert _dom([*_plain(4), _s("approved", unclear=True)]) is None


def test_the_catalog_marks_an_action_recipient_bearing_without_signal_terms() -> None:
    assert _dom(_plain(5), DomainContext(recipient_bearing=True)) is None


def test_a_declined_always_does_not_block_domains() -> None:
    assert blocked(_domains("partner.de"), [Declined("always", None)]) is False
    assert blocked(_domains("partner.de"), [Declined("up_to", Decimal(1900))]) is False


def test_a_declined_domains_does_not_block_always_or_up_to() -> None:
    assert blocked(_always(), [Declined("domains", None)]) is False
    assert blocked(_up_to(1900), [Declined("domains", None)]) is False


def test_stage_3_patterns_are_unchanged_without_domains() -> None:
    p = _dom(_plain(5))
    assert p is not None and p.pattern == "always" and p.domains == ()
    p = _dom(_valued(1200, 1500, 1940))
    assert p is not None and p.pattern == "up_to" and p.bound == Decimal("1900")


def test_domains_only_never_suggests_up_to_or_always() -> None:
    assert _dom([*_valued(100, 200, 300), *_plain(5)], DomainContext(domains_only=True)) is None


def test_domains_only_still_finds_domains() -> None:
    p = _dom([*_to(5, "partner.de"), *_valued(100, 200, 300)], DomainContext(domains_only=True))
    assert p is not None and p.pattern == "domains" and p.domains == ("partner.de",)


# -- malformed signals and the kept union (Task 10 carry) -------------------------------


def test_an_approval_with_domains_and_unclear_counts_for_none() -> None:
    assert _dom(_to(5, "partner.de", unclear=True)) is None
    assert _dom([*_to(4, "partner.de"), _s("approved", "partner.de", unclear=True)]) is None


def test_a_rejection_with_domains_and_unclear_blocks_pattern_3() -> None:
    assert _dom([*_to(5, "partner.de"), _s("rejected", "evil.de", unclear=True)]) is None


@pytest.mark.parametrize(
    ("ctx", "kept"),
    [
        (
            DomainContext(
                accepted=frozenset({"partner.de", "firma.de"}), excluded=frozenset({"firma.de"})
            ),
            "firma.de",
        ),
        (
            DomainContext(
                accepted=frozenset({"partner.de", "alt.de"}), declined=frozenset({"alt.de"})
            ),
            "alt.de",
        ),
        (DomainContext(accepted=frozenset({"partner.de", "gmail.com"})), "gmail.com"),
    ],
    ids=["internal", "declined_then_added_by_hand", "free_mail"],
)
def test_the_kept_union_keeps_every_accepted_domain(ctx: DomainContext, kept: str) -> None:
    """The union is accepted minus R plus new: a domain the person put into
    the rule stays, even one never proposed on its own."""
    p = _dom(_to(5, "kunde.de"), ctx)
    assert p is not None
    assert p.domains == tuple(sorted({"kunde.de", "partner.de", kept}))
    assert p.accepted == tuple(sorted({"partner.de", kept}))


def test_the_kept_union_drops_an_accepted_domain_in_a_rejection() -> None:
    ctx = DomainContext(accepted=frozenset({"partner.de", "alt.de"}))
    p = _dom([_s("rejected", "alt.de"), *_to(5, "kunde.de")], ctx)
    assert p is not None
    assert p.domains == ("kunde.de", "partner.de")
    assert p.accepted == ("partner.de",)


def _from_card(signal: Signal) -> tuple[Signal, uuid.UUID]:
    card = uuid.uuid4()
    return dataclasses.replace(signal, approval_id=card), card


def test_an_up_to_names_every_decision_it_counts() -> None:
    counted = [_from_card(s) for s in [*_valued(300, 400, 500), _sig("rejected", 9000)]]
    other_field, _ = _from_card(_sig(value=7, field=OTHER_FIELD, days=5))
    found = find_pattern([*(s for s, _ in counted), other_field], now=NOW, targets={})
    assert found is not None and found.pattern == "up_to"
    assert set(found.evidence.approvals) == {card for _, card in counted}


def test_a_domains_proposal_names_every_decision_that_shaped_it() -> None:
    """The approvals of its new domains, and the rejection that took an accepted
    domain out of it: what is missing tells of that call."""

    def to(domain: str, decision: str = "approved") -> tuple[Signal, uuid.UUID]:
        return _from_card(dataclasses.replace(_sig(decision), domains=(domain,)))

    used = [to("partner.de") for _ in range(PATTERN3_MIN_APPROVALS)]
    taken_out = to("old.de", "rejected")
    unrelated = [to("once.de"), to("never.de", "rejected")]
    found = find_pattern(
        [s for s, _ in [*used, taken_out, *unrelated]],
        now=NOW,
        targets={},
        domains=DomainContext(accepted=frozenset({"old.de"}), recipient_bearing=True),
    )
    assert found is not None and found.domains == ("partner.de",)
    assert set(found.evidence.approvals) == {card for _, card in [*used, taken_out]}

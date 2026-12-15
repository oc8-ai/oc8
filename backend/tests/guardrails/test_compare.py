"""`oc8.guardrails.compare`: one condition against one call value --
match, no match, or doubt."""

from __future__ import annotations

import datetime as dt
from typing import Any

import pytest

from oc8.guardrails.compare import FieldValue, condition_outcome
from oc8.guardrails.model import FieldRef, FieldType, Op, RuleCondition, State

TODAY = dt.date(2026, 12, 8)

_TYPE_OF: dict[str, FieldType] = {
    "gt": "number",
    "gte": "number",
    "lt": "number",
    "lte": "number",
    "between": "number",
    "ends_with": "text",
    "contains": "text",
    "one_of": "choice",
    "within_days": "date",
    "before": "date",
    "after": "date",
}


def cond(
    op: Op,
    value: Any,
    *,
    type: FieldType | None = None,
    then: State | None = "approval",
) -> RuleCondition:
    return RuleCondition(
        field=FieldRef(source="arg", path="x"),
        type=type or _TYPE_OF[op],
        op=op,
        value=value,
        then=then,
    )


def present(value: Any) -> FieldValue:
    return FieldValue(applicable=True, present=True, value=value)


def outcome(c: RuleCondition, fv: FieldValue, **kw: Any) -> str:
    kw.setdefault("loosens", c.then == "auto")
    return condition_outcome(c, fv, today=TODAY, **kw)


@pytest.mark.parametrize(
    "op,value,actual,expected",
    [
        ("gt", 5000, 5000.01, "match"),
        ("gte", 5000, 5000, "match"),
        ("lte", 2000, 2000, "match"),
        ("between", [1000, 5000], 5000, "match"),
        ("ends_with", "@firma.de", "a@FIRMA.de", "match"),
        ("contains", "rechnung", "Ihre Rechnung", "match"),
        ("one_of", ["DE", "AT"], "CH", "no_match"),
        ("within_days", 7, "<today+3d>", "match"),
        ("before", "2026-12-31", "2027-01-02", "no_match"),
    ],
)
def test_ops(op: Op, value: Any, actual: Any, expected: str) -> None:
    if actual == "<today+3d>":
        actual = (TODAY + dt.timedelta(days=3)).isoformat()
    assert outcome(cond(op, value), present(actual)) == expected


@pytest.mark.parametrize(
    "op,value,actual,expected",
    [
        ("gt", 5000, 5000, "no_match"),
        ("lt", 5000, 4999, "match"),
        ("between", [5000, 1000], 999, "no_match"),
        ("one_of", ["DE", "AT"], "de", "match"),
        ("after", "2026-12-31", "2027-01-02T10:00:00", "match"),
        ("within_days", 7, "2027-02-01", "no_match"),
        ("within_days", 7, "2026-12-01", "no_match"),
    ],
)
def test_more_ops(op: Op, value: Any, actual: Any, expected: str) -> None:
    assert outcome(cond(op, value), present(actual)) == expected


def test_today_and_loosens_come_from_the_caller() -> None:
    with pytest.raises(TypeError):
        condition_outcome(cond("within_days", 2), present("2026-12-09"), loosens=False)  # type: ignore[call-arg]
    with pytest.raises(TypeError):
        condition_outcome(cond("within_days", 2), present("2026-12-09"), today=TODAY)  # type: ignore[call-arg]


@pytest.mark.parametrize(
    "actual,expected",
    [
        ("2026-12-08", "match"),
        ("2026-12-15", "match"),
        ("2026-12-16", "no_match"),
        ("2026-12-07", "no_match"),
        ("2026-12-10T23:30:00", "match"),
    ],
)
def test_within_days_runs_from_today_forward(actual: str, expected: str) -> None:
    assert outcome(cond("within_days", 7), present(actual)) == expected


def test_aware_datetimes_use_the_tenant_date() -> None:
    berlin = dt.timezone(dt.timedelta(hours=1))
    # 23:30 UTC on Dec 15 is Dec 16 in Berlin: outside "within 7 days".
    late = "2026-12-15T23:30:00+00:00"
    assert outcome(cond("within_days", 7), present(late), tz=berlin) == "no_match"
    assert outcome(cond("within_days", 7), present(late)) == "match"
    assert outcome(cond("before", "2026-12-16"), present(late), tz=berlin) == "no_match"


def test_text_eq_and_neq_ignore_case() -> None:
    assert outcome(cond("eq", "Max", type="text"), present("max")) == "match"
    assert outcome(cond("neq", "Max", type="text"), present("max")) == "no_match"
    assert outcome(cond("not_one_of", ["A"], type="choice"), present("b")) == "match"


def test_boolean_eq() -> None:
    assert outcome(cond("eq", True, type="boolean"), present(True)) == "match"
    assert outcome(cond("eq", True, type="boolean"), present("yes")) == "doubt"


def test_numeric_string_is_still_a_number() -> None:
    assert outcome(cond("gt", 10), present("12.5")) == "match"


def test_not_applicable_is_no_match() -> None:
    c = cond("gt", 5000)
    assert outcome(c, FieldValue(False, False, None)) == "no_match"


def test_applicable_but_missing_is_doubt() -> None:
    c = cond("gt", 5000)
    assert outcome(c, FieldValue(True, False, None)) == "doubt"


@pytest.mark.parametrize("op,value", [("neq", "a"), ("not_one_of", ["a"])])
def test_negated_op_on_a_missing_value_is_doubt(op: Op, value: Any) -> None:
    c = cond(op, value, type="text")
    assert outcome(c, FieldValue(True, False, None)) == "doubt"
    assert outcome(c, FieldValue(True, True, None)) == "doubt"


def test_type_mismatch_is_doubt() -> None:
    num_cond = cond("gt", 5000)
    assert outcome(num_cond, FieldValue(True, True, "abc")) == "doubt"
    assert outcome(num_cond, present(True)) == "doubt"
    assert outcome(cond("before", "2026-12-31"), present("soon")) == "doubt"


def test_a_misfit_comparison_value_is_doubt() -> None:
    # Lenient parsing keeps a value that does not fit; the evaluator doubts it.
    bad = RuleCondition(
        field=FieldRef(source="arg", path="x"), type="number", op="gt", value="lots"
    )
    assert outcome(bad, present(10)) == "doubt"


def test_list_value_tightening_matches_any() -> None:
    c = cond("ends_with", "@gmail.com", type="text", then="approval")
    assert outcome(c, present(["a@firma.de", "x@gmail.com"])) == "match"


def test_list_value_loosening_needs_all() -> None:
    c = cond("ends_with", "@firma.de", type="text", then="auto")
    assert outcome(c, present(["a@firma.de", "x@gmail.com"])) == "no_match"
    assert outcome(c, present(["a@firma.de", "b@Firma.de"])) == "match"


def test_list_value_with_an_unreadable_element_is_doubt_when_loosening() -> None:
    c = cond("ends_with", "@firma.de", type="text", then="auto")
    assert outcome(c, present(["a@firma.de", 7])) == "doubt"


def test_empty_list_value_is_doubt() -> None:
    c = cond("ends_with", "@gmail.com", type="text")
    assert outcome(c, present([])) == "doubt"


# --- address-like text --------------------------------------------------------


def firma(then: State | None, op: Op = "ends_with", value: str = "@firma.de") -> RuleCondition:
    return cond(op, value, type="text", then=then)


@pytest.mark.parametrize(
    "actual",
    [
        "a@firma.de, x@evil.com",
        "a@firma.de; x@evil.com",
        "Evil <x@evil.com> a@firma.de",
        "x@evil.com.",
        "x@evil.com.firma.de@",
        "a@b@firma.de",
        ["a@firma.de", "Evil <x@evil.com>"],
    ],
)
def test_address_tricks_never_loosen(actual: Any) -> None:
    checks: list[tuple[Op, str]] = [
        ("ends_with", "@firma.de"),
        ("contains", "firma.de"),
        ("eq", "a@firma.de"),
    ]
    for op, value in checks:
        assert outcome(firma("auto", op, value), present(actual)) != "match", (op, actual)


def test_address_normalisation() -> None:
    assert outcome(firma("auto"), present("  Ann <A@Firma.DE.> ")) == "match"
    assert outcome(firma("auto"), present("a@firma.de, b@firma.de")) == "match"
    assert outcome(firma("auto"), present("a@firma.de; b@firma.de")) == "match"
    assert outcome(firma("auto"), present('"Doe, J" <j@firma.de>')) == "match"
    assert outcome(firma("auto", "eq", "a@firma.de"), present("a@firma.de.")) == "match"


def test_address_list_in_one_string_tightening_matches_any() -> None:
    gmail = cond("ends_with", "@gmail.com", type="text", then="never")
    assert outcome(gmail, present("a@firma.de, x@gmail.com")) == "match"
    assert outcome(gmail, present("x@gmail.com.")) == "match"
    assert outcome(gmail, present("Evil <x@evil.com> a@firma.de")) == "doubt"


def test_unparseable_address_is_doubt() -> None:
    assert outcome(firma("auto"), present("Evil <x@evil.com> a@firma.de")) == "doubt"
    assert outcome(firma("auto"), present("a@b@firma.de")) == "doubt"


def test_list_element_without_a_value_is_doubt() -> None:
    assert outcome(firma("auto"), present(["a@firma.de", None])) == "doubt"
    gmail = cond("ends_with", "@gmail.com", type="text", then="approval")
    assert outcome(gmail, present([None, "x@gmail.com"])) == "match"
    assert outcome(gmail, present([None, "x@firma.de"])) == "doubt"


# --- choice coercion ------------------------------------------------------------


def test_choice_integral_float_is_an_int() -> None:
    assert outcome(cond("one_of", [1, 2], type="choice"), present(1.0)) == "match"
    assert outcome(cond("eq", 1.0, type="choice"), present(1)) == "match"
    assert outcome(cond("eq", 1.5, type="choice"), present(1.5)) == "match"


def test_choice_mixing_numbers_and_text_is_doubt() -> None:
    assert outcome(cond("one_of", ["1", "2"], type="choice"), present(1)) == "doubt"
    assert outcome(cond("eq", 1, type="choice"), present("1")) == "doubt"
    assert outcome(cond("not_one_of", ["a", 1], type="choice"), present("b")) == "doubt"


# --- euro amounts ---------------------------------------------------------------


def eur(op: Op, value: Any) -> RuleCondition:
    return RuleCondition(
        field=FieldRef(source="capa", key="value_eur"), type="number", op=op, value=value
    )


def test_euro_amounts_compare_to_the_cent() -> None:
    assert outcome(eur("gt", 5000), present(5000.004)) == "no_match"
    assert outcome(eur("gt", 5000), present(5000.01)) == "match"
    assert outcome(eur("lte", 5000), present(5000.004)) == "match"
    assert outcome(eur("lt", 5000), present(4999.996)) == "no_match"
    assert outcome(eur("eq", 19.99), present(0.1 * 199.9)) == "match"
    assert outcome(eur("between", [10, 20]), present(20.001)) == "match"


# --- loosening comes from the evaluator ---------------------------------------


def test_loosens_decides_all_or_any_whatever_then_says() -> None:
    # "approval" under a "never" base loosens: every element must match.
    c = cond("ends_with", "@firma.de", type="text", then="approval")
    for actual in ("a@firma.de, x@evil.com", ["a@firma.de", "x@evil.com"]):
        assert outcome(c, present(actual), loosens=True) == "no_match"
        assert outcome(c, present(actual), loosens=False) == "match"


# --- label boundaries and contains on addresses -------------------------------


def test_ends_with_on_an_address_needs_a_label_boundary() -> None:
    assert outcome(firma("auto", value="firma.de"), present("x@evilfirma.de")) == "doubt"
    assert outcome(firma("auto", value="firma.de"), present("x@firma.de")) == "match"
    assert outcome(firma("auto", value="firma.de"), present("x@sub.firma.de")) == "match"
    assert outcome(firma("auto", value=".firma.de"), present("x@sub.firma.de")) == "match"
    assert outcome(firma("auto", value=".firma.de"), present("x@firma.de")) == "no_match"
    assert outcome(firma("auto", value="firma.de"), present("x@evil.com")) == "no_match"


def test_contains_on_an_address_never_loosens() -> None:
    assert outcome(firma("auto", "contains", "firma"), present("x@firma.evil.com")) == "doubt"
    assert outcome(firma("auto", "contains", "@firma"), present("x@firma.evil.com")) == "doubt"
    assert outcome(firma("auto", "contains", "@firma"), present("a@firma.de")) == "doubt"
    assert outcome(firma("auto", "contains", "@firma.de"), present("x@firma.de")) == "doubt"
    assert outcome(firma("never", "contains", "evil"), present("x@evil.com")) == "match"
    assert outcome(firma("never", "contains", "evil"), present("x@firma.de")) == "no_match"
    tight = firma("never", "contains", "gmail")
    assert outcome(tight, present("x@gmail.com")) == "match"


# --- addresses compare as the mailer delivers them ----------------------------


@pytest.mark.parametrize(
    "actual",
    [
        "x@evil.com\uff20firma.de",
        "x@evil.com @firma.de",
        "\u0430@firma.de",
        "x@firm\u00e4.de",
        "x@fi_rma.de",
        "Stra\u00dfe@firma.de",
    ],
)
def test_non_ascii_or_odd_addresses_are_doubt(actual: str) -> None:
    assert outcome(firma("auto"), present(actual)) == "doubt", actual


def test_an_idn_rule_never_loosens() -> None:
    assert outcome(firma("auto", value="@firm\u00e4.de"), present("x@firm\u00e4.de")) == "doubt"
    assert (
        outcome(firma("auto", value="@firm\u00e4.de"), present("x@xn--firm-loa.de")) == "no_match"
    )


def test_euro_condition_value_rounds_to_the_cent() -> None:
    assert outcome(eur("gte", 5000.004), present(4999.998)) == "match"


# --- quoted local parts, lookalike at-signs, choices on addresses ---------------


def test_a_quoted_local_part_is_doubt() -> None:
    never_ceo = cond("one_of", ["ceo@firma.de"], type="choice", then="never")
    assert outcome(never_ceo, present('"ceo"@firma.de')) == "doubt"
    not_ceo = cond("neq", "ceo@firma.de", type="text", then="auto")
    assert outcome(not_ceo, present('"ceo"@firma.de')) == "doubt"


def test_ends_with_a_full_address_matches_only_exactly() -> None:
    bob = firma("auto", value="bob@firma.de")
    assert outcome(bob, present("bob@firma.de")) == "match"
    assert outcome(bob, present("evil.bob@firma.de")) != "match"
    assert outcome(firma("auto", value="a@firma.de"), present("evil.a@firma.de")) != "match"
    assert outcome(bob, present("x@firma.de")) == "no_match"
    assert outcome(firma("auto", value=".bob@firma.de"), present("x.bob@firma.de")) == "doubt"
    # A pure domain suffix keeps the label-boundary rule.
    assert outcome(firma("auto", value="firma.de"), present("x@sub.firma.de")) == "match"


@pytest.mark.parametrize("at", ["\uff20", "\ufe6b"])
def test_lookalike_at_signs_are_doubt(at: str) -> None:
    evil = cond("ends_with", "@evil.com", type="text", then="never")
    assert outcome(evil, present(f"x{at}evil.com")) == "doubt"
    assert outcome(evil, present(["a@firma.de", f"x{at}evil.com"])) == "doubt"
    assert outcome(cond("eq", "hello", type="text"), present(f"hel{at}lo")) == "doubt"


def test_a_choice_on_addresses_uses_the_address_rules() -> None:
    never_evil = cond("one_of", ["x@evil.com"], type="choice", then="never")
    assert outcome(never_evil, present("x@evil.com, a@b.de")) == "match"
    assert outcome(never_evil, present("Evil <X@Evil.com>")) == "match"
    assert outcome(never_evil, present("x\uff20evil.com")) == "doubt"
    only_firma = cond("one_of", ["a@firma.de"], type="choice", then="auto")
    assert outcome(only_firma, present("a@firma.de, x@evil.com")) == "no_match"


# --- subaddresses, comparison values, subdomains -----------------------------


@pytest.mark.parametrize(
    "c,actual",
    [
        (firma("never", "eq", "ceo@firma.de"), "ceo+x@firma.de"),
        (cond("one_of", ["ceo@firma.de"], type="text", then="never"), "ceo+x@firma.de"),
        (firma("never", value="bob@firma.de"), "bob+x@firma.de"),
        (firma("never", value="bob@firma.de"), "evil.bob+x@firma.de"),
        (cond("one_of", ["x@evil.com"], type="choice", then="never"), "x+y@evil.com"),
        (firma("never", "contains", "ceo@firma.de"), "ceo+x@firma.de"),
    ],
)
def test_a_subaddress_of_the_value_is_doubt(c: RuleCondition, actual: str) -> None:
    assert outcome(c, present(actual)) == "doubt"


def test_a_subaddress_never_loosens() -> None:
    assert outcome(firma("auto", "neq", "ceo@firma.de"), present("ceo+x@firma.de")) == "doubt"
    not_ceo = cond("not_one_of", ["ceo@firma.de"], type="text", then="auto")
    assert outcome(not_ceo, present("ceo+x@firma.de")) == "doubt"
    # Exact address and other mailboxes are unaffected.
    assert outcome(firma("auto", "eq", "ceo+x@firma.de"), present("ceo+x@firma.de")) == "match"
    assert outcome(firma("auto", "neq", "ceo@firma.de"), present("cfo+x@firma.de")) == "match"
    assert outcome(firma("auto"), present("a+x@firma.de")) == "match"


@pytest.mark.parametrize(
    "op,value",
    [
        ("eq", "CEO <ceo@firma.de>"),
        ("neq", "CEO <ceo@firma.de>"),
        ("one_of", ["ceo@firma.de; cfo@firma.de"]),
        ("not_one_of", ["ceo@firma.de; cfo@firma.de"]),
        ("not_one_of", ["x@y.de", "ceo@firma.de, cfo@firma.de"]),
        ("neq", "ce\u043e@firma.de"),
        ("neq", "@firma.de"),
        ("neq", "ceo@firma..de"),
    ],
)
def test_a_non_address_comparison_value_is_doubt(op: Op, value: Any) -> None:
    for then in ("auto", "never"):
        c = cond(op, value, type="text", then=then)
        assert outcome(c, present("ceo@firma.de")) == "doubt"


def test_a_tightening_domain_suffix_covers_subdomains() -> None:
    evil = firma("never", value="@evil.com")
    assert outcome(evil, present("x@mail.evil.com")) == "match"
    assert outcome(evil, present("x@evil.com")) == "match"
    assert outcome(evil, present("x@notevil.com")) == "no_match"
    assert outcome(firma("auto"), present("x@mail.firma.de")) == "no_match"
    assert outcome(firma("auto", value=".firma.de"), present("x@mail.firma.de")) == "match"


# --- the recipients domain condition ----------------------------------------


def _dom(value: Any) -> RuleCondition:
    return RuleCondition(
        field=FieldRef(source="recipients"),
        type="text",
        op="all_in_domains",
        value=value,
        then="auto",
    )


DOM = _dom(["kunde.de", "partner.de"])


def _fv(domains: set[str]) -> FieldValue:
    return FieldValue(True, True, sorted(domains))


def test_loosening_matches_only_when_every_domain_is_in_the_set() -> None:
    assert condition_outcome(DOM, _fv({"partner.de"}), today=TODAY, loosens=True) == "match"
    assert (
        condition_outcome(DOM, _fv({"partner.de", "kunde.de"}), today=TODAY, loosens=True)
        == "match"
    )
    assert (
        condition_outcome(DOM, _fv({"partner.de", "evil.de"}), today=TODAY, loosens=True)
        == "no_match"
    )


def test_a_subdomain_never_loosens() -> None:
    assert condition_outcome(DOM, _fv({"mail.partner.de"}), today=TODAY, loosens=True) == "no_match"


def test_tightening_matches_any_domain_and_its_subdomains() -> None:
    assert (
        condition_outcome(DOM, _fv({"evil.de", "mail.partner.de"}), today=TODAY, loosens=False)
        == "match"
    )
    assert condition_outcome(DOM, _fv({"evil.de", "kunde.de"}), today=TODAY, loosens=False) == (
        "match"
    )
    assert condition_outcome(DOM, _fv({"evil.de"}), today=TODAY, loosens=False) == "no_match"


@pytest.mark.parametrize("loosens", [True, False])
def test_no_recipients_is_doubt(loosens: bool) -> None:
    fv = FieldValue(True, False, None)
    assert condition_outcome(DOM, fv, today=TODAY, loosens=loosens) == "doubt"
    assert condition_outcome(DOM, _fv(set()), today=TODAY, loosens=loosens) == "doubt"


@pytest.mark.parametrize("loosens", [True, False])
def test_a_call_without_recipient_fields_does_not_match(loosens: bool) -> None:
    fv = FieldValue(False, False, None)
    assert condition_outcome(DOM, fv, today=TODAY, loosens=loosens) == "no_match"


def test_a_label_suffix_is_not_a_subdomain() -> None:
    assert condition_outcome(DOM, _fv({"evilpartner.de"}), today=TODAY, loosens=False) == "no_match"
    assert condition_outcome(DOM, _fv({"evilpartner.de"}), today=TODAY, loosens=True) == (
        "no_match"
    )


@pytest.mark.parametrize(
    "value", [["Partner.de"], ["@partner.de"], ["partner.de."], [], [7], ["x.de", "x.de"]]
)
@pytest.mark.parametrize("loosens", [True, False])
def test_a_misfit_value_is_doubt(value: Any, loosens: bool) -> None:
    c = _dom(value)
    assert condition_outcome(c, _fv({"partner.de"}), today=TODAY, loosens=loosens) == "doubt"


@pytest.mark.parametrize(
    "actual", ["partner.de", ["Partner.de"], ["a@partner.de"], ["partner.de", None]]
)
@pytest.mark.parametrize("loosens", [True, False])
def test_an_unreadable_call_value_is_doubt(actual: Any, loosens: bool) -> None:
    fv = FieldValue(True, True, actual)
    assert condition_outcome(DOM, fv, today=TODAY, loosens=loosens) == "doubt"

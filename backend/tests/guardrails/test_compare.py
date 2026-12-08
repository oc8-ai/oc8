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
    assert condition_outcome(cond(op, value), present(actual), today=TODAY) == expected


@pytest.mark.parametrize(
    "op,value,actual,expected",
    [
        ("gt", 5000, 5000, "no_match"),
        ("lt", 5000, 4999, "match"),
        ("between", [5000, 1000], 999, "no_match"),
        ("one_of", ["DE", "AT"], "de", "match"),
        ("after", "2026-12-31", "2027-01-02T10:00:00", "match"),
        ("within_days", 7, "2027-02-01", "no_match"),
    ],
)
def test_more_ops(op: Op, value: Any, actual: Any, expected: str) -> None:
    assert condition_outcome(cond(op, value), present(actual), today=TODAY) == expected


def test_within_days_defaults_to_the_real_today() -> None:
    soon = (dt.date.today() + dt.timedelta(days=1)).isoformat()
    assert condition_outcome(cond("within_days", 2), present(soon)) == "match"


def test_text_eq_and_neq_ignore_case() -> None:
    assert condition_outcome(cond("eq", "Max", type="text"), present("max")) == "match"
    assert condition_outcome(cond("neq", "Max", type="text"), present("max")) == "no_match"
    assert condition_outcome(cond("not_one_of", ["A"], type="choice"), present("b")) == "match"


def test_boolean_eq() -> None:
    assert condition_outcome(cond("eq", True, type="boolean"), present(True)) == "match"
    assert condition_outcome(cond("eq", True, type="boolean"), present("yes")) == "doubt"


def test_numeric_string_is_still_a_number() -> None:
    assert condition_outcome(cond("gt", 10), present("12.5")) == "match"


def test_not_applicable_is_no_match() -> None:
    c = cond("gt", 5000)
    assert condition_outcome(c, FieldValue(False, False, None)) == "no_match"


def test_applicable_but_missing_is_doubt() -> None:
    c = cond("gt", 5000)
    assert condition_outcome(c, FieldValue(True, False, None)) == "doubt"


@pytest.mark.parametrize("op,value", [("neq", "a"), ("not_one_of", ["a"])])
def test_negated_op_on_a_missing_value_is_doubt(op: Op, value: Any) -> None:
    c = cond(op, value, type="text")
    assert condition_outcome(c, FieldValue(True, False, None)) == "doubt"
    assert condition_outcome(c, FieldValue(True, True, None)) == "doubt"


def test_type_mismatch_is_doubt() -> None:
    num_cond = cond("gt", 5000)
    assert condition_outcome(num_cond, FieldValue(True, True, "abc")) == "doubt"
    assert condition_outcome(num_cond, present(True)) == "doubt"
    assert condition_outcome(cond("before", "2026-12-31"), present("soon")) == "doubt"


def test_a_misfit_comparison_value_is_doubt() -> None:
    # Lenient parsing keeps a value that does not fit; the evaluator doubts it.
    bad = RuleCondition(
        field=FieldRef(source="arg", path="x"), type="number", op="gt", value="lots"
    )
    assert condition_outcome(bad, present(10)) == "doubt"


def test_list_value_tightening_matches_any() -> None:
    c = cond("ends_with", "@gmail.com", type="text", then="approval")
    assert condition_outcome(c, present(["a@firma.de", "x@gmail.com"])) == "match"


def test_list_value_loosening_needs_all() -> None:
    c = cond("ends_with", "@firma.de", type="text", then="auto")
    assert condition_outcome(c, present(["a@firma.de", "x@gmail.com"])) == "no_match"
    assert condition_outcome(c, present(["a@firma.de", "b@Firma.de"])) == "match"


def test_list_value_with_an_unreadable_element_is_doubt_when_loosening() -> None:
    c = cond("ends_with", "@firma.de", type="text", then="auto")
    assert condition_outcome(c, present(["a@firma.de", 7])) == "doubt"


def test_empty_list_value_is_doubt() -> None:
    c = cond("ends_with", "@gmail.com", type="text")
    assert condition_outcome(c, present([])) == "doubt"

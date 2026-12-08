"""One rule condition against one call value: `match`, `no_match` or `doubt`.

Doubt is never a match. A field that applies to the call but has no value,
a value of the wrong type, or a comparison value that does not fit its op
(lenient parsing keeps those) is doubt, and the evaluator turns doubt into
approval. A field that does not apply to the call at all is `no_match`.

- An amount stays a number (a numeric string is read as one).
- Text compares case-insensitively.
- A date accepts ISO strings; `within_days` counts from `today`, either way.
- A list-valued argument (several recipients): a loosening condition
  (`then == "auto"`) matches only when every element does; any other
  condition matches when one element does.
"""

from __future__ import annotations

import datetime as dt
import math
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Literal

from oc8.guardrails.model import RuleCondition

Outcome = Literal["match", "no_match", "doubt"]


@dataclass(frozen=True)
class FieldValue:
    """A call's value for one condition field. `applicable` says whether the
    field belongs to this call at all; `present` whether it has a value."""

    applicable: bool
    present: bool
    value: Any


class _Doubt(Exception):
    """The value or the comparison value cannot be read for this op."""


def _number(raw: Any) -> float:
    if isinstance(raw, bool):
        raise _Doubt
    if isinstance(raw, int | float):
        n = float(raw)
    elif isinstance(raw, str):
        try:
            n = float(raw.strip())
        except ValueError:
            raise _Doubt from None
    else:
        raise _Doubt
    if not math.isfinite(n):
        raise _Doubt
    return n


def _text(raw: Any) -> str:
    if not isinstance(raw, str):
        raise _Doubt
    return raw.casefold()


def _choice(raw: Any) -> str:
    if isinstance(raw, bool) or not isinstance(raw, str | int | float):
        raise _Doubt
    return str(raw).casefold()


def _date(raw: Any) -> dt.date:
    if isinstance(raw, dt.datetime):
        return raw.date()
    if isinstance(raw, dt.date):
        return raw
    if not isinstance(raw, str):
        raise _Doubt
    try:
        return dt.datetime.fromisoformat(raw.strip()).date()
    except ValueError:
        raise _Doubt from None


def _boolean(raw: Any) -> bool:
    if not isinstance(raw, bool):
        raise _Doubt
    return raw


def _many(raw: Any, read: Callable[[Any], Any]) -> list[Any]:
    if not isinstance(raw, list) or not raw:
        raise _Doubt
    return [read(v) for v in raw]


def _bounds(raw: Any, read: Callable[[Any], Any]) -> tuple[Any, Any]:
    if not isinstance(raw, list) or len(raw) != 2:
        raise _Doubt
    a, b = read(raw[0]), read(raw[1])
    return (a, b) if a <= b else (b, a)


def _ordered(cond: RuleCondition, actual: Any, read: Callable[[Any], Any]) -> bool:
    x = read(actual)
    op = cond.op
    if op == "between":
        lo, hi = _bounds(cond.value, read)
        return bool(lo <= x <= hi)
    v = read(cond.value)
    if op in ("gt", "after"):
        return bool(x > v)
    if op == "gte":
        return bool(x >= v)
    if op in ("lt", "before"):
        return bool(x < v)
    if op == "lte":
        return bool(x <= v)
    if op == "eq":
        return bool(x == v)
    if op == "neq":
        return bool(x != v)
    raise _Doubt


def _equality(cond: RuleCondition, actual: Any, read: Callable[[Any], Any]) -> bool:
    x = read(actual)
    op = cond.op
    if op == "one_of":
        return x in _many(cond.value, read)
    if op == "not_one_of":
        return x not in _many(cond.value, read)
    if op == "ends_with":
        return bool(x.endswith(read(cond.value)))
    if op == "contains":
        return bool(read(cond.value) in x)
    if op == "eq":
        return bool(x == read(cond.value))
    if op == "neq":
        return bool(x != read(cond.value))
    raise _Doubt


def _scalar(cond: RuleCondition, actual: Any, today: dt.date) -> bool:
    if actual is None:
        raise _Doubt
    if cond.type == "number":
        return _ordered(cond, actual, _number)
    if cond.type == "date":
        if cond.op == "within_days":
            days = cond.value
            if isinstance(days, bool) or not isinstance(days, int) or days < 0:
                raise _Doubt
            return abs((_date(actual) - today).days) <= days
        return _ordered(cond, actual, _date)
    if cond.type == "text":
        return _equality(cond, actual, _text)
    if cond.type == "choice":
        return _equality(cond, actual, _choice)
    return _equality(cond, actual, _boolean)


def _one(cond: RuleCondition, actual: Any, today: dt.date) -> Outcome:
    try:
        return "match" if _scalar(cond, actual, today) else "no_match"
    except _Doubt:
        return "doubt"


def condition_outcome(
    cond: RuleCondition, fv: FieldValue, *, today: dt.date | None = None
) -> Outcome:
    """Whether `cond` matches the call value `fv`; see the module docstring."""
    if not fv.applicable:
        return "no_match"
    if not fv.present or fv.value is None:
        return "doubt"
    day = today or dt.date.today()
    if not isinstance(fv.value, list | tuple):
        return _one(cond, fv.value, day)
    if not fv.value:
        return "doubt"
    outcomes = [_one(cond, item, day) for item in fv.value]
    if cond.then == "auto":
        # Loosening: every element must match; any doubt stays doubt.
        if "doubt" in outcomes:
            return "doubt"
        return "match" if all(o == "match" for o in outcomes) else "no_match"
    if "match" in outcomes:
        return "match"
    return "doubt" if "doubt" in outcomes else "no_match"

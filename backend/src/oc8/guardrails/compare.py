"""One rule condition against one call value: `match`, `no_match` or `doubt`.

Doubt is never a match. A field that applies to the call but has no value,
a value of the wrong type, or a comparison value that does not fit its op
(lenient parsing keeps those) is doubt; the evaluator decides what doubt
means for the rule. A field that does not apply to the call is `no_match`.

- An amount stays a number (a numeric string is read as one); a euro amount
  (`capa` `value_eur`) compares to the cent.
- Text compares trimmed and case-insensitively. Text with an `@` is read as
  addresses (`oc8.guardrails.addresses`): display names and trailing dots
  dropped, a comma- or semicolon-separated string split into its
  addresses, compared ASCII-lowercased in the form the mailer delivers.
  Anything that does not parse as plain addresses (a quoted local part, an
  `@` lookalike such as the fullwidth one) is doubt; text holding an `@`
  lookalike never compares as plain text. On an address, the value of
  `eq`, `neq`, `one_of` and `not_one_of` must itself be one plain address
  (no display name, no list in one string), otherwise doubt. A `+tag`
  subaddress of the value (`ceo+x@` for `ceo@`) is doubt for every op: the
  mailer delivers it to the same mailbox. `ends_with` with `@...` pins the
  domain (a tightening condition also covers its subdomains), a whole
  address matches only itself, and a domain suffix matches on a label
  boundary only (otherwise doubt); a loosening `contains` is always doubt:
  a partial match never loosens. A `choice` on an address-like value
  follows the same address rules.
- A choice compares numbers with numbers (`1.0` is `1`) and text with text;
  a mix is doubt.
- A date accepts ISO strings. An aware datetime is read in the tenant's
  timezone (`tz`), a naive one by its date part. `within_days N` means from
  `today` up to and including `today + N`; the caller passes `today` in the
  tenant's timezone.
- Several values (a recipient list, or several addresses in one string): a
  loosening condition (`loosens`, the evaluator's call) matches only when
  every element does; a tightening one when one element does. An element
  without a value is doubt.
- `all_in_domains` (field `recipients`) compares the call's recipient
  domains as a whole, never split into elements: the value is the sorted
  list of every recipient's domain (`recipients.recipient_read`), and an
  unclear read or no recipient at all reaches here as doubt. Both the
  condition's domains and the call's must already be canonical
  (`recipients.canonical_domain`; checked, never rewritten), otherwise
  doubt. Loosening matches only when every domain *equals* one of the set
  -- a subdomain never loosens; tightening matches when any domain equals
  one of the set or is a subdomain of one (on a label boundary, as `ends_with
  "@dom"` does).
"""

from __future__ import annotations

import datetime as dt
import math
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Literal

from oc8.guardrails.addresses import (
    ascii_lower,
    base_address,
    has_at_lookalike,
    looks_like_address,
    normalised_address,
    parse_addresses,
)
from oc8.guardrails.model import RuleCondition, is_domain_set

Outcome = Literal["match", "no_match", "doubt"]

#: Half a cent: euro amounts that differ by less are equal.
_CENT_EPS = 0.005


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


class _Address(str):
    """A parsed, normalised address (`addresses.normalised_address`)."""


def _text(raw: Any) -> str:
    if not isinstance(raw, str) or has_at_lookalike(raw):
        raise _Doubt
    return raw.strip().casefold()


def _address_value(raw: Any) -> str:
    """A comparison value as an address compares: trimmed, ASCII-lowercased,
    a trailing dot dropped. Empty is doubt."""
    if not isinstance(raw, str) or has_at_lookalike(raw):
        raise _Doubt
    value = ascii_lower(raw.strip()).rstrip(".")
    if not value:
        raise _Doubt
    return value


def _choice(raw: Any) -> tuple[str, str]:
    """(kind, comparable text): numbers and text never compare equal."""
    if isinstance(raw, bool):
        raise _Doubt
    if isinstance(raw, str):
        return ("text", raw.strip().casefold())
    if isinstance(raw, int):
        return ("number", str(raw))
    if isinstance(raw, float):
        if not math.isfinite(raw):
            raise _Doubt
        return ("number", str(int(raw)) if raw.is_integer() else repr(raw))
    raise _Doubt


def _date_reader(tz: dt.tzinfo | None) -> Callable[[Any], dt.date]:
    def read(raw: Any) -> dt.date:
        value: object = raw
        if isinstance(value, str):
            try:
                value = dt.datetime.fromisoformat(value.strip())
            except ValueError:
                raise _Doubt from None
        if isinstance(value, dt.datetime):
            if value.tzinfo is not None and tz is not None:
                value = value.astimezone(tz)
            return value.date()
        if isinstance(value, dt.date):
            return value
        raise _Doubt

    return read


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


def _is_eur(cond: RuleCondition) -> bool:
    return cond.field.source == "capa" and cond.field.key == "value_eur"


def _numeric(cond: RuleCondition, actual: Any) -> bool:
    x = _number(actual)
    eps = _CENT_EPS if _is_eur(cond) else 0.0
    op = cond.op
    if op == "between":
        lo, hi = _bounds(cond.value, _number)
        if eps:
            lo, hi = round(lo, 2), round(hi, 2)
        return bool(lo - eps <= x <= hi + eps)
    v = _number(cond.value)
    if eps:
        v = round(v, 2)
    if op == "gt":
        return x > v + eps
    if op == "gte":
        return x >= v - eps
    if op == "lt":
        return x < v - eps
    if op == "lte":
        return x <= v + eps
    if op == "eq":
        return abs(x - v) <= eps
    if op == "neq":
        return abs(x - v) > eps
    raise _Doubt


def _dated(cond: RuleCondition, actual: Any, today: dt.date, tz: dt.tzinfo | None) -> bool:
    read = _date_reader(tz)
    d = read(actual)
    op = cond.op
    if op == "within_days":
        days = cond.value
        if isinstance(days, bool) or not isinstance(days, int) or days < 0:
            raise _Doubt
        return 0 <= (d - today).days <= days
    if op == "between":
        lo, hi = _bounds(cond.value, read)
        return bool(lo <= d <= hi)
    v = read(cond.value)
    if op == "before":
        return d < v
    if op == "after":
        return d > v
    raise _Doubt


def _equality(cond: RuleCondition, actual: Any, read: Callable[[Any], Any]) -> bool:
    x = read(actual)
    op = cond.op
    if op in ("one_of", "not_one_of"):
        values = _many(cond.value, read)
        if cond.type == "choice" and any(v[0] != x[0] for v in values):
            raise _Doubt
        return (x in values) == (op == "one_of")
    v = read(cond.value)
    if cond.type == "choice" and v[0] != x[0]:
        raise _Doubt
    if op == "ends_with":
        return bool(x.endswith(v))
    if op == "contains":
        return bool(v in x)
    if op == "eq":
        return bool(x == v)
    if op == "neq":
        return bool(x != v)
    raise _Doubt


def _exact_address(raw: Any) -> str:
    """An `eq`/`neq`/`one_of`/`not_one_of` value on an address: exactly one
    plain address (`addresses.normalised_address`). A display-name form, a
    list in one string, non-ASCII or anything malformed is doubt."""
    if not isinstance(raw, str):
        raise _Doubt
    address = normalised_address(raw)
    if address is None:
        raise _Doubt
    return address


def _is_mailbox(x: str, values: list[str]) -> bool:
    """Whether `x` is one of `values`. Doubt when it is not, but its `+tag`
    subaddress is the only difference (the mailer delivers both alike)."""
    if x in values:
        return True
    if base_address(x) in {base_address(v) for v in values}:
        raise _Doubt
    return False


def _address_compare(cond: RuleCondition, x: _Address, loosens: bool) -> bool:
    op = cond.op
    if op in ("one_of", "not_one_of"):
        return _is_mailbox(x, _many(cond.value, _exact_address)) == (op == "one_of")
    if op in ("eq", "neq"):
        return _is_mailbox(x, [_exact_address(cond.value)]) == (op == "eq")
    v = _address_value(cond.value)
    if op == "ends_with":
        if v.startswith("@"):
            # Pinned to the domain. A tightening rule covers its subdomains
            # too; a loosening one only the exact domain.
            return x.endswith(v) or (not loosens and x.endswith("." + v[1:]))
        if "@" in v:
            if v.startswith("."):
                raise _Doubt
            # A whole address: only itself. A longer address ending in it
            # ("evil.bob@" for "bob@") or a subaddress of it ("bob+x@") is
            # doubt, so it tightens, never loosens.
            if x == v:
                return True
            if x.endswith(v) or base_address(x).endswith(base_address(v)):
                raise _Doubt
            return False
        if v.startswith(".") or not x.endswith(v):
            return x.endswith(v)
        if x == v or x[-len(v) - 1] in "@.":
            return True
        raise _Doubt  # ends inside a label: "evilfirma.de" for "firma.de"
    if op == "contains":
        if loosens:
            raise _Doubt  # a partial address match never loosens
        if v in x:
            return True
        if v in base_address(x):
            raise _Doubt  # "ceo@firma.de" in "ceo+x@firma.de"
        return False
    raise _Doubt


def _scalar(
    cond: RuleCondition, actual: Any, today: dt.date, tz: dt.tzinfo | None, loosens: bool
) -> bool:
    if actual is None:
        raise _Doubt
    if isinstance(actual, _Address):
        return _address_compare(cond, actual, loosens)
    if cond.type == "number":
        return _numeric(cond, actual)
    if cond.type == "date":
        return _dated(cond, actual, today, tz)
    if cond.type == "text":
        return _equality(cond, actual, _text)
    if cond.type == "choice":
        return _equality(cond, actual, _choice)
    return _equality(cond, actual, _boolean)


def _addresses(text: str) -> list[_Address | None]:
    """The addresses an address-like string names, or one unreadable
    element (None) when any part of it does not parse."""
    parsed = parse_addresses(text)
    if parsed is None:
        return [None]
    return [_Address(a) for a in parsed]


def _elements(cond: RuleCondition, value: Any) -> list[Any]:
    items = list(value) if isinstance(value, list | tuple) else [value]
    if cond.type not in ("text", "choice"):
        return items
    out: list[Any] = []
    for item in items:
        if isinstance(item, str) and looks_like_address(item):
            out.extend(_addresses(item))
        else:
            out.append(item)
    return out


def _in_domains(cond: RuleCondition, actual: Any, loosens: bool) -> Outcome:
    """`all_in_domains`: the call's domains (`actual`) against the set.
    The call side has the same `MAX_DOMAINS` cap as the set: a call to more
    than 50 recipient domains is not a domain set, so it counts as doubt."""
    if not is_domain_set(cond.value) or not is_domain_set(actual):
        return "doubt"
    values = frozenset(cond.value)
    if loosens:
        return "match" if all(d in values for d in actual) else "no_match"
    covered = any(d in values or any(d.endswith("." + v) for v in values) for d in actual)
    return "match" if covered else "no_match"


def _one(
    cond: RuleCondition, actual: Any, today: dt.date, tz: dt.tzinfo | None, loosens: bool
) -> Outcome:
    try:
        return "match" if _scalar(cond, actual, today, tz, loosens) else "no_match"
    except _Doubt:
        return "doubt"


def condition_outcome(
    cond: RuleCondition,
    fv: FieldValue,
    *,
    today: dt.date,
    loosens: bool,
    tz: dt.tzinfo | None = None,
) -> Outcome:
    """Whether `cond` matches the call value `fv`; see the module docstring.
    `loosens` is whether a match would loosen the rule (the evaluator's
    `_loosens`): then every element must match, otherwise any one."""
    if not fv.applicable:
        return "no_match"
    if not fv.present or fv.value is None:
        return "doubt"
    if cond.op == "all_in_domains":
        return _in_domains(cond, fv.value, loosens)
    elements = _elements(cond, fv.value)
    if not elements:
        return "doubt"
    outcomes = [_one(cond, item, today, tz, loosens) for item in elements]
    if loosens:
        # Loosening: every element must match; any doubt stays doubt.
        if "doubt" in outcomes:
            return "doubt"
        return "match" if all(o == "match" for o in outcomes) else "no_match"
    if "match" in outcomes:
        return "match"
    return "doubt" if "doubt" in outcomes else "no_match"

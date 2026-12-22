"""The facts about one tool call that the rule evaluator reads.

`call_facts` resolves every condition field a set's rules name into a
`FieldValue`, once, before the evaluator runs; the evaluator itself never
touches arguments, schemas or capa specs.

A field applies to a call when its root is declared by the tool's input
schema, when the schema is unknown, or when the call carries a value for it
anyway -- a threshold must still hold for a value the schema forgot to
declare. A capa attribute applies only to the tools it names (all of the
connection's tools when it names none). `value_eur` applies only where the
connection declares a value spec, and is rounded to the cent. A capa key
the connection's capa does not declare is applicable without a value:
doubt, which never loosens (a loosening condition in doubt does not match,
a tightening one does), so a key a capa drops later cannot open anything.

A record field takes the value the lookup before the call found for its
check path (`record_values`, keyed by `field_key`). Without one it is
doubt. A looked-up list or object is doubt too: a record field compares
one scalar, never an element of a list (an Odoo many2one is
`[id, "name"]`).

An argument path through a list maps over its elements and keeps a None
for every element without a value, so one unreadable recipient is doubt,
never a silently dropped one.

Every recipient of the call (`recipients`) is read once, always, by
`recipients.recipient_read` (`CallFacts.recipients`: domains only, never
an address): through the paths the capa declares for the tool
(`recipient_fields`, `CallFacts.recipient_fields`), or by argument name on
a tool without them. Only a declared read is trusted: on an undeclared tool
(a generic connection's, or one the capa leaves out) the field is doubt, so
a loosening domain condition never loosens and a tightening one holds,
unless the call is a read: a read reaches nobody, so an undeclared read is
not applicable (an unclassified tool resolves to a write, so anything that
can send stays doubt). A tool the capa declares without recipients (`[]`)
is not applicable either. On a
declared tool the value is the sorted, distinct domains when the read is
clear; an unclear read, or one without any domain, is doubt.

A field whose shape `field_key` does not know gets a key of its own, so it
never takes another field's value and resolves to doubt.

`CallFacts.own_actions` names the own actions the call is
(`own_actions.matching`, exact and type-strict, never through a list), or
is None when the caller did not pass the set's own actions: unknown, which
the evaluator treats as doubt (an own-action rule floors), never as "none
match". Only a computed set, even an empty one, says which match.
"""

from __future__ import annotations

import json
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from types import MappingProxyType
from typing import Any, Literal

from oc8.agent.harness.stages.b_risk_tier import RiskTier
from oc8.agent.tool_semantics import extract_attributes, extract_value
from oc8.guardrails.compare import FieldValue
from oc8.guardrails.model import FieldRef, OwnAction
from oc8.guardrails.own_actions import matching
from oc8.guardrails.recipients import RecipientRead, recipient_read

VALUE_EUR = "value_eur"
_MAX_DEPTH = 8


@dataclass(frozen=True)
class CallFacts:
    connection: str
    tool: str
    tier: RiskTier
    right: Literal["read", "modify"]
    values: Mapping[tuple[str, str], FieldValue]
    #: The ids of the own actions the call is; None: not known (doubt).
    own_actions: frozenset[str] | None = None
    #: The call's recipient domains (`recipient_read`); None: no recipient field.
    recipients: RecipientRead | None = None
    #: The capa's declared recipient paths for the tool; None: undeclared.
    recipient_fields: tuple[str, ...] | None = None
    #: The bulk tool the call was made with, where `tool` is the single tool
    #: it stands for (`agent.bulk_calls`): a rule on either speaks for it.
    called_as: str | None = None


#: No looked-up record values (an immutable default).
_NO_RECORD_VALUES: Mapping[tuple[str, str], FieldValue] = MappingProxyType({})
#: No sums over a call (an immutable default).
_NO_TOTALS: Mapping[str, float] = MappingProxyType({})


def field_key(ref: FieldRef) -> tuple[str, str]:
    """The key a field's value is stored under in `CallFacts.values`. A
    record field's is its check path as a sorted canonical dump without
    defaults, so the same check path always gives the same key."""
    if ref.source == "arg":
        return ("arg", ref.path or "")
    if ref.source == "capa":
        return ("capa", ref.key or "")
    if ref.source == "recipients":
        return ("recipients", "")
    if ref.source == "record" and ref.check_path is not None:
        return (
            "record",
            json.dumps(
                ref.check_path.model_dump(mode="json", exclude_defaults=True), sort_keys=True
            ),
        )
    # A shape `FieldRef` refuses: a key no resolved field has, so doubt.
    return ("unknown", str(ref.source))


def nth_record_key(key: tuple[str, str], index: int | None) -> tuple[str, str]:
    """The key a looked-up value is kept under for the `index`-th record of a
    bulk call; `key` itself for a call on one record."""
    return key if index is None else (f"{key[0]}#{index}", key[1])


def dig(obj: Any, parts: Sequence[str]) -> Any:
    """Follow a dotted path; a numeric part indexes a list, any other part
    maps over a list (`lines.price` gives every line's price, None where a
    line has none)."""
    if not parts:
        return obj
    head, rest = parts[0], parts[1:]
    if isinstance(obj, Mapping):
        return dig(obj.get(head), rest) if head in obj else None
    if isinstance(obj, list | tuple):
        if head.isdigit():
            i = int(head)
            return dig(obj[i], rest) if i < len(obj) else None
        return [dig(item, parts) for item in obj]
    return None


def _properties(schema: Mapping[str, Any] | None) -> Mapping[str, Any]:
    props = (schema or {}).get("properties")
    return props if isinstance(props, Mapping) else {}


def _all_property_names(schema: Any, depth: int = 0) -> set[str]:
    if depth > _MAX_DEPTH or not isinstance(schema, Mapping):
        return set()
    names: set[str] = set()
    for key, sub in _properties(schema).items():
        names.add(str(key))
        names |= _all_property_names(sub, depth + 1)
    items = schema.get("items")
    if isinstance(items, Mapping):
        names |= _all_property_names(items, depth + 1)
    return names


def _declared(
    schema: Mapping[str, Any] | None, *, roots: Iterable[str], anywhere: Iterable[str]
) -> bool:
    """Whether the schema declares one of `roots` at the top level or one of
    `anywhere` at any depth; an unknown schema declares everything."""
    if schema is None:
        return True
    top = _properties(schema)
    if any(r in top for r in roots):
        return True
    names = set(anywhere)
    return bool(names) and bool(names & _all_property_names(schema))


def _spec_fields(spec: Mapping[str, Any] | None) -> tuple[list[str], list[str]]:
    """(top-level roots, keys found at any depth) a value spec reads."""
    spec = spec or {}
    anywhere = [str(k) for k in spec.get("direct_fields") or []]
    roots: list[str] = []
    line_items = spec.get("line_items")
    if isinstance(line_items, Mapping):
        path = line_items.get("path")
        if isinstance(path, list) and path:
            roots.append(str(path[0]))
    field = spec.get("field")
    if field:
        roots.append(str(field).split(".")[0])
    return roots, anywhere


def _value(applicable: bool, raw: Any) -> FieldValue:
    present = raw is not None
    return FieldValue(applicable=applicable or present, present=present, value=raw)


def _arg(path: str, arguments: Mapping[str, Any], schema: Mapping[str, Any] | None) -> FieldValue:
    parts = path.split(".")
    raw = dig(arguments, parts)
    return _value(_declared(schema, roots=[parts[0]], anywhere=()), raw)


def _value_eur(
    arguments: Mapping[str, Any],
    schema: Mapping[str, Any] | None,
    value_spec: Mapping[str, Any] | None,
) -> FieldValue:
    if not value_spec:
        return FieldValue(applicable=False, present=False, value=None)
    raw = extract_value(dict(arguments), dict(value_spec))
    if raw is not None:
        raw = round(raw, 2)
    roots, anywhere = _spec_fields(value_spec)
    return _value(_declared(schema, roots=roots, anywhere=anywhere), raw)


def _attribute(
    key: str,
    names: Sequence[str],
    arguments: Mapping[str, Any],
    schema: Mapping[str, Any] | None,
    attribute_specs: Sequence[Mapping[str, Any]],
) -> FieldValue:
    spec = next((s for s in attribute_specs if s.get("key") == key), None)
    if spec is None:
        return FieldValue(applicable=True, present=False, value=None)
    tools = spec.get("tools") or []
    if tools and not any(name in tools for name in names):
        return FieldValue(applicable=False, present=False, value=None)
    raw = extract_attributes(dict(arguments), [dict(spec)]).get(key)
    extract = spec.get("extract")
    roots, anywhere = _spec_fields(extract if isinstance(extract, Mapping) else None)
    return _value(_declared(schema, roots=roots, anywhere=anywhere), raw)


def _total(fv: FieldValue, total: float | None) -> FieldValue:
    """`fv`, or the sum over the whole call where there is one."""
    if total is None or not fv.applicable:
        return fv
    return FieldValue(applicable=True, present=True, value=round(total, 2))


def _record(fv: FieldValue | None) -> FieldValue:
    """A looked-up record value; doubt without one, or for a list or an
    object (only a scalar is compared)."""
    if fv is None or (fv.present and isinstance(fv.value, list | tuple | Mapping)):
        return FieldValue(applicable=True, present=False, value=None)
    return fv


def _recipients(
    read: RecipientRead | None, fields: tuple[str, ...] | None, *, right: str
) -> FieldValue:
    """Every recipient's domain, sorted and distinct; see the module docstring."""
    if fields == () or (fields is None and right == "read"):
        return FieldValue(applicable=False, present=False, value=None)
    if fields is None or read is None or not read.clear:
        return FieldValue(applicable=True, present=False, value=None)
    return FieldValue(applicable=True, present=True, value=sorted(read.domains))


def call_facts(
    *,
    connection: str,
    tool: str,
    tier: RiskTier,
    right: str,
    arguments: Mapping[str, Any],
    input_schema: Mapping[str, Any] | None,
    value_spec: Mapping[str, Any] | None,
    attribute_specs: Sequence[Mapping[str, Any]],
    refs: Iterable[FieldRef],
    record_values: Mapping[tuple[str, str], FieldValue] = _NO_RECORD_VALUES,
    own_actions: Sequence[OwnAction] | None = None,
    recipient_fields: Sequence[str] | None = None,
    called_as: str | None = None,
    valued: Mapping[str, Any] | None = None,
    totals: Mapping[str, float] = _NO_TOTALS,
    record_index: int | None = None,
) -> CallFacts:
    """Resolve every field in `refs` for this call, and which of
    `own_actions` it is; see the module docstring. `record_values`: what
    the lookups before the call found, by `field_key`. `own_actions`: the
    set's own actions; None leaves the call's own actions unknown.

    For one record of a bulk call: `called_as` is the bulk tool, `valued` the
    arguments its capa values are read from (default: `arguments`), `totals`
    the sums over the whole call that stand in for them by capa key, and
    `record_index` which record's looked-up values are its."""
    values: dict[tuple[str, str], FieldValue] = {}
    fields = None if recipient_fields is None else tuple(recipient_fields)
    recipients = recipient_read(arguments, fields)
    names = [tool] if called_as is None else [tool, called_as]
    own = arguments if valued is None else valued
    for ref in refs:
        key = field_key(ref)
        if key in values:
            continue
        if ref.source == "arg" and ref.path:
            values[key] = _arg(ref.path, arguments, input_schema)
        elif ref.source == "capa" and ref.key == VALUE_EUR:
            values[key] = _total(_value_eur(own, input_schema, value_spec), totals.get(VALUE_EUR))
        elif ref.source == "capa" and ref.key:
            values[key] = _total(
                _attribute(ref.key, names, own, input_schema, attribute_specs),
                totals.get(ref.key),
            )
        elif ref.source == "recipients":
            values[key] = _recipients(recipients, fields, right=right)
        elif ref.source == "record" and ref.check_path is not None:
            values[key] = _record(record_values.get(nth_record_key(key, record_index)))
        else:
            values[key] = FieldValue(applicable=True, present=False, value=None)
    return CallFacts(
        connection=connection,
        tool=tool,
        tier=tier,
        right="read" if right == "read" else "modify",
        values=values,
        own_actions=(
            None
            if own_actions is None
            else frozenset().union(
                *(
                    matching(own_actions, connection=connection, tool=name, arguments=arguments)
                    for name in names
                )
            )
        ),
        recipients=recipients,
        recipient_fields=fields,
        called_as=called_as,
    )

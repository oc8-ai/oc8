"""The calls one tool call is judged as.

A call is judged as itself. Where its connection declares it
(`oc8.agent.bulk_calls`), it is judged as more, and the strictest verdict
decides:

- a bulk call, also as the single call it stands for, once per record;
- a write whose values delete linked records, also as a call of the delete
  tool on a record nobody can name: what a rule compares of it is unknown,
  which never loosens and always tightens.

So every restriction on the single tool and on the delete tool reaches such a
call, and nothing here can loosen one: the call's own verdict always counts.

Values. Each record is judged with its own value and with the sum over the
whole call, so a limit holds for either. A call whose connection declares
none of this has exactly one subject, the call as it is.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from typing import Any

from oc8.agent.bulk_calls import (
    bulk_call,
    delete_tool,
    linked_deletes,
    single_schema,
)
from oc8.agent.harness.stages.b_risk_tier import RiskTier, delete_tier
from oc8.agent.tool_semantics import extract_attributes, extract_value
from oc8.authz.pdp import UNKNOWN, Decision, Effect, required_right
from oc8.guardrails.facts import VALUE_EUR

#: The strictness of a decision.
_RANK = {Effect.ALLOW: 0, Effect.REQUIRE_APPROVAL: 1, Effect.DENY: 2}


@dataclass(frozen=True)
class Subject:
    """One call to judge: the arguments of `call_facts`, and the value and
    attributes the PDP's own thresholds compare."""

    tool: str
    tier: RiskTier
    right: str
    arguments: Mapping[str, Any]
    input_schema: Mapping[str, Any] | None
    value_spec: Mapping[str, Any] | None
    value: float | None
    attributes: Mapping[str, Any]
    #: See `call_facts`.
    called_as: str | None = None
    valued: Mapping[str, Any] | None = None
    totals: Mapping[str, float] = field(default_factory=dict)
    record_index: int | None = None
    #: A delete nobody can describe: also which own action it is is unknown.
    unknown: bool = False


def _applicable(
    specs: Sequence[Mapping[str, Any]], names: Sequence[str | None]
) -> list[dict[str, Any]]:
    """The attribute specs that apply to a call of any of `names`."""
    return [
        dict(s) for s in specs if not s.get("tools") or any(name in s["tools"] for name in names)
    ]


def bulk_records(
    config: Mapping[str, Any] | None, tool: str, arguments: Mapping[str, Any]
) -> tuple[dict[str, Any], ...] | None:
    """Per record of a bulk call, the bulk call's own arguments with that
    record's single call laid over them: what a rule on either tool reads.
    None when `tool` is no bulk tool."""
    bulk = bulk_call(config, tool, arguments)
    return None if bulk is None else tuple({**arguments, **call} for call in bulk.calls)


def subjects(
    *,
    config: Mapping[str, Any] | None,
    tool: str,
    tier: RiskTier,
    right: str,
    scopes: Mapping[str, Any] | None,
    arguments: Mapping[str, Any],
    input_schema: Mapping[str, Any] | None,
    value_spec: Mapping[str, Any] | None,
    attribute_specs: Sequence[Mapping[str, Any]],
) -> list[Subject]:
    """Every call this one is judged as; see the module docstring. The call
    must be readable (`bulk_calls.BulkCall.unclear`)."""
    spec = dict(value_spec) if value_spec is not None else None
    bulk = bulk_call(config, tool, arguments)
    out: list[Subject] = []
    if bulk is None:
        out.append(
            Subject(
                tool=tool,
                tier=tier,
                right=right,
                arguments=arguments,
                input_schema=input_schema,
                value_spec=value_spec,
                value=extract_value(dict(arguments), spec),
                attributes=extract_attributes(
                    dict(arguments), _applicable(attribute_specs, [tool])
                ),
            )
        )
    else:
        single_right = required_right(bulk.single, scopes)
        schema = single_schema(config, tool, input_schema)
        if schema is not None and input_schema is not None:
            own = input_schema.get("properties") or {}
            schema = {**schema, "properties": {**own, **schema["properties"]}}
        specs = _applicable(attribute_specs, [bulk.single, tool])
        values = [extract_value(call, spec) for call in bulk.calls]
        attributes = [extract_attributes(call, specs) for call in bulk.calls]
        totals = _totals(values, attributes, specs)
        for index, call in enumerate(bulk.calls):
            alone = Subject(
                tool=bulk.single,
                tier=tier,
                right="modify" if "modify" in (right, single_right) else single_right,
                arguments={**arguments, **call},
                input_schema=schema,
                value_spec=value_spec,
                value=values[index],
                attributes=attributes[index],
                called_as=tool,
                valued=call,
                record_index=index,
            )
            whole = replace(
                alone,
                value=totals.get(VALUE_EUR, alone.value),
                attributes={
                    **alone.attributes,
                    **{key: total for key, total in totals.items() if key != VALUE_EUR},
                },
                totals=totals,
            )
            # The bulk tool's own verdict, on the same record and values.
            itself = [
                replace(s, tool=tool, called_as=None, right=right)
                for s in ((whole, alone) if totals else (alone,))
            ]
            out += [whole, alone, *itself] if totals else [alone, *itself]
    remover = delete_tool(config)
    if remover is not None and linked_deletes(config, tool, arguments):
        known = _applicable(attribute_specs, [remover])
        out.insert(
            0,
            Subject(
                tool=remover,
                tier=delete_tier(
                    scopes=dict(scopes) if scopes is not None else None,
                    config=dict(config or {}),
                ),
                right=required_right(remover, scopes),
                arguments={},
                input_schema=None,
                # A delete carries no value of its own.
                value_spec=None,
                value=None,
                attributes={str(s["key"]): UNKNOWN for s in known if s.get("key")},
                unknown=True,
            ),
        )
    return out


def _totals(
    values: Sequence[float | None],
    attributes: Sequence[Mapping[str, Any]],
    specs: Sequence[Mapping[str, Any]],
) -> dict[str, float]:
    """The sums over a call's records, by capa key: its value, and every
    number attribute. Empty for one record, whose own value is the sum."""
    if len(values) < 2:
        return {}
    out: dict[str, float] = {}
    known = [v for v in values if v is not None]
    if known:
        out[VALUE_EUR] = sum(known)
    for spec in specs:
        key = str(spec.get("key") or "")
        numbers = [
            a[key]
            for a in attributes
            if isinstance(a.get(key), int | float) and not isinstance(a.get(key), bool)
        ]
        if numbers and spec.get("datatype") == "number":
            out[key] = float(sum(numbers))
    return out


def strictest(decisions: Sequence[Decision]) -> Decision:
    """The strictest decision, the first one on a tie."""
    return max(decisions, key=lambda d: _RANK[d.effect])

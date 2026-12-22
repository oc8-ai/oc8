"""Grouping records, also where Odoo is too old for `formatted_read_group`.

Odoo 19 brought that method. Before it there is `read_group`, which holds the
same facts in another shape; the tools show both the way Odoo 19 does.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any
from weakref import WeakSet

from mcp_bridge.errors import OdooAccessDenied, OdooLoginRefused, OdooRefused
from mcp_bridge.fields import definitions, property_definitions, unexpected_answer
from mcp_bridge.module_backend import Backend

COUNT = "__count"

#: How Odoo says that the method does not exist, up to 17 and from 18 on. The
#: whole text has to match: a refusal may quote what the caller sent.
_METHOD_MISSING = re.compile(
    r"Odoo error: (?:(?:type object )?'[\w.]+'(?: object)? has no attribute"
    r" 'formatted_read_group'"
    r"|The method '[\w.]+\.formatted_read_group' does not exist)\.?"
)
#: Backends where the new method is missing and the old one has worked.
_old: WeakSet[Backend] = WeakSet()


async def read_groups(
    backend: Backend,
    model: str,
    domain: list[Any],
    *,
    groupby: list[str],
    aggregates: list[str],
    order: str | None,
    offset: int,
    limit: int,
    with_context: dict[str, Any],
) -> list[dict[str, Any]]:
    """The groups as `formatted_read_group` returns them. Check the query with
    `paths.check_query` first."""
    paging = {"offset": offset, "limit": limit}
    if backend not in _old:
        query = {"groupby": groupby, "aggregates": aggregates, **paging}
        if order:
            query["order"] = order
        try:
            return _rows(
                await backend.call(
                    model, "formatted_read_group", [domain], query | with_context, write=False
                )
            )
        except OdooRefused as exc:
            if not _is_missing(exc, model):
                raise

    kinds = {spec: await _kind(backend, model, spec) for spec in groupby}
    names = _aggregate_names(aggregates)
    query = {
        # `name:method(field)`: two aggregates of one field need two names.
        "fields": [
            f"{name}:{spec.partition(':')[2]}({spec.partition(':')[0]})"
            for spec, name in names.items()
        ],
        "groupby": groupby,
        "lazy": False,  # else only the first field is grouped by
        **paging,
    }
    if order:
        query["orderby"] = _old_order(order, names)
    rows = _rows(
        await backend.call(model, "read_group", [domain], query | with_context, write=False)
    )
    _old.add(backend)
    try:
        return [_as_new(row, kinds, aggregates, names) for row in rows]
    except (KeyError, TypeError, IndexError):
        raise unexpected_answer() from None


def _is_missing(refusal: OdooRefused, model: str) -> bool:
    """Whether `formatted_read_group` is not there, as opposed to this query
    not being allowed. The module answers for a method it does not know as for
    a forbidden one. Read access was checked before and the module checks
    `read_group` as well, so trying that opens nothing."""
    text = str(refusal)
    if isinstance(refusal, OdooLoginRefused):
        return False
    if isinstance(refusal, OdooAccessDenied):
        denied = f"Access denied by MCP for model '{model}' method 'formatted_read_group'"
        return text.removesuffix(".") == denied
    return bool(_METHOD_MISSING.fullmatch(text))


def _rows(answer: Any) -> list[dict[str, Any]]:
    if not isinstance(answer, list) or not all(isinstance(row, dict) for row in answer):
        raise unexpected_answer()
    return answer


async def _kind(backend: Backend, model: str, spec: str) -> str:
    """The type of the field, or of the property, a groupby entry names."""
    field, _, rest = spec.partition(":")[0].partition(".")
    kind = str((await definitions(backend, model))[field].get("type"))
    if not rest:
        return kind
    if kind != "properties":
        raise OdooRefused(
            f"Grouping by {spec!r} is not possible: this Odoo version cannot group by a field of "
            f"a linked record. Group by {field!r} instead"
        )
    return str((await property_definitions(backend, model, field))[rest].get("type"))


def _aggregate_names(aggregates: list[str]) -> dict[str, str]:
    names: dict[str, str] = {}
    for spec in aggregates:
        field, _, method = spec.partition(":")
        if spec == COUNT:
            continue  # always part of the answer
        if not method:
            raise OdooRefused(f"The aggregate {spec!r} needs a method, e.g. '{spec}:sum'")
        if "." in field:
            raise OdooRefused(f"The aggregate {spec!r} is not possible in this Odoo version")
        names.setdefault(spec, f"oc8_aggregate_{len(names)}")
    return names


def _old_order(order: str, names: Mapping[str, str]) -> str:
    terms = []
    for term in order.split(","):
        first, *direction = term.split()
        terms.append(" ".join([names.get(first, first), *direction]))
    return ", ".join(terms)


def _as_new(
    row: Mapping[str, Any],
    kinds: Mapping[str, str],
    aggregates: list[str],
    names: Mapping[str, str],
) -> dict[str, Any]:
    group: dict[str, Any] = {}
    conditions: list[Any] = []
    for spec, kind in kinds.items():
        group[spec], own = _group_value(row, spec, kind)
        conditions += own
    group["__extra_domain"] = ["&"] * (len(conditions) - 1) + (conditions or [[1, "=", 1]])
    for spec in aggregates:
        group[spec] = row[names.get(spec, spec)]
    return group


def _group_value(row: Mapping[str, Any], spec: str, kind: str) -> tuple[Any, list[Any]]:
    """The group's value, and the conditions that select its records. The old
    answer has only one domain, with the caller's own mixed in."""
    field, _, part = spec.partition(":")
    value = row[spec]
    if value is False or value is None:
        to_many = kind == "many2many" and "." not in field  # not a property
        return value, [[field, "not any", []] if to_many else [field, "=", False]]
    if kind in ("date", "datetime"):
        period = row.get("__range", {}).get(spec)
        if period:
            start, end = period["from"], period["to"]
            return [start, value], [[field, ">=", start], [field, "<", end]]
        return value, [[f"{field}.{part}", "=", value]]
    if isinstance(value, list | tuple):  # [id, name], or a tag with its label and color
        in_list = "." in field and kind in ("many2many", "tags")
        return value, [[field, "in" if in_list else "=", value[0]]]
    return value, [[field, "=", value]]

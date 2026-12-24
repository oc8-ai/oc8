"""Where a query leads: every field it names, and every model it goes through.

Odoo follows `partner_id.country_id.code` through other models, and the module
checks only the model the call is made on. So a query is walked here first:
each model on the way must be open for reading, and a path that cannot be
followed to its end is refused instead of being left to Odoo. So is one that
leads to rows of other models (see `owned`), unless they are the record's own.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass, replace
from typing import Any

from mcp_bridge.backend import Backend
from mcp_bridge.errors import OdooRefused
from mcp_bridge.fields import (
    RELATIONAL,
    TO_MANY,
    Definitions,
    check_not_closed,
    definitions,
    property_definitions,
)
from mcp_bridge.groups import COUNT
from mcp_bridge.owned import holds_only_own_rows
from mcp_bridge.owners import is_open, owned_by
from mcp_bridge.related import readable_fields
from mcp_bridge.tasks import together

MAX_DOMAIN_DEPTH = 20

_JOINERS = {"&": 1, "|": 1, "!": 0}
_ANY = frozenset({"any", "not any"})
#: With one of these and plain ids, a condition on a link looks at the ids in
#: the record itself. Everything else may make Odoo look into the linked model:
#: `ilike` turns even a number into text and searches the names with it.
_ID_OPERATORS = frozenset({"=", "==", "!=", "<>", "in", "not in", "=?"})
#: `create_date.month_number` in a domain compares a part of the date.
_DATE_PARTS = frozenset(
    {
        "year_number",
        "quarter_number",
        "month_number",
        "iso_week_number",
        "day_of_year",
        "day_of_month",
        "day_of_week",
        "hour_number",
        "minute_number",
        "second_number",
    }
)
_PATH = re.compile(r"[a-z_]\w*(?:\.\w+)*", re.ASCII | re.IGNORECASE)
#: `field`, `path.to.field`, `create_date:month`, `amount:sum`
_SPEC = re.compile(r"([a-z_]\w*(?:\.\w+)*)(?::[a-z_]+)?", re.ASCII | re.IGNORECASE)
#: One term of an order. Which words may follow is Odoo's to judge; they can
#: only be words, so no second field hides behind the first.
_TERM = re.compile(
    r"([a-z_]\w*(?:\.\w+)*)(?::[a-z_]+)?(?:\s+[a-z]+){0,4}", re.ASCII | re.IGNORECASE
)


@dataclass(frozen=True, slots=True)
class _Step:
    """The rest of a path, seen from `model`. Without parts only the model
    itself is of interest."""

    model: str
    parts: tuple[str, ...] = ()
    #: The path as the caller wrote it, for the error. None inside a domain,
    #: where Odoo names the model and field that failed.
    written: str | None = None
    #: More is used of the records the last field links to than their ids.
    through: bool = False
    #: The same, for a field that links to several records.
    names_many: bool = False
    nested: list[Any] | None = None

    def invalid(self) -> OdooRefused:
        name = f"{self.model}.{'.'.join(self.parts)}" if self.written is None else self.written
        return OdooRefused(f"Invalid field {name!r} in request")


async def check_query(
    backend: Backend,
    model: str,
    *,
    domain: list[Any] | None = None,
    order: str | None = None,
    groupby: Iterable[str] = (),
    aggregates: Iterable[str] = (),
) -> None:
    """Raise unless `model` and every model the query goes through may be read
    and every field it names exists. `domain` comes from `parse_domain`;
    the rest are the arguments of the same name."""
    steps = [_Step(model), *_domain_steps(model, domain or [])]
    steps += [_Step(model, tuple(path.split(".")), path) for path in _order_paths(order)]
    # A many2one's name is part of the record it stands in. The names behind a
    # one2many or many2many are not, and a group by one shows them.
    steps += [
        _Step(model, tuple(path.split(".")), path, names_many=True) for path in _spec_paths(groupby)
    ]
    steps += [_Step(model, tuple(path.split(".")), path) for path in _spec_paths(aggregates)]
    known: dict[str, Definitions] = {}
    while steps:
        models = [m for m in dict.fromkeys(step.model for step in steps) if m not in known]
        found = await together(readable_fields(backend, m) for m in models)
        known.update(zip(models, found, strict=True))
        following = await together(_follow(backend, step, known[step.model]) for step in steps)
        steps = [step for steps_after in following for step in steps_after]


async def _follow(backend: Backend, step: _Step, defs: Definitions) -> list[_Step]:
    if not step.parts:
        return []
    name, *rest = step.parts
    if name not in defs:
        check_not_closed(step.model, defs, name)
        raise step.invalid()
    kind = defs[name].get("type")
    relation = str(defs[name].get("relation") or "")
    linked = kind in RELATIONAL and bool(relation)
    if rest:
        if linked:
            await _check_leads_to_own_rows(backend, step, defs[name])
            return [replace(step, model=relation, parts=tuple(rest))]
        if kind == "properties" and len(rest) == 1 and step.nested is None:
            return await _follow_property(backend, step, name, rest[0])
        is_part = kind in ("date", "datetime") and len(rest) == 1 and rest[0] in _DATE_PARTS
        if is_part and step.written is None and step.nested is None:
            return []
        raise step.invalid()
    if step.nested is not None:
        if not linked:
            raise OdooRefused(
                f"Field '{step.model}.{name}' does not link to records, so 'any' and 'not any' "
                "do not work on it"
            )
        await _check_leads_to_own_rows(backend, step, defs[name])
        return [_Step(relation), *_domain_steps(relation, step.nested)]
    if not linked or not (step.through or (step.names_many and kind in TO_MANY)):
        return []
    await _check_leads_to_own_rows(backend, step, defs[name])
    return [_Step(relation)]


async def _check_leads_to_own_rows(
    backend: Backend, step: _Step, definition: Mapping[str, Any]
) -> None:
    relation = str(definition["relation"])
    await backend.check_access(relation, "read")
    owned = await owned_by(backend, relation)
    if owned and not holds_only_own_rows(step.model, definition, owned):
        raise _leads_to_others(f"{step.model}.{step.parts[0]}", relation)


def _leads_to_others(place: str, relation: str) -> OdooRefused:
    return OdooRefused(
        f"{place} leads to {relation}, whose rows can belong to other models, also to closed "
        f"ones. Search {relation} itself first, then use the ids you find"
    )


async def _follow_property(backend: Backend, step: _Step, field: str, name: str) -> list[_Step]:
    """Odoo goes no further than the property. A link needs its model to be
    open; one to an unknown model has the empty name, which never is. Only a
    grouping passes: `closed_groupings` tells whose names to withhold."""
    known = await property_definitions(backend, step.model, field)
    if name not in known:
        raise step.invalid()
    if step.names_many:
        return []
    for relation in known[name]["relations"]:
        await backend.check_access(relation, "read")
        if await owned_by(backend, relation):
            raise _leads_to_others(f"{step.model}.{field}.{name}", relation)
    return [_Step(relation) for relation in known[name]["relations"]]


async def closed_groupings(backend: Backend, model: str, groupby: Iterable[str]) -> list[str]:
    """The entries that group by a property linking to a model that is not
    open. Call `check_query` first, which follows the same paths."""
    closed = []
    for spec in groupby:
        name, *rest = spec.partition(":")[0].split(".")
        at = model
        while rest:
            defs = await definitions(backend, at)
            if defs[name].get("type") == "properties":
                links = (await property_definitions(backend, at, name))[rest[0]]["relations"]
                if not all(await together(is_open(backend, link) for link in links)):
                    closed.append(spec)
                break
            at = str(defs[name].get("relation"))
            name, *rest = rest
    return closed


# ---- domains -----------------------------------------------------------------


def parse_domain(domain: Any) -> list[Any]:
    """The domain as a list, also when it was sent as JSON text. Raises when
    it is not built like one; what the operators mean is left to Odoo."""
    if domain is None:
        return []
    if isinstance(domain, str):
        if not domain.strip():
            return []
        try:
            domain = json.loads(domain)
        except (ValueError, RecursionError):
            domain = None
    if not isinstance(domain, list):
        raise OdooRefused(
            'Invalid domain: write it as a list of conditions, e.g. [["name", "ilike", "acme"]]'
        )
    _check_domain(domain, "domain", 1)
    return domain


def _check_domain(domain: list[Any], where: str, depth: int) -> None:
    if depth > MAX_DOMAIN_DEPTH:
        raise OdooRefused(f"Invalid domain: more than {MAX_DOMAIN_DEPTH} domains inside each other")
    missing = 0
    for index, item in enumerate(domain):
        missing = missing or 1  # conditions side by side are joined by "and"
        if isinstance(item, str) and item in _JOINERS:
            missing += _JOINERS[item]
        else:
            _check_condition(item, f"{where}[{index}]", depth)
            missing -= 1
    if missing:
        raise OdooRefused(
            f"Unbalanced domain: its '&'/'|'/'!' operators need {missing} more condition(s)"
        )


def _check_condition(item: Any, where: str, depth: int) -> None:
    if not isinstance(item, list | tuple) or len(item) != 3:
        raise OdooRefused(
            f"Invalid domain condition {_short(item)} at {where}: a condition has three parts, "
            "['field', 'operator', value]"
        )
    if _is_constant(item):
        return
    path, operator, value = item
    if not isinstance(path, str) or not _PATH.fullmatch(path):
        raise OdooRefused(f"Invalid field {_short(path)} at {where}: it is not a field name")
    if not isinstance(operator, str):
        raise OdooRefused(f"Invalid operator {_short(operator)} at {where}: it must be a text")
    # Odoo reads operators in any case, so "ANY" opens a domain as well.
    if operator.lower() in _ANY:
        if not isinstance(value, list | tuple):
            raise OdooRefused(f"Invalid value at {where}: '{operator}' takes a domain, a list")
        _check_domain(list(value), f"{where}[2]", depth + 1)
    elif any(isinstance(v, list | tuple | dict) for v in _values(value)):
        raise OdooRefused(
            f"Invalid value at {where}: '{_short(operator)}' takes a single value or a list of "
            "single values. Use 'any' for conditions on linked records"
        )


def _is_constant(item: Any) -> bool:
    """`[1, "=", 1]` and `[0, "=", 1]`: always and never true."""
    return isinstance(item[0], int) and item[0] in (0, 1) and item[1] == "=" and item[2] == 1


def _domain_steps(model: str, domain: Iterable[Any]) -> Iterator[_Step]:
    for item in domain:
        if isinstance(item, str) or _is_constant(item):
            continue
        path, operator, value = item
        operator = operator.lower()
        parts = tuple(path.split("."))
        if operator in _ANY:
            yield _Step(model, parts, nested=list(value))
        else:
            only_ids = operator in _ID_OPERATORS and all(map(_is_id_or_empty, _values(value)))
            yield _Step(model, parts, through=not only_ids)


def _is_id_or_empty(value: Any) -> bool:
    return value is None or value is False or (isinstance(value, int) and value is not True)


def _values(value: Any) -> Iterable[Any]:
    if isinstance(value, dict):
        return [value]
    return value if isinstance(value, list | tuple) else [value]


# ---- order, groupby, aggregates ----------------------------------------------


def _order_paths(order: str | None) -> Iterator[str]:
    for term in (order or "").split(","):
        if not (term := term.strip()):
            continue
        match = _TERM.fullmatch(term)
        if match is None:
            raise OdooRefused(
                f'Invalid "order" specified ({_short(order)}). Write field names separated by '
                "commas, each optionally followed by asc or desc"
            )
        if match[1] != COUNT:
            yield match[1]


def _spec_paths(specs: Iterable[str]) -> Iterator[str]:
    for spec in specs:
        if spec == COUNT:
            continue
        match = _SPEC.fullmatch(spec)
        if match is None:
            raise OdooRefused(f"Invalid field {_short(spec)} in request")
        yield match[1]


def _short(value: Any) -> str:
    text = value if isinstance(value, str) else repr(value)
    text = text if len(text) <= 200 else f"{text[:200]}…"
    return text

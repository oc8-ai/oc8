"""The tools that only read.

Each takes the backend and the tool's arguments and returns the tool's
structured result, or raises an `OdooError` whose text is meant for the agent.
Access is checked, and the query's paths are followed, before a query is sent.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Iterable, Mapping
from typing import Any

from mcp_bridge.errors import OdooAnswerTooLarge, OdooRefused
from mcp_bridge.fields import (
    ALL_FIELDS,
    ATTRIBUTES,
    BOOKKEEPING,
    TO_MANY,
    Definitions,
    Selection,
    as_definitions,
    odoo_time,
    plain,
    readable_fields,
    record_values,
    select_fields,
    unexpected_answer,
)
from mcp_bridge.module_backend import Backend, Operation
from mcp_bridge.paths import COUNT, check_query, parse_domain
from mcp_bridge.tasks import together

DEFAULT_RECORDS = 25
MAX_RECORDS = 100
#: Odoo reads and drops every row before the offset.
MAX_PAGES = 10_000
MAX_GROUPS = 100
MAX_RECORD_ID = 2**31 - 1
#: A longer list of linked records is given as ids only.
MAX_SUMMARY = 20
#: `get_fields` without names leaves some out of a model with more than this.
MANY_FIELDS = 100
MAX_SELECTION = 20
#: Asking what may be done with a model takes one request each.
OPERATIONS_AT_ONCE = 6
OPERATIONS_SECONDS = 30.0
#: Requests spent on finding the fields that keep a record from being read.
MAX_SPLIT_READS = 64

CONTEXT_KEYS = ("lang", "tz", "active_test", "allowed_company_ids")

_SHOWN_ATTRIBUTES = (
    "type",
    "string",
    "required",
    "readonly",
    "relation",
    "selection",
    "selection_more",
)

#: Rows of `read` by record id.
_Rows = dict[int, dict[str, Any]]


async def search_records(
    backend: Backend,
    model: str,
    domain: list[Any] | str | None = None,
    fields: list[str] | None = None,
    limit: int | None = None,
    offset: int = 0,
    order: str | None = None,
    context: dict[str, Any] | None = None,
) -> dict[str, Any]:
    wanted = _limit(limit, DEFAULT_RECORDS)
    size = min(wanted, MAX_RECORDS)
    _check_offset(offset, size)
    conditions = parse_domain(domain)
    with_context = _with_context(context)
    defs = await readable_fields(backend, model)
    selection = select_fields(model, defs, fields)
    await check_query(backend, model, domain=conditions, order=order)

    async def page() -> tuple[list[int], _Rows, list[str]]:
        paging = {"offset": offset, "limit": size, **({"order": order} if order else {})}
        found = _ids(await _ask(backend, model, "search", [conditions], paging | with_context))
        if not found:
            return [], {}, []
        rows, skipped = await _read(backend, model, found, selection, defs, with_context)
        return found, rows, skipped

    # The page reads as soon as it knows its ids; it does not wait for the count.
    (ids, rows, skipped), total = await together(
        [page(), _ask(backend, model, "search_count", [conditions], with_context)]
    )
    if not isinstance(total, int) or isinstance(total, bool):
        raise unexpected_answer()
    # `read` may sort differently or leave records out.
    records = [
        record_values(model, rows[record_id], selection.names, defs)
        for record_id in ids
        if record_id in rows
    ]
    notes = [selection.withheld_note]
    if wanted > size and total > offset + size:
        notes.append(
            f"limit was cut to {size}, the most per call, and {total} records match. "
            f"Use offset={offset + size} for the next ones."
        )
    if len(records) < len(ids):
        notes.append(f"{len(ids) - len(records)} record(s) of this page could not be read.")
    return {
        "records": records,
        "total": total,
        "limit": size,
        "offset": offset,
        "model": model,
        "note": _joined(notes),
        "skipped_fields": skipped or None,
    }


async def get_record(
    backend: Backend,
    model: str,
    record_id: int,
    fields: list[str] | None = None,
    context: dict[str, Any] | None = None,
) -> dict[str, Any]:
    with_context = _with_context(context)
    defs = await readable_fields(backend, model)
    if not 1 <= record_id <= MAX_RECORD_ID:
        raise OdooRefused(f"Invalid record ID {record_id}: must be between 1 and {MAX_RECORD_ID}")
    selection = select_fields(model, defs, fields)
    rows, skipped = await _read(backend, model, [record_id], selection, defs, with_context)
    if record_id not in rows:
        raise OdooRefused(f"Record not found: {model} with ID {record_id}")
    record = record_values(model, rows[record_id], selection.names, defs)
    return {
        "record": record,
        "metadata": _selection_metadata(selection, len(record), len(defs)),
        "related_summaries": await _summaries(backend, record, defs, with_context),
        "skipped_fields": skipped or None,
    }


async def aggregate_records(
    backend: Backend,
    model: str,
    groupby: list[str] | None = None,
    aggregates: list[str] | None = None,
    domain: list[Any] | str | None = None,
    order: str | None = None,
    limit: int | None = None,
    offset: int = 0,
    context: dict[str, Any] | None = None,
) -> dict[str, Any]:
    size = min(_limit(limit, MAX_GROUPS), MAX_GROUPS)
    _check_offset(offset, size)
    conditions = parse_domain(domain)
    with_context = _with_context(context)
    groupby = groupby or []
    aggregates = aggregates or [COUNT]
    await check_query(
        backend, model, domain=conditions, order=order, groupby=groupby, aggregates=aggregates
    )
    query = {
        "groupby": groupby,
        "aggregates": aggregates,
        "offset": offset,
        "limit": size + 1,  # one more than shown tells whether there are more
        **({"order": order} if order else {}),
    }
    groups = await _ask(backend, model, "formatted_read_group", [conditions], query | with_context)
    if not isinstance(groups, list):
        raise unexpected_answer()
    more = len(groups) > size
    return {
        "groups": [plain(group, odoo_time) for group in groups[:size]],
        "model": model,
        "groupby": groupby,
        "aggregates": aggregates,
        "has_more": more,
        "next_hint": f"aggregate_records with offset={offset + size}, limit={size}"
        if more
        else None,
    }


async def list_models(backend: Backend) -> dict[str, Any]:
    listed = [(str(m.get("model")), str(m.get("name"))) for m in await backend.models()]
    operations = await _operations(backend, [model for model, _ in listed])
    unknown = sum(model not in operations for model, _ in listed)
    note = None
    if unknown:
        note = (
            f"What may be done with {unknown} of the models is not known yet (operations is "
            "null). Call list_models again to complete it."
        )
    return {
        "models": [
            {"model": model, "name": name, "operations": operations.get(model)}
            for model, name in listed
        ],
        "yolo_mode": None,
        "total": len(listed),
        "total_available": len(listed),
        "note": note,
        "error": None,
    }


async def get_fields(
    backend: Backend,
    model: str,
    field_names: list[str] | None = None,
    attributes: list[str] | None = None,
) -> dict[str, Any]:
    defs = await readable_fields(backend, model)
    names, unknown = _described_fields(defs, field_names)
    everything = not field_names or ALL_FIELDS in field_names
    asked = set(attributes or _SHOWN_ATTRIBUTES)
    described: Definitions = defs
    if names and not asked <= {*ATTRIBUTES, *_SHOWN_ATTRIBUTES}:
        query = {"allfields": names, "attributes": sorted(asked)}
        described = as_definitions(await _ask(backend, model, "fields_get", [], query))
    rows = []
    cut = False
    for name in names:
        known = {k: v for k, v in described.get(name, {}).items() if k in asked}
        row = {"name": name, **dict.fromkeys(_SHOWN_ATTRIBUTES), **plain(known)}
        choices = row["selection"]
        # Asked for by name, a field is shown with all of its values.
        listed_only = everything and name not in (field_names or [])
        if listed_only and isinstance(choices, list) and len(choices) > MAX_SELECTION:
            row |= {
                "selection": choices[:MAX_SELECTION],
                "selection_more": len(choices) - MAX_SELECTION,
            }
            cut = True
        rows.append(row)
    omitted = len(defs) - len(names) if everything else 0
    nowhere = [a for a in attributes or [] if a not in _SHOWN_ATTRIBUTES]
    nowhere = [a for a in nowhere if names and not any(a in row for row in rows)]
    notes = [
        f"Showing {len(names)} of {len(defs)} fields. Pass field_names=[...] for specific "
        f'fields or ["{ALL_FIELDS}"] for the complete schema.'
        if omitted
        else None,
        f"Selection lists over {MAX_SELECTION} values are cut (see selection_more); name the "
        "field in field_names to get every value."
        if cut
        else None,
        f"{model} has no field named {', '.join(unknown)}." if unknown else None,
        f"No field has the attribute {', '.join(nowhere)}." if nowhere else None,
    ]
    return {
        "model": model,
        "fields": rows,
        "total": len(rows),
        "omitted": omitted or None,
        "note": _joined(notes),
    }


async def get_current_context(backend: Backend) -> dict[str, Any]:
    user_id = await backend.user_id()
    user = await _own_record(
        backend, "res.users", [user_id], ["name", "login", "tz", "company_id", "company_ids"]
    )
    mine = user.get(user_id, {})
    company = mine.get("company_id") or [None, None]
    allowed = mine.get("company_ids") or []
    companies = None
    if len(allowed) > 1:
        found = await _own_record(backend, "res.company", allowed, ["name"])
        companies = [{"id": i, "name": found[i]["name"]} for i in allowed if i in found] or None
    context = {
        "user_name": mine.get("name") or None,
        "login": mine.get("login") or None,
        "timezone": mine.get("tz") or None,
        "company_id": company[0],
        "company_name": company[1],
        "allowed_companies": companies,
    }
    return {**context, "text": _context_text(context)}


# ---- requests ----------------------------------------------------------------


async def _ask(
    backend: Backend, model: str, method: str, args: list[Any], kwargs: dict[str, Any]
) -> Any:
    return await backend.call(model, method, args, kwargs, write=False)


async def _read(
    backend: Backend,
    model: str,
    ids: list[int],
    selection: Selection,
    defs: Definitions,
    with_context: dict[str, Any],
) -> tuple[_Rows, list[str]]:
    """The rows by id, and the fields that had to be left out.

    A field Odoo cannot compute for this login fails the whole `read`. When
    the caller did not name the fields, the others are still worth having.
    """
    if any(defs[name].get("type") == "binary" for name in selection.names):
        # Files are given as an address, so their size will do.
        context = {**with_context.get("context", {}), "bin_size": True}
        with_context = {"context": context}

    async def rows(names: list[str]) -> _Rows:
        return _by_id(await _ask(backend, model, "read", [ids, names], with_context))

    async def attempt(names: list[str]) -> _Rows | None:
        try:
            return await rows(names)
        except OdooAnswerTooLarge:
            raise
        except OdooRefused:
            return None

    try:
        return await rows(selection.names), []
    except OdooAnswerTooLarge:
        raise
    except OdooRefused:
        if selection.method == "explicit" or await attempt(["id"]) is None:
            raise
        found, skipped = await _read_in_parts(attempt, selection.names)
        if len(skipped) >= len(selection.names) - 1:
            raise
        return found, [name for name in selection.names if name in skipped]


async def _read_in_parts(
    attempt: Callable[[list[str]], Awaitable[_Rows | None]], names: list[str]
) -> tuple[_Rows, set[str]]:
    """Halve the list until the fields that fail stand alone. What is still
    unread when the requests are used up is skipped as well."""
    found: _Rows = {}
    skipped: set[str] = set()
    left = MAX_SPLIT_READS
    parts = _halves([name for name in names if name != "id"])
    while parts:
        now, later = parts[:left], parts[left:]
        left -= len(now)
        skipped.update(name for part in later for name in part)
        parts = []
        for part, rows in zip(now, await together(attempt(part) for part in now), strict=True):
            if rows is not None:
                for record_id, row in rows.items():
                    found.setdefault(record_id, {}).update(row)
            elif len(part) > 1:
                parts += _halves(part)
            else:
                skipped.update(part)
    return found, skipped


def _halves(names: list[str]) -> list[list[str]]:
    middle = (len(names) + 1) // 2
    return [half for half in (names[:middle], names[middle:]) if half]


async def _summaries(
    backend: Backend, record: Mapping[str, Any], defs: Definitions, with_context: dict[str, Any]
) -> dict[str, list[dict[str, Any]]] | None:
    """The names behind short lists of linked records. Left out where the
    linked model may not be read: the ids are in the record anyway."""
    linked = {
        name: (str(defs[name].get("relation")), value)
        for name, value in record.items()
        if defs[name].get("type") in TO_MANY
        and isinstance(value, list)
        and 0 < len(value) <= MAX_SUMMARY
    }
    wanted: dict[str, list[int]] = {}
    for model, ids in linked.values():
        wanted[model] = list(dict.fromkeys([*wanted.get(model, []), *ids]))

    async def names(model: str, ids: list[int]) -> _Rows:
        try:
            await backend.check_access(model, "read")
            return _by_id(await _ask(backend, model, "read", [ids, ["display_name"]], with_context))
        except OdooRefused:
            return {}

    found = await together(names(model, ids) for model, ids in wanted.items())
    by_model = dict(zip(wanted, found, strict=True))
    summaries = {
        name: [
            {"id": i, "display_name": by_model[model][i].get("display_name") or ""}
            for i in ids
            if i in by_model[model]
        ]
        for name, (model, ids) in linked.items()
    }
    return {name: summary for name, summary in summaries.items() if summary} or None


async def _own_record(backend: Backend, model: str, ids: list[int], names: list[str]) -> _Rows:
    """Nothing where the model is not open: the context is still useful."""
    try:
        await backend.check_access(model, "read")
        return _by_id(await _ask(backend, model, "read", [ids, names], {}))
    except OdooRefused:
        return {}


async def _operations(backend: Backend, models: list[str]) -> dict[str, dict[Operation, bool]]:
    """What may be done with each model, as far as time allows. The answers
    are remembered for a while, so asking again gets further."""
    found: dict[str, dict[Operation, bool]] = {}
    todo = iter(models)

    async def work() -> None:
        for model in todo:
            try:
                found[model] = await backend.operations(model)
            except OdooRefused:
                continue

    try:
        async with asyncio.timeout(OPERATIONS_SECONDS):
            await together(work() for _ in range(OPERATIONS_AT_ONCE))
    except TimeoutError:
        pass
    return found


# ---- arguments and answers ---------------------------------------------------


def _limit(limit: int | None, default: int) -> int:
    if limit is not None and limit < 0:
        raise OdooRefused(f"limit must be 0 or more, got {limit}")
    return limit or default


def _check_offset(offset: int, limit: int) -> None:
    if offset < 0:
        raise OdooRefused(f"offset must be >= 0, got {offset}")
    if offset > MAX_PAGES * limit:
        raise OdooRefused(
            f"offset {offset} exceeds the maximum of {MAX_PAGES * limit} for limit {limit} — "
            "narrow the domain or use 'order' to bring the target records into earlier pages"
        )


def _with_context(context: dict[str, Any] | None) -> dict[str, Any]:
    """The keyword argument for Odoo; nothing when there is no context."""
    unknown = [str(key) for key in context or {} if key not in CONTEXT_KEYS]
    if unknown:
        raise OdooRefused(
            f"Unknown context key(s): {', '.join(unknown)}. "
            f"Allowed keys: {', '.join(CONTEXT_KEYS)}."
        )
    return {"context": dict(context)} if context else {}


def _ids(answer: Any) -> list[int]:
    if not isinstance(answer, list) or not all(isinstance(i, int) for i in answer):
        raise unexpected_answer()
    return answer


def _by_id(answer: Any) -> _Rows:
    if not isinstance(answer, list) or not all(isinstance(r, dict) and "id" in r for r in answer):
        raise unexpected_answer()
    return {row["id"]: row for row in answer}


def _joined(notes: Iterable[str | None]) -> str | None:
    return " ".join(note for note in notes if note) or None


def _selection_metadata(
    selection: Selection, returned: int, available: int
) -> dict[str, Any] | None:
    """How the fields were chosen, when the caller may be missing some."""
    notes = [selection.withheld_note]
    if selection.method == "smart_defaults":
        notes.insert(
            0,
            "Limited fields returned for performance. Use fields=['__all__'] for all fields or "
            "get_fields for the available fields.",
        )
    note = _joined(notes)
    if note is None:
        return None
    return {
        "fields_returned": returned,
        "field_selection_method": selection.method,
        "total_fields_available": available,
        "note": note,
    }


def _described_fields(
    defs: Definitions, requested: list[str] | None
) -> tuple[list[str], list[str]]:
    """The fields `get_fields` shows, by name, and the ones that do not exist."""
    named = [name for name in dict.fromkeys(requested or []) if name != ALL_FIELDS]
    unknown = [name for name in named if name not in defs]
    if requested and ALL_FIELDS in requested:
        return sorted(defs), unknown
    if requested:
        return sorted(name for name in named if name in defs), unknown
    names = [name for name in defs if name not in BOOKKEEPING]
    if len(names) > MANY_FIELDS:
        # Computed for display only; the ones agents filter by or set remain.
        names = [
            name
            for name in names
            if defs[name].get("store") or not defs[name].get("readonly") or name == "display_name"
        ]
    return sorted(names), unknown


def _context_text(context: Mapping[str, Any]) -> str:
    user, login = context["user_name"], context["login"]
    who = f"{user} ({login})" if user and login else user or login or "not visible to this login"
    company = context["company_name"]
    company = f"{company} (id {context['company_id']})" if company else "not visible to this login"
    lines = [f"Odoo user: {who}", f"Company: {company}"]
    if context["allowed_companies"]:
        others = ", ".join(f"{c['name']} (id {c['id']})" for c in context["allowed_companies"])
        lines.append(f"Companies this user can work in: {others}")
    lines.append(f"Time zone: {context['timezone'] or 'not set, use UTC'}")
    lines.append(
        "Odoo keeps every date with a time in UTC. Send such values in UTC and convert them to "
        "the user's time zone only when you show them."
    )
    return "\n".join(lines)


__all__ = [
    "aggregate_records",
    "get_current_context",
    "get_fields",
    "get_record",
    "list_models",
    "search_records",
]

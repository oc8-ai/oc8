"""The tools that only read.

Each takes the backend and the tool's arguments and returns the tool's
structured result, or raises an `OdooError` whose text is meant for the agent.
Access is checked, and the query's paths are followed, before a query is sent.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Iterable, Mapping
from dataclasses import dataclass, field, replace
from typing import Any

from mcp_bridge.arguments import check_record_id
from mcp_bridge.arguments import with_context as context_argument
from mcp_bridge.backend import Backend, Operation
from mcp_bridge.errors import (
    OdooAnswerTooLarge,
    OdooError,
    OdooLoginRefused,
    OdooRecordMissing,
    OdooRefused,
)
from mcp_bridge.fields import (
    ALL_FIELDS,
    ATTRIBUTES,
    BOOKKEEPING,
    TO_MANY,
    Definitions,
    Rows,
    Selection,
    as_definitions,
    closed_fields,
    definitions,
    odoo_time,
    plain,
    record_values,
    rows_by_id,
    secret_fields,
    select_fields,
    unexpected_answer,
)
from mcp_bridge.groups import COUNT, read_groups
from mcp_bridge.owners import LEFT_OUT, check_rows, is_open, open_models, open_rows, owner_limits
from mcp_bridge.paths import check_query, closed_groupings, parse_domain
from mcp_bridge.properties import (
    PROPERTY_TYPES,
    ids_only,
    withheld_note,
    without_names,
)
from mcp_bridge.related import readable_fields
from mcp_bridge.stored import not_writable, only_emptied
from mcp_bridge.tasks import together

DEFAULT_RECORDS = 25
MAX_RECORDS = 100
#: Odoo reads and drops every row before the offset.
MAX_PAGES = 10_000
MAX_GROUPS = 100
#: A longer list of linked records is given as ids only.
MAX_SUMMARY = 20
#: `get_fields` without names leaves some out of a model with more than this.
MANY_FIELDS = 100
MAX_SELECTION = 20
_KEYS_WITHOUT_CONTENT = frozenset({"date", "datetime", "boolean", "selection", "many2one"})
_METHODS_WITHOUT_CONTENT = frozenset({"count", "count_distinct", "sum", "avg"})
#: Asking what may be done with a model takes one request each.
OPERATIONS_AT_ONCE = 6
OPERATIONS_SECONDS = 30.0
#: Requests spent on finding the fields that keep a record from being read.
MAX_SPLIT_READS = 64

_SHOWN_ATTRIBUTES = (
    "type",
    "string",
    "required",
    "readonly",
    "relation",
    "selection",
    "selection_more",
)


async def search_records(
    backend: Backend,
    model: str,
    domain: list[Any] | str | None = None,
    fields: list[str] | None = None,
    limit: int | None = None,
    offset: int = 0,
    order: str | None = None,
    context: dict[str, Any] | None = None,
    *,
    owner_checked: bool = False,
) -> dict[str, Any]:
    """`owner_checked` is not an argument of the tool: the caller has made sure
    that all records the domain can find belong to an open one."""
    wanted = _limit(limit, DEFAULT_RECORDS)
    size = min(wanted, MAX_RECORDS)
    _check_offset(offset, size)
    conditions = parse_domain(domain)
    with_context = context_argument(context)
    defs = await readable_fields(backend, model)
    selection = select_fields(model, defs, fields)
    await check_query(backend, model, domain=conditions, order=order)
    limits = None
    if not owner_checked:
        limits = await owner_limits(backend, model, conditions, with_context)
        conditions = conditions + (limits.condition if limits else [])

    async def page() -> tuple[list[int], _Found]:
        paging = {"offset": offset, "limit": size, **({"order": order} if order else {})}
        found = _ids(await _ask(backend, model, "search", [conditions], paging | with_context))
        if not found:
            return [], _Found({})
        reading = _read(backend, model, found, selection, defs, with_context)
        if not limits or not limits.check_found:
            return found, await reading
        rows, shown = await together([reading, open_rows(backend, model, found)])
        return shown, rows

    # The page reads as soon as it knows its ids; it does not wait for the count.
    (ids, found), total = await together(
        [page(), _ask(backend, model, "search_count", [conditions], with_context)]
    )
    if not isinstance(total, int) or isinstance(total, bool):
        raise unexpected_answer()
    allowed, unnamed = await _property_names(backend, found.rows, selection.names, defs)
    # `read` may sort differently or leave records out.
    records = [
        record_values(model, found.rows[record_id], selection.names, defs, allowed)
        for record_id in ids
        if record_id in found.rows
    ]
    notes = [selection.withheld_note, unnamed, found.note, LEFT_OUT if limits else None]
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
        "skipped_fields": found.failed or None,
    }


async def get_record(
    backend: Backend,
    model: str,
    record_id: int,
    fields: list[str] | None = None,
    context: dict[str, Any] | None = None,
) -> dict[str, Any]:
    with_context = context_argument(context)
    defs = await readable_fields(backend, model)
    check_record_id(record_id)
    selection = select_fields(model, defs, fields)
    return await read_record(backend, model, record_id, selection, defs, with_context)


async def read_record(
    backend: Backend,
    model: str,
    record_id: int,
    selection: Selection,
    defs: Definitions,
    with_context: dict[str, Any],
) -> dict[str, Any]:
    """`get_record` for fields that are already chosen."""
    await check_rows(backend, model, [record_id])
    found = await _read(backend, model, [record_id], selection, defs, with_context)
    if record_id not in found.rows:
        raise OdooRecordMissing(f"Record not found: {model} with ID {record_id}")
    allowed, unnamed = await _property_names(backend, found.rows, selection.names, defs)
    record = record_values(model, found.rows[record_id], selection.names, defs, allowed)
    summaries, no_summary = await _summaries(backend, record, defs, with_context)
    problems = [unnamed, found.note, no_summary]
    return {
        "record": record,
        "metadata": _selection_metadata(selection, len(record), len(defs), problems),
        "related_summaries": summaries,
        "skipped_fields": found.failed or None,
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
    with_context = context_argument(context)
    groupby = groupby or []
    aggregates = aggregates or [COUNT]
    await check_query(
        backend, model, domain=conditions, order=order, groupby=groupby, aggregates=aggregates
    )
    closed = await closed_groupings(backend, model, groupby)
    limits = await owner_limits(backend, model, conditions, with_context)
    conditions = conditions + (limits.condition if limits else [])
    if limits and limits.check_found:
        closed += await _check_shows_no_content(backend, model, groupby, aggregates, order)
    groups = await read_groups(
        backend,
        model,
        conditions,
        groupby=groupby,
        aggregates=aggregates,
        order=order,
        offset=offset,
        limit=size + 1,  # one more than shown tells whether there are more
        with_context=with_context,
    )
    more = len(groups) > size
    shown = [
        {key: ids_only(value) if key in closed else value for key, value in group.items()}
        for group in groups[:size]
    ]
    withheld = withheld_note(closed) if shown != groups[:size] else None
    note = _joined([withheld, LEFT_OUT if limits else None])
    return {
        "groups": [plain(group, odoo_time) for group in shown],
        "model": model,
        "groupby": groupby,
        "aggregates": aggregates,
        "has_more": more,
        "next_hint": f"aggregate_records with offset={offset + size}, limit={size}"
        if more
        else None,
        # Not part of the recorded result, so only there when it is needed.
        **({"note": note} if note else {}),
    }


async def _check_shows_no_content(
    backend: Backend, model: str, groupby: list[str], aggregates: list[str], order: str | None
) -> list[str]:
    """For groups that may include rows of a closed model (see `owner_limits`):
    raise unless each group tells only how many there are, sums, averages and
    a few kinds of keys. Returns the keys that are links to owned models; their
    names, such as a folder's, were not looked at either."""
    links = []
    for spec in groupby:
        at, path = model, spec.partition(":")[0].split(".")
        for name in path[:-1]:
            relation = (await definitions(backend, at)).get(name, {}).get("relation")
            if not relation:  # a property
                raise _shows_content(model, spec)
            at = str(relation)
        definition = (await definitions(backend, at)).get(path[-1], {})
        if definition.get("type") not in _KEYS_WITHOUT_CONTENT:
            raise _shows_content(model, spec)
        if definition["type"] == "many2one" and not await is_open(
            backend, str(definition.get("relation"))
        ):
            links.append(spec)
    # The order of the groups tells about content as well.
    ordered = [term.split()[0] for term in (order or "").split(",") if term.strip()]
    for spec in [*aggregates, *(term for term in ordered if term not in groupby)]:
        if spec != COUNT and spec.partition(":")[2] not in _METHODS_WITHOUT_CONTENT:
            raise _shows_content(model, spec)
    return links


def _shows_content(model: str, spec: str) -> OdooRefused:
    return OdooRefused(
        f"{spec!r} could show content of {model} rows that this connection may not read. Possible "
        "here are the aggregates __count, count, count_distinct, sum and avg, and groups by date, "
        "boolean, selection or many2one fields. Use search_records for anything else"
    )


async def list_models(backend: Backend) -> dict[str, Any]:
    rows = await backend.models()
    listed = [(str(m.get("model")), str(m.get("name"))) for m in rows]
    operations = await _operations(backend, [model for model, _ in listed])
    unknown = sum(model not in operations for model, _ in listed)
    notes = [
        f"What may be done with {unknown} of the models is not known yet (operations is "
        "null). Call list_models again to complete it."
        if unknown
        else None,
        "This Odoo login may not read Odoo's list of models. So their names could not be read, "
        "and some may not be installed."
        if any(m.get("unconfirmed") for m in rows)
        else None,
        "No model that this Odoo has is open. Which ones are, is set under the areas of the Odoo "
        "login in oc8."
        if backend.guards_related and not rows
        else None,
        backend.models_note(),
    ]
    return {
        "models": [
            {"model": model, "name": name, "operations": operations.get(model)}
            for model, name in listed
        ],
        "yolo_mode": None,
        "total": len(listed),
        "total_available": len(listed),
        "note": _joined(notes),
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
    fixed: set[str] = set()
    emptied: dict[str, str] = {}
    if "readonly" in asked:
        fixed = await not_writable(backend, model, names)
        settable = [n for n in names if n not in fixed and not defs[n].get("readonly")]
        emptied = await only_emptied(backend, model, settable)
    for name in names:
        known = {k: v for k, v in described.get(name, {}).items() if k in asked}
        row = {"name": name, **dict.fromkeys(_SHOWN_ATTRIBUTES), **plain(known)}
        if name in fixed:
            row["readonly"] = True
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
    # All closed ones when all fields are asked for, else those that are named.
    closed = [n for n in closed_fields(defs) if everything or n in unknown]
    secret = sorted(n for n in secret_fields(defs) if everything or n in unknown)
    unknown = [name for name in unknown if name not in closed and name not in secret]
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
        f"Not shown, because they hold data of models that are not open: {', '.join(closed)}. "
        "Which models are open, is set under the areas of the Odoo login in oc8."
        if closed
        else None,
        "Not shown, because they may hold a password or key and are never read on a direct "
        f"connection: {', '.join(secret)}."
        if secret
        else None,
        "Can be emptied but not set, because Odoo logs the meeting on the linked record, and that "
        "may not be changed: "
        + ", ".join(f"{name} ('{linked}')" for name, linked in emptied.items())
        + ". What may be, is set under the areas of the Odoo login in oc8."
        if emptied
        else None,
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


@dataclass(frozen=True, slots=True)
class _Found:
    rows: Rows
    #: Fields Odoo refused, and fields nobody asked for one by one.
    failed: list[str] = field(default_factory=list)
    untried: list[str] = field(default_factory=list)
    reason: str = ""

    @property
    def note(self) -> str | None:
        """Why the records do not have all the fields they should."""
        if not self.failed and not self.untried:
            return None
        parts = []
        if self.failed:
            parts.append(f"{len(self.failed)} field(s) could not be read (see skipped_fields).")
        if self.untried:
            parts.append(
                f"{len(self.untried)} field(s) were not tried one by one, because that would take "
                f"too many requests: {', '.join(self.untried)}. Name the ones you need in the "
                "'fields' parameter."
            )
        return " ".join([*parts, f"Reason: {self.reason}"])


_Attempt = Callable[[list[str]], Awaitable["Rows | OdooRefused"]]


async def _read(
    backend: Backend,
    model: str,
    ids: list[int],
    selection: Selection,
    defs: Definitions,
    with_context: dict[str, Any],
) -> _Found:
    """The rows by id. A record that does not exist (any more) is left out.

    A field Odoo cannot compute for this login fails the whole `read`. When
    the caller did not name the fields, the others are still worth having.
    """
    if any(defs[name].get("type") == "binary" for name in selection.names):
        # Files are given as an address, so their size will do.
        context = {**with_context.get("context", {}), "bin_size": True}
        with_context = {"context": context}

    async def attempt(names: list[str]) -> Rows | OdooRefused:
        """The refusal is returned when it may be about these fields only."""
        try:
            return rows_by_id(await _ask(backend, model, "read", [ids, names], with_context))
        except (OdooAnswerTooLarge, OdooLoginRefused):
            raise
        except OdooRefused as exc:
            return exc

    everything = await attempt(selection.names)
    if not isinstance(everything, OdooRefused):
        return _Found(everything)
    if selection.method == "explicit" or isinstance(await attempt(["id"]), OdooRefused):
        raise everything
    found = await _read_in_parts(attempt, selection.names, str(everything))
    # A record deleted meanwhile looks like one whose last fields all failed.
    left = await attempt(["id"])
    if isinstance(left, OdooRefused):
        raise left
    if left and len(found.failed) + len(found.untried) >= len(selection.names) - 1:
        raise everything
    return replace(found, rows={i: row for i, row in found.rows.items() if i in left})


async def _property_names(
    backend: Backend, rows: Rows, names: list[str], defs: Definitions
) -> tuple[frozenset[str], str | None]:
    """The models whose names properties may show, and a note on the rest."""
    places = [name for name in names if defs[name].get("type") in PROPERTY_TYPES]
    values = {name: [row[name] for row in rows.values() if row.get(name)] for name in places}
    allowed = await open_models(backend, [value for found in values.values() for value in found])
    cut = [
        name
        for name, found in values.items()
        if any(without_names(value, allowed) != value for value in found)
    ]
    return allowed, withheld_note(cut)


async def _read_in_parts(attempt: _Attempt, names: list[str], reason: str) -> _Found:
    """Halve the list until the fields that fail stand alone, or the requests
    are used up. Only records that every part had are returned."""
    parts_read: list[Rows] = []
    failed: dict[str, str] = {}
    untried: set[str] = set()
    left = MAX_SPLIT_READS
    parts = _halves([name for name in names if name != "id"])
    while parts:
        now, later = parts[:left], parts[left:]
        left -= len(now)
        untried.update(name for part in later for name in part)
        parts = []
        for part, answer in zip(now, await together(attempt(part) for part in now), strict=True):
            if not isinstance(answer, OdooRefused):
                parts_read.append(answer)
            elif len(part) > 1:
                parts += _halves(part)
            else:
                failed[part[0]] = str(answer)
    complete = set.intersection(*(set(rows) for rows in parts_read)) if parts_read else set()
    return _Found(
        {i: {k: v for rows in parts_read for k, v in rows[i].items()} for i in complete},
        [name for name in names if name in failed],
        [name for name in names if name in untried],
        next(iter(failed.values()), reason),
    )


def _halves(names: list[str]) -> list[list[str]]:
    middle = (len(names) + 1) // 2
    return [half for half in (names[:middle], names[middle:]) if half]


async def _summaries(
    backend: Backend, record: Mapping[str, Any], defs: Definitions, with_context: dict[str, Any]
) -> tuple[dict[str, list[dict[str, Any]]] | None, str | None]:
    """The names behind short lists of linked records, and a note when some
    could not be fetched. They are an extra: the ids are in the record, so no
    failure here may cost the caller the record. A closed model needs no note.
    """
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

    async def names(model: str, ids: list[int]) -> Rows:
        try:
            await backend.check_access(model, "read")
        except OdooError as exc:
            if not isinstance(exc, OdooRefused) or isinstance(exc, OdooLoginRefused):
                failed.add(model)
            return {}
        try:
            if not (ids := await open_rows(backend, model, ids)):
                return {}
            return rows_by_id(
                await _ask(backend, model, "read", [ids, ["display_name"]], with_context)
            )
        except OdooError:
            failed.add(model)
            return {}

    failed: set[str] = set()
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
    unnamed = [name for name, (model, _) in linked.items() if model in failed]
    note = None
    if unnamed:
        note = (
            f"The names behind {', '.join(unnamed)} could not be fetched just now; the ids are "
            "complete."
        )
    return {name: summary for name, summary in summaries.items() if summary} or None, note


async def _own_record(backend: Backend, model: str, ids: list[int], names: list[str]) -> Rows:
    """Nothing where the model is not open: the context is still useful."""
    try:
        await backend.check_access(model, "read")
        return rows_by_id(await _ask(backend, model, "read", [ids, names], {}))
    except OdooLoginRefused:
        raise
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
            except OdooLoginRefused:
                raise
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


def _ids(answer: Any) -> list[int]:
    if not isinstance(answer, list) or not all(isinstance(i, int) for i in answer):
        raise unexpected_answer()
    return answer


def _joined(notes: Iterable[str | None]) -> str | None:
    return " ".join(note for note in notes if note) or None


def _selection_metadata(
    selection: Selection, returned: int, available: int, problems: Iterable[str | None]
) -> dict[str, Any] | None:
    """How the fields were chosen, when the caller may be missing some."""
    notes = [selection.withheld_note, *problems]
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

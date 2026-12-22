"""Whose the rows of an owned model are, and whether that owner is open.

A search gets a condition, so that rows of closed models are neither shown nor
counted. A row named by its id is looked at first, and refused. What an owned
model is, and which there are, is in `owned`.
"""

from __future__ import annotations

import time
from collections.abc import Collection, Iterable, Mapping
from typing import Any
from weakref import WeakKeyDictionary

from mcp_bridge.arguments import is_record_id
from mcp_bridge.errors import OdooAccessDenied, OdooError, OdooLoginRefused, OdooRefused
from mcp_bridge.fields import (
    Rows,
    definitions,
    readable_fields,
    rows_by_id,
    unexpected_answer,
)
from mcp_bridge.groups import COUNT, read_groups
from mcp_bridge.module_backend import Backend, Operation
from mcp_bridge.owned import ATTACHMENT, ONLY_POINTS, OWNED, Owned, looks_owned
from mcp_bridge.properties import is_known_form, is_link, linked_model
from mcp_bridge.tasks import together

IR_MODEL = "ir.model"
#: So many different owners at most in what one query finds.
MAX_OWNERS = 500
#: How long the owners of all messages are remembered, where Odoo cannot tell
#: them for one query. A new one stays hidden until then.
OWNERS_SECONDS = 300.0
#: An attachment that holds the content of a field names it here.
_FIELD = "res_field"
_NEW = 0

_now = time.monotonic
_all_owners: WeakKeyDictionary[Backend, dict[str, tuple[float, frozenset[str]]]] = (
    WeakKeyDictionary()
)


async def owned_by(backend: Backend, model: str) -> Owned | None:
    """How rows of `model` name their owner; None if they have none. Check
    access to the model first."""
    if model in OWNED:
        return OWNED[model]
    if model in ONLY_POINTS:
        return None
    return looks_owned(await definitions(backend, model))


# ---- searching ---------------------------------------------------------------


async def owner_condition(
    backend: Backend, model: str, domain: list[Any], with_context: Mapping[str, Any]
) -> list[Any]:
    """What to add to `domain`, a query on `model`: only rows without an
    owner, or with one that may be read. It is a complete domain, so appending
    it joins with "and".

    Which owners occur is asked first, by grouping what the query finds: to
    check every enabled model would take a request for each. An owner that is
    not in that list is not in the condition either.

    Left out as well: contents of fields, which `get_record` checks one by
    one, and rows that belong to a row of another owned model (a file attached
    to a message), because a domain cannot tell whose that one is."""
    owned = await owned_by(backend, model)
    if owned is None:
        return []
    known = await _known_owner_fields(backend, model, owned)
    condition: list[Any] = [[_FIELD, "=", False]] if _FIELD in known else []
    names, or_no_link = [name for name, _ in owned.owners], list[Any]()
    if not names:
        link = str(owned.link)
        if not await _is_readable(backend, owned.behind):
            return [*condition, [link, "=", False]]
        names = [f"{link}.{name}" for name, _ in OWNED[owned.behind].owners]
        or_no_link = ["|", [link, "=", False]]
        if owned.behind == ATTACHMENT:
            condition += [*or_no_link, [f"{link}.{_FIELD}", "=", False]]
    occurring = await _occurring(
        backend, model, owned, domain + condition, names, dict(with_context)
    )
    candidates = sorted(
        name for name in occurring if name not in OWNED or (owned.stands_alone and name == model)
    )
    answers = await together(_is_readable(backend, name) for name in candidates)
    readable = [name for name, answer in zip(candidates, answers, strict=True) if answer]
    for name in names:
        condition += [*or_no_link, "|", [name, "=", False], [name, "in", readable]]
    return condition


async def _occurring(
    backend: Backend,
    model: str,
    owned: Owned,
    domain: list[Any],
    names: list[str],
    with_context: dict[str, Any],
) -> frozenset[str]:
    try:
        return await _grouped(backend, model, domain, names, with_context)
    except OdooLoginRefused:
        raise
    except OdooRefused:
        if owned.owners:
            raise
    # Before Odoo 19 there is no grouping through a link.
    remembered = _all_owners.setdefault(backend, {})
    expires, found = remembered.get(owned.behind, (0.0, frozenset[str]()))
    if expires <= _now():
        asked = _now()
        names = [name for name, _ in OWNED[owned.behind].owners]
        found = await _grouped(backend, owned.behind, [], names, {})
        remembered[owned.behind] = (asked + OWNERS_SECONDS, found)
    return found


async def _grouped(
    backend: Backend,
    model: str,
    domain: list[Any],
    names: list[str],
    with_context: dict[str, Any],
) -> frozenset[str]:
    groups = await read_groups(
        backend,
        model,
        domain,
        groupby=names,
        aggregates=[COUNT],
        order=None,
        offset=0,
        limit=MAX_OWNERS + 1,
        with_context=with_context,
    )
    if len(groups) > MAX_OWNERS:
        raise OdooRefused(
            f"This finds rows of {model} that belong to too many different models to check. "
            "Narrow the domain"
        )
    found = [group.get(name) for group in groups for name in names]
    if not all(owner is False or isinstance(owner, str) for owner in found):
        raise unexpected_answer()
    return frozenset(owner for owner in found if owner)


async def visible_rows(backend: Backend, model: str, ids: list[int]) -> list[int]:
    """Those of `ids` that a search would show, archived ones included."""
    domain, context = [["id", "in", ids]], {"context": {"active_test": False}}
    condition = await owner_condition(backend, model, domain, context)
    if not condition:
        return ids
    found = await backend.call(model, "search", [domain + condition], context, write=False)
    if not isinstance(found, list):
        raise unexpected_answer()
    return [i for i in ids if i in found]


# ---- rows named by their id --------------------------------------------------


async def check_rows(
    backend: Backend, model: str, ids: Iterable[int], operation: Operation = "read"
) -> set[int]:
    """Raise unless `operation` is allowed on the owner of each row. Returns
    the rows that exist; for a model whose rows have no owner, nothing.

    To change or delete such a row is to change the record it belongs to, so
    that takes "write", as in Odoo itself."""
    return await _check(backend, {model: list(ids)}, {}, operation)


async def check_changes(
    backend: Backend,
    rows: Mapping[str, Collection[int]],
    given: Mapping[str, Collection[tuple[Collection[int], Mapping[str, Any]]]],
) -> None:
    """`check_rows` for all rows a call changes, by model, and for the owners
    they get. `given` has what `given_owner` found, with the rows it is for;
    none for a new row. An update can name half an owner, only the id for
    example, so it is put together with what the row has now."""
    await _check(backend, rows, given, "write")


async def _check(
    backend: Backend,
    rows: Mapping[str, Collection[int]],
    given: Mapping[str, Collection[tuple[Collection[int], Mapping[str, Any]]]],
    operation: Operation,
) -> set[int]:
    existing: set[int] | None = None
    seen: dict[str, set[int]] = {}
    changes = {model: list(changes) for model, changes in given.items()}
    todo = [(model, set(rows.get(model, ()))) for model in {**rows, **given}]
    while todo:
        model, wanted = todo.pop()
        new = changes.pop(model, [])
        ids = wanted | {i for changed, _ in new for i in changed}
        ids -= seen.setdefault(model, set()) if not new else set()
        if not ids and not new:
            continue
        await backend.check_access(model, "read")
        owned = await owned_by(backend, model)
        if owned is None:
            continue
        seen.setdefault(model, set()).update(ids)
        now = await _owner_rows(backend, model, owned, sorted(ids)) if ids else {}
        existing = set(now) if existing is None else existing
        todo += await _check_owners(backend, model, owned, now, operation)
        for changed, values in new:
            then = (
                {i: {**now[i], **values} for i in changed if i in now}
                if changed
                else {_NEW: dict(values)}
            )
            todo += await _check_owners(backend, model, owned, then, operation)
    return existing or set()


async def _owner_rows(backend: Backend, model: str, owned: Owned, ids: list[int]) -> Rows:
    names = await _known_owner_fields(backend, model, owned)
    rows = rows_by_id(await backend.call(model, "read", [ids, names], {}, write=False))
    if not all(row.keys() >= set(names) for row in rows.values()):
        raise unexpected_answer()
    return rows


async def _check_owners(
    backend: Backend,
    model: str,
    owned: Owned,
    rows: Mapping[int, Mapping[str, Any]],
    operation: Operation,
) -> list[tuple[str, set[int]]]:
    """Returns the rows of owned models that these belong to in turn."""
    behind: dict[str, set[int]] = {}
    checked: set[tuple[str, Any]] = set()
    for row_id, row in rows.items():
        # A row that names its owner itself needs no look behind the link,
        # unless the link is only now being set.
        if owned.link and (linked := _id_of(row.get(owned.link))):
            behind.setdefault(owned.behind, set()).add(linked)
        for name, id_name in owned.owners:
            owner, record_id = row.get(name), _id_of(row.get(id_name))
            if not owner or (owned.stands_alone and (owner, record_id) == (model, row_id)):
                continue
            hidden_in = row.get(_FIELD)
            if (owner, hidden_in) not in checked:
                checked.add((owner, hidden_in))
                what = f"{_called(model, row_id)} belongs to"
                await check_owner(backend, str(owner), what, operation)
                # The content of a field, which this login may not be allowed to see.
                if hidden_in and hidden_in not in await readable_fields(backend, str(owner)):
                    raise OdooAccessDenied(
                        f"Access denied: {what} a field of '{owner}' that this user cannot see"
                    )
            if owner in OWNED and record_id:
                behind.setdefault(str(owner), set()).add(record_id)
    return list(behind.items())


async def check_owner(
    backend: Backend, model: str, what: str, operation: Operation = "read"
) -> None:
    if not await _is_readable(backend, model):
        raise OdooAccessDenied(f"Access denied: {what} '{model}', which is not accessible via MCP")
    if operation != "read" and not await _is_allowed(backend, model, operation):
        raise OdooAccessDenied(
            f"Access denied: {what} '{model}', whose records may not be changed via MCP"
        )


# ---- owners given by the caller ----------------------------------------------


async def given_owner(
    backend: Backend, model: str, owned: Owned, values: Mapping[str, Any], where: str
) -> dict[str, Any]:
    """The fields of `values` that say whose a row is. Raises if they name an
    owner whose records may not be changed."""
    names = [name for pair in owned.owners for name in pair]
    names += [owned.link] if owned.link else []
    given = {name: values[name] or False for name in [*names, _FIELD] if name in values}
    what = f"{where} would {'attach a file to' if model == ATTACHMENT else 'belong to'}"
    for name, _ in owned.owners:
        owner = given.get(name, False)
        if owner is False:
            continue
        if not isinstance(owner, str):
            raise OdooRefused(
                f"Invalid value for {where}.{name}: it takes the name of a model, "
                f"got {repr(owner)[:100]}"
            )
        await check_owner(backend, owner, what, "write")
    for link, name in owned.named_by.items():
        if model_id := _id_of(values.get(link)):
            owner = await _model_with_id(backend, model, link, name, model_id, where)
            await check_owner(backend, owner, what, "write")
            given[name] = owner
    return given


async def _model_with_id(
    backend: Backend, model: str, link: str, name: str, model_id: int, where: str
) -> str:
    """The name behind an id of `ir.model`. Where that is closed, a row that
    has the same link tells it: from there the caller has the id as well."""
    if await _is_readable(backend, IR_MODEL):
        query: list[Any] = [[model_id], ["model"]]
        rows = rows_by_id(await backend.call(IR_MODEL, "read", query, {}, write=False))
        found = rows.get(model_id, {}).get("model")
    else:
        await backend.check_access(model, "read")
        more = {"limit": 1, "context": {"active_test": False}}
        ids = await backend.call(model, "search", [[[link, "=", model_id]]], more, write=False)
        query = [ids, [name]]
        answer = await backend.call(model, "read", query, {}, write=False) if ids else []
        found = next((row.get(name) for row in rows_by_id(answer).values()), None)
    if not isinstance(found, str) or not found:
        raise OdooRefused(
            f"Invalid value for {where}.{link}: it cannot be told which model {model_id} is. "
            f"Look it up in {IR_MODEL}, which has to be enabled for that"
        )
    return found


# ---- names in properties -----------------------------------------------------


async def is_open(backend: Backend, model: str) -> bool:
    """Whether the names of its records may be shown. Not when that cannot be
    found out, nor for an owned model: whose the row is was not looked at."""
    try:
        await backend.check_access(model, "read")
        return await owned_by(backend, model) is None
    except OdooError:
        return False


async def open_models(backend: Backend, values: Iterable[Any]) -> frozenset[str]:
    """Which of the models that these property values link to are open. Asks
    nothing when there is no link."""
    models = {
        linked_model(entry)
        for value in values
        if is_known_form(value)
        for entry in value
        if is_link(entry) and (entry.get("value") or entry.get("default"))
    } - {""}
    asked = sorted(models)
    answers = await together(is_open(backend, model) for model in asked)
    return frozenset(model for model, answer in zip(asked, answers, strict=True) if answer)


# ---- helpers -----------------------------------------------------------------


async def _known_owner_fields(backend: Backend, model: str, owned: Owned) -> list[str]:
    """The fields that say whose a row is. Raises when this login cannot see
    one that is needed."""
    known = await definitions(backend, model)
    needed = [name for name, _ in owned.owners] or [str(owned.link)]
    needed += [_FIELD] if model == ATTACHMENT else []
    if missing := [name for name in needed if name not in known]:
        raise OdooAccessDenied(
            f"Access denied: rows of '{model}' belong to records of other models, and without "
            f"its field {missing[0]} it cannot be told to which"
        )
    names = [*needed, *(id_name for _, id_name in owned.owners), _FIELD]
    return [name for name in dict.fromkeys(names) if name in known]


async def _is_readable(backend: Backend, model: str) -> bool:
    return await _is_allowed(backend, model, "read")


async def _is_allowed(backend: Backend, model: str, operation: Operation) -> bool:
    try:
        await backend.check_access(model, operation)
    except OdooLoginRefused:
        raise
    except OdooRefused:
        return False
    return True


def _id_of(link: Any) -> int:
    if isinstance(link, list | tuple) and link:
        link = link[0]
    return link if is_record_id(link) else 0


def _called(model: str, row_id: int) -> str:
    kind = "attachment" if model == ATTACHMENT else f"{model} record"
    return f"{kind} {row_id}" if row_id != _NEW else f"a new {kind}"


__all__ = [
    "check_changes",
    "check_owner",
    "check_rows",
    "given_owner",
    "is_open",
    "open_models",
    "owned_by",
    "owner_condition",
    "visible_rows",
]

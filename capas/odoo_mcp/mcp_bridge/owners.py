"""Whose the rows of `owned.OWNED` are, and whether that owner is open.

A search gets a condition, so that rows of closed models are neither shown nor
counted. A row named by its id is looked at first, and refused.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Any

from mcp_bridge.arguments import is_record_id
from mcp_bridge.errors import OdooAccessDenied, OdooLoginRefused, OdooRefused
from mcp_bridge.fields import definitions, readable_fields, rows_by_id, unexpected_answer
from mcp_bridge.module_backend import Backend, Operation
from mcp_bridge.owned import ATTACHMENT, MESSAGE, OWNED, Owned

IR_MODEL = "ir.model"


async def owner_condition(backend: Backend, model: str) -> list[Any]:
    """What to add to a domain on `model`: only rows without an owner, or with
    an enabled one. It is a complete domain, so appending it joins with "and".

    Rows that belong to a row of another such table (a file attached to a
    message) are left out: a domain cannot tell whose that one is."""
    owned = OWNED.get(model)
    if owned is None:
        return []
    await _check_can_tell(backend, model, owned)
    enabled = sorted(await backend.enabled_models() - OWNED.keys())
    domain = [part for name, _ in owned.owners for part in _empty_or(name, enabled)]
    if not owned.owners and owned.message:
        link = owned.message
        if not await _is_readable(backend, MESSAGE):
            return [[link, "=", False]]
        domain += ["|", [link, "=", False], *_empty_or(f"{link}.model", enabled)]
    return domain


def _empty_or(name: str, enabled: list[str]) -> list[Any]:
    return ["|", [name, "=", False], [name, "in", enabled]]


async def visible_rows(backend: Backend, model: str, ids: list[int]) -> list[int]:
    """Those of `ids` that a search would show, archived ones included."""
    condition = await owner_condition(backend, model)
    if not condition:
        return ids
    query = [[["id", "in", ids], *condition]]
    found = await backend.call(
        model, "search", query, {"context": {"active_test": False}}, write=False
    )
    if not isinstance(found, list):
        raise unexpected_answer()
    return [i for i in ids if i in found]


async def check_rows(
    backend: Backend, model: str, ids: Iterable[int], operation: Operation = "read"
) -> set[int]:
    """Raise unless `operation` is allowed on the owner of each row. Returns
    the rows that exist; for a model whose rows have no owner, nothing.

    To change or delete such a row is to change the record it belongs to, so
    that takes "write", as in Odoo itself."""
    existing: set[int] | None = None
    seen: dict[str, set[int]] = {}
    todo: list[tuple[str, set[int]]] = [(model, set(ids))]
    while todo:
        at, wanted = todo.pop()
        owned = OWNED.get(at)
        wanted = wanted - seen.setdefault(at, set())
        if owned is None or not wanted:
            continue
        seen[at] |= wanted
        rows = await _owner_rows(backend, at, owned, sorted(wanted))
        existing = set(rows) if existing is None else existing
        todo += await _check_owners(backend, at, owned, rows, operation)
    return existing or set()


async def _owner_rows(
    backend: Backend, model: str, owned: Owned, ids: list[int]
) -> dict[int, dict[str, Any]]:
    await backend.check_access(model, "read")
    await _check_can_tell(backend, model, owned)
    known = await definitions(backend, model)
    names = [name for pair in owned.owners for name in pair]
    names += [owned.message] if owned.message and not owned.owners else []
    names += ["res_field"] if model == ATTACHMENT else []
    names = [name for name in names if name in known]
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
    """Returns the rows of such models that these belong to in turn."""
    behind: list[tuple[str, set[int]]] = []
    checked: set[tuple[str, Any]] = set()
    for row_id, row in rows.items():
        if not owned.owners and (message := _id_of(row[str(owned.message)])):
            behind.append((MESSAGE, {message}))
        for name, id_name in owned.owners:
            if not (owner := row[name]):
                continue
            hidden_in = row.get("res_field") if model == ATTACHMENT else None
            if (owner, hidden_in) not in checked:
                checked.add((owner, hidden_in))
                what = f"{_called(model)} {row_id} belongs to"
                await check_owner(backend, str(owner), what, operation)
                # The content of a field, which this login may not be allowed to see.
                if hidden_in and hidden_in not in await readable_fields(backend, str(owner)):
                    raise OdooAccessDenied(
                        f"Access denied: {_called(model)} {row_id} belongs to a field of "
                        f"'{owner}' that this user cannot see"
                    )
            if owner in OWNED and (record_id := _id_of(row.get(id_name))):
                behind.append((str(owner), {record_id}))
    merged: dict[str, set[int]] = {}
    for at, ids in behind:
        merged.setdefault(at, set()).update(ids)
    return list(merged.items())


async def check_owner(
    backend: Backend, model: str, what: str, operation: Operation = "read"
) -> None:
    try:
        await backend.check_access(model, "read")
    except OdooLoginRefused:
        raise
    except OdooRefused:
        raise OdooAccessDenied(
            f"Access denied: {what} '{model}', which is not accessible via MCP"
        ) from None
    if operation == "read":
        return
    try:
        await backend.check_access(model, operation)
    except OdooLoginRefused:
        raise
    except OdooRefused:
        raise OdooAccessDenied(
            f"Access denied: {what} '{model}', whose records may not be changed via MCP"
        ) from None


async def check_given_owner(
    backend: Backend, model: str, values: Mapping[str, Any], where: str
) -> list[tuple[str, int]]:
    """Raise if `values` give a row of `model` to an owner that may not be
    changed. Returns the rows of such models named as owners, for `check_rows`."""
    owned = OWNED[model]
    rows: list[tuple[str, int]] = []
    if owned.message and (message := _id_of(values.get(owned.message))):
        rows.append((MESSAGE, message))
    for link, name in owned.named_by.items():
        if model_id := _id_of(values.get(link)):
            owner = await _model_with_id(backend, model, link, name, model_id, where)
            await check_owner(backend, owner, f"{where} would belong to", "write")
    for name, id_name in owned.owners:
        given = values.get(name)
        if given is None or given is False or given == "":
            continue
        if not isinstance(given, str):
            raise OdooRefused(
                f"Invalid value for {where}.{name}: it takes the name of a model, "
                f"got {repr(given)[:100]}"
            )
        what = "attach a file to" if model == ATTACHMENT else "belong to"
        await check_owner(backend, given, f"{where} would {what}", "write")
        if given in OWNED and (record_id := _id_of(values.get(id_name))):
            rows.append((given, record_id))
    return rows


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
        context = {"limit": 1, "context": {"active_test": False}}
        ids = await backend.call(model, "search", [[[link, "=", model_id]]], context, write=False)
        query = [ids, [name]]
        answer = await backend.call(model, "read", query, {}, write=False) if ids else []
        found = next((row.get(name) for row in rows_by_id(answer).values()), None)
    if not isinstance(found, str) or not found:
        raise OdooRefused(
            f"Invalid value for {where}.{link}: it cannot be told which model {model_id} is. "
            f"Look it up in {IR_MODEL}, which has to be enabled for that"
        )
    return found


async def _check_can_tell(backend: Backend, model: str, owned: Owned) -> None:
    known = await definitions(backend, model)
    needed = [name for name, _ in owned.owners] or [str(owned.message)]
    if missing := [name for name in needed if name not in known]:
        raise OdooAccessDenied(
            f"Access denied: rows of '{model}' belong to records of other models, and without "
            f"its field {missing[0]} it cannot be told to which"
        )


async def _is_readable(backend: Backend, model: str) -> bool:
    try:
        await backend.check_access(model, "read")
    except OdooLoginRefused:
        raise
    except OdooRefused:
        return False
    return True


def _id_of(link: Any) -> int:
    if isinstance(link, list | tuple) and link:
        link = link[0]
    return link if is_record_id(link) else 0


def _called(model: str) -> str:
    return "attachment" if model == ATTACHMENT else f"{model} record"


__all__ = [
    "check_given_owner",
    "check_owner",
    "check_rows",
    "owner_condition",
    "visible_rows",
]

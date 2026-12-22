"""The values of a write, checked before anything is sent.

A value of a one2many or many2many field is a list of commands, and through
them one write can create, change and delete records of other models. The
module checks only the model the call is made on, so every linked model is
checked here, however deep the commands are nested.

Which commands delete is Odoo's rule. 2 always does. 3 takes a record out of
the list, 5 empties the list and 6 replaces it; in a many2many that removes
links only, but in a one2many the records taken out are deleted when they
cannot exist without their parent, as order lines cannot. `fields_get` does
not say whether that is so, hence all three need the right to delete.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any, NamedTuple

from mcp_bridge.arguments import is_record_id
from mcp_bridge.errors import OdooAccessDenied, OdooLoginRefused, OdooRefused
from mcp_bridge.fields import TO_MANY, definitions, require_fields
from mcp_bridge.module_backend import Backend, Operation

MAX_VALUE_DEPTH = 20

CREATE, UPDATE, DELETE, UNLINK, LINK, CLEAR, SET = range(7)


class _Command(NamedTuple):
    code: int
    values: Mapping[str, Any] | None = None


class _Need(NamedTuple):
    operations: tuple[Operation, ...]
    effect: str


_ALWAYS = {
    CREATE: _Need(("create",), "create"),
    UPDATE: _Need(("write",), "change"),
    DELETE: _Need(("unlink",), "delete"),
}
_CHANGE_OR_DELETE = _Need(("write", "unlink"), "change or delete")
#: The link of a one2many is a field of the linked record. A many2many keeps
#: its links in a table of their own, so these change no linked record there.
_IN_ONE2MANY = {
    UNLINK: _CHANGE_OR_DELETE,
    LINK: _Need(("write",), "change"),
    CLEAR: _CHANGE_OR_DELETE,
    SET: _CHANGE_OR_DELETE,
}


async def check_values(
    backend: Backend, model: str, values: Mapping[str, Any], where: str, *, new: bool
) -> None:
    """Raise unless Odoo can be given `values` for a record of `model`: every
    field exists, and what happens to linked records is allowed. Check access
    to `model` first. `where` is the place of `values` in the tool's
    arguments, `new` whether the record is only being created."""
    await _check(backend, model, values, where, new=new, depth=1)


async def _check(
    backend: Backend, model: str, values: Mapping[str, Any], where: str, *, new: bool, depth: int
) -> None:
    if depth > MAX_VALUE_DEPTH:
        raise OdooRefused(f"Invalid value: more than {MAX_VALUE_DEPTH} records inside each other")
    defs = await definitions(backend, model)
    require_fields(model, defs, values)
    for name, value in values.items():
        kind, place = defs[name].get("type"), f"{where}.{name}"
        relation = str(defs[name].get("relation") or "")
        if kind == "many2one":
            _check_link(value, relation, place)
        if kind not in TO_MANY:
            continue
        for command in _commands(value, relation, place, new=new):
            need = _ALWAYS.get(command.code)
            if need is None and kind == "one2many":
                need = _IN_ONE2MANY[command.code]
            if need is not None:
                await _check_allowed(backend, relation, need, place)
            if command.values is not None:
                is_new = command.code == CREATE
                await _check(backend, relation, command.values, place, new=is_new, depth=depth + 1)


async def _check_allowed(backend: Backend, model: str, need: _Need, place: str) -> None:
    for operation in need.operations:
        try:
            await backend.check_access(model, operation)
        except OdooLoginRefused:
            raise
        except OdooAccessDenied as exc:
            reason = str(exc).removeprefix("Access denied: ").removesuffix(".")
            hint = ""
            if need is _CHANGE_OR_DELETE and operation == "unlink":
                hint = f" To detach a record, set its own link field on {model} instead."
            raise OdooAccessDenied(
                f"Access denied: {place} would {need.effect} {model} records. {reason}.{hint}"
            ) from None


def _check_link(value: Any, relation: str, place: str) -> None:
    if value is None or value is False:
        return
    if isinstance(value, int) and value is not True:
        return  # whether the record exists is Odoo's to say
    if isinstance(value, list | tuple) and len(value) == 2 and is_record_id(value[0]):
        hint = f"Pass {value[0]}, not the [id, name] pair a read returns."
    else:
        hint = f"Find the id with search_records on {relation} first."
    raise OdooRefused(
        f"Invalid value for {place}: it links to {relation} and takes a record id or false, "
        f"got {_short(value)}. {hint}"
    )


def _commands(value: Any, relation: str, place: str, *, new: bool) -> list[_Command]:
    """The commands Odoo will read in `value`. A form not known here is
    refused: what it does could not be checked."""
    if value is None or value is False:
        # Empties the list, and a record that is being created has none yet.
        return [] if new else [_Command(CLEAR)]
    if isinstance(value, list | tuple):
        if value and all(map(is_record_id, value)):
            return [_Command(SET)]
        commands = [_command(item) for item in value]
        known = [command for command in commands if command is not None]
        if len(known) == len(commands):
            return known
    raise OdooRefused(
        f"Invalid value for {place}: it links to several {relation} records and takes a list of "
        "commands: [0, 0, {values}] creates a record, [1, id, {values}] changes one, [2, id] "
        "deletes one, [3, id] removes one from the list, [4, id] adds one, [5] empties the list "
        f"and [6, 0, [ids]] replaces it. Got {_short(value)}"
    )


def _command(item: Any) -> _Command | None:
    if not isinstance(item, list | tuple) or not 1 <= len(item) <= 3:
        return None
    code, target, extra = (*item, None, None)[:3]
    if type(code) is not int:  # Odoo reads true as 1 and 2.0 as 2
        return None
    if code == CREATE:
        return _Command(code, extra) if isinstance(extra, Mapping) else None
    if code == UPDATE:
        fits = is_record_id(target) and isinstance(extra, Mapping)
        return _Command(code, extra) if fits else None
    if code in (DELETE, UNLINK, LINK):
        return _Command(code) if is_record_id(target) else None
    if code == CLEAR:
        return _Command(code)
    if code == SET:
        fits = isinstance(extra, list | tuple) and all(map(is_record_id, extra))
        return _Command(code) if fits else None
    return None


def _short(value: Any) -> str:
    text = repr(value)
    return text if len(text) <= 100 else f"{text[:100]}…"

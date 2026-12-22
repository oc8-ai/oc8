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

Not checked: a delegated or related field writes to another record. `email`
of `res.users` is stored at the contact, most fields of `product.product` at
its template. Such a write is allowed when the model the call is made on is,
as it always was; the module is in charge there. A backend with an allow-list
of its own, as planned for the direct way, MUST check these models as well.
"""

from __future__ import annotations

from collections.abc import Collection, Iterable, Mapping
from typing import Any, NamedTuple

from mcp_bridge.arguments import is_record_id
from mcp_bridge.errors import OdooAccessDenied, OdooLoginRefused, OdooRefused
from mcp_bridge.fields import (
    BOOKKEEPING,
    TO_MANY,
    Definitions,
    definitions,
    property_definitions,
    require_fields,
    rows_by_id,
    writable_time,
)
from mcp_bridge.module_backend import Backend, Operation

ATTACHMENT = "ir.attachment"
MAX_VALUE_DEPTH = 20

CREATE, UPDATE, DELETE, UNLINK, LINK, CLEAR, SET = range(7)

#: Kept by Odoo itself; it drops them from a write without a word.
_ODOOS_OWN = BOOKKEEPING | {"id", "parent_path"}
#: Fields of a file that say whose it is, or let others open it.
_OWNER = frozenset({"res_model", "res_id", "res_field"})
_WHO_MAY_OPEN = _OWNER | {"public", "access_token"}
#: Properties that hold one simple value.
_SIMPLE_PROPERTIES = frozenset(
    {
        "boolean",
        "integer",
        "float",
        "monetary",
        "char",
        "text",
        "html",
        "date",
        "datetime",
        "selection",
        "signature",
    }
)


class Change(NamedTuple):
    """Values for one record or more. `where` is their place in the tool's
    arguments; without `ids` they are for a new record."""

    values: Mapping[str, Any]
    where: str
    ids: Collection[int] = ()


class _Command(NamedTuple):
    code: int
    ids: Collection[int] = ()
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


async def checked_values(
    backend: Backend, model: str, changes: Iterable[Change]
) -> list[dict[str, Any]]:
    """The values as Odoo takes them, once it is clear that it can be given
    them: every field exists and can be set, and what happens to linked
    records is allowed. Check access to `model` first."""
    check = _Check(backend)
    sendable = [await check.values(model, change, 1) for change in changes]
    await check_files(backend, check.files)
    return sendable


async def check_files(backend: Backend, ids: Iterable[int]) -> None:
    """Raise unless each file belongs to an open model. Who can read the
    record that links to a file can open it, wherever else it belongs."""
    wanted = list(dict.fromkeys(ids))
    if not wanted:
        return
    await backend.check_access(ATTACHMENT, "read")
    query = [wanted, ["res_model"]]
    rows = rows_by_id(await backend.call(ATTACHMENT, "read", query, {}, write=False))
    if missing := [i for i in wanted if i not in rows]:
        raise OdooRefused(f"Record(s) not found: {ATTACHMENT} with ID(s) {missing}")
    for file_id in wanted:
        if owner := rows[file_id].get("res_model"):
            await _check_owner(backend, str(owner), f"attachment {file_id} belongs to")


async def _check_owner(backend: Backend, model: str, what: str) -> None:
    try:
        await backend.check_access(model, "read")
    except OdooLoginRefused:
        raise
    except OdooRefused:
        raise OdooAccessDenied(
            f"Access denied: {what} '{model}', which is not accessible via MCP"
        ) from None


class _Check:
    """One walk through the values of a call. The files they link to are
    collected, to be looked up in one request."""

    def __init__(self, backend: Backend) -> None:
        self._backend = backend
        self.files: list[int] = []

    async def values(self, model: str, change: Change, depth: int) -> dict[str, Any]:
        if depth > MAX_VALUE_DEPTH:
            raise OdooRefused(
                f"Invalid value: more than {MAX_VALUE_DEPTH} records inside each other"
            )
        defs = await definitions(self._backend, model)
        require_fields(model, defs, change.values)
        for name in change.values:
            _check_can_be_set(model, name, defs)
        if model == ATTACHMENT:
            await self._file(change)
        return {
            name: await self._value(model, name, value, change, defs, depth)
            for name, value in change.values.items()
        }

    async def _value(
        self, model: str, name: str, value: Any, change: Change, defs: Definitions, depth: int
    ) -> Any:
        kind, place = defs[name].get("type"), f"{change.where}.{name}"
        relation = str(defs[name].get("relation") or "")
        if kind == "datetime":
            return writable_time(value)
        if kind == "many2one":
            _check_link(value, relation, place)
            self._linked(relation, [value] if value else [])
        elif kind == "reference" and isinstance(value, str):
            # "ir.attachment,5"
            linked, _, record_id = value.partition(",")
            if linked.strip() == ATTACHMENT:
                if not record_id.isascii() or not record_id.isdigit():
                    raise OdooRefused(
                        f"Invalid value for {place}: write it as '{ATTACHMENT},<record id>', got "
                        f"{_short(value)}"
                    )
                self.files.append(int(record_id))
        elif kind == "properties":
            await self._properties(model, name, value, place)
        elif kind in TO_MANY:
            # The list of a new record is empty, unless it is another record's
            # that exists already: that of the template of a new variant.
            is_empty = not change.ids and not defs[name].get("related")
            return await self._records(str(kind), relation, value, place, is_empty, depth)
        return value

    def _linked(self, relation: str, ids: Iterable[int]) -> None:
        if relation == ATTACHMENT:
            self.files += ids

    async def _records(
        self, kind: str, relation: str, value: Any, place: str, is_empty: bool, depth: int
    ) -> Any:
        if is_empty and (value is None or value is False):
            return value
        commands = _commands(value, relation, place)
        sendable = value
        for index, command in enumerate(commands):
            need = _ALWAYS.get(command.code)
            if need is None and kind == "one2many":
                need = _IN_ONE2MANY[command.code]
            if need is not None:
                await _check_allowed(self._backend, relation, need, place)
            if command.code in (LINK, SET):
                self._linked(relation, command.ids)
            if command.values is not None:
                inner = Change(command.values, place, command.ids)
                code, target, _ = value[index]
                if sendable is value:
                    sendable = list(value)
                values = await self.values(relation, inner, depth + 1)
                sendable[index] = [code, target, values]
        return sendable

    async def _file(self, change: Change) -> None:
        """Whose file it is decides who can open it, so neither a file may be
        taken from a closed model nor one be given to it."""
        owner = change.values.get("res_model")
        if owner is not None and owner is not False:
            if not isinstance(owner, str):
                raise OdooRefused(
                    f"Invalid value for {change.where}.res_model: it takes the name of a model, "
                    f"got {_short(owner)}"
                )
            if owner:
                await _check_owner(self._backend, owner, f"{change.where} would attach a file to")
        if not _WHO_MAY_OPEN.isdisjoint(change.values):
            self.files += change.ids

    async def _properties(self, model: str, field: str, value: Any, place: str) -> None:
        """Only `{name: value}`. In its other form, a list, Odoo also takes
        changes to the definition, which all records of the parent share."""
        if not isinstance(value, Mapping):
            raise OdooRefused(
                f"Invalid value for {place}: write properties as an object, "
                f'{{"<property name>": value}}. Got {_short(value)}'
            )
        known = await property_definitions(self._backend, model, field) if value else {}
        for name, item in value.items():
            if name not in known:
                raise OdooRefused(f"Invalid property {_short(name)} in {place}: it does not exist")
            await self._property(known[name], item, f"{place}.{name}")

    async def _property(self, definition: Mapping[str, Any], value: Any, place: str) -> None:
        kind = definition.get("type")
        if value is None or value is False:
            return
        if kind in ("many2one", "many2many"):
            ids = value if kind == "many2many" else [value]
            if not isinstance(ids, list | tuple) or not all(map(is_record_id, ids)):
                form = "a list of record ids" if kind == "many2many" else "a record id or false"
                raise OdooRefused(
                    f"Invalid value for {place}: it takes {form}, got {_short(value)}"
                )
            for relation in definition["relations"] if ids else []:
                await _check_owner(self._backend, relation, f"{place} would link to")
                self._linked(relation, ids)
            return
        is_list = isinstance(value, list | tuple)
        if kind == "tags" and is_list and all(isinstance(item, str) for item in value):
            return
        if kind not in _SIMPLE_PROPERTIES or not isinstance(value, str | int | float):
            raise OdooRefused(
                f"Invalid value for {place}: this does not fit a property of type "
                f"{_short(kind)}, got {_short(value)}"
            )


def _check_can_be_set(model: str, name: str, defs: Definitions) -> None:
    """Odoo ignores such a value and still reports success."""
    definition = defs[name]
    computed = bool(definition.get("readonly")) and definition.get("store") is False
    if definition.get("type") == "properties_definition":
        reason = "it defines properties for other records, which has to be done in Odoo"
    elif name in _ODOOS_OWN or computed:
        reason = "Odoo sets it itself"
    else:
        return
    raise OdooRefused(f"Field '{name}' on {model} cannot be set: {reason}. Leave it out")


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
    if is_record_id(value):
        return  # whether the record exists is Odoo's to say
    if isinstance(value, list | tuple) and len(value) == 2 and is_record_id(value[0]):
        hint = f"Pass {value[0]}, not the [id, name] pair a read returns."
    else:
        hint = f"Find the id with search_records on {relation} first."
    raise OdooRefused(
        f"Invalid value for {place}: it links to {relation} and takes a record id or false, "
        f"got {_short(value)}. {hint}"
    )


def _commands(value: Any, relation: str, place: str) -> list[_Command]:
    """The commands Odoo will read in `value`. A form not known here is
    refused: what it does could not be checked."""
    if value is None or value is False:
        return [_Command(CLEAR)]
    if isinstance(value, list | tuple):
        if value and all(map(is_record_id, value)):
            return [_Command(SET, value)]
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
        return _Command(code, (), extra) if isinstance(extra, Mapping) else None
    if code == UPDATE:
        fits = is_record_id(target) and isinstance(extra, Mapping)
        return _Command(code, (target,), extra) if fits else None
    if code in (DELETE, UNLINK, LINK):
        return _Command(code, (target,)) if is_record_id(target) else None
    if code == CLEAR:
        return _Command(code)
    if code == SET:
        fits = isinstance(extra, list | tuple) and all(map(is_record_id, extra))
        return _Command(code, extra) if fits else None
    return None


def _short(value: Any) -> str:
    text = repr(value)
    return text if len(text) <= 100 else f"{text[:100]}…"

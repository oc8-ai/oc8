"""Where the value of a related field is stored, and whether it may change there.

Odoo writes a related field to the record it comes from: `list_price` of a
variant to the template, `email` of a user to the contact. The module leaves
that to Odoo. On the direct way (`Backend.guards_related`) such a write needs
"write" on the model that has the value in the end, and on each on the way that
keeps a copy of it, as Odoo updates that too. The other models on the way are
only read, and a path that cannot be followed is refused.

Not checked: fields with their own save logic. The module that defines them can
change other records as well: `email_from` of a lead, for example, updates the
contact. From outside such a field looks like any other. The only ones known
here are those in `LOGGED_ON`.
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any

from mcp_bridge.backend import Backend
from mcp_bridge.errors import OdooAccessDenied, OdooLoginRefused, OdooRefused
from mcp_bridge.fields import RELATIONAL, Definitions, definitions, related_path
from mcp_bridge.owned import ATTACHMENT, LOGGED_ON
from mcp_bridge.owners import owned_by, pointed_by
from mcp_bridge.related import IR_MODEL, MAX_STEPS

_WHERE = "Which models are open, is set under the areas of the Odoo login in oc8."


async def check_stored(
    backend: Backend, model: str, name: str, defs: Definitions, value: Any, place: str
) -> None:
    """Raise unless `value` may be written to the field `name` of `model` as far
    as other models are concerned. `defs` are all fields of `model`. Only for a
    backend with `guards_related`."""
    at, field = model, name
    if defs[name].get("related"):
        at, field = await _origin(backend, model, name, defs, place)
        await _check_origin(backend, at, field, place)
    if value and (at, field) in LOGGED_ON:
        linked = str(defs[name].get("relation"))
        what = f"{place} would log the meeting on a record of '{linked}'"
        await _check_write(backend, linked, what)


async def check_inverse(
    backend: Backend, model: str, name: str, defs: Definitions, place: str
) -> None:
    """Raise unless the one2many `name` of `model` may take entries in or let
    them go: each gets its link written, which can be a related field too. A
    read-only one that is stored stays in the entry. Only for a backend with
    `guards_related`, and after the checks of the list itself."""
    relation, inverse = str(defs[name].get("relation")), defs[name].get("relation_field")
    if not inverse and defs[name].get("related"):
        # Odoo names the link only for the list this one comes from.
        at, field = await _origin(backend, model, name, defs, place)
        inverse = (await definitions(backend, at))[field].get("relation_field")
    await backend.check_access(relation, "read")
    entries = await definitions(backend, relation)
    if not isinstance(inverse, str) or inverse not in entries:
        raise OdooAccessDenied(
            f"Access denied: {place} would set a link on '{relation}' records that Odoo does not "
            f"show, so it cannot be told where that is stored. {_WHERE}"
        )
    link = entries[inverse]
    if link.get("related") and not (link.get("readonly") and link.get("store")):
        what = f"{place}: '{inverse}' of '{relation}'"
        await check_stored(backend, relation, inverse, entries, None, what)


async def only_emptied(backend: Backend, model: str, names: Iterable[str]) -> dict[str, str]:
    """The links among `names` that can be emptied but not set, because Odoo
    would log a meeting on a record that may not be changed, each with the model
    it leads to. `names` are writable ones; check access to `model` first."""
    if not backend.guards_related:
        return {}
    defs = await definitions(backend, model)
    found = {}
    for name in names:
        try:
            await check_stored(backend, model, name, defs, True, name)
        except OdooLoginRefused:
            raise
        except OdooRefused:
            found[name] = str(defs[name].get("relation"))
    return found


async def not_writable(backend: Backend, model: str, names: Iterable[str]) -> set[str]:
    """Those of `names` that do not look read-only in Odoo, but `check_stored`
    would refuse whatever the value. One that can at least be emptied is not
    among them, see `only_emptied`. Check access to `model` first."""
    if not backend.guards_related:
        return set()
    defs = await definitions(backend, model)
    found = set()
    for name in names:
        if name not in defs or defs[name].get("readonly"):
            continue
        try:
            await check_stored(backend, model, name, defs, None, name)
        except OdooLoginRefused:
            raise
        except OdooRefused:
            found.add(name)
    return found


def names_a_model(name: str, defs: Definitions) -> bool:
    """Whether the field shows the name of a model that a link to `ir.model`
    sets. Odoo changes no model through it."""
    path = related_path(defs[name])
    return (
        len(path) == 2 and path[1] == "model" and defs.get(path[0], {}).get("relation") == IR_MODEL
    )


async def _origin(
    backend: Backend, model: str, name: str, defs: Definitions, place: str
) -> tuple[str, str]:
    """The model and field that a related field has its value from in the end.
    Raises if a copy on the way there may not be changed."""
    at, path, is_start = model, [name], True
    for _ in range(MAX_STEPS):
        name, *rest = path
        if name not in defs:
            raise _cannot_be_told(place, f"'{at}' shows no field '{name}'")
        if not rest:
            if not defs[name].get("related"):
                return at, name
            if not is_start and defs[name].get("store") is not False:
                await _check_origin(backend, at, name, place)
            path = related_path(defs[name])
            continue
        relation = str(defs[name].get("relation") or "")
        if defs[name].get("type") not in RELATIONAL or not relation:
            raise _cannot_be_told(place, f"'{name}' of '{at}' links to no model")
        at, path, is_start = relation, rest, False
        if at == ATTACHMENT and len(path) == 1:
            return at, path[0]
        defs = await _definitions_at(backend, at, len(path) == 1, place)
    raise _cannot_be_told(place, "it leads through too many other fields")


async def _definitions_at(backend: Backend, at: str, is_last: bool, place: str) -> Definitions:
    """The fields of a model on the way. They are not looked at if it is closed."""
    try:
        await backend.check_access(at, "read")
    except OdooLoginRefused:
        raise
    except OdooRefused as exc:
        if is_last:
            raise _denied(f"{place} is stored in '{at}'", exc) from None
        raise _denied(f"{place} is stored in another record, found through '{at}'", exc) from None
    try:
        return await definitions(backend, at)
    except OdooLoginRefused:
        raise
    except OdooRefused:
        raise _cannot_be_told(place, f"Odoo does not show the fields of '{at}'") from None


async def _check_origin(backend: Backend, at: str, field: str, place: str) -> None:
    stored = f"{place} is stored in '{at}'"
    if at == ATTACHMENT:
        raise OdooAccessDenied(
            f"Access denied: {stored}, and a file is not changed through another record. Use "
            f"upload_attachment to add a file to a record. {_WHERE}"
        )
    await _check_write(backend, at, stored)
    points = await pointed_by(backend, at)
    pointing = {name for pair in points.owners for name in pair} if points else set()
    if points:
        pointing |= points.named_by.keys()
    if field in pointing or await owned_by(backend, at):
        raise OdooAccessDenied(
            f"Access denied: {stored}, whose rows can belong to records of closed models. From "
            f"here it cannot be told to which, so change the '{at}' record itself. {_WHERE}"
        )


async def _check_write(backend: Backend, model: str, what: str) -> None:
    try:
        await backend.check_access(model, "write")
    except OdooLoginRefused:
        raise
    except OdooRefused as exc:
        raise _denied(what, exc) from None


def _denied(what: str, exc: OdooRefused) -> OdooAccessDenied:
    return OdooAccessDenied(f"Access denied: {what}. {str(exc).removeprefix('Access denied: ')}")


def _cannot_be_told(place: str, why: str) -> OdooAccessDenied:
    return OdooAccessDenied(
        f"Access denied: {place} is stored in another record, and it cannot be told in which "
        f"model: {why}. {_WHERE}"
    )


__all__ = ["check_inverse", "check_stored", "names_a_model", "not_writable", "only_emptied"]

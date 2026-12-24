"""The fields of a model that may be read, without data of closed models.

A related field shows what stands in another record: `email` of `res.users` is
that of the contact, and Odoo reads it there without asking who may see it. The
module leaves that to Odoo. On the direct way (`Backend.guards_related`) such a
field is closed with the model it comes from, for reading as well as in a
filter, an order or a grouping.

A field that may hold a password or key is closed there as well, on every
model and whatever is open, and so is one that shows the value of such a field.

A computed field can show such data too, and Odoo does not tell which do. That
cannot be recognised here.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import NamedTuple

from mcp_bridge.backend import Backend
from mcp_bridge.errors import OdooLoginRefused, OdooRefused
from mcp_bridge.fields import (
    Definitions,
    OpenFields,
    definitions,
    is_password_like,
    related_path,
)
from mcp_bridge.owned import ONLY_POINTS, OWNED, OWNER_NAMES, holds_only_own_rows, looks_owned
from mcp_bridge.tasks import together

IR_MODEL = "ir.model"
#: So many models at most from a field to where its value stands.
MAX_STEPS = 10
#: Models whose `name` is what Odoo shows for a link to them. It gives that with
#: every link, so a field with just this name shows nothing more.
_SHOWN_BY_NAME = frozenset({"res.partner", "product.template"})


async def readable_fields(backend: Backend, model: str) -> Definitions:
    """`definitions` for a model that is only read, access check included."""
    await backend.check_access(model, "read")
    defs = await definitions(backend, model)
    if not backend.guards_related:
        return defs
    secret = {name for name in defs if is_password_like(name, defs[name])}
    closed = await _closed_fields(backend, model, defs, secret)
    shown = {n: d for n, d in defs.items() if n not in closed and n not in secret}
    return OpenFields(shown, closed, secret)


class _Step(NamedTuple):
    """The rest of a path that `field` takes its value from, seen from `at`."""

    field: str
    at: str
    path: list[str]
    #: The model and link it was followed from; empty at the start.
    before: str = ""
    link: str = ""


async def _closed_fields(
    backend: Backend, model: str, defs: Definitions, secret: set[str]
) -> dict[str, str]:
    """The fields that show data of a model that is not open, with that model;
    it is empty where the data cannot be followed to its origin. Those that
    show a field that may hold a password or key are added to `secret`."""
    closed: dict[str, str] = {}
    known: dict[str, Definitions | None] = {model: defs}
    steps = [_Step(name, model, [name]) for name in defs if _is_related(defs[name])]
    for _ in range(MAX_STEPS):
        steps = [s for s in steps if s.field not in closed and s.field not in secret]
        missing = [m for m in dict.fromkeys(step.at for step in steps) if m not in known]
        found = await together(_open_definitions(backend, m) for m in missing)
        known.update(zip(missing, found, strict=True))
        following: list[_Step] = []
        for step in steps:
            here = known[step.at]
            if here is None or _is_others(step, known):
                closed[step.field] = step.at
            elif step.path[0] not in here:
                closed[step.field] = ""
            elif is_password_like(step.path[0], here[step.path[0]]):
                secret.add(step.field)
            else:
                following += _next(step, here, closed)
        steps = following
        if not steps:
            return closed
    return closed | {step.field: "" for step in steps}


def _next(step: _Step, here: Definitions, closed: dict[str, str]) -> list[_Step]:
    """Where to look next: at the origin of the field the path names here, and
    in the model this field links to."""
    name, *rest = step.path
    following = []
    if _is_related(here[name]):
        following.append(_Step(step.field, step.at, related_path(here[name])))
    if rest:
        relation = here[name].get("relation")
        if not isinstance(relation, str) or not relation:
            closed[step.field] = ""
        elif not _is_shown_with_link(here[name], relation, rest):
            following.append(_Step(step.field, relation, rest, step.at, name))
    return following


def _is_related(definition: Mapping[str, object]) -> bool:
    return bool(definition.get("related"))


def _is_shown_with_link(definition: Mapping[str, object], relation: str, rest: list[str]) -> bool:
    if definition.get("type") != "many2one":
        return False
    return rest == ["display_name"] or (rest == ["name"] and relation in _SHOWN_BY_NAME)


async def _open_definitions(backend: Backend, model: str) -> Definitions | None:
    try:
        await backend.check_access(model, "read")
        return await definitions(backend, model)
    except OdooLoginRefused:
        raise
    except OdooRefused:
        return None


def _is_others(step: _Step, known: Mapping[str, Definitions | None]) -> bool:
    """Whether the path has come to a row of an owned model, such as a file,
    whose owner nobody looks at. For the row that says whose the first one is,
    `owners` does, and the activities of a record can only be its own."""
    here, before = known[step.at], known.get(step.before)
    if not step.link or here is None or before is None or step.at in ONLY_POINTS:
        return False
    owned = OWNED.get(step.at) or looks_owned(here)
    if owned is None and not _takes_owner_over(here):
        return False
    if owned and holds_only_own_rows(step.before, before[step.link], owned):
        return False
    own = OWNED.get(step.before) or looks_owned(before)
    return own is None or (own.link, own.behind) != (step.link, step.at)


def _takes_owner_over(defs: Definitions) -> bool:
    """The name of an owner that comes from another record, a setting about a
    model excepted. How far away does not matter here."""
    paths = [related_path(defs.get(name, {})) for name in OWNER_NAMES]
    return any(
        len(path) > 1 and defs.get(path[0], {}).get("relation") != IR_MODEL for path in paths
    )


__all__ = ["readable_fields"]

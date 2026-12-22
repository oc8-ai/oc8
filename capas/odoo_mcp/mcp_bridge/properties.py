"""The names Odoo puts into the values of `properties` fields.

A property can link to records of any model, and `read` returns it as id and
name, whether or not that model is open. Names are shown only for models known
to be open; in every other case, also for a form not known here, the ids stay
and the names go.
"""

from __future__ import annotations

from collections.abc import Collection, Iterable, Mapping
from typing import Any

from mcp_bridge.errors import OdooError
from mcp_bridge.module_backend import Backend
from mcp_bridge.owned import OWNED
from mcp_bridge.tasks import together

#: Field types that hold properties, or the definitions with their defaults.
PROPERTY_TYPES = frozenset({"properties", "properties_definition"})
#: Properties that link to nothing. Any other type counts as a link.
_PLAIN = frozenset(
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
        "tags",
        "separator",
        "signature",
    }
)
_NAMED_KEYS = ("value", "default")


def is_link(definition: Mapping[str, Any]) -> bool:
    kind = definition.get("type")
    return not isinstance(kind, str) or kind not in _PLAIN


def linked_model(definition: Mapping[str, Any]) -> str:
    """The model a link leads to; empty, which no model is, when unknown."""
    model = definition.get("comodel")
    return model if isinstance(model, str) else ""


async def is_open(backend: Backend, model: str) -> bool:
    """False as well when it cannot be found out, and for a model whose rows
    can belong to closed ones: which row it is was not looked at."""
    if model in OWNED:
        return False
    try:
        await backend.check_access(model, "read")
    except OdooError:
        return False
    return True


async def open_models(backend: Backend, values: Iterable[Any]) -> frozenset[str]:
    """Which of the models that these property values link to may be read.
    Asks nothing when there is no link."""
    models = {
        linked_model(entry)
        for value in values
        if _is_known_form(value)
        for entry in value
        if is_link(entry) and any(entry.get(key) for key in _NAMED_KEYS)
    } - {""}
    asked = sorted(models)
    answers = await together(is_open(backend, model) for model in asked)
    return frozenset(model for model, answer in zip(asked, answers, strict=True) if answer)


def without_names(value: Any, allowed: Collection[str]) -> Any:
    """The value of a properties field, with names from `allowed` models only."""
    if not _is_known_form(value):
        return ids_only(value)
    return [
        entry
        if not is_link(entry) or linked_model(entry) in allowed
        else entry | {key: ids_only(entry[key]) for key in _NAMED_KEYS if key in entry}
        for entry in value
    ]


def ids_only(value: Any) -> Any:
    """`[5, "Jane"]` becomes 5 and `[[5, "Jane"], [6, "Joe"]]` `[5, 6]`."""
    if value is None or (isinstance(value, int) and value is not True):
        return value
    if isinstance(value, Mapping):
        if "id" in value:
            return ids_only(value["id"])
        return {key: ids_only(item) for key, item in value.items()}
    if isinstance(value, list | tuple):
        is_pair = len(value) == 2 and _is_number(value[0]) and not _is_number(value[1])
        return value[0] if is_pair else [ids_only(item) for item in value]
    return False


def withheld_note(places: Collection[str]) -> str | None:
    if not places:
        return None
    return (
        f"The names of linked records in {', '.join(places)} were withheld, because their model "
        "is not open for reading; only the ids are given."
    )


def _is_number(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _is_known_form(value: Any) -> bool:
    return isinstance(value, list) and all(isinstance(entry, dict) for entry in value)

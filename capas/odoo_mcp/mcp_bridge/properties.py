"""The names Odoo puts into the values of `properties` fields.

A property can link to records of any model, and `read` returns it as id and
name, whether or not that model is open. Names are shown only for models known
to be open (see `owners.open_models`); in every other case, also for a form not
known here, the ids stay and the names go.
"""

from __future__ import annotations

from collections.abc import Collection, Mapping
from typing import Any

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


def without_names(value: Any, allowed: Collection[str]) -> Any:
    """The value of a properties field, with names from `allowed` models only."""
    if not is_known_form(value):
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
        "is not open for reading or can hold rows of other models; only the ids are given."
    )


def _is_number(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def is_known_form(value: Any) -> bool:
    return isinstance(value, list) and all(isinstance(entry, dict) for entry in value)

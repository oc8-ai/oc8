"""Per-row instruction template and result-column definitions (pure)."""

from __future__ import annotations

import math
import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date
from typing import Any

PLACEHOLDER = re.compile(r"\{\{\s*([^{}]+?)\s*\}\}")

RESULT_TYPES = ("string", "number", "boolean", "date", "choice")
#: A list of objects with scalar `item_fields`; only a flow's agent stage may
#: ask for one (`parse_result_columns(..., allow_list=True)`).
LIST_TYPE = "list"
MAX_RESULT_COLUMNS = 10
MAX_LIST_ITEMS = 200
MAX_CHOICE_OPTIONS = 20
_RESERVED = ("status", "error", "run")
#: Characters a text result may hold: a row's result is a table cell, not a
#: document, and a thousand rows must still export.
MAX_TEXT_RESULT = 32_000


def unknown_placeholders(template: str, columns: list[str]) -> list[str]:
    known = set(columns)
    out: list[str] = []
    for match in PLACEHOLDER.finditer(template):
        name = match.group(1).strip()
        if name not in known and name not in out:
            out.append(name)
    return out


def render(template: str, row: dict[str, str]) -> str:
    return PLACEHOLDER.sub(lambda m: row.get(m.group(1).strip(), ""), template)


@dataclass(frozen=True)
class ResultColumn:
    name: str
    description: str
    type: str = "string"
    options: tuple[str, ...] = ()
    #: The fields of each item of a `list` column (scalar columns only).
    item_fields: tuple[ResultColumn, ...] = ()


def column_json(col: ResultColumn) -> dict[str, Any]:
    """A result column as a run's context stores it (`column_from_json` reads it back)."""
    out: dict[str, Any] = {
        "name": col.name,
        "description": col.description,
        "type": col.type,
        "options": list(col.options),
    }
    if col.type == LIST_TYPE:
        out["item_fields"] = [column_json(f) for f in col.item_fields]
    return out


def column_from_json(raw: Any) -> ResultColumn | None:
    """A result column read back from a run's context; None if it is malformed."""
    if not isinstance(raw, Mapping):
        return None
    name, description, ctype, options = (
        raw.get("name"),
        raw.get("description", ""),
        raw.get("type", "string"),
        raw.get("options", []),
    )
    if not isinstance(name, str) or not name:
        return None
    if not isinstance(description, str) or not isinstance(ctype, str):
        return None
    if not isinstance(options, (list, tuple)) or not all(isinstance(o, str) for o in options):
        return None
    if ctype != LIST_TYPE:
        return ResultColumn(name, description, ctype, tuple(options))
    raw_items = raw.get("item_fields")
    if not isinstance(raw_items, (list, tuple)) or not raw_items:
        return None
    items = [column_from_json(f) for f in raw_items]
    if any(f is None or f.type == LIST_TYPE for f in items):
        return None
    return ResultColumn(name, description, ctype, (), tuple(f for f in items if f is not None))


class ResultColumnsInvalid(ValueError):
    pass


def parse_result_columns(
    raw: list[dict[str, Any]], *, source_columns: list[str], allow_list: bool = False
) -> list[ResultColumn]:
    """Result columns from their raw form. `allow_list` admits the `list`
    type; only a flow's agent stage passes it (a batch row's result is a table
    cell)."""
    if not 1 <= len(raw) <= MAX_RESULT_COLUMNS:
        raise ResultColumnsInvalid(f"Define between 1 and {MAX_RESULT_COLUMNS} result columns.")
    taken = {c.casefold() for c in source_columns} | set(_RESERVED)
    seen: set[str] = set()
    out: list[ResultColumn] = []
    for item in raw:
        name = str(item.get("name") or "").strip()
        if not name:
            raise ResultColumnsInvalid("Result column names must not be empty.")
        key = name.casefold()
        if key in seen:
            raise ResultColumnsInvalid(f'Result column "{name}" is defined more than once.')
        if key in taken:
            raise ResultColumnsInvalid(f'Result column name "{name}" is already in use.')
        seen.add(key)
        ctype = item.get("type") or "string"
        if ctype == LIST_TYPE:
            if not allow_list:
                raise ResultColumnsInvalid(
                    f'Result column "{name}" is a list; only a flow\'s agent stage may '
                    "return a list."
                )
            out.append(
                ResultColumn(
                    name,
                    str(item.get("description") or "").strip(),
                    ctype,
                    (),
                    _parse_item_fields(name, item.get("item_fields")),
                )
            )
            continue
        if ctype not in RESULT_TYPES:
            raise ResultColumnsInvalid(f'Result column "{name}" has an unknown type "{ctype}".')
        options = tuple(str(o).strip() for o in (item.get("options") or ()))
        if ctype == "choice":
            if not 1 <= len(options) <= MAX_CHOICE_OPTIONS or not all(options):
                raise ResultColumnsInvalid(
                    f'Result column "{name}" needs 1 to {MAX_CHOICE_OPTIONS} non-empty options.'
                )
        else:
            options = ()
        out.append(ResultColumn(name, str(item.get("description") or "").strip(), ctype, options))
    return out


def _parse_item_fields(name: str, raw: Any) -> tuple[ResultColumn, ...]:
    """A list column's item fields: scalar columns by the same rules, and
    names a flow path can address (no `.`, `{` or `}`)."""
    if not isinstance(raw, list) or not all(isinstance(f, Mapping) for f in raw):
        raise ResultColumnsInvalid(f'Result column "{name}" needs a list of item fields.')
    if any(f.get("type") == LIST_TYPE for f in raw):
        raise ResultColumnsInvalid(f'Result column "{name}": an item field cannot be a list.')
    try:
        fields = parse_result_columns(raw, source_columns=[])
    except ResultColumnsInvalid as exc:
        # The batch wording ("result columns") reads as item fields here.
        detail = (
            str(exc).replace("result columns", "item fields").replace("Result column", "Item field")
        )
        raise ResultColumnsInvalid(f'Result column "{name}": {detail}') from exc
    for field in fields:
        if any(ch in field.name for ch in ".{}"):
            raise ResultColumnsInvalid(
                f'Result column "{name}": item field "{field.name}" must not '
                "contain '.', '{' or '}'."
            )
    return tuple(fields)


def result_schema(columns: list[ResultColumn]) -> dict[str, Any]:
    props: dict[str, Any] = {}
    for col in columns:
        if col.type == LIST_TYPE:
            prop: dict[str, Any] = {
                "type": "array",
                "maxItems": MAX_LIST_ITEMS,
                "items": result_schema(list(col.item_fields)),
            }
        elif col.type == "date":
            prop = {"type": "string", "format": "date"}
        elif col.type == "choice":
            prop = {"type": "string", "enum": list(col.options)}
        else:
            prop = {"type": col.type}
        prop["description"] = col.description
        props[col.name] = prop
    return {
        "type": "object",
        "properties": props,
        "required": [c.name for c in columns],
        "additionalProperties": False,
    }


def _check(col: ResultColumn, value: Any) -> str | None:
    if col.type == "string":
        if not isinstance(value, str):
            return "must be a string"
        if len(value) > MAX_TEXT_RESULT:
            return f"must be at most {MAX_TEXT_RESULT:,} characters"
        return None
    if col.type == "number":
        if not isinstance(value, (int, float)) or isinstance(value, bool):
            return "must be a number"
        # NaN and infinity are not JSON: the result must store and export.
        return None if math.isfinite(value) else "must be a finite number"
    if col.type == "boolean":
        return None if isinstance(value, bool) else "must be true or false"
    if col.type == "date":
        try:
            date.fromisoformat(value)  # type: ignore[arg-type]
        except (TypeError, ValueError):
            return "must be an ISO date (YYYY-MM-DD)"
        return None
    if col.type == "choice":
        return None if value in col.options else f"must be one of: {', '.join(col.options)}"
    return "has an unknown type"


def _check_list(col: ResultColumn, value: Any) -> list[str]:
    """Problems with a list column's value, each naming its 1-based item."""
    if not isinstance(value, list):
        return [f'"{col.name}" must be a list']
    if len(value) > MAX_LIST_ITEMS:
        return [f'"{col.name}" must have at most {MAX_LIST_ITEMS} items']
    errors: list[str] = []
    for index, item in enumerate(value, start=1):
        if not isinstance(item, Mapping):
            errors.append(f'"{col.name}" item {index} must be an object')
            continue
        _, problems = _validate(list(col.item_fields), item, "is not an item field")
        errors.extend(f'"{col.name}" item {index}: {p}' for p in problems)
    return errors


def _validate(
    columns: list[ResultColumn], args: Mapping[str, Any], unknown: str
) -> tuple[dict[str, Any] | None, list[str]]:
    errors: list[str] = []
    known = {c.name for c in columns}
    for col in columns:
        if col.name not in args:
            errors.append(f'"{col.name}" is missing')
            continue
        if col.type == LIST_TYPE:
            errors.extend(_check_list(col, args[col.name]))
            continue
        problem = _check(col, args[col.name])
        if problem:
            errors.append(f'"{col.name}" {problem}')
    errors.extend(f'"{key}" {unknown}' for key in args if key not in known)
    if errors:
        return None, errors
    return {c.name: args[c.name] for c in columns}, []


def validate_result(
    columns: list[ResultColumn], args: Mapping[str, Any]
) -> tuple[dict[str, Any] | None, list[str]]:
    return _validate(columns, args, "is not a result column")

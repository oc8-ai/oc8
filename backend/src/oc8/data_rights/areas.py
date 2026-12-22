"""Which data areas a tool call touches.

Callers block a call when the person asking has no right to one of its areas, so
every doubt is `None` ("cannot tell"), never a guess. Which entity belongs to
which area is the tool pack's data (`ToolPackConnection.data_areas`), read live
off the manifest; core names no system.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any, Literal, get_args

if TYPE_CHECKING:
    from oc8 import models as m
    from oc8.capas.manifest import ToolPackConnection

Area = Literal["contacts", "sales", "accounting", "support", "projects", "all"]

#: One term of a field list, sort order, grouping or aggregate: "name",
#: "name desc nulls last", "date_order:month", "amount_total:sum". The first
#: group is the field. A dot, a quote, a bracket or `*` never matches.
_TERM = re.compile(
    r"\s*(\w+)(?::\w+)?(?:\s+(?:asc|desc))?(?:\s+nulls\s+(?:first|last))?\s*", re.IGNORECASE
)
#: Prefix operators that stand between the conditions of a filter.
_FILTER_OPERATORS = frozenset({"&", "|", "!"})
#: The only comparisons on a relation field, and then with ids or false/null: a
#: text makes the source system search the other record by name, and more.
_ID_OPERATORS = frozenset({"=", "!=", "in", "not in"})
#: Always usable: the record's own id, and the row count of an aggregate
#: (no field of any record).
_ALWAYS_LISTED = frozenset({"id", "__count"})


def _config(conn: m.McpConnection) -> dict[str, Any]:
    return conn.config if isinstance(conn.config, dict) else {}


def _manifest_connection(conn: m.McpConnection) -> ToolPackConnection | None:
    from oc8.capas.discovery import resolve_tool_pack_connection

    cfg = _config(conn)
    return resolve_tool_pack_connection(
        str(cfg.get("_plugin_name", "")), str(cfg.get("_connection_key", ""))
    )


def call_areas(
    conn: m.McpConnection, tool: str, arguments: Mapping[str, Any]
) -> frozenset[str] | None:
    """The areas a call of `tool` touches. Empty: it returns no records.
    None: cannot tell, which callers must block.

    A connection without a mapping is the single area `all`. One a capa made
    whose manifest no longer resolves is None: its mapping is unknown.
    """
    # Imported here: the manifest imports `Area` from this module, and the agent
    # package imports the manifest.
    from oc8.agent.tool_semantics import call_entity

    declared = _manifest_connection(conn)
    if declared is None:
        return None if _config(conn).get("_plugin_name") else frozenset({"all"})
    if tool in declared.metadata_tools:
        return frozenset()
    if not declared.data_areas:
        return frozenset({"all"})
    # A tool the pack does not classify may do anything with the entity it names.
    if tool not in declared.served_tools:
        return None
    entity = call_entity(tool, dict(arguments), _config(conn).get("focus_spec"))
    area = declared.data_areas.get(entity)
    if not area or not _arguments_are_covered(declared, entity, tool, arguments):
        return None
    return frozenset({area})


def unplaced_hint(conn: m.McpConnection, tool: str, arguments: Mapping[str, Any]) -> str | None:
    """Text for the model when `call_areas` refused a call that other fields
    could make: the entity and the fields it may use. Built from the manifest
    and the call's entity only, never from data, so it says nothing about what
    exists. None when the call is placed or the entity is not mapped."""
    from oc8.agent.tool_semantics import call_entity

    declared = _manifest_connection(conn)
    if declared is None or tool not in declared.served_tools:
        return None
    entity = call_entity(tool, dict(arguments), _config(conn).get("focus_spec"))
    if entity not in declared.data_areas or call_areas(conn, tool, arguments) is not None:
        return None
    fields = ", ".join(dict.fromkeys(["id", *declared.data_fields[entity]]))
    hint = (
        f"On {entity} only these fields can be used: {fields}. Use no other field, no "
        "`__all__`, no dotted paths or sub-queries, and only plain values "
        "(text, number, true, false or null) when writing."
    )
    if relations := declared.relation_fields.get(entity):
        hint += (
            f" {', '.join(relations)} point to other records: look the record up first and "
            "filter by its id (=, !=, in, not in), never by text, and do not sort by them."
        )
    if refused := declared.refused_arguments.get(tool):
        hint += f" Do not pass {', '.join(f'`{name}`' for name in refused)}."
    if argument := declared.field_list_arguments.get(tool):
        hint += f" Name the fields to read in `{argument}`."
    return hint


def _arguments_are_covered(
    declared: ToolPackConnection, entity: str, tool: str, arguments: Mapping[str, Any]
) -> bool:
    """Whether every argument of the call is one the manifest classifies and
    keeps to its rule, and a read that needs a field list has one."""
    listed = _ALWAYS_LISTED.union(declared.data_fields.get(entity, ()))
    relations = frozenset(declared.relation_fields.get(entity, ()))
    field_list = declared.field_list_arguments.get(tool)
    if field_list is not None:
        # Without one the server picks the fields itself.
        named = _parsed(arguments.get(field_list))
        if not isinstance(named, list) or not named:
            return False
    refused = declared.refused_arguments.get(tool, ())
    for name, value in arguments.items():
        if name in refused:
            if _parsed(value) not in (None, "", [], {}):
                return False
        elif name in declared.path_arguments:
            # Sorting by a relation orders by the other record's values.
            usable = listed - relations if name in declared.sort_arguments else listed
            if not _paths_are_listed(value, usable, relations):
                return False
        elif name in declared.value_arguments:
            if not _written_values_are_plain(value, listed):
                return False
        elif name not in declared.plain_arguments:
            return False
    return True


def _parsed(value: Any) -> Any:
    """An argument as the server reads it: a JSON string is decoded, any other
    string stays. A string that looks like JSON and is not one stays a string,
    which no check below accepts."""
    if isinstance(value, str) and value.strip().startswith(("[", "{", '"')):
        try:
            return json.loads(value)
        except (ValueError, RecursionError):
            return value
    return value


def _paths_are_listed(value: Any, listed: frozenset[str], relations: frozenset[str]) -> bool:
    """Whether a path argument (field names, a sort expression or a filter,
    possibly as a JSON string) names listed fields only. A dotted path or a
    sub-query reads another entity; what cannot be read counts as doing so."""
    if value is None:
        return True
    parsed = _parsed(value)
    if isinstance(parsed, str):
        # A JSON string that decodes to a string is no form a server takes.
        return parsed is value and _terms_are_listed(parsed, listed)
    return isinstance(parsed, list) and all(
        _path_item_is_listed(item, listed, relations) for item in parsed
    )


def _terms_are_listed(text: str, listed: frozenset[str]) -> bool:
    """A comma-separated expression ("name asc, id desc") or a single term."""
    if not text.strip():
        return True
    return all(
        (match := _TERM.fullmatch(term)) is not None and match[1] in listed
        for term in text.split(",")
    )


def _path_item_is_listed(item: Any, listed: frozenset[str], relations: frozenset[str]) -> bool:
    """One entry of a path argument: a field expression, a filter operator, or a
    condition `[field, operator, compared value]`. The compared value is data,
    not a path, unless it holds conditions of its own."""
    if isinstance(item, str):
        return item in _FILTER_OPERATORS or _terms_are_listed(item, listed)
    if not isinstance(item, list) or len(item) != 3:
        return False
    field, operator, compared = item
    if not (isinstance(field, str) and field in listed and isinstance(operator, str)):
        return False
    if field in relations:
        return operator in _ID_OPERATORS and _is_id_or_empty(compared)
    if isinstance(compared, list):
        return not any(isinstance(part, (list, dict)) for part in compared)
    return not isinstance(compared, dict)


def _is_id_or_empty(compared: Any) -> bool:
    """An id, a list of ids, or false/null (`bool` is an `int`: true is neither)."""
    if compared is None or compared is False:
        return True
    ids = compared if isinstance(compared, list) else [compared]
    return all(type(item) is int for item in ids)


def _written_values_are_plain(value: Any, listed: frozenset[str]) -> bool:
    """Whether an object of written values sets listed fields to plain values
    only. Any list or object value can change related records: a command such
    as `[[2, id]]`, and a plain id list on a one-to-many field."""
    if value is None:
        return True
    parsed = _parsed(value)
    return isinstance(parsed, dict) and all(
        field in listed and not isinstance(written, (list, dict))
        for field, written in parsed.items()
    )


def is_data_system(conn: m.McpConnection) -> bool:
    """False only for a shipped connection that logs in to nothing (no
    credential type, no OAuth). A custom server, and a capa row whose manifest
    no longer resolves, count as data systems."""
    from oc8.capas.discovery import find_plugin
    from oc8.capas.manifest import ManifestError, parse_manifest

    cfg = _config(conn)
    found = find_plugin(str(cfg.get("_plugin_name", "")))
    if found is None or not found.valid or found.manifest is None:
        return True
    try:
        manifest = parse_manifest(found.manifest)
    except ManifestError:
        return True
    connections = manifest.tool_pack.connections if manifest.tool_pack else []
    declared = next((c for c in connections if c.key == cfg.get("_connection_key")), None)
    if declared is None:
        return True
    oauth = manifest.setup is not None and manifest.setup.oauth_provision is not None
    return bool(declared.credential_type) or oauth


def declared_areas(conn: m.McpConnection) -> list[str]:
    """The areas a right can be granted on for this connection, in `Area` order.
    Empty for a capa row whose manifest no longer resolves."""
    declared = _manifest_connection(conn)
    if declared is None:
        return [] if _config(conn).get("_plugin_name") else ["all"]
    mapped = set(declared.data_areas.values())
    return [area for area in get_args(Area) if area in mapped] or ["all"]

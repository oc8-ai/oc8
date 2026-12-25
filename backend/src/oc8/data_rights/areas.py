"""Which data areas a tool call touches.

Callers block a call when the person asking has no right to one of its areas, so
every doubt is `None` ("cannot tell"), never a guess. Which entity belongs to
which area is the tool pack's data (`ToolPackConnection.data_areas`), read live
off the manifest; core names no system.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping, Sequence
from typing import TYPE_CHECKING, Any, Literal, get_args

if TYPE_CHECKING:
    from oc8 import models as m
    from oc8.capas.manifest import ToolPackConnection

#: Set on the row by the server when a custom capa's connection is created;
#: stripped from anything a manifest or setup supplies (`without_reserved`).
CUSTOM_CAPA_KEY = "_custom_capa"

Area = Literal["contacts", "sales", "accounting", "support", "projects", "all"]

#: One field expression: "name", "date_order:month", "amount_total:sum". The
#: first group is the field. A dot, a quote, a bracket or `*` never matches.
_TERM = re.compile(r"\s*(\w+)(?::\w+)?\s*")
#: One term of a sort order: a field expression with "desc nulls last".
_SORT_TERM = re.compile(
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


def _has_no_manifest(conn: m.McpConnection) -> bool:
    """Whether the connection never had a shipped mapping: made by hand, or a
    custom capa's, which the server marks on the row when it creates or enables
    it. A row whose shipped capa is gone has no mark until somebody enables
    that capa again: the folder is what tells the two apart."""
    from oc8.capas.discovery import find_plugin

    cfg = _config(conn)
    plugin = str(cfg.get("_plugin_name", ""))
    return not plugin or (cfg.get(CUSTOM_CAPA_KEY) is True and find_plugin(plugin) is None)


def call_areas(
    conn: m.McpConnection, tool: str, arguments: Mapping[str, Any]
) -> frozenset[str] | None:
    """The areas a call of `tool` touches. Empty: it returns no records.
    None: cannot tell, which callers must block.

    A connection without a mapping is the single area `all`, a custom capa's
    included. One a shipped capa made whose manifest no longer resolves is
    None: its mapping is unknown. A bulk call touches what the single calls it
    stands for touch, and cannot be told when one of them cannot.
    """
    declared = _manifest_connection(conn)
    if declared is None:
        return frozenset({"all"}) if _has_no_manifest(conn) else None
    return declared_call_areas(declared, tool, arguments)


def declared_call_areas(
    declared: ToolPackConnection, tool: str, arguments: Mapping[str, Any]
) -> frozenset[str] | None:
    """`call_areas` by what a manifest declares, also before it is installed."""
    if tool in declared.metadata_tools:
        return frozenset()
    if not declared.data_areas:
        return frozenset({"all"})
    # A tool the pack does not classify may do anything with the entity it names.
    if tool not in declared.served_tools or tool in declared.unplaceable_tools:
        return None
    touched: set[str] = set()
    for name, call in _single_calls(declared, tool, arguments):
        areas = _single_call_areas(declared, name, call)
        if areas is None:
            return None
        touched |= areas
    # Nothing touched: the bulk call could not be read.
    return frozenset(touched) or None


def _single_calls(
    declared: ToolPackConnection, tool: str, arguments: Mapping[str, Any]
) -> Sequence[tuple[str, Mapping[str, Any]]]:
    """The call, or the single calls a bulk call stands for; none when they
    cannot be read. By the manifest, never the row's copy: that one may be
    older than the bulk tools."""
    # Imported here: the manifest imports `Area` from this module, and the agent
    # package imports the manifest.
    from oc8.agent.bulk_calls import bulk_call

    bulk = bulk_call(declared.config, tool, arguments)
    return [(tool, arguments)] if bulk is None else [(bulk.single, call) for call in bulk.calls]


def _single_call_areas(
    declared: ToolPackConnection, tool: str, arguments: Mapping[str, Any]
) -> frozenset[str] | None:
    from oc8.agent.tool_semantics import call_entity

    # The manifest's focus_spec, never the row's copy, which may be edited or stale.
    entity = call_entity(tool, dict(arguments), declared.config.get("focus_spec"))
    area = declared.data_areas.get(entity)
    listed = _ALWAYS_LISTED.union(declared.data_fields.get(entity, ()))
    if not area or not _arguments_are_covered(declared, entity, tool, arguments, listed):
        return None
    # A further area is needed when the call is not covered without its fields.
    extra = declared.field_areas.get(entity, {})
    further = {
        other
        for other in set(extra.values())
        if not _arguments_are_covered(
            declared, entity, tool, arguments, listed - {f for f, a in extra.items() if a == other}
        )
    }
    return frozenset({area, *further})


def resource_areas(conn: m.McpConnection) -> frozenset[str] | None:
    """The areas an MCP resource of the connection touches. Its address says
    nothing about which entity it is, and that may be one no area lists: on a
    connection with a mapping it cannot be told (None)."""
    return frozenset({"all"}) if declared_areas(conn) == ["all"] else None


def entity_area(conn: m.McpConnection, tool: str, arguments: Mapping[str, Any]) -> str | None:
    """The area of the entity a call names, whatever fields it uses. Not what
    the call touches (`call_areas`): only for telling who may be told more."""
    from oc8.agent.tool_semantics import call_entity

    declared = _manifest_connection(conn)
    if (
        declared is None
        or tool not in declared.served_tools
        or tool in declared.unplaceable_tools  # no other arguments would help
    ):
        return None
    entity = call_entity(tool, dict(arguments), declared.config.get("focus_spec"))
    return declared.data_areas.get(entity)


def unplaced_hint(conn: m.McpConnection, tool: str, arguments: Mapping[str, Any]) -> str | None:
    """Text for the model when `call_areas` refused a call that other fields
    could make: the entity and the fields it may use. Built from the manifest
    and the call's entity only, never from data, so it says nothing about what
    exists. None when the call is placed or the entity is not mapped."""
    from oc8.agent.bulk_calls import bulk_call
    from oc8.agent.tool_semantics import call_entity

    declared = _manifest_connection(conn)
    if declared is None or entity_area(conn, tool, arguments) is None:
        return None
    entity = call_entity(tool, dict(arguments), declared.config.get("focus_spec"))
    if call_areas(conn, tool, arguments) is not None:
        return None
    bulk = bulk_call(declared.config, tool, arguments)
    if bulk is not None and bulk.unclear:
        return f"The call cannot be read: {bulk.unclear}."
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
    if to_many := declared.to_many_fields.get(entity):
        hint += f" {', '.join(to_many)} can be read, not written."
    if refused := declared.refused_arguments.get(tool):
        hint += f" Do not pass {', '.join(f'`{name}`' for name in refused)}."
    if argument := declared.field_list_arguments.get(tool):
        hint += f" Name the fields to read in `{argument}`."
    return hint


def _arguments_are_covered(
    declared: ToolPackConnection,
    entity: str,
    tool: str,
    arguments: Mapping[str, Any],
    listed: frozenset[str],
) -> bool:
    """Whether every argument of the call is one the manifest classifies and
    keeps to its rule, and a read that needs a field list has one."""
    relations = frozenset(declared.relation_fields.get(entity, ()))
    writable = listed - set(declared.to_many_fields.get(entity, ()))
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
        elif name in declared.filter_arguments:
            if not _is_listed_filter(value, listed, relations):
                return False
        elif name in declared.sort_arguments:
            # Sorting by a relation orders by the other record's values.
            if not _names_are_listed(value, listed - relations, _SORT_TERM):
                return False
        elif name in declared.path_arguments:
            if not _names_are_listed(value, listed, _TERM):
                return False
        elif name in declared.value_arguments:
            if not _written_values_are_plain(value, writable):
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


def _names_are_listed(value: Any, listed: frozenset[str], term: re.Pattern[str]) -> bool:
    """Whether an argument that names fields (a field list, grouping, aggregates
    or a sort order, possibly as a JSON string) names listed fields only, in
    that argument's syntax. A sort order is one comma-separated string."""
    if value is None:
        return True
    parsed = _parsed(value)
    if isinstance(parsed, str):
        # A JSON string that decodes to a string is no form a server takes.
        if parsed is not value:
            return False
        if term is _SORT_TERM:
            if not parsed.strip():
                return True
            parsed = parsed.split(",")
        else:
            parsed = [parsed]
    return isinstance(parsed, list) and all(
        isinstance(item, str) and (match := term.fullmatch(item)) is not None and match[1] in listed
        for item in parsed
    )


def _is_listed_filter(value: Any, listed: frozenset[str], relations: frozenset[str]) -> bool:
    """Whether a filter (operators and `[field, operator, compared value]`
    conditions, possibly as a JSON string) tests listed fields only. The
    compared value is data, not a path, unless it holds conditions of its own."""
    if value is None:
        return True
    parsed = _parsed(value)
    return isinstance(parsed, list) and all(
        item in _FILTER_OPERATORS
        if isinstance(item, str)
        else _is_listed_condition(item, listed, relations)
        for item in parsed
    )


def _is_listed_condition(item: Any, listed: frozenset[str], relations: frozenset[str]) -> bool:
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
        return ["all"] if _has_no_manifest(conn) else []
    mapped = set(declared.data_areas.values()).union(
        *(fields.values() for fields in declared.field_areas.values())
    )
    return [area for area in get_args(Area) if area in mapped] or ["all"]

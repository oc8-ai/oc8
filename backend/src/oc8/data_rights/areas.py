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

#: A field name or an expression over field names ("name asc, id desc",
#: "date:month"). An allow-list: a dot, a quote or a bracket is never part of it.
_PATH_TEXT = re.compile(r"[A-Za-z0-9_:,\s]*")
#: Prefix operators that stand between the conditions of a filter.
_FILTER_OPERATORS = frozenset({"&", "|", "!"})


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
    if not all(
        _stays_on_the_entity(arguments[name])
        for name in declared.path_arguments
        if name in arguments
    ):
        return None
    entity = call_entity(tool, dict(arguments), _config(conn).get("focus_spec"))
    area = declared.data_areas.get(entity)
    return frozenset({area}) if area else None


def _stays_on_the_entity(value: Any) -> bool:
    """Whether a path argument (field names, a sort expression or a filter,
    possibly as a JSON string) reads nothing beyond the call's own entity. A
    dotted path or a sub-query does; what cannot be read counts as doing so."""
    if value is None:
        return True
    if isinstance(value, str):
        if not value.strip().startswith(("[", "{", '"')):
            return _PATH_TEXT.fullmatch(value) is not None
        try:
            value = json.loads(value)
        except (ValueError, RecursionError):
            return False
    return isinstance(value, list) and all(_is_path_item(item) for item in value)


def _is_path_item(item: Any) -> bool:
    """One entry of a path argument: a field expression, a filter operator, or a
    condition `[field, operator, compared value]`. The compared value is data,
    not a path, unless it holds conditions of its own."""
    if isinstance(item, str):
        return item in _FILTER_OPERATORS or _PATH_TEXT.fullmatch(item) is not None
    if not isinstance(item, list) or len(item) != 3:
        return False
    field, operator, compared = item
    if not (isinstance(field, str) and _PATH_TEXT.fullmatch(field) and isinstance(operator, str)):
        return False
    if isinstance(compared, list):
        return not any(isinstance(part, (list, dict)) for part in compared)
    return not isinstance(compared, dict)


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

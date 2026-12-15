"""A connection's frame-check inputs (scopes, value, focus, attributes):
what the runtime (`agent.engine`) and a guardrail setup read
(`guardrails.setup_read`) both check a call against. One reading of the
connection's manifest and row for both."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from oc8 import models as m
from oc8.capas.discovery import resolve_tool_pack_connection
from oc8.guardrails.recipients import recipient_fields_spec


@dataclass(frozen=True)
class McpAuth:
    connection_key: str
    tool_scopes: dict[str, Any] | None
    value_spec: dict[str, Any] | None
    focus_spec: dict[str, Any] | None
    outward_tools: list[str] | None
    guardrail_attribute_specs: list[dict[str, Any]]
    #: The capa's declared recipient paths per tool; None: none declared.
    recipient_fields: dict[str, tuple[str, ...]] | None = None


def declared_recipient_fields(
    config: Mapping[str, Any] | None,
) -> dict[str, tuple[str, ...]] | None:
    """A connection's recipient paths per tool, as its capa's manifest
    declares them (`recipients.recipient_fields_spec`), read live off the
    manifest and never off the row, as `focus_spec` is for the catalog. None
    for a generic connection (no capa) or a capa that declares none: a
    recipients condition is then doubt on every tool."""
    cfg = config if isinstance(config, Mapping) else {}
    if not cfg.get("_plugin_name"):
        return None
    manifest_conn = resolve_tool_pack_connection(
        str(cfg.get("_plugin_name", "")), str(cfg.get("_connection_key", ""))
    )
    if manifest_conn is None:
        return None
    return recipient_fields_spec(manifest_conn.config)


def mcp_auth(mcp_conn: m.McpConnection) -> McpAuth:
    """Frame-check inputs for one connection -- scopes, value, focus, attributes."""
    cfg = mcp_conn.config if isinstance(mcp_conn.config, dict) else {}
    # The read/write/send classification `required_right` needs lives
    # on the manifest's own ToolPackConnection, not this row's
    # `scopes` column -- that column is an unrelated, list-shaped
    # field (see `resolve_tool_pack_connection`'s docstring). Reading
    # it here used to fail closed to "write" for every tool call
    # whenever the row's `scopes` wasn't itself a dict, which is the
    # common case.
    manifest_conn = resolve_tool_pack_connection(
        str(cfg.get("_plugin_name", "")), str(cfg.get("_connection_key", ""))
    )
    if manifest_conn is not None and isinstance(manifest_conn.scopes, dict):
        tool_scopes: dict[str, Any] | None = manifest_conn.scopes
    elif isinstance(mcp_conn.scopes, dict):
        # A connection with no manifest (plugin removed from disk, or
        # never plugin-backed at all) that still carries an operator-
        # supplied dict on the row itself -- `CreateMcpConnectionRequest`
        # allows this. Kept as a fallback, not the primary path.
        tool_scopes = mcp_conn.scopes
    else:
        tool_scopes = None
    vs = cfg.get("value_spec")
    fs = cfg.get("focus_spec")
    ot = cfg.get("outward_tools")
    return McpAuth(
        connection_key=mcp_conn.name,
        tool_scopes=tool_scopes,
        value_spec=vs if isinstance(vs, dict) else None,
        focus_spec=fs if isinstance(fs, dict) else None,
        outward_tools=ot if isinstance(ot, list) else None,
        guardrail_attribute_specs=(
            [
                {
                    "key": a.key,
                    "datatype": a.datatype,
                    "tools": a.tools,
                    "extract": a.extract,
                }
                for a in manifest_conn.guardrail_attributes
            ]
            if manifest_conn is not None
            else []
        ),
        recipient_fields=declared_recipient_fields(cfg),
    )

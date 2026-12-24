"""Logins only the capa's own tool server understands.

A capa may give a login a setting its earlier servers do not know. The
setting reaches every row at once (`credential_env_fields` is read from the
capa on disk), while a row goes on starting what it was set up with until the
capa is updated, or for ever when its launch was set by hand. Such a server
would ignore the setting without a word, so it is not started with it
(`ToolPackConnection.credential_launch_values`)."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from oc8.capas.discovery import find_plugin
from oc8.capas.manifest import ManifestError, parse_manifest
from oc8.capas.materialise import launch_of
from oc8.connections.access import ConnectionRequired
from oc8.connections.integrations import integration_from_manifest


def require_own_launch(cfg: Mapping[str, Any]) -> None:
    """Refuse `cfg` (`update_required`) when its environment carries a login
    value the capa keeps for its own launch and `cfg` starts something else.
    `cfg` is a row's config with the login's values in it, so it does not
    matter whether a chosen login or the row itself brought them."""
    env = cfg.get("env")
    plugin = cfg.get("_plugin_name")
    if not isinstance(env, Mapping) or not env or not isinstance(plugin, str) or not plugin:
        return
    found = find_plugin(plugin)
    if found is None or not found.valid or found.manifest is None:
        return
    try:
        manifest = parse_manifest(found.manifest)
    except ManifestError:
        return
    connections = manifest.tool_pack.connections if manifest.tool_pack is not None else []
    if not connections:
        return
    # A row that names none of them still gets the first one's login values
    # (`integration_for_connection`).
    declared = next((c for c in connections if c.key == cfg.get("_connection_key")), connections[0])
    if not declared.credential_launch_values:
        return
    needed = any(
        str(env.get(env_name) or "").strip() in declared.credential_launch_values.get(field, [])
        for env_name, field in declared.credential_env_fields.items()
    )
    if not needed or launch_of(dict(cfg)) == launch_of(declared.config):
        return
    integration = integration_from_manifest(manifest)
    if integration is not None:
        raise ConnectionRequired(integration, "update_required")

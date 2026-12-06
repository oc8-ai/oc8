"""Capability seam keys on the microsoft365 tool pack connection config."""

from __future__ import annotations

from pathlib import Path

from oc8.capas.discovery import find_plugin
from oc8.capas.manifest import ToolPackConnection, parse_manifest

_PLUGINS_DIR = Path(__file__).resolve().parents[3] / "capas"


def _connection() -> ToolPackConnection:
    found = find_plugin("microsoft365", [str(_PLUGINS_DIR)])
    assert found is not None, "microsoft365 plugin not found"
    assert found.valid, found.error
    assert found.manifest is not None
    manifest = parse_manifest(found.manifest)
    assert manifest.tool_pack is not None
    return manifest.tool_pack.connections[0]


def test_connection_config_declares_capability_seam_keys() -> None:
    cfg = _connection().config
    assert cfg.get("destructive_tools") == [
        "mail_delete",
        "files_delete",
        "calendar_cancel_event",
        "mail_delete_rule",
    ]
    assert cfg.get("irreversible_tools") == [
        "mail_send",
        "mail_reply",
        "mail_reply_all",
        "mail_forward",
        "mail_send_draft",
        "teams_send_chat_as_me",
        "teams_post_channel_as_me",
    ]
    assert cfg.get("read_before_write") is True
    assert cfg.get("entity_lookup_tools") == ["mail_search", "calendar_list_events"]
    assert "preview" not in cfg

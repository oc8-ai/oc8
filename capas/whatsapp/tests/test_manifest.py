"""The shipped manifest: the tool pack names exactly the tools the bridge
serves, the risk flags and presets follow the ruling, and the login, the
setup form and the trigger describe what the event source expects."""

from __future__ import annotations

import tomllib
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

from oc8.capas.discovery import find_plugin
from oc8.capas.manifest import GuardrailPreset, Manifest, parse_manifest

PLUGIN_ROOT = Path(__file__).resolve().parents[1]
PLUGINS_ROOT = PLUGIN_ROOT.parent


def _w(*names: str) -> list[str]:
    return [f"whatsapp_{n}" for n in names]


READ = _w("get_media", "list_templates")
MODIFY = _w("send_message", "send_template", "react", "mark_read")
OUTWARD = _w("send_message", "send_template", "react")
IRREVERSIBLE = _w("send_message", "send_template")


@pytest.fixture
def served(wa_tools: ModuleType) -> set[str]:
    return {t.name for t in wa_tools.TOOLS}


def _manifest() -> Manifest:
    discovered = find_plugin("whatsapp", [str(PLUGINS_ROOT)])
    assert discovered is not None, "whatsapp was not discovered"
    assert discovered.valid, f"whatsapp manifest is invalid: {discovered.error}"
    assert discovered.manifest is not None
    return parse_manifest(discovered.manifest)


def _connection() -> Any:
    manifest = _manifest()
    assert manifest.tool_pack is not None
    assert len(manifest.tool_pack.connections) == 1
    return manifest.tool_pack.connections[0]


def _preset(key: str) -> GuardrailPreset:
    found: GuardrailPreset = next(p for p in _connection().guardrail_presets if p.key == key)
    return found


def _reach(preset: GuardrailPreset) -> set[str]:
    scopes = _connection().scopes
    granted = (set(scopes["read"]) if preset.read else set()) | (
        set(scopes["modify"]) if preset.modify else set()
    )
    return granted & set(preset.only) if preset.only else granted


def test_the_core_manifest() -> None:
    manifest = _manifest()
    assert (manifest.name, manifest.type, manifest.trust) == (
        "whatsapp",
        "tool_pack",
        "first_party",
    )
    assert manifest.version == "1.0.1"
    assert set(manifest.permissions) == {"mcp:connect", "secrets:use"}
    assert manifest.capabilities == ["integration:chat"]
    icon = (PLUGIN_ROOT / "icon.svg").read_text()
    assert "<svg" in icon and "whatsapp" not in icon.lower() and "meta" not in icon.lower()


def test_the_trigger_is_a_webhook_with_its_settings() -> None:
    manifest = _manifest()
    (trigger,) = manifest.triggers
    assert not isinstance(trigger, str)
    assert trigger.type == "whatsapp.message_received"
    assert trigger.webhook is True and trigger.polled is False
    settings = {f.key: f for f in trigger.config}
    assert list(settings) == ["message_types", "contains", "ignore_from"]
    assert settings["message_types"].kind == "list"
    assert [o.value for o in settings["message_types"].options] == [
        "text",
        "image",
        "document",
        "audio",
        "video",
        "location",
        "contacts",
        "interactive",
    ]
    assert settings["contains"].kind == "text"
    assert settings["ignore_from"].kind == "list"
    assert manifest.entry_points["event_sources"] == "events.source:register"


def test_scopes_equal_the_served_tools(served: set[str]) -> None:
    scopes = _connection().scopes
    assert scopes["read"] == READ
    assert scopes["modify"] == MODIFY
    assert set(READ) | set(MODIFY) == served


def test_the_flags_follow_the_ruling() -> None:
    config = _connection().config
    assert config["outward_tools"] == OUTWARD
    assert config["irreversible_tools"] == IRREVERSIBLE
    assert config.get("destructive_tools", []) == []
    assert config["read_before_write"] is False


def test_outward_tools_are_keyed_by_the_customer() -> None:
    focus = _connection().config["focus_spec"]
    assert focus["id_fields"][0] == "to"
    assert set(focus["tool_entities"]) <= set(READ) | set(MODIFY)
    for tool in OUTWARD:
        assert focus["tool_entities"][tool] == "customer"


def test_the_conversation_tools_are_served(served: set[str]) -> None:
    conn = _connection()
    tools = conn.conversation_tools
    assert set(tools) == {"whatsapp_send_message", "whatsapp_send_template"}
    assert set(tools) <= served
    assert (tools["whatsapp_send_message"].key, tools["whatsapp_send_message"].text) == (
        "to",
        "text",
    )
    assert (tools["whatsapp_send_template"].key, tools["whatsapp_send_template"].text) == (
        "to",
        "name",
    )


def test_the_bridge_launch_and_the_login(wa_client: ModuleType) -> None:
    manifest = _manifest()
    conn = _connection()
    assert (conn.key, conn.name, conn.transport) == ("primary", "whatsapp", "stdio")
    assert conn.config["command"] == "python"
    assert conn.config["args"] == ["-m", "mcp_bridge"]
    assert conn.config["env"]["PYTHONPATH"] == "/app/capas/whatsapp"
    assert manifest.setup is not None and manifest.setup.mcp is not None
    assert manifest.setup.mcp.command == conn.config["command"]
    assert manifest.setup.mcp.args == conn.config["args"]
    assert conn.credential_type == "whatsapp_cloud"
    assert conn.credential_env_fields == {
        wa_client.PHONE_NUMBER_ID_ENV: "phone_number_id",
        wa_client.WABA_ID_ENV: "waba_id",
        wa_client.ACCESS_TOKEN_ENV: "access_token",
    }
    cred = tomllib.loads((PLUGIN_ROOT / "credential_types" / "whatsapp_cloud.toml").read_text())
    assert cred["name"] == "whatsapp_cloud"
    assert cred["validate_entry_point"] == "credential:validate_whatsapp_cloud"
    assert [(f["key"], f["kind"]) for f in cred["fields"]] == [
        ("phone_number_id", "text"),
        ("waba_id", "text"),
        ("access_token", "password"),
        ("app_secret", "password"),
        ("verify_token", "password"),
    ]


def test_the_setup_form_explains_the_meta_app() -> None:
    manifest = _manifest()
    assert manifest.setup is not None
    text = manifest.setup.description
    assert "/api/v1/events/whatsapp/webhook/<organisation id>" in text
    assert "messages" in text and "separate" in text.lower()
    assert [f.key for f in manifest.setup.fields] == ["department", "account"]
    account = manifest.setup.fields[1]
    assert (account.kind, account.credential_type) == ("credential", "whatsapp_cloud")


def test_four_presets_and_reply_with_approval_is_recommended() -> None:
    conn = _connection()
    assert {p.key for p in conn.guardrail_presets} == {
        "read_only",
        "reply_with_approval",
        "answer_on_its_own",
        "no_templates",
    }
    assert [p.key for p in conn.guardrail_presets if p.recommended] == ["reply_with_approval"]


def test_presets_reference_only_served_tools(served: set[str]) -> None:
    for path in sorted((PLUGIN_ROOT / "guardrails").glob("*.toml")):
        entry = tomllib.loads(path.read_text())
        assert entry["kind"] == "preset", path
        assert entry["key"] == path.stem, path
        assert set(entry.get("only", [])) <= served, path
        assert set(entry.get("approval_actions", [])) <= {"read", "modify"} | served, path
        for limit in entry.get("limits", []):
            assert set(limit["tools"]) <= served, path


def test_read_only_sends_nothing() -> None:
    preset = _preset("read_only")
    assert preset.modify is False
    assert _reach(preset) == set(READ)


def test_reply_with_approval_holds_every_outward_tool() -> None:
    preset = _preset("reply_with_approval")
    assert _reach(preset) == set(READ) | set(MODIFY)
    held = set(preset.approval_actions)
    assert "modify" in held or set(OUTWARD) <= held


def test_answer_on_its_own_holds_only_templates() -> None:
    preset = _preset("answer_on_its_own")
    assert _reach(preset) == set(READ) | set(MODIFY)
    assert preset.approval_actions == ["whatsapp_send_template"]


def test_no_templates_leaves_templates_out() -> None:
    preset = _preset("no_templates")
    assert "whatsapp_send_template" not in _reach(preset)
    assert _reach(preset) == set(READ) | set(MODIFY) - {"whatsapp_send_template"}


def test_selbststaendig_suggests_approval_for_templates() -> None:
    (suggestion,) = _connection().selbststaendig_suggestions
    assert suggestion.state == "approval"
    assert suggestion.tools == ["whatsapp_send_template"]
    assert suggestion.reason_en and suggestion.reason_de


def test_every_served_tool_has_a_timeline_label(served: set[str]) -> None:
    assert set(_connection().tool_labels) == served

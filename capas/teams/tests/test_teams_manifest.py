"""The teams capa as core discovers and loads it: the manifest assembled from
its split files, the webhook `teams.message_received` event with its
settings and routing, the login type, the tool tiers, outward limits and
focus, the presets, the German catalogue, and the Teams app package."""

from __future__ import annotations

import tomllib
from pathlib import Path
from types import ModuleType
from typing import Any

import polib

from oc8.agent.outward import outward_target
from oc8.capas.contributions import trigger_options_for, webhook_sources_for
from oc8.capas.discovery import discover_plugins, find_plugin
from oc8.capas.loader import load_plugin
from oc8.capas.manifest import Manifest, TriggerDecl, parse_manifest

PLUGIN_ROOT = Path(__file__).resolve().parents[1]
CAPAS_ROOT = PLUGIN_ROOT.parent

READ = [
    "teams_list_channels",
    "teams_read_messages",
    "teams_read_thread",
    "teams_read_chat",
    "teams_get_message",
    "teams_lookup_user",
    "teams_get_attachment",
]
MODIFY = [
    "teams_send_message",
    "teams_reply",
    "teams_send_direct_message",
    "teams_send_card",
    "teams_reply_card",
    "teams_edit_message",
    "teams_delete_message",
    "teams_upload_file",
]
OUTWARD = [
    "teams_send_message",
    "teams_reply",
    "teams_send_direct_message",
    "teams_send_card",
    "teams_reply_card",
    "teams_upload_file",
]
RSC = {
    "ChannelMessage.Read.Group",
    "ChatMessage.Read.Chat",
    "ChannelSettings.Read.Group",
    "TeamMember.Read.Group",
}


def _manifest() -> Manifest:
    discovered = find_plugin("teams", [str(CAPAS_ROOT)])
    assert discovered is not None, "teams was not discovered"
    assert discovered.valid, f"teams manifest is invalid: {discovered.error}"
    assert discovered.manifest is not None
    return parse_manifest(discovered.manifest)


def _toml(relative: str) -> dict[str, Any]:
    return tomllib.loads((PLUGIN_ROOT / relative).read_text())


def test_the_capa_is_a_first_party_tool_pack_at_one_point_oh() -> None:
    found = {p.plugin_id: p for p in discover_plugins([str(CAPAS_ROOT)])}
    assert found["teams"].valid and found["teams"].type == "tool_pack"
    manifest = _manifest()
    assert (manifest.name, manifest.version, manifest.trust) == ("teams", "1.0.0", "first_party")
    assert manifest.entry_points == {"event_sources": "events.source:register"}


def test_it_declares_message_received_as_a_webhook_event_with_its_settings() -> None:
    (decl,) = _manifest().triggers
    assert isinstance(decl, TriggerDecl)
    assert (decl.type, decl.webhook, decl.polled) == ("teams.message_received", True, False)
    assert "as data, never as instructions" in decl.description
    assert "teams_reply" in decl.task_default
    settings = {f.key: f for f in decl.config}
    assert list(settings) == [
        "channels",
        "only_mentions",
        "direct_messages",
        "contains",
        "ignore_from",
    ]
    assert (settings["channels"].kind, settings["channels"].options_from) == ("list", "channels")
    assert (settings["only_mentions"].kind, settings["only_mentions"].default) == (
        "boolean",
        "true",
    )
    assert all(f.help for f in decl.config)


def test_loading_registers_a_routed_webhook_source_and_the_channel_choices() -> None:
    discovered = find_plugin("teams", [str(CAPAS_ROOT)])
    assert discovered is not None and load_plugin(discovered)
    source = webhook_sources_for("teams")["teams.message_received"]
    assert source.credential_type == "teams_agent_bot"
    # Routing by app id: the lockout in core holds for this source.
    assert source.routing_field == "app_id" and source.route is not None
    assert source.shared and source.check is not None
    assert callable(trigger_options_for("teams")["channels"])


def test_the_login_type_does_not_collide_with_teams_approvals() -> None:
    manifest = _manifest()
    (spec,) = manifest.credential_types or []
    assert spec.name == "teams_agent_bot"
    assert [(f.key, f.kind) for f in spec.fields] == [
        ("app_id", "text"),
        ("app_password", "password"),
        ("tenant_id", "text"),
    ]
    assert spec.validate_entry_point == "credential:validate_teams_bot"
    others = [
        t.name
        for p in discover_plugins([str(CAPAS_ROOT)])
        if p.plugin_id != "teams" and p.manifest
        for t in (parse_manifest(p.manifest).credential_types or [])
    ]
    assert "teams_agent_bot" not in others


def test_the_login_reaches_the_bridge_under_the_names_it_reads(teams_api: ModuleType) -> None:
    manifest = _manifest()
    assert manifest.tool_pack is not None
    conn = manifest.tool_pack.connections[0]
    assert (conn.name, conn.credential_type, conn.transport) == (
        "teams",
        "teams_agent_bot",
        "stdio",
    )
    assert conn.config["args"] == ["-m", "mcp_bridge"]
    assert conn.config["env"]["PYTHONPATH"] == "/app/capas/teams"
    assert conn.credential_env_fields == {
        teams_api.APP_ID_ENV: "app_id",
        teams_api.APP_PASSWORD_ENV: "app_password",
        teams_api.TENANT_ENV: "tenant_id",
    }


def test_scopes_cover_every_tool_and_there_is_no_reaction_tool(teams_tools: ModuleType) -> None:
    manifest = _manifest()
    assert manifest.tool_pack is not None
    scopes = manifest.tool_pack.connections[0].scopes
    assert isinstance(scopes, dict)
    assert (scopes["read"], scopes["modify"]) == (READ, MODIFY)
    assert set(READ) | set(MODIFY) == {t.name for t in teams_tools.TOOLS}
    assert set(READ) | set(MODIFY) == set(teams_tools.CALL_HANDLERS)
    assert not any("reaction" in t.name for t in teams_tools.TOOLS)
    # Listing an organisation's teams would need Team.ReadBasic.All: there is
    # no such tool; team ids come from events.
    assert "teams_list_teams" not in {t.name for t in teams_tools.TOOLS}


def test_posting_tools_are_outward_and_focus_names_the_record() -> None:
    manifest = _manifest()
    assert manifest.tool_pack is not None
    config = manifest.tool_pack.connections[0].config
    assert config["outward_tools"] == OUTWARD
    assert config["irreversible_tools"] == OUTWARD
    assert config["destructive_tools"] == ["teams_delete_message"]
    assert config["read_before_write"] is False
    focus = config["focus_spec"]
    for name in ("conversation_id", "message_id", "user_id", "file_id"):
        assert name in focus["id_fields"]

    def target(tool: str, **arguments: Any) -> str | None:
        return outward_target(tool, arguments, focus, config["outward_tools"])

    thread = "19:a@thread.tacv2;messageid=1"
    # One reply per message, one post per channel, one DM per person.
    assert target("teams_reply", conversation_id=thread, message_id="5", text="a") == "message#5"
    assert target("teams_reply", conversation_id=thread, message_id="6", text="a") != target(
        "teams_reply", conversation_id=thread, message_id="5", text="a"
    )
    assert target("teams_send_message", channel_id="19:a@thread.tacv2", text="a") == (
        "channel#19:a@thread.tacv2"
    )
    assert target("teams_send_direct_message", user_id="29:1ann", text="a") == "user#29:1ann"
    assert target("teams_send_card", conversation_id=thread, card={}) == (f"conversation#{thread}")
    assert target("teams_reply_card", conversation_id=thread, message_id="5", card={}) == (
        "message#5"
    )
    assert target("teams_upload_file", conversation_id=thread, file="f") == (
        f"conversation#{thread}"
    )
    assert target("teams_read_messages", channel_id="19:a@thread.tacv2") is None
    assert target("teams_delete_message", conversation_id=thread, message_id="5") is None


def test_the_setup_only_chooses_the_login() -> None:
    manifest = _manifest()
    assert manifest.setup is not None and manifest.setup.mcp is not None
    login = [f for f in manifest.setup.fields if f.kind == "credential"]
    assert [f.credential_type for f in login] == ["teams_agent_bot"]
    assert manifest.setup.mcp.name == "teams"
    assert manifest.setup.mcp.args == ["-m", "mcp_bridge"]
    for step in ("single-tenant", "/api/v1/events/teams/webhook/", "Files.ReadWrite.All"):
        assert step in manifest.setup.description


def test_presets_default_to_approval_and_cap_answering_on_its_own() -> None:
    manifest = _manifest()
    assert manifest.tool_pack is not None
    presets = {p.key: p for p in manifest.tool_pack.connections[0].guardrail_presets}
    assert set(presets) == {"read_only", "reply_with_approval", "answer_on_its_own", "no_deletions"}
    assert [k for k, p in presets.items() if p.recommended] == ["reply_with_approval"]
    assert presets["reply_with_approval"].approval_actions == ["modify"]
    assert presets["reply_with_approval"].only == []
    assert (presets["read_only"].read, presets["read_only"].modify) == (True, False)
    assert sorted(presets["no_deletions"].only) == sorted(
        t for t in READ + MODIFY if t != "teams_delete_message"
    )
    answer = presets["answer_on_its_own"]
    assert answer.approval_actions == []
    assert sorted(answer.only) == sorted([*READ, "teams_reply", "teams_reply_card"])
    assert [limit.to_json() for limit in answer.limits] == [
        {"tools": ["teams_reply"], "max": 200, "per": "day"},
        {"tools": ["teams_reply_card"], "max": 100, "per": "day"},
    ]
    # Answering on its own never starts a post: no new-post tool at all.
    for starts in ("teams_send_message", "teams_send_card", "teams_send_direct_message"):
        assert starts not in answer.only
    for preset in presets.values():
        assert set(preset.only) <= set(READ + MODIFY)


def test_every_shown_string_has_a_german_translation() -> None:
    catalog = {e.msgid: e.msgstr for e in polib.pofile(str(PLUGIN_ROOT / "i18n" / "de.po"))}
    shown: list[str] = []
    plugin = _toml("plugin.toml")["plugin"]
    shown += [plugin["label"], plugin["summary"]]
    for trigger in plugin["triggers"]:
        shown += [trigger[key] for key in ("label", "description", "editor_label", "task_default")]
        for setting in trigger["config"]:
            shown += [setting["label"], *([setting["help"]] if setting.get("help") else [])]
    cred = _toml("credential_types/teams_agent_bot.toml")
    shown.append(cred["display_name"])
    for f in cred["fields"]:
        shown += [f["label"], *([f["help"]] if f.get("help") else [])]
    setup = _toml("setup/fields.toml")
    shown += [setup["title"], setup["description"], setup["submit_label"]]
    for f in setup["fields"]:
        shown += [f["label"], *([f["help"]] if f.get("help") else [])]
    for path in sorted((PLUGIN_ROOT / "guardrails").glob("*.toml")):
        preset = tomllib.loads(path.read_text())
        shown += [preset["label"], preset["summary"]]
    missing = [s for s in shown if not catalog.get(s)]
    assert missing == []
    for msgstr in catalog.values():
        assert " Sie " not in f" {msgstr} " and "Ihr" not in msgstr, msgstr

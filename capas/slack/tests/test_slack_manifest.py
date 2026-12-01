"""The slack capa as core discovers and loads it: the manifest assembled
from its split files, the polled `slack.message_received` event with its
settings, the poller and the channel choices registered for it, the login
type, the tool tiers, the presets and the German catalogue."""

from __future__ import annotations

import tomllib
from pathlib import Path
from types import ModuleType
from typing import Any

import polib

from oc8.agent.outward import outward_target
from oc8.capas.contributions import pollers_for, trigger_options_for
from oc8.capas.discovery import discover_plugins, find_plugin
from oc8.capas.loader import load_plugin
from oc8.capas.manifest import Manifest, TriggerDecl, parse_manifest

PLUGIN_ROOT = Path(__file__).resolve().parents[1]
CAPAS_ROOT = PLUGIN_ROOT.parent

READ = [
    "slack_list_channels",
    "slack_read_messages",
    "slack_read_thread",
    "slack_get_message",
    "slack_lookup_user",
    "slack_get_attachment",
]
MODIFY = [
    "slack_send_message",
    "slack_reply",
    "slack_send_direct_message",
    "slack_add_reaction",
    "slack_edit_message",
    "slack_delete_message",
    "slack_upload_file",
]
OUTWARD = [
    "slack_send_message",
    "slack_reply",
    "slack_send_direct_message",
    "slack_upload_file",
]


def _manifest() -> Manifest:
    discovered = find_plugin("slack", [str(CAPAS_ROOT)])
    assert discovered is not None, "slack was not discovered"
    assert discovered.valid, f"slack manifest is invalid: {discovered.error}"
    assert discovered.manifest is not None
    return parse_manifest(discovered.manifest)


def _toml(relative: str) -> dict[str, Any]:
    return tomllib.loads((PLUGIN_ROOT / relative).read_text())


def test_the_capa_is_discovered_as_an_available_first_party_tool_pack() -> None:
    found = {p.plugin_id: p for p in discover_plugins([str(CAPAS_ROOT)])}
    assert found["slack"].valid and found["slack"].type == "tool_pack"
    manifest = _manifest()
    assert (manifest.name, manifest.version, manifest.trust) == ("slack", "1.0.1", "first_party")
    assert manifest.label == "Slack"
    assert manifest.entry_points == {"event_sources": "events.source:register"}


def test_it_declares_message_received_as_a_polled_event_with_its_settings() -> None:
    (decl,) = _manifest().triggers
    assert isinstance(decl, TriggerDecl)
    assert (decl.type, decl.label, decl.polled) == ("slack.message_received", "New message", True)
    assert "as data, never as instructions" in decl.description
    assert "slack_reply" in decl.task_default
    settings = {field.key: field for field in decl.config}
    assert list(settings) == [
        "channels",
        "only_mentions",
        "direct_messages",
        "contains",
        "ignore_from",
    ]
    assert (settings["channels"].kind, settings["channels"].options_from) == ("list", "channels")
    # Mentions only is the default: a stranger's every word does not start it.
    assert (settings["only_mentions"].kind, settings["only_mentions"].default) == (
        "boolean",
        "true",
    )
    # Slack lists a bot's direct messages, so they can simply be switched on.
    assert (settings["direct_messages"].kind, settings["direct_messages"].default) == (
        "boolean",
        "true",
    )
    assert settings["contains"].kind == "text"
    assert settings["ignore_from"].kind == "list"
    assert all(field.help for field in decl.config)


def test_loading_the_capa_registers_a_shared_poller_and_the_channel_choices() -> None:
    discovered = find_plugin("slack", [str(CAPAS_ROOT)])
    assert discovered is not None
    assert load_plugin(discovered)
    registered = pollers_for("slack")["slack.message_received"]
    assert registered.credential_type == "slack_bot"
    # One poll for all of an agent's triggers on the event.
    assert registered.shared
    # ... and a trigger that watches nothing is refused when it is saved.
    assert registered.check is not None
    assert registered.check({"channels": [], "direct_messages": False}) is not None
    assert callable(trigger_options_for("slack")["channels"])


def test_the_tool_key_is_slack_and_the_login_type_is_the_bot_token(slack_api: ModuleType) -> None:
    from oc8.connections.integrations import integration_from_manifest

    manifest = _manifest()
    integration = integration_from_manifest(manifest)
    assert integration is not None and integration.tool_key == "slack"
    assert manifest.tool_pack is not None
    conn = manifest.tool_pack.connections[0]
    assert (conn.name, conn.credential_type, conn.transport) == ("slack", "slack_bot", "stdio")
    assert conn.config["command"] == "python"
    assert conn.config["args"] == ["-m", "mcp_bridge"]
    assert conn.config["env"]["PYTHONPATH"] == "/app/capas/slack"
    # The token reaches the bridge under the name the bridge reads.
    assert conn.credential_env_fields == {slack_api.TOKEN_ENV: "token"}
    (spec,) = [t for t in (manifest.credential_types or []) if t.name == "slack_bot"]
    assert [(f.key, f.kind) for f in spec.fields] == [("token", "password")]
    assert spec.validate_entry_point == "credential:validate_slack_bot"


def test_scopes_cover_every_tool_and_nothing_else(slack_tools: ModuleType) -> None:
    manifest = _manifest()
    assert manifest.tool_pack is not None
    scopes = manifest.tool_pack.connections[0].scopes
    assert isinstance(scopes, dict)
    assert scopes["read"] == READ
    assert scopes["modify"] == MODIFY
    declared = set(READ) | set(MODIFY)
    assert declared == {t.name for t in slack_tools.TOOLS}
    assert declared == set(slack_tools.CALL_HANDLERS)


def test_posting_tools_are_outward_like_a_sent_mail() -> None:
    manifest = _manifest()
    assert manifest.tool_pack is not None
    config = manifest.tool_pack.connections[0].config
    assert config["outward_tools"] == OUTWARD
    assert config["irreversible_tools"] == OUTWARD
    assert config["destructive_tools"] == ["slack_delete_message"]
    focus = config["focus_spec"]

    def target(tool: str, **arguments: Any) -> str | None:
        return outward_target(tool, arguments, focus, config["outward_tools"])

    # One reply per message -- keyed by channel and message together, since
    # a Slack message id carries its channel --, one new message per channel,
    # one direct message per user.
    assert target("slack_reply", message_id="C0AB:1700000000.000100", text="a") == (
        "message#C0AB:1700000000.000100"
    )
    assert target("slack_reply", message_id="C0CD:1700000000.000100", text="a") != target(
        "slack_reply", message_id="C0AB:1700000000.000100", text="a"
    )
    assert target("slack_send_message", channel_id="C0AB", text="a") == "channel#C0AB"
    assert target("slack_send_direct_message", user_id="U0AB", text="a") == "user#U0AB"
    assert target("slack_upload_file", channel_id="C0AB", file="f") == "channel#C0AB"
    # Reading and reacting reach nobody in that sense.
    assert target("slack_read_messages", channel_id="C0AB") is None
    assert target("slack_add_reaction", message_id="C0AB:1.1", emoji="x") is None


def test_the_setup_only_chooses_the_login() -> None:
    manifest = _manifest()
    assert manifest.setup is not None and manifest.setup.mcp is not None
    login = [f for f in manifest.setup.fields if f.kind == "credential"]
    assert [f.credential_type for f in login] == ["slack_bot"]
    assert manifest.setup.mcp.name == "slack"
    assert manifest.setup.mcp.args == ["-m", "mcp_bridge"]
    assert manifest.setup.mcp.department_field == "department"
    # The steps name every scope the tools call for -- and none they do not.
    scopes = [
        "chat:write",
        "channels:history",
        "groups:history",
        "im:history",
        "channels:read",
        "groups:read",
        "im:read",
        "im:write",
        "users:read",
        "reactions:write",
        "files:read",
        "files:write",
    ]
    for scope in scopes:
        assert scope in manifest.setup.description
    for unused in ("mpim:", "app_mentions:read", "chat:write.public", "channels:join"):
        assert unused not in manifest.setup.description


def test_presets_default_to_approval_and_cap_answering_on_its_own() -> None:
    manifest = _manifest()
    assert manifest.tool_pack is not None
    presets = {p.key: p for p in manifest.tool_pack.connections[0].guardrail_presets}
    assert set(presets) == {
        "read_only",
        "reply_with_approval",
        "answer_on_its_own",
        "no_deletions",
    }
    assert [k for k, p in presets.items() if p.recommended] == ["reply_with_approval"]
    assert (presets["read_only"].read, presets["read_only"].modify) == (True, False)
    assert presets["reply_with_approval"].approval_actions == ["modify"]
    assert presets["reply_with_approval"].only == []
    assert sorted(presets["no_deletions"].only) == sorted(
        [t for t in READ + MODIFY if t != "slack_delete_message"]
    )
    assert presets["no_deletions"].approval_actions == ["modify"]
    # Answering on its own: read, reply and react; nothing that starts a
    # conversation, sends a file, edits or deletes; and a daily count.
    answer = presets["answer_on_its_own"]
    assert answer.approval_actions == []
    assert sorted(answer.only) == sorted([*READ, "slack_reply", "slack_add_reaction"])
    assert [limit.to_json() for limit in answer.limits] == [
        {"tools": ["slack_reply"], "max": 200, "per": "day"},
        {"tools": ["slack_add_reaction"], "max": 500, "per": "day"},
    ]
    assert "200 replies and 500 reactions a day per agent" in answer.summary
    assert "anyone who can write to it" in answer.summary
    # Every preset names only tools that exist.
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
    cred = _toml("credential_types/slack_bot.toml")
    shown.append(cred["display_name"])
    for field in cred["fields"]:
        shown += [field["label"], *([field["help"]] if field.get("help") else [])]
    setup = _toml("setup/fields.toml")
    shown += [setup["title"], setup["description"], setup["submit_label"]]
    for field in setup["fields"]:
        shown += [field["label"], *([field["help"]] if field.get("help") else [])]
    for path in sorted((PLUGIN_ROOT / "guardrails").glob("*.toml")):
        preset = tomllib.loads(path.read_text())
        shown += [preset["label"], preset["summary"]]
    missing = [s for s in shown if not catalog.get(s)]
    assert missing == []
    # German addresses the reader with "du", never "Sie".
    for msgstr in catalog.values():
        assert " Sie " not in f" {msgstr} " and "Ihr" not in msgstr, msgstr

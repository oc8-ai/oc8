"""The email capa as core discovers and loads it: the manifest assembled from
its split files, the polled `mail.received` event and the poller registered
for it, the login type, the presets and the German catalogue."""

from __future__ import annotations

import tomllib
from pathlib import Path
from types import ModuleType
from typing import Any

import polib

from oc8.capas.contributions import pollers_for
from oc8.capas.discovery import find_plugin
from oc8.capas.loader import load_plugin
from oc8.capas.manifest import Manifest, TriggerDecl, parse_manifest

PLUGIN_ROOT = Path(__file__).resolve().parents[1]
CAPAS_ROOT = PLUGIN_ROOT.parent
CALENDAR_AND_CONTACTS_READS = [
    "calendar_list_calendars",
    "calendar_list_events",
    "calendar_get_event",
    "calendar_check_free_busy",
    "contacts_search",
    "contacts_get",
]
CALENDAR_WRITES = [
    "calendar_create_event",
    "calendar_update_event",
    "calendar_cancel_event",
    "calendar_respond_to_invite",
]


def _manifest() -> Manifest:
    discovered = find_plugin("email", [str(CAPAS_ROOT)])
    assert discovered is not None, "email was not discovered"
    assert discovered.valid, f"email manifest is invalid: {discovered.error}"
    assert discovered.manifest is not None
    return parse_manifest(discovered.manifest)


def _toml(relative: str) -> dict[str, Any]:
    return tomllib.loads((PLUGIN_ROOT / relative).read_text())


def test_the_capa_is_a_tool_pack_at_version_one() -> None:
    manifest = _manifest()
    assert manifest.name == "email"
    assert manifest.version == "1.5.5"
    assert manifest.type == "tool_pack"
    assert manifest.entry_points == {
        "event_sources": "events.source:register",
        "own_feeds": "own:register",
    }


def test_it_declares_mail_received_as_a_polled_event() -> None:
    manifest = _manifest()
    (decl,) = manifest.triggers
    assert isinstance(decl, TriggerDecl) and decl.description
    assert (decl.type, decl.label, decl.polled) == ("mail.received", "New email", True)
    assert decl.editor_label == "On new email"
    assert decl.task_default == "Read the new email and take care of it."
    folder, sender, subject = decl.config
    # The folder is offered from the mailbox and still takes a typed name.
    assert (folder.key, folder.kind, folder.options_from, folder.default) == (
        "folder",
        "select",
        "folders",
        "INBOX",
    )
    assert (sender.key, sender.kind, sender.required) == ("from_contains", "text", False)
    assert (subject.key, subject.kind, subject.required) == ("subject_contains", "text", False)
    assert all(field.help for field in decl.config)


def test_loading_the_capa_registers_the_folder_choices() -> None:
    from oc8.capas.contributions import trigger_options_for

    discovered = find_plugin("email", [str(CAPAS_ROOT)])
    assert discovered is not None
    assert load_plugin(discovered)
    assert callable(trigger_options_for("email")["folders"])


def test_loading_the_capa_registers_the_poller_for_mail_accounts() -> None:
    discovered = find_plugin("email", [str(CAPAS_ROOT)])
    assert discovered is not None
    assert load_plugin(discovered)
    registered = pollers_for("email")["mail.received"]
    assert registered.credential_type == "mail_account"
    assert callable(registered.poller)


def test_the_tool_key_is_email_and_the_login_type_is_mail_account() -> None:
    from oc8.connections.integrations import integration_from_manifest

    manifest = _manifest()
    integration = integration_from_manifest(manifest)
    assert integration is not None and integration.tool_key == "email"
    assert manifest.tool_pack is not None
    conn = manifest.tool_pack.connections[0]
    assert conn.name == "email"
    assert conn.credential_type == "mail_account"
    assert conn.transport == "stdio"
    assert conn.config["command"] == "python"
    assert conn.config["args"] == ["-m", "mcp_bridge"]
    assert conn.config["env"]["PYTHONPATH"] == "/app/capas/email"


def test_scopes_cover_every_tool_and_nothing_else(tools: ModuleType) -> None:
    manifest = _manifest()
    assert manifest.tool_pack is not None
    scopes = manifest.tool_pack.connections[0].scopes
    assert isinstance(scopes, dict)
    assert scopes["read"] == [
        "mail_list_folders",
        "mail_search",
        "mail_get",
        "mail_get_attachment",
        "calendar_list_calendars",
        "calendar_list_events",
        "calendar_get_event",
        "calendar_check_free_busy",
        "contacts_search",
        "contacts_get",
    ]
    assert scopes["modify"] == [
        "mail_send",
        "mail_reply",
        "mail_draft",
        "mail_forward",
        "mail_move",
        "mail_mark_read",
        "mail_delete",
        "calendar_create_event",
        "calendar_update_event",
        "calendar_cancel_event",
        "calendar_respond_to_invite",
    ]
    declared = set(scopes["read"]) | set(scopes["modify"])
    assert declared == {t.name for t in tools.TOOLS}
    assert declared == set(tools.CALL_HANDLERS)


def test_sending_tools_are_outward_and_irreversible() -> None:
    manifest = _manifest()
    assert manifest.tool_pack is not None
    config = manifest.tool_pack.connections[0].config
    assert config["outward_tools"] == [
        "mail_send",
        "mail_reply",
        "mail_forward",
        "calendar_create_event",
        "calendar_update_event",
        "calendar_cancel_event",
        "calendar_respond_to_invite",
    ]
    assert config["irreversible_tools"] == ["mail_send", "mail_reply", "mail_forward"]
    assert config["destructive_tools"] == ["mail_delete", "calendar_cancel_event"]
    assert config["create_tools"] == ["calendar_create_event"]
    focus = config["focus_spec"]
    assert focus["id_fields"] == ["id", "eventId", "start", "contactId"]
    # No calendar tool is keyed on its people: each event is its own record.
    assert not any(name.startswith("calendar_") for name in focus["outward_fields"])
    assert {
        name: entity
        for name, entity in focus["tool_entities"].items()
        if name.startswith("calendar_")
    } == {
        "calendar_get_event": "calendar_event",
        "calendar_create_event": "calendar_event",
        "calendar_update_event": "calendar_event",
        "calendar_cancel_event": "calendar_event",
        "calendar_respond_to_invite": "calendar_event",
    }
    # Contacts are read-only: never outward, destructive or a create.
    lists = ("outward_tools", "irreversible_tools", "destructive_tools", "create_tools")
    assert not any(name.startswith("contacts_") for key in lists for name in config[key])
    assert focus["tool_entities"]["contacts_get"] == "contact"


def test_the_login_type_has_the_mail_account_fields_and_no_plain_text_option(
    mailbox: ModuleType,
) -> None:
    discovered = find_plugin("email", [str(CAPAS_ROOT)])
    assert discovered is not None and discovered.manifest is not None
    cred_types = {t["name"]: t for t in discovered.manifest["credential_types"]}
    spec = cred_types["mail_account"]
    fields = {f["key"]: f for f in spec["fields"]}
    assert list(fields) == [
        "incoming_protocol",
        "incoming_host",
        "incoming_port",
        "incoming_security",
        "smtp_host",
        "smtp_port",
        "smtp_security",
        "username",
        "password",
        "smtp_username",
        "smtp_password",
        "from_address",
        "from_name",
        "sent_folder",
        "jmap_url",
        "jmap_auth",
        "caldav_url",
        "carddav_url",
        "dav_username",
        "dav_password",
        "time_zone",
        "ca_certificate",
    ]
    assert fields["incoming_protocol"]["options"] == ["imap", "pop3", "jmap"]
    assert fields["incoming_security"]["options"] == ["ssl", "starttls"]
    assert fields["smtp_security"]["options"] == ["ssl", "starttls"]
    assert fields["jmap_auth"]["options"] == ["basic", "bearer"]
    assert fields["time_zone"]["default"] == "UTC"
    secret = {k for k, f in fields.items() if f.get("kind") == "password"}
    assert secret == {"password", "smtp_password", "dav_password"}
    assert {k for k, f in fields.items() if f.get("kind") == "url"} == {
        "jmap_url",
        "caldav_url",
        "carddav_url",
    }
    required = {k for k, f in fields.items() if f.get("required") is not False}
    # The mail servers stay required, but only while they are shown (a
    # hidden field is never required).
    assert required == {
        "incoming_protocol",
        "incoming_host",
        "incoming_port",
        "incoming_security",
        "smtp_host",
        "smtp_port",
        "smtp_security",
        "username",
        "password",
        "from_address",
    }
    # IMAP/POP3 and SMTP fields only for those; JMAP fields only for JMAP;
    # the rest for every protocol.
    shown = {k: f["shown_when"] for k, f in fields.items() if f.get("shown_when")}
    mail_servers = {"field": "incoming_protocol", "any_of": ["imap", "pop3"]}
    assert shown == {
        **{
            key: mail_servers
            for key in (
                "incoming_host",
                "incoming_port",
                "incoming_security",
                "smtp_host",
                "smtp_port",
                "smtp_security",
                "smtp_username",
                "smtp_password",
            )
        },
        "jmap_url": {"field": "incoming_protocol", "any_of": ["jmap"]},
        "jmap_auth": {"field": "incoming_protocol", "any_of": ["jmap"]},
    }
    assert "api.fastmail.com/jmap/session" in fields["jmap_url"]["help"]
    assert spec["validate_entry_point"] == "credential:validate_mail_account"
    # Every field reaches the bridge under the name the bridge reads.
    manifest = _manifest()
    assert manifest.tool_pack is not None
    env_fields = manifest.tool_pack.connections[0].credential_env_fields
    assert env_fields == mailbox.ENV_FIELDS
    assert set(env_fields.values()) == set(fields)


def test_the_setup_only_chooses_the_login() -> None:
    manifest = _manifest()
    assert manifest.setup is not None and manifest.setup.mcp is not None
    login = [f for f in manifest.setup.fields if f.kind == "credential"]
    assert [f.credential_type for f in login] == ["mail_account"]
    assert manifest.setup.mcp.name == "email"
    assert manifest.setup.mcp.command == "python"
    assert manifest.setup.mcp.args == ["-m", "mcp_bridge"]
    assert manifest.setup.mcp.env_fields == {}
    assert manifest.setup.mcp.secret_env_fields == {}


def test_presets_default_to_approval_before_sending() -> None:
    manifest = _manifest()
    assert manifest.tool_pack is not None
    presets = {p.key: p for p in manifest.tool_pack.connections[0].guardrail_presets}
    assert set(presets) == {
        "read_only",
        "send_with_approval",
        "answer_on_its_own",
        "autonomous_with_limit",
        "no_deletions",
        "drafts_only",
    }
    assert [k for k, p in presets.items() if p.recommended] == ["send_with_approval"]
    assert presets["read_only"].modify is False
    assert presets["send_with_approval"].approval_actions == ["modify"]
    assert "mail_delete" not in presets["no_deletions"].only
    # Answering on its own reads, replies and marks read; nothing else.
    answer = presets["answer_on_its_own"]
    assert answer.label == "Answer on its own"
    assert answer.approval_actions == []
    assert sorted(answer.only) == sorted(
        [
            "mail_list_folders",
            "mail_search",
            "mail_get",
            "mail_get_attachment",
            "mail_reply",
            "mail_mark_read",
            "calendar_check_free_busy",
        ]
    )
    assert "no daily" in answer.summary
    assert "when you are free" in answer.summary
    assert "anyone who writes" in answer.summary
    assert "Approval before sending" in answer.summary


def test_drafts_only_never_sends() -> None:
    manifest = _manifest()
    assert manifest.tool_pack is not None
    presets = {p.key: p for p in manifest.tool_pack.connections[0].guardrail_presets}
    drafts = presets["drafts_only"]
    assert drafts.label == "Drafts only"
    assert not drafts.recommended
    assert (drafts.read, drafts.modify, drafts.approval_actions) == (True, True, [])
    assert sorted(drafts.only) == sorted(
        [
            "mail_list_folders",
            "mail_search",
            "mail_get",
            "mail_get_attachment",
            "mail_draft",
            "mail_mark_read",
            *CALENDAR_AND_CONTACTS_READS,
        ]
    )
    outward = manifest.tool_pack.connections[0].config["outward_tools"]
    assert not set(outward) & set(drafts.only), "nothing in it reaches a person"
    assert "never sends" in drafts.summary
    # The same as a use-case library entry, as the other mail capas offer it.
    discovered = find_plugin("email", [str(CAPAS_ROOT)])
    assert discovered is not None and discovered.guardrail_library is not None
    [library] = [
        g for g in discovered.guardrail_library.guardrail if g.key == "mail_assistant_drafts_only"
    ]
    assert sorted(library.only) == sorted(drafts.only) and not library.approval_actions


def test_autonomous_with_limit_sends_at_most_fifty_mails_a_day() -> None:
    manifest = _manifest()
    assert manifest.tool_pack is not None
    presets = {p.key: p for p in manifest.tool_pack.connections[0].guardrail_presets}
    capped = presets["autonomous_with_limit"]
    assert capped.label == "Autonomous, max 50 mails a day"
    assert not capped.recommended
    assert (capped.read, capped.modify, capped.approval_actions) == (True, True, [])
    assert sorted(capped.only) == sorted(
        [
            "mail_list_folders",
            "mail_search",
            "mail_get",
            "mail_get_attachment",
            "mail_send",
            "mail_reply",
            "mail_forward",
            "mail_mark_read",
            "calendar_check_free_busy",
        ]
    )
    assert "mail_delete" not in capped.only and "mail_move" not in capped.only
    assert "when you are free" in capped.summary
    assert [lim.to_json() for lim in capped.limits] == [
        {"tools": ["mail_send", "mail_reply", "mail_forward"], "max": 50, "per": "day"}
    ]
    # Honest about what it allows: new mail to anyone, up to the cap -- which
    # is per agent, counts calls that reached the mail server even if it
    # refused them, and is per mail, not per recipient.
    assert "anyone" in capped.summary
    assert "per agent" in capped.summary
    assert "up to 50 recipients" in capped.summary
    assert (
        "A mail counts once it was handed to the mail tool, even if sending then failed."
        in capped.summary
    )


def _presets_and_library() -> dict[str, Any]:
    """Every preset and the library entry, by key, as their files say."""
    return {
        path.stem: tomllib.loads(path.read_text())
        for path in sorted((PLUGIN_ROOT / "guardrails").glob("*.toml"))
    }


def test_every_preset_names_only_tools_that_exist(tools: ModuleType) -> None:
    names = {t.name for t in tools.TOOLS}
    for key, preset in _presets_and_library().items():
        assert set(preset.get("only", [])) <= names, key


def _reached(preset: dict[str, Any], tools: ModuleType) -> set[str]:
    """What a preset lets the agent call: its list, else every tool its
    rights cover."""
    if preset.get("only"):
        return set(preset["only"])
    return {t.name for t in tools.TOOLS} if preset["modify"] else _read_scope()


def _read_scope() -> set[str]:
    return set(_toml("tool_pack.toml")["connections"][0]["scopes"]["read"])


def _waits_for_a_person(preset: dict[str, Any], tool: str) -> bool:
    return "modify" in preset["approval_actions"] or tool in preset["approval_actions"]


def test_no_preset_changes_a_calendar_without_a_person(tools: ModuleType) -> None:
    """A calendar write reaches the attendees: every one a preset reaches
    waits for a person, whatever else the preset allows."""
    for key, preset in _presets_and_library().items():
        for tool in _reached(preset, tools) & set(CALENDAR_WRITES):
            assert _waits_for_a_person(preset, tool), (key, tool)


def test_a_preset_that_sends_on_its_own_sees_free_busy_only(tools: ModuleType) -> None:
    """Whoever writes to an agent that answers unasked could ask it about
    appointments or other people: such a preset tells when the owner is free
    and nothing else of the calendar or the address book."""
    outward = _toml("tool_pack.toml")["connections"][0]["config"]["outward_tools"]
    sends = [t for t in outward if t.startswith("mail_")]
    unasked_senders = 0
    for key, preset in _presets_and_library().items():
        reached = _reached(preset, tools)
        if not any(t in reached and not _waits_for_a_person(preset, t) for t in sends):
            continue
        unasked_senders += 1
        seen = {t for t in reached if t.startswith(("calendar_", "contacts_"))}
        assert seen == {"calendar_check_free_busy"}, key
        assert "free" in preset["summary"] and "contacts" in preset["summary"], key
    assert unasked_senders == 2  # answer_on_its_own, autonomous_with_limit


def test_selbststaendig_suggests_free_busy_only() -> None:
    """Presets are no longer offered on hire or on the agent's page: picking
    "Selbstständig" proposes the same narrowing as rules instead -- of the
    calendar and contacts only free/busy stays usable."""
    manifest = _manifest()
    assert manifest.tool_pack is not None
    (suggestion,) = manifest.tool_pack.connections[0].selbststaendig_suggestions
    assert suggestion.key == "free_busy_only"
    assert suggestion.state == "never"
    every = set(CALENDAR_AND_CONTACTS_READS + CALENDAR_WRITES)
    assert set(suggestion.tools) == every - {"calendar_check_free_busy"}
    assert suggestion.reason_en == "So it never tells strangers about appointments or contacts"
    assert suggestion.reason_de == "Damit er Fremden keine Termin- oder Kontaktdaten verrät"


def test_the_approval_presets_offer_the_calendar_and_contacts() -> None:
    presets = _presets_and_library()
    # The default has no list: every tool, every change waits for a person.
    default = presets["send_with_approval"]
    assert "only" not in default and default["approval_actions"] == ["modify"]
    assert "calendar" in default["summary"]
    # Never deletes: no mail_delete, and no cancelled event either.
    careful = presets["no_deletions"]
    assert careful["approval_actions"] == ["modify"]
    offered = set(CALENDAR_AND_CONTACTS_READS + CALENDAR_WRITES) - {"calendar_cancel_event"}
    assert offered <= set(careful["only"])
    assert not {"mail_delete", "calendar_cancel_event"} & set(careful["only"])
    assert "cancel" in careful["summary"]
    # Read only: no list, nothing changes; it says it reads calendars too.
    reader = presets["read_only"]
    assert "only" not in reader and reader["modify"] is False
    assert "calendars and contacts" in reader["summary"]


def test_every_shown_string_has_a_german_translation() -> None:
    catalog = {e.msgid: e.msgstr for e in polib.pofile(str(PLUGIN_ROOT / "i18n" / "de.po"))}
    shown: list[str] = []
    plugin = _toml("plugin.toml")["plugin"]
    shown += [plugin["label"], plugin["summary"]]
    for trigger in plugin["triggers"]:
        shown += [trigger["label"], trigger["description"]]
        shown += [trigger["editor_label"]] if trigger.get("editor_label") else []
        shown += [trigger["task_default"]] if trigger.get("task_default") else []
        for setting in trigger.get("config", []):
            shown += [setting["label"], *([setting["help"]] if setting.get("help") else [])]
    cred = _toml("credential_types/mail_account.toml")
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


#: Tools that reach people the call does not name: left out of
#: `recipient_fields` on purpose, so a domain condition never loosens them.
_RECIPIENTS_UNDECLARED = {"mail_reply", "mail_draft"}
#: Arguments that carry addresses wherever a tool has them.
_ADDRESS_ARGS = {
    "to",
    "cc",
    "bcc",
    "recipients",
    "attendees",
    "remove_attendees",
    "organizer",
    "chatMembers",
    "externalMembers",
    "replyTo",
}


def test_recipient_fields_name_every_address_argument(tools: ModuleType) -> None:
    from oc8.guardrails.recipients import recipient_fields_spec

    manifest = _manifest()
    assert manifest.tool_pack is not None
    conn = manifest.tool_pack.connections[0]
    fields = conn.config["recipient_fields"]
    assert recipient_fields_spec(conn.config) is not None, "core refuses the table"
    schemas = {t.name: t.input_schema for t in tools.TOOLS}
    assert not set(fields) & _RECIPIENTS_UNDECLARED
    assert set(fields) | _RECIPIENTS_UNDECLARED == set(schemas)
    for tool in conn.config["outward_tools"]:
        assert fields.get(tool) != [], f"{tool} reaches people"
    for tool, paths in fields.items():
        props = schemas[tool].get("properties", {})
        for path in paths:
            assert path.split(".")[0] in props, (tool, path)
        if paths:
            assert _ADDRESS_ARGS & set(props) <= set(paths), tool

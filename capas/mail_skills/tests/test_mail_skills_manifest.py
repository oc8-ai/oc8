"""The mail skills ship as one skill pack, and the personal mail assistant
hires with exactly the skills it ships."""

from __future__ import annotations

import re
from pathlib import Path

import polib

from oc8.capas.discovery import find_plugin
from oc8.capas.manifest import Manifest, parse_manifest

PLUGIN_ROOT = Path(__file__).resolve().parents[1]
CAPAS_ROOT = PLUGIN_ROOT.parent
SKILLS = [
    "Sort a mail",
    "Answer a request",
    "Put a decision to the owner",
    "Spot phishing",
    "Arrange a meeting",
    "Follow up",
    "Daily summary",
    "Write in my style",
    "File a mail",
    "Track deadlines",
]


def _manifest(capa: str) -> Manifest:
    found = find_plugin(capa, [str(CAPAS_ROOT)])
    assert found is not None and found.valid, found and found.error
    assert found.manifest is not None
    return parse_manifest(found.manifest)


def test_it_ships_the_mail_skills() -> None:
    manifest = _manifest("mail_skills")
    assert manifest.type == "skill"
    assert manifest.skill_pack is not None
    skills = {skill.name: skill for skill in manifest.skill_pack.skills}
    assert sorted(skills) == sorted(SKILLS)
    for skill in skills.values():
        assert skill.description and skill.instruction.strip() and skill.guardrails
        # One skill for every mailbox: no connection key ties it to IMAP,
        # Gmail or Microsoft 365.
        assert not skill.requires_tools


def test_the_mail_assistant_hires_with_them() -> None:
    manifest = _manifest("personal_mail_assistant")
    assert "mail_skills" in manifest.plugin_depends
    assert manifest.agent_template is not None
    assert manifest.agent_template.skills == SKILLS
    assert '"Sort a mail"' in manifest.agent_template.mission


def test_the_summary_is_translated() -> None:
    summary = _manifest("mail_skills").summary
    catalog = polib.pofile(str(PLUGIN_ROOT / "i18n" / "de.po"))
    assert any(entry.msgid == summary and entry.msgstr for entry in catalog)


def test_the_scheduled_runs_name_their_skills() -> None:
    template = _manifest("personal_mail_assistant").agent_template
    assert template is not None
    crons = [t for t in template.triggers if t.kind == "cron"]
    assert [t.cron_expression for t in crons] == ["0 6 * * 1-5", "30 6 * * 1-5", "0 8,14 * * 1-5"]
    assert "Daily summary" in crons[0].task_text
    assert "Follow up" in crons[1].task_text
    assert "Track deadlines" in crons[2].task_text
    # A reminder reaches the owner now, not when they next open the agent.
    assert "notify_owner" in crons[2].task_text


def test_the_deadline_skill_is_tool_neutral_and_wired_into_the_assistant() -> None:
    """Deadlines are found on intake, checked twice a workday, and the
    unsure ones reach the owner in the daily summary."""
    pack = _manifest("mail_skills").skill_pack
    assert pack is not None
    skills = {s.name: s for s in pack.skills}
    skill = skills["Track deadlines"]
    assert skill.category == "mail"
    assert skill.reference_root == "skills/track-deadlines"
    assert 1500 <= len(skill.instruction.encode()) <= 3000
    # Tool-neutral: no tool of any one mailbox is named.
    assert not re.search(r"\b(?:mail|gmail)_[a-z_]+\(", skill.instruction)
    for word in (
        "bis 12.12.",
        "by end of week",
        "Angebot gilt 14 Tage",
        "possible",
        "overdue",
        "notify_owner",
        # One list, found with a fixed query, so recall stays small.
        "Frist offen / deadline open",
        "as ONE list",
        # A draft is no answer; a holiday counts only when known.
        "A draft is no answer",
        "if you know it is one",
    ):
        assert word in skill.instruction, word
    assert "Possible deadlines" in skills["Daily summary"].instruction
    template = _manifest("personal_mail_assistant").agent_template
    assert template is not None
    assert '"Track deadlines"' in template.mission
    assert "notify_owner" in template.mission
    events = [t for t in template.triggers if t.kind == "event"]
    assert events and all("deadline" in t.task_text for t in events)


# What reaches other people, per mailbox kind: these wait for the owner.
_OUTWARD = {
    "email": {
        "mail_send",
        "mail_reply",
        "mail_forward",
        "calendar_create_event",
        "calendar_update_event",
        "calendar_cancel_event",
        "calendar_respond_to_invite",
    },
    "google_workspace": {"gmail_send", "gmail_reply", "calendar_respond_to_invite"},
    "microsoft365": {
        "mail_send",
        "mail_reply",
        "mail_reply_all",
        "mail_forward",
        "mail_send_draft",
        "calendar_respond_to_invite",
    },
}


def test_the_mail_assistant_asks_before_anything_leaves() -> None:
    template = _manifest("personal_mail_assistant").agent_template
    assert template is not None
    tools = template.narrowing["tools"]
    assert set(tools) == set(_OUTWARD)
    for key, outward in _OUTWARD.items():
        policy = tools[key]
        assert outward <= set(policy["approval_actions"]), key
        # Approval per tool, not per right: drafting and filing need none.
        assert "modify" not in policy["approval_actions"], key
        assert outward <= set(policy["only"]), key
        # Never deletes mail; removing an inbox rule waits for the owner.
        deleting = {tool for tool in policy["only"] if "delete" in tool}
        assert deleting <= {"mail_delete_rule"}, key
        assert deleting <= set(policy["approval_actions"]), key


def test_the_mail_assistant_files_and_reads_outlook_mail_unasked() -> None:
    template = _manifest("personal_mail_assistant").agent_template
    assert template is not None
    policy = template.narrowing["tools"]["microsoft365"]
    unasked = {
        "mail_list_messages",
        "mail_get_thread",
        "mail_update_draft",
        "mail_flag",
        "mail_categorize",
        "mail_list_folders",
        "mail_create_folder",
        "mail_move_many",
        "mail_categorize_many",
        "mail_list_categories",
        "mail_create_category",
        "mail_list_rules",
    }
    assert unasked <= set(policy["only"])
    assert not unasked & set(policy["approval_actions"])


def test_the_mail_assistant_asks_before_an_outlook_rule_changes() -> None:
    """A rule acts on every mail still to come: the owner approves it."""
    template = _manifest("personal_mail_assistant").agent_template
    assert template is not None
    policy = template.narrowing["tools"]["microsoft365"]
    rules = {"mail_create_rule", "mail_delete_rule"}
    assert rules <= set(policy["only"])
    assert rules <= set(policy["approval_actions"])


# Calendar tools that only read; every other calendar tool changes an event
# and, through its invitations, reaches the attendees.
_CALENDAR_READS = {
    "calendar_list_calendars",
    "calendar_list_events",
    "calendar_get_event",
    "calendar_check_free_busy",
}


def test_the_mail_assistant_asks_before_every_calendar_write() -> None:
    template = _manifest("personal_mail_assistant").agent_template
    assert template is not None
    for key, policy in template.narrowing["tools"].items():
        writes = {
            tool
            for tool in policy["only"]
            if tool.startswith("calendar_") and tool not in _CALENDAR_READS
        }
        assert writes <= set(policy["approval_actions"]), key


def test_the_mail_assistant_reaches_every_calendar_and_contacts_tool_of_email() -> None:
    """As for Microsoft 365: the assistant reads the calendar and the
    address book unasked, and changes events only with the owner."""
    template = _manifest("personal_mail_assistant").agent_template
    assert template is not None
    policy = template.narrowing["tools"]["email"]
    pack = _manifest("email").tool_pack
    assert pack is not None
    scopes = pack.connections[0].scopes
    assert isinstance(scopes, dict)
    offered = {
        tool
        for tool in scopes["read"] + scopes["modify"]
        if tool.startswith(("calendar_", "contacts_"))
    }
    assert offered and offered <= set(policy["only"])
    assert set(policy["only"]) <= set(scopes["read"] + scopes["modify"])
    reads = {tool for tool in offered if tool in scopes["read"]}
    assert not reads & set(policy["approval_actions"])
    assert offered - reads <= set(policy["approval_actions"])

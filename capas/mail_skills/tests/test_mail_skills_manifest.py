"""The mail skills ship as one skill pack, and the personal mail assistant
hires with exactly the skills it ships."""

from __future__ import annotations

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
    assert [t.cron_expression for t in crons] == ["0 6 * * 1-5", "30 6 * * 1-5"]
    assert "Daily summary" in crons[0].task_text
    assert "Follow up" in crons[1].task_text

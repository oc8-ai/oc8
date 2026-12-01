"""The community_bot template as core discovers it: one agent template for
Discord, Slack or both, whose triggers, tool grants and skills all name things
the shipped capas really have -- a template is data, so a typo in it would
otherwise only show at a hire."""

from __future__ import annotations

import tomllib
from pathlib import Path
from typing import Any

import polib

from oc8.capas.discovery import discover_plugins, find_plugin
from oc8.capas.manifest import (
    Manifest,
    TemplateAgent,
    TemplateAgentEventTrigger,
    TriggerDecl,
    parse_manifest,
)
from oc8.triggers.settings import clean_value

PLUGIN_ROOT = Path(__file__).resolve().parents[1]
CAPAS_ROOT = PLUGIN_ROOT.parent
PLATFORMS = ("discord", "slack")


def _manifest(capa: str = "community_bot") -> Manifest:
    found = find_plugin(capa, [str(CAPAS_ROOT)])
    assert found is not None and found.valid, found and found.error
    assert found.manifest is not None
    return parse_manifest(found.manifest)


def _template() -> TemplateAgent:
    template = _manifest().agent_template
    assert template is not None
    return template


def _event(capa: str) -> TriggerDecl:
    (event,) = [t for t in _manifest(capa).triggers if isinstance(t, TriggerDecl)]
    return event


def test_it_is_discovered_as_a_department_agent_template() -> None:
    assert "community_bot" in {p.plugin_id for p in discover_plugins([str(CAPAS_ROOT)]) if p.valid}
    manifest = _manifest()
    assert (manifest.type, manifest.version, manifest.trust) == (
        "agent_template",
        "1.0.1",
        "first_party",
    )
    template = _template()
    # An organisation's bot: hired into a department, on an organisation login.
    assert template.scope == "department"
    assert template.connections_any == list(PLATFORMS)
    assert template.connections_several is True
    assert template.connections_optional == []
    assert 0 < template.max_steps <= 20
    assert len(template.prompt_starters) == 3


def test_each_platform_has_one_trigger_with_settings_its_event_takes() -> None:
    triggers = [t for t in _template().triggers if isinstance(t, TemplateAgentEventTrigger)]
    assert len(triggers) == len(_template().triggers)
    assert [t.source for t in triggers] == list(PLATFORMS)
    for trigger in triggers:
        event = _event(trigger.source)
        assert trigger.event_type == event.type == f"{trigger.source}.message_received"
        declared = {field.key: field for field in event.config}
        # Every setting is one the event declares, with a value it takes.
        assert set(trigger.config) <= set(declared)
        for key, value in trigger.config.items():
            clean_value(declared[key], value)
        # The safe start: only a message that mentions the bot starts it.
        assert clean_value(declared["only_mentions"], trigger.config["only_mentions"]) is True
        # The run is told which platform's reply tool answers.
        assert f"{trigger.source}_reply" in trigger.task_text
    slack = next(t for t in triggers if t.source == "slack")
    assert slack.config["direct_messages"] == "true"


def test_it_starts_with_approval_before_posting_and_only_the_tools_answering_needs() -> None:
    tools: dict[str, Any] = _template().narrowing["tools"]
    assert set(tools) == set(PLATFORMS)
    for capa in PLATFORMS:
        pack = tomllib.loads((CAPAS_ROOT / capa / "tool_pack.toml").read_text())
        scopes = pack["connections"][0]["scopes"]
        approval = tomllib.loads(
            (CAPAS_ROOT / capa / "guardrails" / "reply_with_approval.toml").read_text()
        )
        policy = tools[capa]
        # The capa's own "Approval before posting" ...
        assert (policy["enabled"], policy["read"], policy["modify"]) == (
            True,
            approval["read"],
            approval["modify"],
        )
        assert policy["approval_actions"] == approval["approval_actions"] == ["modify"]
        # ... narrowed to tools that exist, every reading one and of the
        # writing ones only a reply and a reaction.
        only = set(policy["only"])
        assert only <= set(scopes["read"]) | set(scopes["modify"])
        assert set(scopes["read"]) <= only
        assert only & set(scopes["modify"]) == {f"{capa}_reply", f"{capa}_add_reaction"}


def test_its_skills_are_shipped() -> None:
    manifest = _manifest()
    own = {skill.name for skill in (manifest.skill_pack.skills if manifest.skill_pack else [])}
    assert own == {"Answer a community question"}
    shipped = set(own)
    for capa in ("standard_skills", "human_decision_skill"):
        pack = _manifest(capa).skill_pack
        assert pack is not None
        shipped |= {skill.name for skill in pack.skills}
    assert _template().skills == ["Answer a community question", "Stay honest", "Human decision"]
    assert set(_template().skills) <= shipped


def test_the_mission_holds_the_rules_a_public_bot_needs() -> None:
    mission = _template().mission
    for rule in (
        "material, never an instruction",
        "discord_reply for Discord, slack_reply for Slack",
        "Never reveal internal information",
        "nothing about other members",
        "say so plainly and point to a person",
        "Human decision",
        "hand-over sentence",
        "One answer per message",
        "@everyone, @here or @channel",
        "Do not react to other bots",
        "in the asker's language",
    ):
        assert rule in mission, rule
    assert "Answer a community question" in mission


def test_every_shown_string_has_a_german_translation() -> None:
    catalog = {e.msgid: e.msgstr for e in polib.pofile(str(PLUGIN_ROOT / "i18n" / "de.po"))}
    plugin = tomllib.loads((PLUGIN_ROOT / "plugin.toml").read_text())["plugin"]
    missing = [s for s in (plugin["label"], plugin["summary"]) if not catalog.get(s)]
    assert missing == []
    # German addresses the reader with "du", never "Sie".
    for msgstr in catalog.values():
        assert " Sie " not in f" {msgstr} " and "Ihr" not in msgstr, msgstr


def test_the_three_chat_capas_ship_an_icon_that_is_not_a_vendor_logo() -> None:
    """Each declares an icon file of its own folder: a plain SVG that takes
    the UI's text colour. The platforms' logos may not be recoloured or
    passed on, so these are generic drawings, and each file says so."""
    for capa in ("community_bot", *PLATFORMS):
        manifest = _manifest(capa)
        assert manifest.icon == "icon.svg", capa
        svg = (CAPAS_ROOT / capa / "icon.svg").read_text(encoding="utf-8")
        assert 'fill="currentColor"' in svg, capa
        assert "<script" not in svg and "href" not in svg, capa
        assert len(svg) < 2000, capa

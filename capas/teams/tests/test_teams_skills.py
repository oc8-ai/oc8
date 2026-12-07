"""The skills this capa ships beside its bot tools.

Each reaches every agent holding the `teams` tools (`auto_assign`), so each
must name only tools and arguments the bridge really has: a skill that
teaches a call the bridge refuses makes the model fail on every run.
"""

from __future__ import annotations

import re
from pathlib import Path
from types import ModuleType

import oc8.agent  # noqa: F401  (skills.runtime needs the agent package first)
from oc8.capas.discovery import discover_plugins, find_plugin
from oc8.capas.manifest import SkillTemplateSpec, parse_manifest
from oc8.skills.runtime import slugify

CAPA = "teams"
PLUGIN_ROOT = Path(__file__).resolve().parents[1]
CAPAS_ROOT = PLUGIN_ROOT.parent
SKILLS = {
    "answer-in-teams": "Answer in Teams",
    "summarise-a-channel": "Summarise a Teams channel",
    "post-an-update": "Post an update in Teams",
    "hand-off-to-a-person": "Hand off to a person in Teams",
}
#: Tools each skill is built around; it must name them.
CORE_TOOLS = {
    "answer-in-teams": ["teams_reply", "teams_reply_card", "teams_read_thread"],
    "summarise-a-channel": ["teams_read_messages", "teams_read_thread", "teams_read_chat"],
    "post-an-update": ["teams_send_card", "teams_send_message", "teams_list_channels"],
    "hand-off-to-a-person": ["teams_reply", "teams_lookup_user"],
}
_TOOL_MENTION = re.compile(r"\bteams_[a-z_]+\b")


def _skills() -> dict[str, SkillTemplateSpec]:
    found = find_plugin(CAPA, [str(CAPAS_ROOT)])
    assert found is not None and found.valid, found and found.error
    assert found.manifest is not None
    manifest = parse_manifest(found.manifest)
    assert manifest.skill_pack is not None
    by_root = {skill.reference_root: skill for skill in manifest.skill_pack.skills}
    return {slug: by_root[f"skills/{slug}"] for slug in SKILLS if f"skills/{slug}" in by_root}


def _text(slug: str) -> str:
    return (PLUGIN_ROOT / "skills" / slug / "SKILL.md").read_text(encoding="utf-8")


def _schemas(tools: ModuleType) -> dict[str, set[str]]:
    return {t.name: set(t.input_schema.get("properties") or {}) for t in tools.TOOLS}


def _calls(text: str) -> list[tuple[str, list[str]]]:
    """Each `teams_tool(arg, arg, ...)` the text writes out: the tool and the
    argument names it passes (bare words; anything else is skipped)."""
    found: list[tuple[str, list[str]]] = []
    for match in re.finditer(r"\b(teams_[a-z_]+)\(", text):
        depth, piece, pieces = 1, "", []
        for char in text[match.end() :]:
            if char in "([{":
                depth += 1
            elif char in ")]}":
                depth -= 1
                if depth == 0:
                    break
            elif char == "," and depth == 1:
                pieces.append(piece)
                piece = ""
                continue
            piece += char
        pieces.append(piece)
        names = [p.split("=", 1)[0].strip() for p in pieces]
        found.append((match.group(1), [n for n in names if re.fullmatch(r"[A-Za-z_]+", n)]))
    return found


def test_the_capa_ships_the_teams_skills() -> None:
    skills = _skills()
    assert sorted(skills) == sorted(SKILLS)
    for slug, skill in skills.items():
        assert skill.name == SKILLS[slug]
        # A connection key: auto-assignment matches skills by connection.
        assert skill.requires_tools == [CAPA]
        assert skill.auto_assign
        assert skill.category == "chat"
        assert not skill.source_id
        assert not skill.requires_runtime
        assert skill.guardrails
        assert 0 < len(skill.description) <= 1024
        assert "{{" not in skill.name + skill.description + skill.instruction


def test_every_tool_a_skill_names_exists_in_the_bridge(teams_tools: ModuleType) -> None:
    known = set(_schemas(teams_tools))
    for slug in SKILLS:
        named = set(_TOOL_MENTION.findall(_text(slug)))
        assert named, slug
        assert named <= known, (slug, sorted(named - known))
        for tool in CORE_TOOLS[slug]:
            assert tool in named, (slug, tool)


def test_every_call_a_skill_writes_out_uses_the_tool_s_own_arguments(
    teams_tools: ModuleType,
) -> None:
    schemas = _schemas(teams_tools)
    for slug in SKILLS:
        calls = _calls(_text(slug))
        assert calls, slug
        for tool, names in calls:
            unknown = set(names) - schemas[tool]
            assert not unknown, (slug, tool, sorted(unknown))


def test_the_skills_stay_lean_and_follow_the_rules() -> None:
    for slug, skill in _skills().items():
        size = len(skill.instruction.encode())
        assert 1500 <= size <= 3000, (slug, size)
        assert "raw message JSON" in skill.instruction, slug
        assert "same error twice" in skill.instruction, slug
        assert "German requests" in skill.description, slug
        assert "English too" in skill.description, slug


def test_the_answer_skill_replies_in_the_thread_and_mentions_the_asker() -> None:
    text = _skills()["answer-in-teams"].instruction
    calls = dict(_calls(text))
    assert {"conversation_id", "message_id", "team_id", "mention_user_ids"} <= set(
        calls["teams_reply"]
    )
    assert "card" in calls["teams_reply_card"]
    for word in ("signed key", "Hand off to a person in Teams", "link"):
        assert word in text, word
    rules = " ".join(_skills()["answer-in-teams"].guardrails)
    assert "never post in another channel" in rules


def test_summaries_and_updates_post_once_and_only_where_named() -> None:
    skills = _skills()
    assert any("only when asked" in r for r in skills["summarise-a-channel"].guardrails)
    assert any("One post per request" in r for r in skills["post-an-update"].guardrails)
    assert "approval" in skills["post-an-update"].instruction
    for word in ("Decisions", "Open questions", "Owners"):
        assert word in skills["summarise-a-channel"].instruction, word


def test_no_skill_name_or_slug_collides_with_another_capa() -> None:
    """Skill names are unique per tenant (materialise matches by name), and a
    skill's tool name is its slug."""
    ours = {skill.name for skill in _skills().values()}
    others: set[str] = set()
    for plugin in discover_plugins([str(CAPAS_ROOT)]):
        if plugin.plugin_id == CAPA or not plugin.valid or plugin.manifest is None:
            continue
        manifest = parse_manifest(plugin.manifest)
        if manifest.skill_pack is not None:
            others |= {skill.name for skill in manifest.skill_pack.skills}
    assert others
    assert not ours & others
    assert not {slugify(n) for n in ours} & {slugify(n) for n in others}

"""The `teams-as-me` skill: how an agent writes in Teams as the signed-in
person. It reaches every agent holding the microsoft365 tools, so every
tool and argument it names must exist (in this bridge, or for the bot
tools it contrasts with, in the teams capa's)."""

from __future__ import annotations

import re
import sys
from pathlib import Path

import oc8.agent  # noqa: F401  (skills.runtime needs the agent package first)
from oc8.capas.discovery import find_plugin
from oc8.capas.manifest import SkillTemplateSpec, parse_manifest

PLUGIN_ROOT = Path(__file__).resolve().parents[1]
CAPAS_ROOT = PLUGIN_ROOT.parent
SLUG = "teams-as-me"
NAME = "Write in Teams as the person"


def _evict() -> None:
    names = {"connector", "mcp_bridge", "events"}
    prefixes = ("connector.", "mcp_bridge.", "events.")
    for stale in [n for n in sys.modules if n in names or n.startswith(prefixes)]:
        del sys.modules[stale]


def _tools(root: Path, module: str) -> dict[str, set[str]]:
    _evict()
    sys.path.insert(0, str(root))
    try:
        loaded = __import__(module, fromlist=["TOOLS"])
    finally:
        sys.path.remove(str(root))
        _evict()
    return {t.name: set(t.input_schema.get("properties") or {}) for t in loaded.TOOLS}


OURS = _tools(PLUGIN_ROOT, "mcp_bridge.tools.teams")
BOT = _tools(CAPAS_ROOT / "teams", "mcp_bridge.tools")


def _skill() -> SkillTemplateSpec:
    found = find_plugin("microsoft365", [str(CAPAS_ROOT)])
    assert found is not None and found.valid and found.manifest is not None
    manifest = parse_manifest(found.manifest)
    assert manifest.skill_pack is not None
    [skill] = [s for s in manifest.skill_pack.skills if s.reference_root == f"skills/{SLUG}"]
    return skill


def _calls(text: str) -> list[tuple[str, list[str]]]:
    found = []
    for match in re.finditer(r"\b(teams_[a-z_]+)\(([^)]*)\)", text):
        names = [p.split("=", 1)[0].strip() for p in match.group(2).split(",")]
        found.append((match.group(1), [n for n in names if re.fullmatch(r"[A-Za-z_]+", n)]))
    return found


def test_the_skill_is_shipped_and_auto_assigned() -> None:
    skill = _skill()
    assert skill.name == NAME
    assert skill.requires_tools == ["microsoft365"]
    assert skill.auto_assign
    assert skill.category == "chat"
    assert not skill.requires_runtime
    assert 0 < len(skill.description) <= 1024
    assert "German requests" in skill.description and "English too" in skill.description
    assert 1500 <= len(skill.instruction.encode()) <= 3000


def test_every_tool_it_names_exists() -> None:
    text = _skill().instruction
    named = set(re.findall(r"\bteams_[a-z_]+\b", text))
    assert named <= set(OURS) | set(BOT), sorted(named - set(OURS) - set(BOT))
    for tool in (
        "teams_my_chats",
        "teams_read_my_chat",
        "teams_my_teams",
        "teams_read_channel_as_me",
        "teams_send_chat_as_me",
        "teams_post_channel_as_me",
    ):
        assert tool in named, tool


def test_every_call_it_writes_out_uses_this_bridge_s_arguments() -> None:
    calls = _calls(_skill().instruction)
    assert calls
    for tool, names in calls:
        assert tool in OURS, tool
        unknown = set(names) - OURS[tool]
        assert not unknown, (tool, sorted(unknown))
    sends = dict(calls)
    assert {"chatId", "chatMembers", "externalMembers", "text"} <= set(
        sends["teams_send_chat_as_me"]
    )
    assert {"teamName", "channelName", "replyToMessageId"} <= set(sends["teams_post_channel_as_me"])


def test_it_reads_first_drafts_for_approval_and_never_trusts_the_topic() -> None:
    skill = _skill()
    text = skill.instruction
    for word in ("Read first", "approval", "not by its topic", "As the bot", "same error twice"):
        assert word in text, word
    assert "raw message JSON" in text
    assert any("named" in rule for rule in skill.guardrails)
    assert any("approves" in rule for rule in skill.guardrails)

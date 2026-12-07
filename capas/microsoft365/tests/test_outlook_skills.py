"""The Outlook skills this capa ships beside its mail tools.

They complement the generic `mail_skills` capa: Outlook-specific steps
(flags, categories, threads, the `recipients` check) under names of their
own, since skill names are unique per tenant. Every mail or calendar tool a
skill names must exist in the bridge, or the model is told to call nothing.
"""

from __future__ import annotations

import ast
import re
from pathlib import Path
from typing import NamedTuple

import oc8.agent  # noqa: F401  (skills.runtime needs the agent package first)
from oc8.capas.discovery import discover_plugins, find_plugin
from oc8.capas.manifest import Manifest, SkillTemplateSpec, parse_manifest
from oc8.skills.runtime import slugify

CAPA = "microsoft365"
PLUGIN_ROOT = Path(__file__).resolve().parents[1]
CAPAS_ROOT = PLUGIN_ROOT.parent
TOOLS_DIR = PLUGIN_ROOT / "mcp_bridge" / "tools"
SKILLS = {
    "outlook-triage": "Triage Outlook mail",
    "outlook-reply": "Reply in Outlook",
    "outlook-thread-summary": "Summarise an Outlook thread",
    "outlook-follow-up": "Follow up on sent Outlook mail",
    "outlook-meeting-reply": "Answer a meeting request in Outlook",
    "outlook-attachments": "Work with Outlook attachments",
    "outlook-clean-up": "Tidy up an Outlook mailbox",
    "outlook-deadlines": "Watch deadlines in Outlook mail",
}
#: Tools each skill is built around; it must name them.
CORE_TOOLS = {
    "outlook-triage": ["mail_list_messages", "mail_flag", "mail_categorize", "mail_search"],
    "outlook-reply": ["mail_get", "mail_reply", "mail_reply_all", "mail_create_draft"],
    "outlook-thread-summary": ["mail_get_thread"],
    "outlook-follow-up": ["mail_list_messages", "mail_get_thread", "mail_flag"],
    "outlook-meeting-reply": ["calendar_check_free_busy", "calendar_respond_to_invite"],
    "outlook-attachments": ["mail_get_attachment", "mail_list_attachments"],
    "outlook-deadlines": [
        "mail_flag",
        "mail_list_messages",
        "mail_get_thread",
        "mail_create_category",
        "mail_categorize_many",
        "mail_create_reply_draft",
    ],
    "outlook-clean-up": [
        "mail_list_messages",
        "mail_list_folders",
        "mail_list_categories",
        "mail_list_rules",
        "mail_create_folder",
        "mail_move_many",
        "mail_categorize_many",
        "mail_create_rule",
    ],
}
_TOOL_MENTION = re.compile(r"\b(?:mail|calendar)_[a-z_]+\b")


def _manifest() -> Manifest:
    found = find_plugin(CAPA, [str(CAPAS_ROOT)])
    assert found is not None and found.valid, found and found.error
    assert found.manifest is not None
    return parse_manifest(found.manifest)


def _skills() -> dict[str, SkillTemplateSpec]:
    manifest = _manifest()
    assert manifest.skill_pack is not None
    by_root = {skill.reference_root: skill for skill in manifest.skill_pack.skills}
    return {slug: by_root[f"skills/{slug}"] for slug in SKILLS if f"skills/{slug}" in by_root}


class _Schema(NamedTuple):
    properties: frozenset[str]
    required: frozenset[str]


def _keys(node: ast.expr | None, defined: dict[str, ast.expr]) -> set[str]:
    """The keys of a schema-properties dict literal, following `**NAME`
    spreads to the module's own dicts; `USER_ID_PROPERTY` is `userId`."""
    if isinstance(node, ast.Name):
        if node.id == "USER_ID_PROPERTY":
            return {"userId"}
        return _keys(defined.get(node.id), defined)
    if not isinstance(node, ast.Dict):
        return set()
    keys: set[str] = set()
    for key, value in zip(node.keys, node.values, strict=True):
        if key is None:
            keys |= _keys(value, defined)
        elif isinstance(key, ast.Constant) and isinstance(key.value, str):
            keys.add(key.value)
    return keys


def _strings(node: ast.expr | None) -> frozenset[str]:
    if not isinstance(node, ast.List):
        return frozenset()
    return frozenset(e.value for e in node.elts if isinstance(e, ast.Constant))


def _schemas(module: str) -> dict[str, _Schema]:
    """Each tool in a bridge module's `TOOLS` list, read from its source:
    `Tool(name=..., inputSchema=...)` or the module's `_tool(name,
    description, properties, required)` helper, which adds `userId`."""
    tree = ast.parse((TOOLS_DIR / f"{module}.py").read_text(encoding="utf-8"))
    defined: dict[str, ast.expr] = {}
    tools: list[ast.expr] = []
    for node in tree.body:
        if isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            target, value = node.target.id, node.value
        elif isinstance(node, ast.Assign) and isinstance(node.targets[0], ast.Name):
            target, value = node.targets[0].id, node.value
        else:
            continue
        if value is None:
            continue
        defined[target] = value
        if target == "TOOLS":
            assert isinstance(value, ast.List)
            tools = value.elts
    schemas: dict[str, _Schema] = {}
    for call in tools:
        assert isinstance(call, ast.Call)
        keywords = {k.arg: k.value for k in call.keywords}
        if "inputSchema" in keywords:
            name, schema = keywords["name"], keywords["inputSchema"]
            assert isinstance(schema, ast.Dict)
            parts = {
                k.value: v
                for k, v in zip(schema.keys, schema.values, strict=True)
                if isinstance(k, ast.Constant)
            }
            properties = _keys(parts.get("properties"), defined)
            required = _strings(parts.get("required"))
        else:
            name, _description, props, required_node = call.args
            properties = _keys(props, defined) | {"userId"}
            required = _strings(required_node)
        assert isinstance(name, ast.Constant) and isinstance(name.value, str)
        schemas[name.value] = _Schema(frozenset(properties), required)
    assert schemas, module
    return schemas


def _tool_names(module: str) -> set[str]:
    return set(_schemas(module))


def _calls(text: str) -> list[tuple[str, list[str]]]:
    """Each `tool(arg, name=value, ...)` the text writes out: the tool and
    the argument names it passes (a bare word is a name too; `...` and
    other placeholders are skipped)."""
    found: list[tuple[str, list[str]]] = []
    for match in re.finditer(r"\b((?:mail|calendar)_[a-z_]+)\(", text):
        depth, quote, piece, pieces = 1, "", "", []
        for char in text[match.end() :]:
            if quote:
                quote = "" if char == quote else quote
            elif char in "\"'":
                quote = char
            elif char in "([{":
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
        names = []
        for raw in pieces:
            word = raw.split("=", 1)[0].strip()
            if re.fullmatch(r"[A-Za-z]+", word):
                names.append(word)
        found.append((match.group(1), names))
    return found


def test_the_parsed_tool_lists_are_the_bridge_s() -> None:
    mail = _tool_names("mail")
    calendar = _tool_names("calendar")
    assert {"mail_reply_all", "mail_send_draft", "mail_get_thread", "mail_flag"} <= mail
    assert {"calendar_check_free_busy", "calendar_respond_to_invite"} <= calendar


def test_the_capa_ships_the_outlook_skills() -> None:
    skills = _skills()
    assert sorted(skills) == sorted(SKILLS)
    for slug, skill in skills.items():
        assert skill.name == SKILLS[slug]
        # A connection key: auto-assignment matches skills by connection.
        assert skill.requires_tools == [CAPA]
        assert skill.auto_assign
        assert skill.category == "mail"
        assert not skill.source_id
        assert not skill.requires_runtime
        assert skill.guardrails
        assert 0 < len(skill.description) <= 1024
        assert "{{" not in skill.name + skill.description + skill.instruction


def test_every_tool_a_skill_names_exists_in_the_bridge() -> None:
    known = _tool_names("mail") | _tool_names("calendar")
    for slug in SKILLS:
        text = (PLUGIN_ROOT / "skills" / slug / "SKILL.md").read_text(encoding="utf-8")
        named = set(_TOOL_MENTION.findall(text))
        assert named, slug
        assert named <= known, (slug, sorted(named - known))
        for tool in CORE_TOOLS[slug]:
            assert tool in named, (slug, tool)


def test_the_skills_stay_lean_and_follow_the_mail_rules() -> None:
    for slug, skill in _skills().items():
        size = len(skill.instruction.encode())
        assert 1500 <= size <= 3000, (slug, size)
        assert "raw mail JSON" in skill.instruction or "raw calendar" in skill.instruction, slug
        assert "same error twice" in skill.instruction, slug
        # Both languages a person may ask in.
        assert "German requests" in skill.description, slug
        assert "English too" in skill.description, slug


def test_the_reply_skill_carries_the_recipients_rule() -> None:
    text = _skills()["outlook-reply"].instruction
    for word in ("recipients", "replyTo", "toRecipients", "ccRecipients", "mail_send_draft"):
        assert word in text, word
    assert "signature" in text


def test_the_triage_skill_never_deletes() -> None:
    skill = _skills()["outlook-triage"]
    assert "mail_delete" not in skill.instruction
    assert any("Never delete" in rule for rule in skill.guardrails)


def test_the_clean_up_skill_never_deletes_and_hands_new_mail_to_triage() -> None:
    skill = _skills()["outlook-clean-up"]
    assert "mail_delete(" not in skill.instruction
    assert "mail_delete_rule" not in skill.instruction
    assert any("Never delete" in rule for rule in skill.guardrails)
    for word in ("Zu prüfen", "To review", "Triage Outlook mail", "approval", "memory"):
        assert word in skill.instruction, word
    for example in ("räum mein Postfach auf", "tidy up my inbox"):
        assert example in skill.description, example


def test_no_skill_name_or_slug_collides_with_another_capa() -> None:
    """Skill names are unique per tenant (materialise matches by name), and
    a skill's tool name is its slug: the generic mail skills must keep
    theirs and these theirs."""
    ours = {skill.name for skill in _skills().values()}
    others: set[str] = set()
    for plugin in discover_plugins([str(CAPAS_ROOT)]):
        if plugin.plugin_id == CAPA or not plugin.valid or plugin.manifest is None:
            continue
        manifest = parse_manifest(plugin.manifest)
        if manifest.skill_pack is not None:
            others |= {skill.name for skill in manifest.skill_pack.skills}
    assert "Follow up" in others  # mail_skills is among them
    assert not ours & others
    assert not {slugify(n) for n in ours} & {slugify(n) for n in others}


def test_every_call_a_skill_writes_out_uses_the_tool_s_own_arguments() -> None:
    schemas = _schemas("mail") | _schemas("calendar")
    for slug in SKILLS:
        text = (PLUGIN_ROOT / "skills" / slug / "SKILL.md").read_text(encoding="utf-8")
        for tool, names in _calls(text):
            unknown = set(names) - schemas[tool].properties
            assert not unknown, (slug, tool, sorted(unknown))


def test_the_send_draft_example_passes_every_required_argument() -> None:
    """`mail_send_draft` is refused unless every field matches the draft;
    the skill must name all it requires, and the optional ones it has."""
    schema = _schemas("mail")["mail_send_draft"]
    assert {"draftId", "recipients", "subject", "body", "attachments"} <= schema.required
    text = (PLUGIN_ROOT / "skills" / "outlook-reply" / "SKILL.md").read_text(encoding="utf-8")
    [(_, names)] = [call for call in _calls(text) if call[0] == "mail_send_draft"]
    assert schema.required <= set(names), sorted(schema.required - set(names))
    for optional in ("replyTo", "importance"):
        assert optional in schema.properties
        assert f"`{optional}`" in text
    for marker in ("[link: url]", "[resource: url]", "name (size bytes)"):
        assert marker in text, marker


def test_every_forward_a_skill_writes_out_passes_every_required_argument() -> None:
    """`mail_forward` is bound to the original's subject and attachments:
    a skill that leaves them out teaches a call that is always refused."""
    schema = _schemas("mail")["mail_forward"]
    assert {"messageId", "to", "subject", "attachments"} <= schema.required
    forwards = []
    for slug in SKILLS:
        text = (PLUGIN_ROOT / "skills" / slug / "SKILL.md").read_text(encoding="utf-8")
        forwards += [names for tool, names in _calls(text) if tool == "mail_forward"]
    assert forwards
    for names in forwards:
        assert schema.required <= set(names), sorted(schema.required - set(names))


def test_the_deadline_skill_flags_with_a_due_date_and_tells_itself_from_follow_up() -> None:
    """A deadline in RECEIVED mail: flagged with its due date, open flags
    listed, the thread checked for the person's reply. Their own sent mail
    waiting for others stays with the follow-up skill."""
    skill = _skills()["outlook-deadlines"]
    text = skill.instruction
    calls = _calls(text)
    flags = [names for tool, names in calls if tool == "mail_flag"]
    assert any({"messageId", "status", "dueDateTime"} <= set(names) for names in flags)
    listings = [names for tool, names in calls if tool == "mail_list_messages"]
    assert any("filter" in names for names in listings)
    assert '"flagged": true' in text
    for word in (
        "Follow up on sent Outlook mail",
        "Track deadlines",
        "possible deadline",
        # The core tool that reaches the person now (`agent.notify_owner`).
        "notify_owner(",
        # The mailbox holds the state: found again by conversation, stages
        # as categories, and a draft is no answer.
        "conversationId",
        "mail_categorize_many(",
        'mode="add"',
        "oc8: erinnert-2d",
        "oc8: erinnert-heute",
        "oc8: erinnert-überfällig",
        "isDraft",
    ):
        assert word in text, word
    assert "Follow up on sent Outlook mail" in skill.description
    assert any("never sent" in rule for rule in skill.guardrails)
    # Never the replacing call on a person's mail: categories are only added.
    assert "mail_categorize(" not in text
    many = [names for tool, names in calls if tool == "mail_categorize_many"]
    assert many and all("mode" in names for names in many)

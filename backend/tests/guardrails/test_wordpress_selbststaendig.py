"""The shipped wordpress capa under "Selbstständig": outward ranks above
irreversible and destructive in `classify_tier`, and Selbstständig lets
outward run on its own, so the capa's `selbststaendig_suggestions` are what
hold publishing, live edits, comment replies and the generic write for a
person. Runs the real manifest through the catalogue, the Copilot's
suggestion rules and the evaluator, as a hire would."""

from __future__ import annotations

from pathlib import Path

import pytest

from oc8.capas.discovery import find_plugin
from oc8.capas.manifest import ToolPackConnection, parse_manifest
from oc8.copilot.guardrail_rules import selbststaendig_rules
from oc8.guardrails.catalog import ConnectionActions, build_connection_actions
from oc8.guardrails.evaluate import basic_state, static_state
from oc8.guardrails.model import GuardrailSet, RuleStatus, rule_hash

_PLUGINS_DIR = Path(__file__).resolve().parents[3] / "capas"
HELD = [
    "wordpress_publish_post",
    "wordpress_update_published_post",
    "wordpress_reply_comment",
    "wordpress_api_write",
    "wordpress_update_menu_item",
]


def _connection() -> ToolPackConnection:
    found = find_plugin("wordpress", [str(_PLUGINS_DIR)])
    assert found is not None and found.valid, found and found.error
    assert found.manifest is not None
    manifest = parse_manifest(found.manifest)
    assert manifest.tool_pack is not None
    return manifest.tool_pack.connections[0]


def _actions() -> ConnectionActions:
    conn = _connection()
    return build_connection_actions(
        "wordpress",
        label="WordPress",
        scopes=conn.scopes if isinstance(conn.scopes, dict) else None,
        config=conn.config,
        tool_labels=conn.tool_labels,
        guardrail_attributes=conn.guardrail_attributes,
        value_spec=False,
        listing=None,
        suggestions=conn.selbststaendig_suggestions,
        capa=True,
        focus_spec=conn.config.get("focus_spec"),
    )


def _selbststaendig() -> tuple[GuardrailSet, dict[str, RuleStatus]]:
    rules = [r.rule(accepted=True) for r in selbststaendig_rules([_actions()], taken=[])]
    gs = GuardrailSet(basic="selbststaendig", rules=rules)
    statuses = {
        r.id: RuleStatus(rule_hash=rule_hash(r), check="checkable", detail={}) for r in rules
    }
    return gs, statuses


def test_outward_tools_would_run_on_their_own_without_the_suggestions() -> None:
    entries = {a.tool: a for a in _actions().actions}
    for tool in HELD:
        assert entries[tool].tier == "outward", tool
        assert basic_state("selbststaendig", entries[tool].tier) == "auto", tool


@pytest.mark.parametrize("tool", HELD)
def test_selbststaendig_holds_publishing_replies_and_the_generic_write(tool: str) -> None:
    gs, statuses = _selbststaendig()
    entry = next(a for a in _actions().actions if a.tool == tool)
    verdict = static_state(
        gs, statuses, connection="wordpress", tool=tool, tier=entry.tier, right=entry.right
    )
    assert verdict.state == "approval", tool


@pytest.mark.parametrize("tool", ["wordpress_create_post", "wordpress_update_post"])
def test_selbststaendig_leaves_draft_work_on_its_own(tool: str) -> None:
    gs, statuses = _selbststaendig()
    entry = next(a for a in _actions().actions if a.tool == tool)
    verdict = static_state(
        gs, statuses, connection="wordpress", tool=tool, tier=entry.tier, right=entry.right
    )
    assert verdict.state == "auto", tool


def test_the_suggestions_never_forbid_anything() -> None:
    """The owner wants every tool reachable, with a person approving."""
    rules = selbststaendig_rules([_actions()], taken=[])
    assert sorted(r.scope.tool or "" for r in rules) == sorted(HELD)
    assert {r.state for r in rules} == {"approval"}

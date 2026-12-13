"""The reserved rule origin `learned`: a rule from an accepted suggestion. A
save keeps it unchanged or not at all, and it never changes the rule's hash."""

from __future__ import annotations

from typing import Any

import pytest

from oc8.guardrails.model import GuardrailRule, GuardrailSet, parse_guardrails, rule_hash
from oc8.guardrails.validate import RuleRefused, parse_for_save


def _rule(rule_id: str, **more: Any) -> dict[str, Any]:
    return {
        "id": rule_id,
        "scope": {"connection": "email", "tool": "send_email"},
        "state": "auto",
        "accepted": True,
        **more,
    }


def _set(*rules: dict[str, Any]) -> dict[str, Any]:
    return {"schema_version": 1, "basic": "ausgewogen", "rules": list(rules)}


def test_save_refuses_a_new_learned_rule() -> None:
    with pytest.raises(RuleRefused) as e:
        parse_for_save(_set(_rule("l1", origin="learned")), stored=GuardrailSet())
    assert e.value.code == "invalid_rule" and "'learned'" in e.value.detail


def test_save_keeps_an_unchanged_learned_rule() -> None:
    stored = parse_guardrails(_set(_rule("l1", origin="learned")), strict=True)
    kept = parse_for_save(_set(_rule("l1", origin="learned")), stored=stored)
    assert kept.rules[0].origin == "learned"


def test_save_refuses_a_changed_learned_rule() -> None:
    stored = parse_guardrails(_set(_rule("l1", origin="learned")), strict=True)
    with pytest.raises(RuleRefused) as e:
        parse_for_save(_set(_rule("l1", origin="learned", state="approval")), stored=stored)
    assert e.value.code == "invalid_rule"


def test_origin_does_not_change_the_hash() -> None:
    learned = GuardrailRule.model_validate(_rule("l1", origin="learned"))
    user = GuardrailRule.model_validate(_rule("l1", origin="user"))
    assert rule_hash(learned) == rule_hash(user)


def test_older_releases_read_a_learned_rule_as_broken_not_looser() -> None:
    """0.67 does not know `learned`: it reads such a rule as invalid, salvages
    a `never` and marks the set broken. This documents the rollback."""
    raw = _set(
        _rule("l1", origin="unknown", state="never"),
        _rule("l2", origin="unknown", state="auto"),
    )
    gs = parse_guardrails(raw, strict=False)
    assert gs.broken
    assert [(r.id, r.state) for r in gs.rules] == [("l1", "never")]

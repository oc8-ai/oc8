"""Which cards may offer "Immer erlauben": only a plain hold -- one the basic
setting or a rule's plain state raised -- never one a condition, doubt, a
rule not yet in effect, an admin limit or a skill threshold raised, and never
a delete, irreversible or outward call."""

from __future__ import annotations

import uuid
from typing import Any

import pytest

from oc8 import models as m
from oc8.approvals.allow_rules import rule_eligible
from oc8.guardrails.card_rule import ELIGIBLE_SOURCES, card_guardrail, rule_offered


def card(
    *,
    source: str | None = "basic",
    tier: str = "write",
    connection: str | None = "email",
    tool: str = "mail_draft",
    member_owned: bool = True,
    scope: str | None = None,
) -> m.ApprovalRequest:
    payload: dict[str, Any] = {
        "tool": tool,
        "arguments": {},
        "risk_tier": tier,
        "connection_id": str(uuid.uuid4()) if connection else None,
    }
    if source is not None:
        payload["guardrail"] = {
            "source": source,
            "rule_id": None,
            "state": "approval",
            **({"connection": connection, "tool": tool} if connection else {}),
        }
    if scope is not None:
        payload["scope"] = scope
    if member_owned:
        payload["direct_access"] = {
            "member_id": str(uuid.uuid4()),
            "decider": "member",
            "account": "organisation" if connection else None,
        }
    return m.ApprovalRequest(
        tenant_id=uuid.uuid4(),
        agent_id=uuid.uuid4(),
        action_type="tool_send",
        title="t",
        status="pending",
        payload=payload,
    )


def test_eligible_sources_are_the_plain_holds() -> None:
    assert ELIGIBLE_SOURCES == frozenset({"basic", "row", "rule"})


@pytest.mark.parametrize("source", ["basic", "row", "rule"])
def test_card_from_a_plain_hold_is_eligible(source: str) -> None:
    assert rule_eligible(card(source=source))
    assert rule_offered(card(source=source, member_owned=False))


@pytest.mark.parametrize(
    "source", ["condition", "doubt", "strict", "admin", "skill", "broken", "risk_floor"]
)
def test_card_from_source_not_eligible(source: str) -> None:
    assert not rule_eligible(card(source=source))
    assert not rule_offered(card(source=source))


@pytest.mark.parametrize("account", ["own", None])
def test_a_change_on_the_persons_own_login_is_not_eligible(account: str | None) -> None:
    """Nor one whose card does not say whose login it is about."""
    approval = card()
    assert rule_eligible(approval)
    direct = {**approval.payload["direct_access"], "account": account}
    approval.payload = {**approval.payload, "direct_access": direct}
    assert not rule_eligible(approval)


def test_card_without_a_guardrail_source_is_not_eligible() -> None:
    """A card raised before cards named their source: nothing says it was a
    plain hold, so it offers nothing (fail safe)."""
    assert not rule_eligible(card(source=None))
    assert not rule_offered(card(source=None))


@pytest.mark.parametrize("tier", ["outward", "destructive", "irreversible", "read"])
def test_outward_and_delete_tier_never_eligible(tier: str) -> None:
    assert not rule_eligible(card(tier=tier))
    assert not rule_offered(card(tier=tier))
    assert not rule_offered(card(tier=tier, member_owned=False))


def test_a_core_tool_card_offers_only_the_personal_rule() -> None:
    """No connection: no agent rule can name it."""
    core = card(connection=None, tool="memory_note")
    assert rule_eligible(core)
    assert not rule_offered(core)


def test_a_web_ask_stays_a_personal_offer() -> None:
    web = card(source="web_access", connection=None, tool="fetch_url", scope="example.org")
    assert rule_eligible(web)
    assert not rule_offered(web)
    # The marker without a host is no web ask.
    assert not rule_eligible(card(source="web_access", connection=None, tool="fetch_url"))


def test_a_department_card_offers_no_personal_rule() -> None:
    """A personal rule answers only its member's own card."""
    dept = card(member_owned=False)
    assert not rule_eligible(dept)
    assert rule_offered(dept)


class _Gate:
    def __init__(self, effect: str, rule: str = "", scope: str | None = None) -> None:
        self.effect, self.rule, self.scope = effect, rule, scope


def test_card_guardrail_names_the_rules_verdict_and_the_action() -> None:
    ctx = {"guardrail": {"source": "row", "rule_id": "r1", "state": "approval"}}
    assert card_guardrail(ctx, connection="email", tool="mail_draft") == {
        "source": "row",
        "rule_id": "r1",
        "state": "approval",
        "connection": "email",
        "tool": "mail_draft",
    }


def test_card_guardrail_of_the_gates_own_asks() -> None:
    assert card_guardrail({}, connection=None, tool="note", gate=_Gate("ask")) == {
        "source": "basic"
    }
    assert card_guardrail(
        {}, connection=None, tool="fetch_url", gate=_Gate("ask", "web_access", "example.org")
    ) == {"source": "web_access"}
    assert card_guardrail({}, connection=None, tool="note", gate=None) is None
    assert card_guardrail({}, connection=None, tool="note", gate=_Gate("allow")) is None

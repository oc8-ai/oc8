"""B0 judges a connection call with the record values its lookups found and
the own actions it is: without a lookup a record field is doubt, and a call
that is no own action is judged by the generic tool's rules."""

from __future__ import annotations

import uuid
from typing import Any

from oc8 import models as m
from oc8.agent.harness.stages.b_authorize import authorize
from oc8.authz.pdp import Effect
from oc8.guardrails.compare import FieldValue
from oc8.guardrails.facts import field_key
from oc8.guardrails.model import (
    CheckPath,
    FieldRef,
    GuardrailRule,
    RuleStatus,
    own_action_id,
    rule_hash,
)
from oc8.guardrails.runtime import GuardrailContext, context_from
from oc8.modelrouter import ToolCall

OPEN = {"enabled": True, "read": True, "modify": True}
SCOPES = {"read": ["mail_get"], "modify": ["mail_send", "mail_draft"]}
CHECK_PATH: dict[str, Any] = {
    "read_tool": "mail_get",
    "from_call": {"record_id": "record_id"},
    "id_arg": "record_id",
    "response_id": "id",
    "field": "amount",
}
KEY = field_key(FieldRef(source="record", check_path=CheckPath.model_validate(CHECK_PATH)))
OWN_MATCH = {"to": "boss@x.de"}
OWN_ID = own_action_id("mail", "mail_draft", OWN_MATCH)
OWN_ACTION = {
    "id": OWN_ID,
    "label": "Entwurf an den Chef",
    "connection": "mail",
    "tool": "mail_draft",
    "match": OWN_MATCH,
}


def _agent() -> m.Agent:
    return m.Agent(
        id=uuid.uuid4(),
        tenant_id=uuid.uuid4(),
        department_id=uuid.uuid4(),
        name="A",
        mission="m",
        narrowing={"tools": {"mail": OPEN}},
        definition={},
        presentation={},
        is_team_lead=False,
        is_tenant_assistant=False,
    )


def _ctx(
    *rules: dict[str, Any], own_actions: list[dict[str, Any]] | None = None
) -> GuardrailContext:
    guardrails: dict[str, Any] = {"schema_version": 1, "basic": "ausgewogen", "rules": list(rules)}
    if own_actions:
        guardrails["own_actions"] = own_actions
    statuses = {
        r["id"]: RuleStatus(rule_hash(GuardrailRule.model_validate(r)), "checkable", {})
        for r in rules
    }
    return context_from(
        payload={"guardrails": guardrails, "narrowing": {"tools": {"mail": OPEN}}},
        frame={},
        statuses=statuses,
        agent_threshold_eur=None,
    )


RECORD_RULE = {
    "id": "r1",
    "scope": {"connection": "mail", "tool": "mail_send"},
    "state": "auto",
    "accepted": True,
    "conditions": [
        {
            "field": {"source": "record", "check_path": CHECK_PATH},
            "type": "number",
            "op": "gt",
            "value": 2000,
            "then": "approval",
        }
    ],
}
SEND = ToolCall(id="1", name="mail_send", arguments={"record_id": 1})


def _decide(tc: ToolCall, ctx: GuardrailContext, **kw: Any) -> Any:
    return authorize(
        _agent(),
        tc,
        frame={},
        guardrails=ctx,
        tier="write",
        input_schema=None,
        connection_key="mail",
        tool_scopes=SCOPES,
        **kw,
    )


def test_record_value_decides_the_call() -> None:
    ctx = _ctx(RECORD_RULE)
    over = _decide(SEND, ctx, record_values={KEY: FieldValue(True, True, 3240.0)})
    assert over.effect is Effect.REQUIRE_APPROVAL
    under = _decide(SEND, ctx, record_values={KEY: FieldValue(True, True, 120.0)})
    assert under.effect is Effect.ALLOW


def test_without_record_values_it_is_doubt() -> None:
    assert _decide(SEND, _ctx(RECORD_RULE)).effect is Effect.REQUIRE_APPROVAL


def test_the_reason_never_carries_the_value() -> None:
    d = _decide(SEND, _ctx(RECORD_RULE), record_values={KEY: FieldValue(True, True, 3240.0)})
    assert d.effect is Effect.REQUIRE_APPROVAL
    assert "3240" not in (d.reason or "")


def _own_rule(state: str) -> dict[str, Any]:
    return {
        "id": "o1",
        "scope": {"connection": "mail", "tool": "mail_draft", "own_action": OWN_ID},
        "state": state,
        "accepted": True,
    }


def test_an_own_action_call_is_judged_by_its_own_rule() -> None:
    generic = {
        "id": "g1",
        "scope": {"connection": "mail", "tool": "mail_draft"},
        "state": "approval",
        "accepted": True,
    }
    ctx = _ctx(generic, _own_rule("auto"), own_actions=[OWN_ACTION])
    own = ToolCall(id="1", name="mail_draft", arguments={"to": "boss@x.de"})
    assert _decide(own, ctx).effect is Effect.ALLOW
    near_miss = ToolCall(id="1", name="mail_draft", arguments={"to": "Boss@x.de"})
    assert _decide(near_miss, ctx).effect is Effect.REQUIRE_APPROVAL


def test_a_call_that_is_no_own_action_is_judged_by_the_generic_row() -> None:
    """The interim floor is gone: an own-action rule says nothing about a
    call that is not that own action, so the generic `auto` decides it."""
    generic = {
        "id": "g1",
        "scope": {"connection": "mail", "tool": "mail_draft"},
        "state": "auto",
        "accepted": True,
    }
    ctx = _ctx(generic, _own_rule("never"), own_actions=[OWN_ACTION])
    other = ToolCall(id="1", name="mail_draft", arguments={"to": "someone@x.de"})
    assert _decide(other, ctx).effect is Effect.ALLOW
    own = ToolCall(id="1", name="mail_draft", arguments={"to": "boss@x.de"})
    assert _decide(own, ctx).effect is Effect.DENY

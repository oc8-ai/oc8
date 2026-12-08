"""B0 decides every connection call by the agent's guardrail rules; core
tools keep their own branches."""

from __future__ import annotations

import uuid
from typing import Any

import pytest

from oc8 import models as m
from oc8.agent.harness.stages.b_authorize import authorize
from oc8.authz.pdp import NOT_THIS_CONNECTION, Effect
from oc8.chat.modes import MODE_WITHHELD, MODES
from oc8.guardrails.model import GuardrailRule, RuleStatus, rule_hash
from oc8.guardrails.runtime import GuardrailContext, context_from, rules_decided
from oc8.modelrouter import ToolCall

OPEN = {"enabled": True, "read": True, "modify": True}
SCOPES = {"read": ["mail_read", "read_resource"], "modify": ["mail_send", "mail_delete"]}


def _agent(**kw: Any) -> m.Agent:
    return m.Agent(
        id=uuid.uuid4(),
        tenant_id=uuid.uuid4(),
        department_id=uuid.uuid4(),
        name="A",
        mission="m",
        narrowing={"tools": {"mail": OPEN}},
        definition={},
        presentation={},
        is_team_lead=kw.pop("is_team_lead", False),
        is_tenant_assistant=False,
        **kw,
    )


def _ctx(*rules: dict[str, Any], basic: str = "ausgewogen") -> GuardrailContext:
    payload = {
        "guardrails": {"schema_version": 1, "basic": basic, "rules": list(rules)},
        "narrowing": {"tools": {"mail": OPEN}},
    }
    statuses = {
        r["id"]: RuleStatus(rule_hash(GuardrailRule.model_validate(r)), "checkable", {})
        for r in rules
    }
    return context_from(payload=payload, frame={}, statuses=statuses, agent_threshold_eur=None)


def _rule(rid: str, scope: dict[str, Any], state: str) -> dict[str, Any]:
    return {"id": rid, "scope": scope, "state": state, "accepted": True}


def _decide(tc: ToolCall, ctx: GuardrailContext, *, tier: Any = "outward", **kw: Any) -> Any:
    return authorize(
        kw.pop("agent", None) or _agent(),
        tc,
        frame={},
        guardrails=ctx,
        tier=tier,
        input_schema=kw.pop("input_schema", None),
        connection_key=kw.pop("connection_key", "mail"),
        tool_scopes=kw.pop("tool_scopes", SCOPES),
        **kw,
    )


def test_connection_tool_decided_by_rules() -> None:
    send = ToolCall(id="1", name="mail_send", arguments={"to": "a@b.de"})
    never = _ctx(_rule("r1", {"connection": "mail", "tool": "mail_send"}, "never"))
    d = _decide(send, never)
    assert d.effect is Effect.DENY and d.reason_code == "guardrail_never"

    approval = _ctx(_rule("r1", {"connection": "mail", "tool": "mail_send"}, "approval"))
    d = _decide(send, approval)
    assert d.effect is Effect.REQUIRE_APPROVAL and rules_decided(d)

    auto = _ctx(_rule("r1", {"connection": "mail", "tool": "mail_send"}, "auto"))
    d = _decide(send, auto)
    assert d.effect is Effect.ALLOW and rules_decided(d)


def test_the_tier_given_is_the_tier_judged() -> None:
    """The basic setting is applied to the tier the caller passes: the same
    call is allowed as a write and held as an outward one."""
    send = ToolCall(id="1", name="mail_send", arguments={})
    assert _decide(send, _ctx(), tier="write").effect is Effect.ALLOW
    assert _decide(send, _ctx(), tier="outward").effect is Effect.REQUIRE_APPROVAL


def test_input_schema_decides_which_conditions_apply() -> None:
    cond_rule = {
        "id": "r1",
        "scope": {"connection": "mail"},
        "state": None,
        "accepted": True,
        "conditions": [
            {
                "field": {"source": "arg", "path": "amount"},
                "type": "number",
                "op": "gt",
                "value": 5,
                "then": "approval",
            }
        ],
    }
    send = ToolCall(id="1", name="mail_send", arguments={})
    ctx = _ctx(cond_rule, basic="selbststaendig")
    # Unknown schema: the field may apply, its value is missing -> doubt.
    assert _decide(send, ctx).effect is Effect.REQUIRE_APPROVAL
    # The tool declares no such field: the condition does not apply.
    schema = {"type": "object", "properties": {"to": {"type": "string"}}}
    assert _decide(send, ctx, input_schema=schema).effect is Effect.ALLOW


def test_read_resource_decided_as_read() -> None:
    tc = ToolCall(id="1", name="read_resource", arguments={"connection": "mail", "uri": "x://1"})
    # Vorsichtig asks for every change, never for a read.
    d = _decide(tc, _ctx(basic="vorsichtig"), tier="write")
    assert d.effect is Effect.ALLOW
    assert d.context["guardrail"]["source"] == "basic"
    read_never = _ctx(_rule("r1", {"kind": "read"}, "never"))
    assert _decide(tc, read_never).effect is Effect.DENY
    unassigned = ToolCall(
        id="1", name="read_resource", arguments={"connection": "odoo", "uri": "x"}
    )
    d = _decide(unassigned, _ctx())
    assert d.effect is Effect.DENY and d.reason_code == "connection_not_in_frame"


def test_core_tools_unchanged() -> None:
    never_all = _ctx(_rule("r1", {"connection": "mail"}, "never"))
    ask = ToolCall(id="1", name="ask_user", arguments={"question": "?"})
    assert _decide(ask, never_all, tier="read").effect is Effect.ALLOW

    target = uuid.uuid4()
    delegate = ToolCall(
        id="2", name="delegate_task", arguments={"agent_id": str(target), "task_text": "do it"}
    )
    assert _decide(delegate, never_all, tier="write").effect is Effect.DENY
    lead = _agent(is_team_lead=True)
    assert _decide(delegate, never_all, tier="write", agent=lead).effect is Effect.ALLOW

    memory = ToolCall(id="3", name="memory_write", arguments={"content": "", "tier": "personal"})
    d = _decide(memory, never_all, tier="write")
    assert d.effect is Effect.DENY and d.reason == "content must not be empty"


def test_core_tool_without_branch_is_judged_by_its_posture() -> None:
    """A core tool with no branch is decided against the run's bound
    connection; an ALLOW there leaves the posture to the gate."""
    todo = ToolCall(id="1", name="todo_write", arguments={"todos": []})
    d = _decide(todo, _ctx(), tier="read")
    assert d.effect is Effect.ALLOW and not rules_decided(d)
    d = _decide(todo, _ctx(), tier="read", connection_key="odoo")
    assert d.effect is Effect.DENY and d.reason_code == NOT_THIS_CONNECTION


def test_mode_refusal_still_first() -> None:
    auto = _ctx(_rule("r1", {"connection": "mail"}, "auto"))
    send = ToolCall(id="1", name="mail_send", arguments={})
    d = _decide(send, auto, chat_mode=MODES["plan"])
    assert d.effect is Effect.DENY and d.reason_code == MODE_WITHHELD


@pytest.mark.parametrize("connection_key", [None])
def test_no_connection_is_denied(connection_key: str | None) -> None:
    send = ToolCall(id="1", name="mail_send", arguments={})
    d = _decide(send, _ctx(), connection_key=connection_key)
    assert d.effect is Effect.DENY


def _pending_auto() -> GuardrailContext:
    """A connection `auto` rule with no check status: not in effect, strict."""
    payload = {
        "guardrails": {
            "schema_version": 1,
            "basic": "ausgewogen",
            "rules": [_rule("p1", {"connection": "mail"}, "auto")],
        },
        "narrowing": {"tools": {"mail": OPEN}},
    }
    return context_from(payload=payload, frame={}, statuses={}, agent_threshold_eur=None)


def _broken() -> GuardrailContext:
    payload = {
        "guardrails": {
            "schema_version": 1,
            "basic": "ausgewogen",
            "rules": [{"id": "bad", "scope": {"connection": "mail"}, "state": "maybe"}],
        },
        "narrowing": {"tools": {"mail": OPEN}},
    }
    ctx = context_from(payload=payload, frame={}, statuses={}, agent_threshold_eur=None)
    assert ctx.rules.broken
    return ctx


CORE_CALLS = [
    ToolCall(id="1", name="todo_write", arguments={"todos": []}),
    ToolCall(id="2", name="search_memory", arguments={"query": "x"}),
    ToolCall(id="3", name="fetch_url", arguments={"url": "https://example.com"}),
]


@pytest.mark.parametrize("case", ["approval", "pending_auto", "broken"])
@pytest.mark.parametrize("tc", CORE_CALLS, ids=[c.name for c in CORE_CALLS])
def test_a_core_tool_never_inherits_the_bound_connections_verdict(case: str, tc: ToolCall) -> None:
    """A core tool with no branch of its own is no call on the run's bound
    connection: a rule that holds that connection must not hold it. The B
    gate's basic posture judges it."""
    ctx = {
        "approval": lambda: _ctx(_rule("r1", {"connection": "mail"}, "approval")),
        "pending_auto": _pending_auto,
        "broken": _broken,
    }[case]()
    d = _decide(tc, ctx, tier="read")
    assert d.effect is Effect.ALLOW, d
    assert not rules_decided(d)


def test_a_skill_load_is_never_held_by_a_connection_rule() -> None:
    skill = ToolCall(id="1", name="skill_quote", arguments={})
    ctx = _ctx(_rule("r1", {"connection": "mail"}, "approval"))
    d = _decide(skill, ctx, tier="read", skill_tool_names=frozenset({"skill_quote"}))
    assert d.effect is Effect.ALLOW

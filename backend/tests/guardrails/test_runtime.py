"""`oc8.guardrails.runtime`: the one place every runtime asks how a
connection call is decided, offered and counted."""

from __future__ import annotations

import datetime as dt
import uuid
from collections.abc import Mapping
from typing import Any

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m
from oc8.agent.harness.stages.b_risk_tier import RiskTier
from oc8.authz.pdp import Effect, UsageLimit
from oc8.guardrails.compare import FieldValue
from oc8.guardrails.facts import CallFacts
from oc8.guardrails.model import (
    BasicSetting,
    GuardrailRule,
    RuleStatus,
    rule_hash,
)
from oc8.guardrails.runtime import (
    GUARDRAIL_CODES,
    GuardrailContext,
    assigned_policies,
    basic_posture,
    context_from,
    decide_connection_call,
    load_guardrail_context,
    offers,
    reachable,
    usage_limits,
)
from tests.conftest import AppSessionFactory

OPEN = {"enabled": True, "read": True, "modify": True}
VALUE = ("capa", "value_eur")


def rule(rid: str, scope: dict[str, Any], state: str | None, **extra: Any) -> dict[str, Any]:
    return {"id": rid, "scope": scope, "state": state, "accepted": True, **extra}


def value_cond(op: str, value: Any, then: str | None) -> dict[str, Any]:
    return {
        "field": {"source": "capa", "key": "value_eur"},
        "type": "number",
        "op": op,
        "value": value,
        "then": then,
    }


def payload(
    *rules: dict[str, Any], basic: BasicSetting = "ausgewogen", **tools: Any
) -> dict[str, Any]:
    return {
        "guardrails": {"schema_version": 1, "basic": basic, "rules": list(rules)},
        "narrowing": {"tools": {k: v for k, v in tools.items()} or {"mail": OPEN}},
        "definition": {},
    }


def checked(p: dict[str, Any]) -> dict[str, RuleStatus]:
    """Every rule of the payload checked for its exact version."""
    return {
        r["id"]: RuleStatus(
            rule_hash=rule_hash(GuardrailRule.model_validate(r)), check="checkable", detail={}
        )
        for r in p["guardrails"]["rules"]
    }


def ctx_of(p: dict[str, Any], frame: dict[str, Any] | None = None) -> GuardrailContext:
    return context_from(payload=p, frame=frame or {}, statuses=checked(p), agent_threshold_eur=None)


def facts(
    tier: RiskTier = "outward",
    *,
    connection: str = "mail",
    tool: str = "mail_send",
    right: str = "modify",
    value: float | None = None,
) -> CallFacts:
    return CallFacts(
        connection=connection,
        tool=tool,
        tier=tier,
        right="read" if right == "read" else "modify",
        values={VALUE: FieldValue(True, value is not None, value)},
    )


def decide(ctx: GuardrailContext, f: CallFacts | None = None, **kw: Any) -> Any:
    f = f or facts()
    return decide_connection_call(
        ctx,
        facts=f,
        skill_thresholds=kw.get("skill_thresholds", ()),
        value_eur=kw.get("value_eur"),
        attributes=kw.get("attributes", {}),
    )


# --- assignment ---------------------------------------------------------------


def test_unassigned_connection_denied_with_legacy_code() -> None:
    d = decide(ctx_of(payload()), facts(connection="odoo", tool="create"))
    assert d.effect is Effect.DENY
    assert d.reason_code == "connection_not_in_frame"


def test_disabled_narrowing_denies_with_legacy_code() -> None:
    d = decide(ctx_of(payload(mail={**OPEN, "enabled": False})))
    assert d.effect is Effect.DENY and d.reason_code == "connection_disabled"


def test_frame_only_connection_stays_assigned() -> None:
    """A department connection the agent never overrode is the agent's,
    as before: the old intersection granted it (`assignment_only`)."""
    frame = {"tools": {"odoo": {**OPEN, "approval_eur": 5}}}
    ctx = ctx_of(payload(), frame)
    assert set(ctx.assigned) == {"mail", "odoo"}
    d = decide(ctx, facts("write", connection="odoo", tool="write"))
    assert d.effect is Effect.ALLOW


def test_closed_frame_is_admin_floor_open_frame_is_dormant() -> None:
    restrictive = {"mail": {**OPEN, "approval_actions": ["mail_send"]}}
    p = payload(basic="selbststaendig")
    open_ctx = ctx_of(p, {"tools": restrictive})
    assert open_ctx.admin_frame is None
    assert decide(open_ctx).effect is Effect.ALLOW

    closed = {"closed": True, "tools": restrictive}
    closed_ctx = ctx_of(p, closed)
    assert closed_ctx.admin_frame == closed
    d = decide(closed_ctx)
    assert d.effect is Effect.REQUIRE_APPROVAL
    assert d.reason_code == "always_requires_approval"
    assert d.context["guardrail"]["source"] == "admin"


def test_closed_frame_denies_tool_it_does_not_list() -> None:
    closed = {"closed": True, "tools": {"mail": {**OPEN, "only": ["mail_read"]}}}
    p = payload(rule("r1", {"connection": "mail", "tool": "mail_send"}, "auto"))
    d = decide(ctx_of(p, closed))
    assert d.effect is Effect.DENY and d.reason_code == "tool_not_in_frame"


def test_open_frame_disabled_connection_denies_even_overriding_agent() -> None:
    frame = {"tools": {"mail": {**OPEN, "enabled": False}, "odoo": {**OPEN, "read": False}}}
    p = payload(mail=OPEN, odoo=OPEN)
    ctx = ctx_of(p, frame)
    d = decide(ctx)
    assert d.effect is Effect.DENY and d.reason_code == "connection_not_in_frame"
    # The open frame's rights stay dormant: they live in the rules now.
    read = decide(ctx, facts("read", connection="odoo", tool="search", right="read"))
    assert read.effect is Effect.ALLOW


def test_narrowing_only_surface_is_a_hard_floor() -> None:
    """A tool outside the narrowing's `only` list is denied and not offered,
    even where the rules would let it run on its own."""
    p = payload(
        rule("r1", {"connection": "mail", "tool": "mail_send"}, "auto"),
        mail={**OPEN, "only": ["mail_read"]},
    )
    ctx = ctx_of(p)
    d = decide(ctx)
    assert d.effect is Effect.DENY and d.reason_code == "tool_not_in_frame"
    assert not offers(ctx, connection="mail", tool="mail_send", tier="outward", right="modify")
    assert offers(ctx, connection="mail", tool="mail_read", tier="read", right="read")


def test_assigned_policies_closed_frame_is_the_intersection() -> None:
    closed = {"closed": True, "tools": {"mail": OPEN}}
    out = assigned_policies(closed, {"tools": {"mail": {**OPEN, "modify": False}, "x": OPEN}})
    assert set(out) == {"mail"} and out["mail"].modify is False


# --- statuses -----------------------------------------------------------------


def test_payload_without_rules_reads_legacy_settings_as_in_effect() -> None:
    """A `{}` set plus an unreduced narrowing never runs open: the legacy
    settings become rules, and those count as checked (they are exactly the
    old decision)."""
    p = {
        "guardrails": {},
        "narrowing": {"tools": {"mail": {**OPEN, "approval_eur": 500}}},
        "definition": {"autonomy": "autonomous", "b5_grants": ["outward"]},
    }
    ctx = context_from(payload=p, frame={}, statuses={}, agent_threshold_eur=None)
    assert decide(ctx, facts(value=100.0)).effect is Effect.ALLOW
    held = decide(ctx, facts(value=900.0))
    assert held.effect is Effect.REQUIRE_APPROVAL


def test_unchecked_rule_counts_strictly() -> None:
    p = payload(rule("r1", {"connection": "mail"}, "auto"), basic="selbststaendig")
    ctx = context_from(payload=p, frame={}, statuses={}, agent_threshold_eur=None)
    d = decide(ctx)
    assert d.effect is Effect.REQUIRE_APPROVAL
    assert d.reason_code == "guardrail_strict"


@pytest.mark.asyncio
async def test_context_uses_status_row_of_published_hash(app_session: AppSessionFactory) -> None:
    tenant_id, agent_id = uuid.uuid4(), uuid.uuid4()
    published = rule("r1", {"connection": "mail"}, "auto")
    draft = rule("r1", {"connection": "mail"}, "approval")
    p = payload(published, basic="vorsichtig")
    async with app_session(tenant_id) as db:
        db.add_all(
            [
                m.AgentGuardrailRuleStatus(
                    tenant_id=tenant_id,
                    agent_id=agent_id,
                    rule_id="r1",
                    rule_hash=rule_hash(GuardrailRule.model_validate(published)),
                    check="checkable",
                ),
                # A draft save after it: a newer row for another version.
                m.AgentGuardrailRuleStatus(
                    tenant_id=tenant_id,
                    agent_id=agent_id,
                    rule_id="r1",
                    rule_hash=rule_hash(GuardrailRule.model_validate(draft)),
                    check="pending",
                ),
            ]
        )
        await db.flush()
        ctx = await load_guardrail_context(
            db,
            tenant_id=tenant_id,
            agent_id=agent_id,
            payload=p,
            frame={},
            agent_threshold_eur=None,
        )
    assert ctx.statuses["r1"].check == "checkable"
    assert decide(ctx).effect is Effect.ALLOW


@pytest.mark.asyncio
async def test_context_reads_dates_in_the_tenant_timezone(app_session: AppSessionFactory) -> None:
    tenant_id = uuid.uuid4()
    async with app_session(tenant_id) as db:
        db.add(
            m.Organization(
                id=tenant_id, slug=f"t-{tenant_id.hex[:8]}", name="Acme", timezone="Asia/Tokyo"
            )
        )
        department = m.Department(tenant_id=tenant_id, name="D", frame={})
        db.add(department)
        await db.flush()
        agent = m.Agent(
            tenant_id=tenant_id,
            department_id=department.id,
            name="A",
            mission="m",
            narrowing={},
            definition={},
        )
        db.add(agent)
        await db.flush()
        ctx = await load_guardrail_context(
            db,
            tenant_id=tenant_id,
            agent_id=agent.id,
            payload=payload(),
            frame={},
            agent_threshold_eur=None,
        )
    assert str(ctx.tz) == "Asia/Tokyo"


@pytest.mark.asyncio
async def test_the_context_is_loaded_once_per_request(app_session: AppSessionFactory) -> None:
    """Every part of one request (the listing, the call, a relisting) asks
    `request_guardrail_context` and shares one load: same session, agent,
    payload and frame."""
    from unittest import mock

    from oc8.guardrails import runtime

    tenant_id, agent_id = uuid.uuid4(), uuid.uuid4()
    p = payload()
    async with app_session(tenant_id) as db:
        with mock.patch.object(
            runtime, "load_guardrail_context", wraps=runtime.load_guardrail_context
        ) as load:
            kw: dict[str, Any] = {
                "tenant_id": tenant_id,
                "agent_id": agent_id,
                "payload": p,
                "frame": {},
                "agent_threshold_eur": None,
            }
            first = await runtime.request_guardrail_context(db, **kw)
            again = await runtime.request_guardrail_context(db, **{**kw, "payload": dict(p)})
            other = await runtime.request_guardrail_context(
                db, **{**kw, "frame": {"tools": {"x": OPEN}}}
            )
    assert first is again and other is not first
    assert load.call_count == 2


def test_context_without_tenant_reads_dates_in_berlin() -> None:
    assert str(ctx_of(payload()).tz) == "Europe/Berlin"


# --- the decision -------------------------------------------------------------


def test_decision_context_names_source_and_rule() -> None:
    p = payload(
        rule("r1", {"connection": "mail"}, None, conditions=[value_cond("lt", 50, "approval")])
    )
    d = decide(ctx_of(p), facts(value=12.0))
    assert d.effect is Effect.REQUIRE_APPROVAL
    # The approval card's own code, so its translated sentence still shows.
    assert d.reason_code == "condition_matched"
    assert d.context["guardrail"] == {
        "source": "condition",
        "rule_id": "r1",
        "state": "approval",
        # The one value the condition compared, for learning from the card.
        "compared": {"field": {"source": "capa", "key": "value_eur"}, "value": 12.0},
    }
    # What the approval card shows: the condition and the call's value.
    assert d.context["attribute"] == "value_eur"
    assert d.context["operator"] == "<"
    assert d.context["threshold"] == 50
    assert d.context["actual"] == 12.0


def test_a_rule_threshold_speaks_the_cards_threshold_sentence() -> None:
    p = payload(
        rule("r1", {"connection": "mail"}, None, conditions=[value_cond("gt", 5, "approval")])
    )
    d = decide(ctx_of(p), facts(value=12.0))
    assert d.reason_code == "value_threshold_exceeded"
    assert (d.context["threshold"], d.context["actual"]) == (5, 12.0)


def test_never_rule_denies_with_its_code() -> None:
    p = payload(rule("r1", {"connection": "mail", "tool": "mail_send"}, "never"))
    d = decide(ctx_of(p))
    assert d.effect is Effect.DENY and d.reason_code == "guardrail_never"
    assert d.context["guardrail"]["rule_id"] == "r1"


def test_basic_setting_decides_without_rules() -> None:
    d = decide(ctx_of(payload(basic="vorsichtig")), facts("write"))
    assert d.effect is Effect.REQUIRE_APPROVAL and d.reason_code == "guardrail_approval"
    assert d.context["guardrail"] == {"source": "basic", "rule_id": None, "state": "approval"}
    ok = decide(ctx_of(payload(basic="ausgewogen")), facts("write"))
    assert ok.effect is Effect.ALLOW
    assert ok.context["guardrail"]["state"] == "auto"


def test_skill_threshold_is_a_floor() -> None:
    p = payload(basic="selbststaendig")
    d = decide(ctx_of(p), skill_thresholds=(100.0,), value_eur=500.0)
    assert d.effect is Effect.REQUIRE_APPROVAL
    assert d.reason_code == "value_threshold_exceeded"


def test_broken_set_asks_even_for_reads() -> None:
    p = payload(basic="selbststaendig")
    p["guardrails"]["rules"] = [{"id": "bad", "scope": {"connection": "mail"}, "state": "maybe"}]
    ctx = context_from(payload=p, frame={}, statuses={}, agent_threshold_eur=None)
    assert ctx.rules.broken
    d = decide(ctx, facts("read", tool="mail_read", right="read"))
    assert d.effect is Effect.REQUIRE_APPROVAL


def test_a_migrated_threshold_keeps_the_cards_threshold_code() -> None:
    """A euro threshold from before rules (`value_eur gte X`) is shown as
    the old "exceeds the limit of X" sentence."""
    p = {
        "guardrails": {},
        "narrowing": {"tools": {"mail": {**OPEN, "approval_eur": 500}}},
        "definition": {"autonomy": "autonomous", "b5_grants": ["outward"]},
    }
    ctx = context_from(payload=p, frame={}, statuses={}, agent_threshold_eur=None)
    d = decide(ctx, facts(value=900.0))
    assert d.effect is Effect.REQUIRE_APPROVAL
    assert d.reason_code == "value_threshold_exceeded"
    assert d.context["threshold"] == 500
    assert d.context["actual"] == 900.0


@pytest.mark.parametrize(
    "rules,basic,tier",
    [
        ([rule("m-abc123", {"connection": "mail"}, "approval")], "ausgewogen", "write"),
        ([rule("m-abc123", {"connection": "mail"}, "never")], "ausgewogen", "write"),
        ([], "vorsichtig", "write"),
    ],
)
def test_no_rule_id_reaches_people_or_the_model(rules: Any, basic: Any, tier: Any) -> None:
    d = decide(ctx_of(payload(*rules, basic=basic)), facts(tier))
    assert "m-abc123" not in d.reason and "rule " not in d.reason
    # Kept for the audit.
    if rules:
        assert d.context["guardrail"]["rule_id"] == "m-abc123"


def test_guardrail_codes() -> None:
    assert GUARDRAIL_CODES == frozenset(
        {
            "guardrail_never",
            "guardrail_approval",
            "guardrail_condition",
            "guardrail_strict",
            "guardrail_doubt",
        }
    )


# --- the offer ----------------------------------------------------------------


def test_offers_hides_unconditional_never_only() -> None:
    p = payload(
        rule("r1", {"connection": "mail", "tool": "mail_delete"}, "never"),
        rule(
            "r2",
            {"connection": "mail", "tool": "mail_send"},
            None,
            conditions=[value_cond("gt", 5, "never")],
        ),
        rule("r3", {"connection": "mail", "tool": "mail_move"}, "approval"),
    )
    ctx = ctx_of(p)
    assert not offers(
        ctx, connection="mail", tool="mail_delete", tier="destructive", right="modify"
    )
    assert offers(ctx, connection="mail", tool="mail_send", tier="outward", right="modify")
    assert offers(ctx, connection="mail", tool="mail_move", tier="write", right="modify")
    assert not offers(ctx, connection="odoo", tool="x", tier="read", right="read")
    assert not offers(ctx, connection=None, tool="x", tier="read", right="read")


def test_offers_hides_admin_denied_tool() -> None:
    closed = {"closed": True, "tools": {"mail": {**OPEN, "only": ["mail_read"]}}}
    p = payload(rule("r1", {"connection": "mail", "tool": "mail_send"}, "auto"))
    ctx = ctx_of(p, closed)
    assert not offers(ctx, connection="mail", tool="mail_send", tier="outward", right="modify")
    assert offers(ctx, connection="mail", tool="mail_read", tier="read", right="read")


def test_reachable_drops_a_connection_set_to_never() -> None:
    p = payload(
        rule("r1", {"connection": "odoo"}, "never"),
        rule("r2", {"connection": "files", "except_tools": ["file_read"]}, "never"),
        mail=OPEN,
        odoo=OPEN,
        files=OPEN,
        off={**OPEN, "enabled": False},
    )
    assert reachable(ctx_of(p)) == ["files", "mail"]


# --- usage limits -------------------------------------------------------------


def test_usage_limits_follow_rules() -> None:
    p = payload(
        rule("r1", {"connection": "mail"}, None, limit={"max": 10, "per": "day"}),
        rule(
            "r2", {"connection": "mail", "tool": "mail_send"}, None, limit={"max": 2, "per": "hour"}
        ),
    )
    ctx = ctx_of(p)
    assert set(
        usage_limits(ctx, connection="mail", tool="mail_send", tier="outward", right="modify")
    ) == {
        UsageLimit(tools=("*",), max=10, per="day"),
        UsageLimit(tools=("mail_send",), max=2, per="hour"),
    }
    assert usage_limits(ctx, connection="mail", tool="mail_read", tier="read", right="read") == (
        UsageLimit(tools=("*",), max=10, per="day"),
    )
    assert usage_limits(ctx, connection=None, tool="x", tier="read", right="read") == ()


def test_except_tools_are_not_counted_against_the_connection_limit() -> None:
    p = payload(
        rule(
            "r1",
            {"connection": "mail", "except_tools": ["mail_read"]},
            None,
            limit={"max": 10, "per": "day"},
        )
    )
    ctx = ctx_of(p)
    assert usage_limits(ctx, connection="mail", tool="mail_read", tier="read", right="read") == ()
    assert usage_limits(ctx, connection="mail", tool="mail_send", tier="outward", right="modify")


def test_an_except_tools_limit_never_shares_the_floors_counter() -> None:
    """The admin's `*` limit counts every tool; the agent's connection limit
    that leaves `mail_read` out must count on its own -- one shared counter
    would let `mail_read` calls use up the agent's limit."""
    closed = {
        "closed": True,
        "tools": {"mail": {**OPEN, "limits": [{"tools": ["*"], "max": 20, "per": "day"}]}},
    }
    p = payload(
        rule(
            "r1",
            {"connection": "mail", "except_tools": ["mail_read"]},
            None,
            limit={"max": 10, "per": "day"},
        )
    )
    ctx = ctx_of(p, closed)
    send = usage_limits(ctx, connection="mail", tool="mail_send", tier="outward", right="modify")
    assert len(send) == 2
    assert len({(lim.key, lim.per) for lim in send}) == 2
    assert {lim.max for lim in send} == {10, 20}
    read = usage_limits(ctx, connection="mail", tool="mail_read", tier="read", right="read")
    assert [lim.max for lim in read] == [20]


def test_limit_naming_other_tools_does_not_count_this_one() -> None:
    p = payload(
        rule(
            "r1",
            {"connection": "mail"},
            None,
            limit={"max": 5, "per": "day", "tools": ["mail_send"]},
        )
    )
    ctx = ctx_of(p)
    assert usage_limits(ctx, connection="mail", tool="mail_read", tier="read", right="read") == ()


def test_admin_frame_limits_hold_as_a_floor() -> None:
    """A closed personal frame's limits are counted even after the person
    deleted the migrated rule that copied them."""
    closed = {
        "closed": True,
        "tools": {"mail": {**OPEN, "limits": [{"tools": ["mail_send"], "max": 3, "per": "day"}]}},
    }
    ctx = ctx_of(payload(), closed)
    assert usage_limits(
        ctx, connection="mail", tool="mail_send", tier="outward", right="modify"
    ) == (UsageLimit(tools=("mail_send",), max=3, per="day"),)


def test_admin_and_migrated_limit_share_one_counter() -> None:
    closed = {
        "closed": True,
        "tools": {"mail": {**OPEN, "limits": [{"tools": ["mail_send"], "max": 3, "per": "day"}]}},
    }
    p = payload(
        rule(
            "m-1",
            {"connection": "mail"},
            None,
            limit={"max": 3, "per": "day", "tools": ["mail_send"]},
            origin="migrated",
        )
    )
    ctx = ctx_of(p, closed)
    assert usage_limits(
        ctx, connection="mail", tool="mail_send", tier="outward", right="modify"
    ) == (UsageLimit(tools=("mail_send",), max=3, per="day"),)


# --- the basic posture --------------------------------------------------------


@pytest.mark.parametrize(
    "basic,tier,posture",
    [
        ("vorsichtig", "read", "allow"),
        ("vorsichtig", "write", "ask"),
        ("vorsichtig", "outward", "ask"),
        ("vorsichtig", "destructive", "ask"),
        ("vorsichtig", "irreversible", "ask"),
        ("ausgewogen", "read", "allow"),
        ("ausgewogen", "write", "allow"),
        ("ausgewogen", "outward", "ask"),
        ("ausgewogen", "destructive", "ask"),
        ("ausgewogen", "irreversible", "ask"),
        ("selbststaendig", "read", "allow"),
        ("selbststaendig", "write", "allow"),
        ("selbststaendig", "outward", "allow"),
        ("selbststaendig", "destructive", "ask"),
        ("selbststaendig", "irreversible", "ask"),
    ],
)
def test_basic_posture(basic: BasicSetting, tier: str, posture: str) -> None:
    assert basic_posture(basic, tier) == posture


def test_basic_posture_always_ask_writes() -> None:
    assert basic_posture("selbststaendig", "read", always_ask_writes=True) == "allow"
    for tier in ("write", "outward", "destructive", "irreversible"):
        assert basic_posture("selbststaendig", tier, always_ask_writes=True) == "ask"


def test_today_is_read_at_decision_time() -> None:
    """A run that crosses midnight compares dates against the new day."""
    p = payload(
        rule(
            "r1",
            {"connection": "mail"},
            None,
            conditions=[
                {
                    "field": {"source": "arg", "path": "due"},
                    "type": "date",
                    "op": "before",
                    "value": "2000-01-01",
                    "then": "never",
                }
            ],
        )
    )
    ctx = ctx_of(p)
    f = CallFacts(
        connection="mail",
        tool="mail_send",
        tier="write",
        right="modify",
        values={("arg", "due"): FieldValue(True, True, "1999-01-01")},
    )
    assert decide(ctx, f).effect is Effect.DENY
    assert isinstance(ctx.tz, dt.tzinfo)


def test_a_record_condition_names_its_field_on_the_card() -> None:
    """The card's attribute for a record field is the field it reads, never
    empty; the looked-up value is the card's `actual` only, not in the
    reason the model reads."""
    from oc8.guardrails.facts import field_key
    from oc8.guardrails.model import CheckPath, FieldRef

    ref = FieldRef(
        source="record",
        check_path=CheckPath(
            read_tool="read_record",
            from_call={"record_id": "id"},
            id_arg="record_id",
            response_id="id",
            field="amount_total",
        ),
    )
    cond = {
        "field": ref.model_dump(mode="json", exclude_defaults=True),
        "type": "number",
        "op": "lt",
        "value": 5000,
        "then": "approval",
    }
    p = payload(rule("r1", {"connection": "mail"}, "auto", conditions=[cond]))
    f = CallFacts(
        connection="mail",
        tool="mail_send",
        tier="outward",
        right="modify",
        values={field_key(ref): FieldValue(True, True, 3240.0)},
    )
    d = decide(ctx_of(p), f)
    assert d.reason_code == "condition_matched"
    assert d.context["attribute"] == "amount_total"
    assert d.context["actual"] == 3240.0
    assert "3240" not in d.reason


def test_an_own_action_verdict_says_why() -> None:
    from oc8.guardrails.model import own_action_id

    match = {"subject": "Angebot"}
    oa = own_action_id("mail", "mail_send", match)
    p = payload(
        rule("o", {"connection": "mail", "tool": "mail_send", "own_action": oa}, "approval"),
        basic="selbststaendig",
    )
    p["guardrails"]["own_actions"] = [
        {
            "id": oa,
            "label": "Angebot senden",
            "connection": "mail",
            "tool": "mail_send",
            "match": match,
        }
    ]
    f = CallFacts(
        connection="mail",
        tool="mail_send",
        tier="outward",
        right="modify",
        values={},
        own_actions=frozenset({oa}),
    )
    d = decide(ctx_of(p), f)
    assert d.effect is Effect.REQUIRE_APPROVAL
    assert d.context["guardrail"]["source"] == "own_action"
    assert d.reason_code == "guardrail_approval"
    assert "the agent's guardrails" in d.reason


# --- the learning terms on a held card ------------------------------------------


VALUE_FIELD = {"source": "capa", "key": "value_eur"}


def test_a_condition_hold_records_the_compared_value() -> None:
    p = payload(
        rule("r1", {"connection": "mail"}, None, conditions=[value_cond("gt", 5000, "approval")])
    )
    d = decide(ctx_of(p), facts(value=6000.0), value_eur=6000.0)
    assert d.effect is Effect.REQUIRE_APPROVAL
    assert d.context["guardrail"]["compared"] == {"field": VALUE_FIELD, "value": 6000.0}


def test_a_plain_hold_records_value_eur() -> None:
    d = decide(ctx_of(payload(basic="vorsichtig")), facts("write", value=1940.0), value_eur=1940.0)
    assert d.effect is Effect.REQUIRE_APPROVAL
    g = d.context["guardrail"]
    assert g["source"] == "basic"
    assert g["compared"] == {"field": VALUE_FIELD, "value": 1940.0}


def test_a_plain_hold_without_a_value_records_none() -> None:
    d = decide(ctx_of(payload(basic="vorsichtig")), facts("write"))
    assert d.effect is Effect.REQUIRE_APPROVAL
    assert "compared" not in d.context["guardrail"]
    assert "own_actions" not in d.context["guardrail"]


def test_a_record_condition_hold_records_the_looked_up_value() -> None:
    from oc8.guardrails.facts import field_key
    from oc8.guardrails.model import CheckPath, FieldRef

    ref = FieldRef(
        source="record",
        check_path=CheckPath(
            read_tool="read_record",
            from_call={"record_id": "id"},
            id_arg="record_id",
            response_id="id",
            field="amount_total",
        ),
    )
    dumped = ref.model_dump(mode="json", exclude_defaults=True)
    cond = {"field": dumped, "type": "number", "op": "gt", "value": 2000, "then": "approval"}
    p = payload(rule("r1", {"connection": "mail"}, "auto", conditions=[cond]))
    f = CallFacts(
        connection="mail",
        tool="mail_send",
        tier="outward",
        right="modify",
        values={field_key(ref): FieldValue(True, True, 3240.0)},
    )
    d = decide(ctx_of(p), f)
    compared = d.context["guardrail"]["compared"]
    assert compared == {"field": dumped, "value": 3240.0}
    assert compared["field"]["check_path"]["field"] == "amount_total"


def test_a_text_condition_hold_records_nothing() -> None:
    cond = {
        "field": {"source": "arg", "path": "to"},
        "type": "text",
        "op": "ends_with",
        "value": "@x.de",
        "then": "approval",
    }
    p = payload(rule("r1", {"connection": "mail"}, "auto", conditions=[cond]))
    f = CallFacts(
        connection="mail",
        tool="mail_send",
        tier="outward",
        right="modify",
        values={("arg", "to"): FieldValue(True, True, "a@x.de")},
    )
    d = decide(ctx_of(p), f, value_eur=None)
    assert d.effect is Effect.REQUIRE_APPROVAL
    assert d.context["guardrail"]["source"] == "condition"
    assert "compared" not in d.context["guardrail"]


def test_a_boolean_fact_is_never_a_compared_value() -> None:
    cond = {
        "field": {"source": "arg", "path": "urgent"},
        "type": "number",
        "op": "gt",
        "value": 0,
        "then": "approval",
    }
    p = payload(rule("r1", {"connection": "mail"}, "auto", conditions=[cond]))
    f = CallFacts(
        connection="mail",
        tool="mail_send",
        tier="outward",
        right="modify",
        values={("arg", "urgent"): FieldValue(True, True, True)},
    )
    d = decide(ctx_of(p), f)
    assert "compared" not in d.context["guardrail"]


def test_auto_and_never_record_nothing() -> None:
    auto = decide(
        ctx_of(payload(basic="selbststaendig")), facts("write", value=12.0), value_eur=12.0
    )
    assert auto.effect is Effect.ALLOW
    assert set(auto.context["guardrail"]) == {"source", "rule_id", "state"}
    never = decide(
        ctx_of(payload(rule("n1", {"connection": "mail", "tool": "mail_send"}, "never"))),
        facts(value=12.0),
        value_eur=12.0,
    )
    assert never.effect is Effect.DENY
    assert set(never.context["guardrail"]) == {"source", "rule_id", "state"}


def _own_action_payload(state: str) -> tuple[dict[str, Any], str]:
    from oc8.guardrails.model import own_action_id

    match = {"subject": "Angebot"}
    oa = own_action_id("mail", "mail_send", match)
    p = payload(
        rule("o", {"connection": "mail", "tool": "mail_send", "own_action": oa}, state),
        basic="selbststaendig",
    )
    p["guardrails"]["own_actions"] = [
        {
            "id": oa,
            "label": "Angebot senden",
            "connection": "mail",
            "tool": "mail_send",
            "match": match,
        }
    ]
    return p, oa


def test_an_own_action_call_names_its_own_action() -> None:
    p, oa = _own_action_payload("approval")
    f = CallFacts(
        connection="mail",
        tool="mail_send",
        tier="outward",
        right="modify",
        values={VALUE: FieldValue(True, True, 812.5)},
        own_actions=frozenset({oa}),
    )
    d = decide(ctx_of(p), f, value_eur=812.5)
    g = d.context["guardrail"]
    assert g["source"] == "own_action"
    assert g["own_actions"] == [oa]
    assert g["compared"] == {"field": VALUE_FIELD, "value": 812.5}


def test_the_reason_never_carries_the_compared_value() -> None:
    p, oa = _own_action_payload("approval")
    f = CallFacts(
        connection="mail",
        tool="mail_send",
        tier="outward",
        right="modify",
        values={VALUE: FieldValue(True, True, 1940.0)},
        own_actions=frozenset({oa}),
    )
    d = decide(ctx_of(p), f, value_eur=1940.0)
    assert d.context["guardrail"]["compared"]["value"] == 1940.0
    assert "1940" not in d.reason and oa not in d.reason
    plain = decide(
        ctx_of(payload(basic="vorsichtig")), facts("write", value=1940.0), value_eur=1940.0
    )
    assert "1940" not in plain.reason


# --- a learned domain rule, through the gate ------------------------------------

#: A capa's declared recipient paths (`recipient_fields`), per tool.
DECLARED: dict[str, tuple[str, ...]] = {"mail_send": ("to", "cc", "bcc"), "mail_search": ()}


def _domains_cond(domains: list[str], then: str) -> dict[str, Any]:
    return {
        "field": {"source": "recipients"},
        "type": "text",
        "op": "all_in_domains",
        "value": domains,
        "then": then,
    }


def _domain_rule(**extra: Any) -> dict[str, Any]:
    return rule(
        "learned",
        {"connection": "mail", "tool": "mail_send", "kind": "outward"},
        None,
        conditions=[_domains_cond(["kunde.de", "partner.de"], "auto")],
        origin="learned",
        yields_to_conditions=True,
        **extra,
    )


def _gate(
    ctx: GuardrailContext,
    arguments: dict[str, Any],
    tier: RiskTier = "outward",
    *,
    tool: str = "mail_send",
    declared: Mapping[str, tuple[str, ...]] | None = DECLARED,
    right: str = "modify",
) -> Any:
    """The B gate's own path: the call's facts from its arguments, then
    `decide_connection_call`."""
    # Imported here, not at the top: `b_authorize` pulls in the agent
    # harness, which imports `oc8.guardrails.runtime` back (an import cycle
    # at collection time).
    from oc8.agent.harness.stages.b_authorize import _rules_decision
    from oc8.modelrouter import ToolCall

    return _rules_decision(
        ToolCall(id="c1", name=tool, arguments=arguments),
        guardrails=ctx,
        connection_key="mail",
        tier=tier,
        right=right,
        input_schema={"type": "object", "properties": {"to": {"type": "string"}}},
        skill_thresholds=(),
        value_spec=None,
        guardrail_attribute_specs=(),
        recipient_fields=declared,
    )


def test_a_domain_rule_runs_only_when_every_recipient_is_in_the_set() -> None:
    ctx = ctx_of(payload(_domain_rule(), basic="vorsichtig"))
    d = _gate(ctx, {"to": "a@partner.de, b@kunde.de", "cc": ["c@partner.de"], "body": "x@y.de"})
    assert d.effect is Effect.ALLOW
    assert d.context["guardrail"]["rule_id"] == "learned"
    for args in (
        {"to": "a@partner.de", "cc": "x@evil.de"},
        {"to": "a@partner.de", "replyTo": "x@evil.de"},
        {"to": "a@partner.de", "options": {"forwardTo": ["x@evil.de"]}},
        {"to": "a+tag@partner.de"},
        {"to": "not an address"},
        {"to": "a@partner.de", "message": {"ccRecipients": ["a@partner.de"]}},
        {"to": "a@mail.partner.de"},
        {"subject": "no recipient at all"},
    ):
        assert _gate(ctx, args).effect is Effect.REQUIRE_APPROVAL, args


def test_a_domain_rule_never_loosens_an_undeclared_tool_or_connection() -> None:
    ctx = ctx_of(payload(_domain_rule(), basic="vorsichtig"))
    # A generic connection: nothing declared.
    assert _gate(ctx, {"to": "a@partner.de"}, declared=None).effect is Effect.REQUIRE_APPROVAL
    # A capa that leaves the tool out.
    other = {"mail_search": ()}
    assert _gate(ctx, {"to": "a@partner.de"}, declared=other).effect is Effect.REQUIRE_APPROVAL


def test_a_tightening_domain_rule_holds_an_undeclared_tool() -> None:
    never = rule(
        "n", {"connection": "mail"}, "auto", conditions=[_domains_cond(["evil.de"], "never")]
    )
    ctx = ctx_of(payload(never, basic="selbststaendig"))
    d = _gate(ctx, {"to": "a@partner.de"}, tool="mail_reply")
    assert d.effect is Effect.DENY
    # Declared without recipients: the rule does not apply to it.
    d = _gate(ctx, {"query": "from:x@evil.de"}, tool="mail_search")
    assert d.effect is Effect.ALLOW
    # Declared with them: it holds what reaches the domain, not the rest.
    assert _gate(ctx, {"to": "x@evil.de"}).effect is Effect.DENY
    assert _gate(ctx, {"to": "a@partner.de"}).effect is Effect.ALLOW


def test_a_domain_rule_never_lifts_a_never_on_the_tool() -> None:
    never = rule("n", {"connection": "mail", "tool": "mail_send"}, "never")
    ctx = ctx_of(payload(_domain_rule(), never, basic="selbststaendig"))
    d = _gate(ctx, {"to": "a@partner.de"})
    assert d.effect is Effect.DENY and d.reason_code == "guardrail_never"


def test_a_domain_rule_never_lifts_the_admin_floor() -> None:
    closed = {"closed": True, "tools": {"mail": {**OPEN, "approval_actions": ["mail_send"]}}}
    ctx = ctx_of(payload(_domain_rule(), basic="selbststaendig"), closed)
    d = _gate(ctx, {"to": "a@partner.de"})
    assert d.effect is Effect.REQUIRE_APPROVAL
    assert d.context["guardrail"]["source"] == "admin"


def test_a_domain_rule_never_lifts_the_risk_floor() -> None:
    tool_wide = rule(
        "learned",
        {"connection": "mail", "tool": "mail_send"},
        None,
        conditions=[_domains_cond(["partner.de"], "auto")],
    )
    ctx = ctx_of(payload(tool_wide, basic="selbststaendig"))
    d = _gate(ctx, {"to": "a@partner.de"}, tier="irreversible")
    assert d.effect is Effect.REQUIRE_APPROVAL


def test_a_tightening_domain_rule_never_holds_a_read() -> None:
    never = rule(
        "n", {"connection": "mail"}, "auto", conditions=[_domains_cond(["evil.de"], "never")]
    )
    ctx = ctx_of(payload(never, basic="selbststaendig"))
    query = {"query": "from:x@evil.de"}
    # A generic connection's read tool.
    d = _gate(ctx, query, "read", tool="mail_search", declared=None, right="read")
    assert d.effect is Effect.ALLOW
    # A capa connection's read the capa leaves out.
    d = _gate(ctx, query, "read", tool="mail_get", right="read")
    assert d.effect is Effect.ALLOW
    # An undeclared write is still held, generic or capa.
    for declared in (None, DECLARED):
        d = _gate(ctx, {"to": "a@partner.de"}, "write", tool="mail_reply", declared=declared)
        assert d.effect is Effect.DENY, declared


def test_an_unclassified_tool_is_held_by_a_tightening_domain_rule() -> None:
    """A tool no scope names resolves to a write (`required_right`), so a
    tightening domain rule holds it when undeclared."""
    from oc8.authz.pdp import required_right

    never = rule(
        "n", {"connection": "mail"}, "auto", conditions=[_domains_cond(["evil.de"], "never")]
    )
    ctx = ctx_of(payload(never, basic="selbststaendig"))
    right = required_right("mystery_tool", {"read": ["mail_search"], "modify": ["mail_send"]})
    assert right != "read"
    d = _gate(ctx, {"q": "x"}, "write", tool="mystery_tool", declared=None, right=right)
    assert d.effect is Effect.DENY


# --- a held call's recipient domains on its card ---------------------------------


def test_a_held_call_records_its_recipient_domains() -> None:
    ctx = ctx_of(payload(basic="vorsichtig"))
    d = _gate(ctx, {"to": "A <a@Partner.de>", "cc": "b@kunde.de"})
    assert d.effect is Effect.REQUIRE_APPROVAL
    assert d.context["guardrail"]["recipients"] == {"domains": ["kunde.de", "partner.de"]}


def test_unclear_recipients_are_recorded_as_unclear() -> None:
    ctx = ctx_of(payload(basic="vorsichtig"))
    for args in (
        {"to": "ceo+x@partner.de"},
        {"to": "a@partner.de", "replyTo": "x@evil.de"},
        {"subject": "no recipient at all"},
    ):
        d = _gate(ctx, args)
        assert d.effect is Effect.REQUIRE_APPROVAL
        assert d.context["guardrail"]["recipients"] == {"unclear": True}, args


def test_a_call_without_recipients_records_none() -> None:
    """Only a tool the capa declares recipient paths for carries the term:
    an undeclared tool's read is never trusted, so nothing is learned from
    it; a tool declared without recipients has none."""
    ctx = ctx_of(payload(basic="vorsichtig"))
    for tool, declared in (
        ("mail_send", None),
        ("mail_send", {"mail_search": ()}),
        ("mail_search", DECLARED),
    ):
        d = _gate(ctx, {"to": "a@partner.de"}, "write", tool=tool, declared=declared)
        assert d.effect is Effect.REQUIRE_APPROVAL
        assert "recipients" not in d.context["guardrail"], (tool, declared)


def test_auto_records_no_recipients() -> None:
    ctx = ctx_of(payload(basic="selbststaendig"))
    d = _gate(ctx, {"to": "a@partner.de"})
    assert d.effect is Effect.ALLOW
    assert "recipients" not in d.context["guardrail"]


def test_the_reason_never_names_a_domain() -> None:
    ctx = ctx_of(payload(basic="vorsichtig"))
    d = _gate(ctx, {"to": "a@partner.de"})
    assert d.context["guardrail"]["recipients"] == {"domains": ["partner.de"]}
    assert "partner.de" not in d.reason


def test_a_matched_domain_condition_names_recipients_on_the_card() -> None:
    tighten = rule(
        "t", {"connection": "mail"}, "auto", conditions=[_domains_cond(["partner.de"], "approval")]
    )
    ctx = ctx_of(payload(tighten, basic="selbststaendig"))
    d = _gate(ctx, {"to": "a@mail.partner.de"})
    assert d.effect is Effect.REQUIRE_APPROVAL
    assert d.reason_code == "condition_matched"
    assert d.context["attribute"] == "recipients"
    assert d.context["operator"] == "in"
    assert d.context["threshold"] == ["partner.de"]
    assert d.context["actual"] == ["mail.partner.de"]
    assert d.context["guardrail"]["recipients"] == {"domains": ["mail.partner.de"]}
    assert "partner.de" not in d.reason


# --- a name two systems have -------------------------------------------------


async def _loaded(
    db: AsyncSession, tenant_id: uuid.UUID, p: dict[str, Any], *systems: dict[str, Any]
) -> GuardrailContext:
    """The context of an agent whose rules `p` holds, all checked, beside one
    connection per entry of `systems`."""
    agent_id = uuid.uuid4()
    for config in systems:
        db.add(
            m.McpConnection(
                tenant_id=tenant_id, name="mail", server_url="", transport="stdio", config=config
            )
        )
    for rule_id, status in checked(p).items():
        db.add(
            m.AgentGuardrailRuleStatus(
                tenant_id=tenant_id,
                agent_id=agent_id,
                rule_id=rule_id,
                rule_hash=status.rule_hash,
                check=status.check,
                detail={},
            )
        )
    await db.flush()
    return await load_guardrail_context(
        db,
        tenant_id=tenant_id,
        agent_id=agent_id,
        payload=p,
        frame={},
        agent_threshold_eur=None,
    )


_OVER_500 = {
    "field": {"source": "capa", "key": "value_eur"},
    "type": "number",
    "op": "gt",
    "value": 500,
    "then": "approval",
}


@pytest.mark.parametrize(
    "said",
    [
        rule("r1", {"connection": "mail"}, "auto"),
        rule("r1", {"connection": "mail", "tool": "mail_send"}, "auto"),
        rule("r1", {"connection": "mail"}, "auto", conditions=[_OVER_500]),
    ],
)
async def test_a_rule_on_a_name_two_systems_have_never_allows(
    app_session: AppSessionFactory, said: dict[str, Any]
) -> None:
    """Nobody can tell which of the two the person meant."""
    tenant_id = uuid.uuid4()
    wider = rule("r2", {"kind": "outward"}, "auto")
    async with app_session(tenant_id) as db:
        ctx = await _loaded(db, tenant_id, payload(said, wider, basic="vorsichtig"), {}, {})
    held = decide(ctx, facts(value=10.0))
    assert held.effect is Effect.REQUIRE_APPROVAL
    assert held.context["guardrail"]["rule_id"] == "r1"
    assert "another system" in held.reason


async def test_a_never_on_a_name_two_systems_have_stays_a_never(
    app_session: AppSessionFactory,
) -> None:
    tenant_id = uuid.uuid4()
    said = rule("r1", {"connection": "mail"}, "never")
    async with app_session(tenant_id) as db:
        ctx = await _loaded(db, tenant_id, payload(said), {}, {})
    assert decide(ctx).effect is Effect.DENY


async def test_a_shared_name_changes_nothing_no_rule_names(
    app_session: AppSessionFactory,
) -> None:
    tenant_id = uuid.uuid4()
    said = rule("r1", {"kind": "outward"}, "auto")
    async with app_session(tenant_id) as db:
        ctx = await _loaded(db, tenant_id, payload(said, basic="vorsichtig"), {}, {})
    assert decide(ctx).effect is Effect.ALLOW


async def test_one_system_may_have_several_rows(app_session: AppSessionFactory) -> None:
    """A capa's row per department or login is one system still; so is a row
    consolidation took out of use."""
    tenant_id = uuid.uuid4()
    said = rule("r1", {"connection": "mail"}, "auto")
    capa = {"_plugin_name": "post"}
    retired = {"_retired_into": str(uuid.uuid4())}
    async with app_session(tenant_id) as db:
        ctx = await _loaded(
            db, tenant_id, payload(said, basic="vorsichtig"), capa, capa, dict(retired)
        )
    assert decide(ctx).effect is Effect.ALLOW


async def test_another_organisations_system_does_not_count(
    app_session: AppSessionFactory,
) -> None:
    tenant_id, other = uuid.uuid4(), uuid.uuid4()
    async with app_session(other) as db:
        db.add(m.McpConnection(tenant_id=other, name="mail", server_url="", transport="stdio"))
    async with app_session(tenant_id) as db:
        said = rule("r1", {"connection": "mail"}, "auto")
        ctx = await _loaded(db, tenant_id, payload(said, basic="vorsichtig"), {})
    assert decide(ctx).effect is Effect.ALLOW

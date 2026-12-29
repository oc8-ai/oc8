""" "Immer erlauben" as an agent rule (`guardrails.card_rule`): whoever may edit
the agent gets an ordinary visible rule, at most as loose as the card's call;
everybody else keeps today's personal standing approval."""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from typing import Any

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m
from oc8.agent.harness.stages.b_risk_tier import RiskTier
from oc8.agents.versioning import publish_version, version_payload
from oc8.approvals.allow_rules import NotEligible, create_rule_from_approval
from oc8.authz.pdp import Effect
from oc8.authz.scope import subject_uuid_for
from oc8.guardrails.card_rule import (
    UNDERSTOOD_AS,
    card_rule_id,
    may_edit_agent,
    rule_from_approval,
    rule_offered,
    rule_published,
)
from oc8.guardrails.compare import FieldValue
from oc8.guardrails.facts import CallFacts
from oc8.guardrails.model import GuardrailRule, RuleStatus, parse_guardrails, rule_hash
from oc8.guardrails.runtime import context_from, decide_connection_call, load_guardrail_context
from tests.conftest import AppSessionFactory

MAIL = {"enabled": True, "read": True, "modify": True}


def _set(*rules: dict[str, Any], basic: str = "vorsichtig") -> dict[str, Any]:
    return {"schema_version": 1, "basic": basic, "rules": list(rules)}


@dataclass
class Office:
    tenant: uuid.UUID
    dept: uuid.UUID
    agent: m.Agent
    connection: m.McpConnection
    editor: uuid.UUID
    approver: uuid.UUID


async def _office(db: AsyncSession, tenant: uuid.UUID, guardrails: dict[str, Any]) -> Office:
    dept = m.Department(tenant_id=tenant, name="Support", frame={"tools": {"email": MAIL}})
    db.add(dept)
    await db.flush()
    agent = m.Agent(
        tenant_id=tenant,
        department_id=dept.id,
        name="Nora",
        narrowing={"tools": {"email": MAIL}},
        definition={"oc8_agent": 1},
        guardrails=guardrails,
    )
    conn = m.McpConnection(
        tenant_id=tenant,
        name="email",
        server_url="",
        transport="stdio",
        config={"outward_tools": ["mail_send"], "destructive_tools": ["mail_delete"]},
        # The catalog knows the actions only from the scopes: a rule on an
        # unknown action is never checked.
        scopes={"read": ["mail_read"], "modify": ["mail_draft", "mail_send", "mail_delete"]},
    )
    editor = m.OrgMember(tenant_id=tenant, subject="ed", subject_uuid=subject_uuid_for("ed"))
    approver = m.OrgMember(tenant_id=tenant, subject="ap", subject_uuid=subject_uuid_for("ap"))
    db.add_all([agent, conn, editor, approver])
    await db.flush()
    db.add(
        m.OrgMemberDepartment(
            tenant_id=tenant,
            member_id=approver.id,
            department_id=dept.id,
            seat_role="dept_approver",
        )
    )
    await db.flush()
    await publish_version(db, agent, origin="system")
    return Office(tenant, dept.id, agent, conn, editor.id, approver.id)


async def _card(
    db: AsyncSession,
    office: Office,
    *,
    decided_by: uuid.UUID,
    source: str = "basic",
    tool: str = "mail_draft",
    member_owned: bool = False,
) -> m.ApprovalRequest:
    """A held write of `tool` on `email`, approved by `decided_by`."""
    payload: dict[str, Any] = {
        "tool": tool,
        "arguments": {"to": "x@kunde.de"},
        "risk_tier": "write",
        "connection_id": str(office.connection.id),
        "guardrail": {
            "source": source,
            "rule_id": None,
            "state": "approval",
            "connection": "email",
            "tool": tool,
        },
    }
    if member_owned:
        payload["direct_access"] = {
            "member_id": str(decided_by),
            "decider": "member",
            "account": "organisation",
        }
    row = m.ApprovalRequest(
        tenant_id=office.tenant,
        agent_id=office.agent.id,
        department_id=None if member_owned else office.dept,
        action_type="tool_send",
        title="Nora wants to call mail_draft",
        status="approved",
        decided_by=decided_by,
        payload=payload,
    )
    db.add(row)
    await db.flush()
    return row


async def _version_no(db: AsyncSession, agent: m.Agent) -> int:
    no = (
        await db.execute(
            select(func.max(m.AgentVersion.version_no)).where(m.AgentVersion.agent_id == agent.id)
        )
    ).scalar()
    return int(no or 0)


async def _events(db: AsyncSession, action: str) -> list[m.AuditEvent]:
    from tests.audit.helpers import flush_audit

    await flush_audit(db)
    return list(
        (await db.execute(select(m.AuditEvent).where(m.AuditEvent.action == action))).scalars()
    )


async def test_editor_gets_a_visible_rule_and_publish(app_session: AppSessionFactory) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        office = await _office(db, tenant, _set())
        before = await _version_no(db, office.agent)
        approval = await _card(db, office, decided_by=office.editor)

        rule = await rule_from_approval(
            db,
            approval=approval,
            member_id=office.editor,
            token_role="org_admin",
            may_publish=True,
        )

        assert rule.origin == "approval_card"
        assert rule.id == card_rule_id("email", "mail_draft")
        assert rule.id.startswith("card-") and len(rule.id) == len("card-") + 12
        assert rule.state == "auto" and rule.accepted and rule.yields_to_conditions
        assert rule.understood_as == UNDERSTOOD_AS == "Immer erlauben (von der Freigabe)"
        # Scoped to that one action, and only as loose as the card's call.
        assert rule.scope.connection == "email" and rule.scope.tool == "mail_draft"
        assert rule.scope.kind == "write"
        assert not rule.risk_acknowledged
        await db.refresh(office.agent)
        stored = parse_guardrails(office.agent.guardrails, strict=False)
        assert [r.id for r in stored.rules] == [rule.id]
        assert await _version_no(db, office.agent) == before + 1
        current = await db.get(m.AgentVersion, office.agent.current_version_id)
        assert current is not None and current.note == "Immer erlauben"
        assert current.published_by == office.editor
        assert await rule_published(db, office.agent.id, rule)
        status = (
            await db.execute(
                select(m.AgentGuardrailRuleStatus).where(
                    m.AgentGuardrailRuleStatus.rule_id == rule.id
                )
            )
        ).scalar_one()
        assert status.check == "checkable" and status.rule_hash == rule_hash(rule)
        assert status.effective_since is not None
        # Not a personal rule as well: the agent's rule answers it.
        assert (await db.execute(select(m.ToolAllowRule))).scalars().first() is None
        (event,) = await _events(db, "agent.guardrails.rule_from_approval")
        assert event.resource["rule_id"] == rule.id
        assert event.resource["approval_id"] == str(approval.id)
        assert event.resource["published"] is True

        # In effect for the next write call of that action.
        ctx = await load_guardrail_context(
            db,
            tenant_id=tenant,
            agent_id=office.agent.id,
            payload=version_payload(current),
            frame={"tools": {"email": MAIL}},
            agent_threshold_eur=None,
        )
        assert (
            decide_connection_call(
                ctx,
                facts=_facts("write"),
                skill_thresholds=(),
                value_eur=None,
                attributes={},
            ).effect
            is Effect.ALLOW
        )


async def test_a_second_click_replaces_the_cards_own_rule(app_session: AppSessionFactory) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        office = await _office(db, tenant, _set())
        for _ in range(2):
            approval = await _card(db, office, decided_by=office.editor)
            await rule_from_approval(
                db, approval=approval, member_id=office.editor, token_role="org_admin"
            )
        await db.refresh(office.agent)
        stored = parse_guardrails(office.agent.guardrails, strict=False)
        assert [r.id for r in stored.rules] == [card_rule_id("email", "mail_draft")]


async def test_non_editor_keeps_personal_allow_rule(app_session: AppSessionFactory) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        office = await _office(db, tenant, _set())
        member = await db.get(m.OrgMember, office.approver)
        assert member is not None
        assert not await may_edit_agent(
            db, member_id=office.approver, agent=office.agent, token_role="member"
        )
        assert await may_edit_agent(
            db, member_id=office.editor, agent=office.agent, token_role="org_admin"
        )
        approval = await _card(db, office, decided_by=office.approver, member_owned=True)
        with pytest.raises(NotEligible):
            await rule_from_approval(
                db, approval=approval, member_id=office.approver, token_role="member"
            )
        await db.refresh(office.agent)
        assert office.agent.guardrails == _set()
        rule = await create_rule_from_approval(db, approval=approval, member_id=office.approver)
        assert rule.member_id == office.approver and rule.tool_key == "mail_draft"


async def test_unpublished_draft_keeps_rule_in_working_copy_and_personal_rule(
    app_session: AppSessionFactory,
) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        office = await _office(db, tenant, _set())
        before = await _version_no(db, office.agent)
        office.agent.mission = "Antworte freundlich."
        await db.flush()
        approval = await _card(db, office, decided_by=office.editor, member_owned=True)

        rule = await rule_from_approval(
            db, approval=approval, member_id=office.editor, token_role="org_admin", may_publish=True
        )

        assert await _version_no(db, office.agent) == before
        await db.refresh(office.agent)
        stored = parse_guardrails(office.agent.guardrails, strict=False)
        assert rule.id in {r.id for r in stored.rules}
        assert not await rule_published(db, office.agent.id, rule)
        (personal,) = (await db.execute(select(m.ToolAllowRule))).scalars().all()
        assert personal.member_id == office.editor and personal.tool_key == "mail_draft"
        (event,) = await _events(db, "agent.guardrails.rule_from_approval")
        assert event.resource["published"] is False


async def test_without_publish_right_the_rule_waits_in_the_working_copy(
    app_session: AppSessionFactory,
) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        office = await _office(db, tenant, _set())
        before = await _version_no(db, office.agent)
        approval = await _card(db, office, decided_by=office.editor)
        rule = await rule_from_approval(
            db, approval=approval, member_id=office.editor, token_role="org_admin"
        )
        assert await _version_no(db, office.agent) == before
        assert not await rule_published(db, office.agent.id, rule)


@pytest.mark.parametrize("source", ["condition", "doubt", "strict", "admin", "skill", "own_action"])
async def test_no_rule_from_a_card_a_condition_or_limit_raised(
    app_session: AppSessionFactory, source: str
) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        office = await _office(db, tenant, _set())
        approval = await _card(db, office, decided_by=office.editor, source=source)
        with pytest.raises(NotEligible):
            await rule_from_approval(
                db, approval=approval, member_id=office.editor, token_role="org_admin"
            )


async def test_another_rule_on_the_action_is_never_overwritten(
    app_session: AppSessionFactory,
) -> None:
    """The person's own row on the action (here: "Mit Freigabe") is theirs:
    the card does not replace it, so the call falls back to the personal
    approval."""
    row = {
        "id": "r-draft",
        "scope": {"connection": "email", "tool": "mail_draft"},
        "state": "approval",
        "accepted": True,
    }
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        office = await _office(db, tenant, _set(row))
        approval = await _card(db, office, decided_by=office.editor, source="row")
        with pytest.raises(NotEligible):
            await rule_from_approval(
                db, approval=approval, member_id=office.editor, token_role="org_admin"
            )
        await db.refresh(office.agent)
        assert office.agent.guardrails == _set(row)


async def test_a_broken_set_is_never_rewritten(app_session: AppSessionFactory) -> None:
    broken = _set({"id": "bad", "scope": {"connection": "email"}, "state": "maybe"})
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        office = await _office(db, tenant, broken)
        approval = await _card(db, office, decided_by=office.editor)
        with pytest.raises(NotEligible):
            await rule_from_approval(
                db, approval=approval, member_id=office.editor, token_role="org_admin"
            )


@pytest.mark.parametrize("what", ["renamed", "another_with_the_name", "gone"])
async def test_no_rule_when_the_name_is_not_the_cards_connection_alone(
    app_session: AppSessionFactory, what: str
) -> None:
    """The rule would name the system by its name: whichever has it now."""
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        office = await _office(db, tenant, _set())
        approval = await _card(db, office, decided_by=office.editor)
        if what == "renamed":
            office.connection.name = "old mail"
        elif what == "gone":
            await db.delete(office.connection)
        db.add(
            m.McpConnection(
                tenant_id=tenant,
                name="email",
                server_url="",
                transport="stdio",
                config={},
                scopes={"read": ["mail_read"], "modify": ["mail_draft"]},
            )
        )
        await db.flush()
        with pytest.raises(NotEligible):
            await rule_from_approval(
                db, approval=approval, member_id=office.editor, token_role="org_admin"
            )
        await db.refresh(office.agent)
        assert parse_guardrails(office.agent.guardrails, strict=False).rules == []


async def test_only_the_person_who_approved_it(app_session: AppSessionFactory) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        office = await _office(db, tenant, _set())
        approval = await _card(db, office, decided_by=office.approver)
        with pytest.raises(NotEligible):
            await rule_from_approval(
                db, approval=approval, member_id=office.editor, token_role="org_admin"
            )


# -- what the rule does -----------------------------------------------------------


def _facts(tier: RiskTier, *, to: str | None = None, tool: str = "mail_draft") -> CallFacts:
    return CallFacts(
        connection="email",
        tool=tool,
        tier=tier,
        right="modify",
        values={("arg", "to"): FieldValue(True, to is not None, to)},
    )


def _card_rule() -> dict[str, Any]:
    return {
        "id": card_rule_id("email", "mail_draft"),
        "scope": {"connection": "email", "tool": "mail_draft", "kind": "write"},
        "state": "auto",
        "accepted": True,
        "origin": "approval_card",
        "yields_to_conditions": True,
        "understood_as": UNDERSTOOD_AS,
    }


def _payload(*rules: dict[str, Any]) -> dict[str, Any]:
    return {
        "guardrails": _set(*rules),
        "narrowing": {"tools": {"email": MAIL}},
        "definition": {},
    }


def _checked(p: dict[str, Any]) -> dict[str, RuleStatus]:
    return {
        r["id"]: RuleStatus(rule_hash(GuardrailRule.model_validate(r)), "checkable", {})
        for r in p["guardrails"]["rules"]
    }


def _decide(p: dict[str, Any], f: CallFacts, statuses: dict[str, RuleStatus] | None = None) -> Any:
    ctx = context_from(
        payload=p,
        frame={},
        statuses=_checked(p) if statuses is None else statuses,
        agent_threshold_eur=None,
    )
    return decide_connection_call(ctx, facts=f, skill_thresholds=(), value_eur=None, attributes={})


def test_card_rule_never_lifts_a_condition() -> None:
    """A later call that matches a condition on the connection still parks."""
    external = {
        "id": "c-extern",
        "scope": {"connection": "email"},
        "state": None,
        "accepted": True,
        "conditions": [
            {
                "field": {"source": "arg", "path": "to"},
                "type": "text",
                "op": "ends_with",
                "value": "@kunde.de",
                "then": "approval",
            }
        ],
    }
    p = _payload(external, _card_rule())
    held = _decide(p, _facts("write", to="x@kunde.de"))
    assert held.effect is Effect.REQUIRE_APPROVAL
    assert held.context["guardrail"]["source"] == "condition"
    assert _decide(p, _facts("write", to="x@firma.de")).effect is Effect.ALLOW


def test_card_rule_never_beats_a_never() -> None:
    never = {"id": "n", "scope": {"connection": "email"}, "state": "never", "accepted": True}
    p = _payload(never, _card_rule())
    assert _decide(p, _facts("write")).effect is Effect.DENY


@pytest.mark.parametrize("tier", ["outward", "destructive", "irreversible"])
def test_card_rule_covers_only_the_cards_tier(tier: RiskTier) -> None:
    """The same tool sent outward (or deleting) is not what the person allowed:
    the basic setting (vorsichtig) still asks."""
    p = _payload(_card_rule())
    assert _decide(p, _facts(tier)).effect is Effect.REQUIRE_APPROVAL
    assert _decide(p, _facts("write")).effect is Effect.ALLOW


def test_status_for_old_hash_does_not_apply() -> None:
    """Edit an accepted rule: the status row of its old version is ignored,
    so the edited rule counts strictly until it is checked again."""
    original = _card_rule()
    old_status = _checked(_payload(original))
    edited = {**original, "scope": {"connection": "email", "tool": "mail_draft"}}
    p = _payload(edited)
    verdict = _decide(p, _facts("write"), statuses=old_status)
    assert verdict.effect is Effect.REQUIRE_APPROVAL
    assert verdict.context["guardrail"]["source"] == "strict"
    assert _decide(p, _facts("write")).effect is Effect.ALLOW


async def test_publishing_the_card_rule_retires_the_personal_bridge(
    app_session: AppSessionFactory,
) -> None:
    """While the rule waited in the working copy the person got a personal
    approval; once the rule is published that approval is revoked, so deleting
    the visible rule later really ends the shortcut."""
    from oc8.agents.versioning import publish_version

    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        office = await _office(db, tenant, _set())
        office.agent.mission = "Antworte freundlich."
        await db.flush()
        approval = await _card(db, office, decided_by=office.editor, member_owned=True)
        rule = await rule_from_approval(
            db, approval=approval, member_id=office.editor, token_role="org_admin", may_publish=True
        )
        (bridge,) = (await db.execute(select(m.ToolAllowRule))).scalars().all()
        assert bridge.revoked_at is None

        await publish_version(db, office.agent, origin="person", published_by=office.editor)

        assert await rule_published(db, office.agent.id, rule)
        await db.refresh(bridge)
        assert bridge.revoked_at is not None
        # Once only: the marker is gone, a later publish does not look again.
        await db.refresh(approval)
        assert "card_rule" not in approval.payload


async def test_a_bridge_stays_while_the_published_rule_is_another_version(
    app_session: AppSessionFactory,
) -> None:
    """A publish that carries the card rule edited (another hash) does not
    retire the personal approval: the person's shortcut is not in effect."""
    from oc8.agents.versioning import publish_version

    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        office = await _office(db, tenant, _set())
        office.agent.mission = "Antworte freundlich."
        await db.flush()
        approval = await _card(db, office, decided_by=office.editor, member_owned=True)
        await rule_from_approval(
            db, approval=approval, member_id=office.editor, token_role="org_admin"
        )
        stored = dict(office.agent.guardrails)
        stored["rules"] = [{**r, "state": "approval"} for r in stored["rules"]]
        office.agent.guardrails = stored
        await db.flush()
        await publish_version(db, office.agent, origin="person", published_by=office.editor)
        (bridge,) = (await db.execute(select(m.ToolAllowRule))).scalars().all()
        assert bridge.revoked_at is None


async def test_another_persons_binding_breaks_when_the_card_rule_loosens_it(
    app_session: AppSessionFactory,
) -> None:
    from oc8.connections.access import binding_fingerprint
    from oc8.connections.confirmation import confirmation_holds, split_fingerprint

    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        office = await _office(db, tenant, _set())
        agent = office.agent
        digest = await binding_fingerprint(db, agent, "email", version_id=agent.current_version_id)
        split = await split_fingerprint(
            db, agent, "email", version_id=agent.current_version_id, held_back=True
        )
        approval = await _card(db, office, decided_by=office.editor)
        rule = await rule_from_approval(
            db, approval=approval, member_id=office.editor, token_role="org_admin", may_publish=True
        )
        assert await rule_published(db, agent.id, rule)
        await db.refresh(agent)
        assert not await confirmation_holds(
            db,
            agent,
            "email",
            version_id=agent.current_version_id,
            digest=digest,
            split=split.to_json(),
        )


def test_own_action_hold_does_not_offer_always_allow() -> None:
    """A hold an own action's rule raised was set deliberately for that
    exact action: "Immer erlauben" must not lift it with a tool-wide rule."""
    payload: dict[str, Any] = {
        "tool": "call_method",
        "arguments": {"model": "sale.order", "method": "action_confirm"},
        "risk_tier": "write",
        "connection_id": str(uuid.uuid4()),
        "guardrail": {
            "source": "own_action",
            "rule_id": "own-1",
            "state": "approval",
            "connection": "odoo",
            "tool": "call_method",
        },
    }
    approval = m.ApprovalRequest(action_type="tool_send", agent_id=uuid.uuid4(), payload=payload)
    assert not rule_offered(approval)
    row = {**payload, "guardrail": {**payload["guardrail"], "source": "row"}}
    assert rule_offered(
        m.ApprovalRequest(action_type="tool_send", agent_id=uuid.uuid4(), payload=row)
    )

"""Always allow for one web host: a rule carries the card's `scope` and
answers only a card with the same scope -- never a scoped card from a rule
without one, nor the reverse."""

from __future__ import annotations

import uuid
from typing import Any

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m
from oc8.approvals import decide_approval
from oc8.approvals.allow_rules import (
    auto_decide_by_rules,
    create_rule_from_approval,
    revoke_rule,
)
from oc8.auth.principal import Principal
from oc8.authz.scope import HumanActor, scope_for_principal
from tests.conftest import AppSessionFactory
from tests.copilot.direct_access_helpers import DirectOffice, chat_run, direct_office

pytestmark = pytest.mark.asyncio


async def _anna(db: AsyncSession, office: DirectOffice) -> HumanActor:
    principal = Principal(subject=office.subject, tenant_id=office.tenant, role="member")
    member, scope = await scope_for_principal(db, principal, upsert=True)
    assert member is not None
    return HumanActor(principal=principal, member=member, scope=scope)


async def _card(
    db: AsyncSession,
    office: DirectOffice,
    run: m.AgentRun,
    *,
    tool: str = "fetch_url",
    scope: str | None = "example.com",
) -> m.ApprovalRequest:
    payload: dict[str, Any] = {
        "tool": tool,
        "arguments": {"url": "https://example.com/"},
        "run_id": str(run.id),
        "risk_tier": "write",
        "connection_id": None,
        # Why it is held (`guardrails.card_rule.card_guardrail`): the gate's
        # per-host ask, or the basic posture for a card with no host.
        "guardrail": {"source": "web_access" if scope is not None else "basic"},
        "direct_access": {
            "member_id": str(office.member_id),
            "member_name": "Anna",
            "session_id": str(office.session_id),
            "tool_key": "web",
            "label": "web",
            "account": "organisation",
            "decider": "member",
            "department_id": None,
        },
    }
    if scope is not None:
        payload["scope"] = scope
    row = m.ApprovalRequest(
        tenant_id=office.tenant,
        agent_id=office.copilot_id,
        task_id=office.task_id,
        department_id=None,
        action_type="tool_send",
        title="web access",
        status="pending",
        payload=payload,
    )
    db.add(row)
    await db.flush()
    return row


async def _parked(db: AsyncSession, office: DirectOffice) -> m.AgentRun:
    run = await chat_run(db, office, state="waiting_for_approval")
    task = await db.get(m.Task, office.task_id)
    assert task is not None
    task.state = "waiting_for_approval"
    await db.flush()
    return run


async def _rule_for(
    db: AsyncSession, office: DirectOffice, *, scope: str | None
) -> tuple[m.ToolAllowRule, m.AgentRun]:
    run = await _parked(db, office)
    first = await _card(db, office, run, scope=scope)
    await decide_approval(
        db, first, decision="approve", tenant_id=office.tenant, actor=await _anna(db, office)
    )
    rule = await create_rule_from_approval(db, approval=first, member_id=office.member_id)
    run.state = "done"
    await db.flush()
    return rule, run


async def test_a_host_rule_answers_only_that_host(
    app_session: AppSessionFactory, redis_url: str
) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        office = await direct_office(db, tenant)
        rule, _ = await _rule_for(db, office, scope="example.com")
        assert rule.scope == "example.com"

        run = await _parked(db, office)
        same = await _card(db, office, run, scope="example.com")
        other = await _card(db, office, run, scope="other.com")
        assert await auto_decide_by_rules(db, run=run) == [run.id]
        await db.refresh(same)
        await db.refresh(other)
        assert same.status == "approved"
        assert other.status == "pending"


async def test_a_tool_rule_without_scope_does_not_cover_web_cards(
    app_session: AppSessionFactory, redis_url: str
) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        office = await direct_office(db, tenant)
        rule, _ = await _rule_for(db, office, scope=None)
        assert rule.scope is None

        run = await _parked(db, office)
        scoped = await _card(db, office, run, scope="example.com")
        assert await auto_decide_by_rules(db, run=run) == []
        await db.refresh(scoped)
        assert scoped.status == "pending"


async def test_a_host_rule_does_not_cover_a_card_without_scope(
    app_session: AppSessionFactory, redis_url: str
) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        office = await direct_office(db, tenant)
        await _rule_for(db, office, scope="example.com")

        run = await _parked(db, office)
        plain = await _card(db, office, run, scope=None)
        assert await auto_decide_by_rules(db, run=run) == []
        await db.refresh(plain)
        assert plain.status == "pending"


async def test_revoking_a_host_rule_brings_the_card_back(
    app_session: AppSessionFactory, redis_url: str
) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        office = await direct_office(db, tenant)
        rule, _ = await _rule_for(db, office, scope="example.com")
        assert await revoke_rule(db, rule_id=rule.id, member_id=office.member_id)

        run = await _parked(db, office)
        card = await _card(db, office, run, scope="example.com")
        assert await auto_decide_by_rules(db, run=run) == []
        await db.refresh(card)
        assert card.status == "pending"


async def test_one_live_rule_per_scope(app_session: AppSessionFactory, redis_url: str) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        office = await direct_office(db, tenant)
        a, _ = await _rule_for(db, office, scope="example.com")
        b, _ = await _rule_for(db, office, scope="other.com")
        again, _ = await _rule_for(db, office, scope="example.com")
        assert a.id != b.id
        assert again.id == a.id

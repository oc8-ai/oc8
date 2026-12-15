"""The tables rule suggestions learn from (`agent_rule_signal`) and offer
(`agent_rule_suggestion`): tenant-isolated, one signal per approval card, one
open suggestion per action and tier."""

from __future__ import annotations

import datetime as dt
import uuid
from decimal import Decimal
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from oc8 import models as m
from tests.conftest import AppSessionFactory

pytestmark = pytest.mark.asyncio


def _signal(tenant: uuid.UUID, agent: uuid.UUID, approval: uuid.UUID) -> m.RuleSignal:
    return m.RuleSignal(
        tenant_id=tenant,
        agent_id=agent,
        approval_id=approval,
        connection="erp",
        tool="create_invoice",
        tier="write",
        decision="approved",
        hold="plain",
        value=Decimal("1940"),
        value_field={"source": "arg", "path": "amount"},
        decided_by=uuid.uuid4(),
        marker="m1",
        decided_at=dt.datetime.now(tz=dt.UTC),
    )


def _suggestion(
    tenant: uuid.UUID, agent: uuid.UUID, *, tier: str = "write", state: str = "open"
) -> m.RuleSuggestion:
    evidence: dict[str, Any] = {
        "approved": 5,
        "rejected": 0,
        "highest_approved": None,
        "lowest_rejected": None,
        "approvers": {},
    }
    return m.RuleSuggestion(
        tenant_id=tenant,
        agent_id=agent,
        connection="erp",
        tool="create_invoice",
        tier=tier,
        pattern="always",
        state=state,
        proposal={"change": "new_rule", "field": None, "target": None},
        evidence=evidence,
        marker="m1",
    )


async def test_rows_are_tenant_isolated(app_session: AppSessionFactory) -> None:
    tenant_a, tenant_b, agent = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    async with app_session(tenant_a) as db:
        db.add(_signal(tenant_a, agent, uuid.uuid4()))
        db.add(_suggestion(tenant_a, agent))
    async with app_session(tenant_a) as db:
        assert len((await db.execute(select(m.RuleSignal))).scalars().all()) >= 1
        suggestion = (
            await db.execute(select(m.RuleSuggestion).where(m.RuleSuggestion.agent_id == agent))
        ).scalar_one()
        assert suggestion.own_action == "" and suggestion.state == "open"
    async with app_session(tenant_b) as db:
        assert (await db.execute(select(m.RuleSignal))).scalars().all() == []
        assert (await db.execute(select(m.RuleSuggestion))).scalars().all() == []


async def test_one_open_suggestion_per_action_and_tier(app_session: AppSessionFactory) -> None:
    tenant, agent = uuid.uuid4(), uuid.uuid4()
    async with app_session(tenant) as db:
        db.add(_suggestion(tenant, agent))
        db.add(_suggestion(tenant, agent, state="declined"))
        db.add(_suggestion(tenant, agent, tier="outward"))
    with pytest.raises(IntegrityError):
        async with app_session(tenant) as db:
            db.add(_suggestion(tenant, agent))
            await db.flush()


async def test_one_signal_per_card(app_session: AppSessionFactory) -> None:
    tenant, agent, approval = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    async with app_session(tenant) as db:
        db.add(_signal(tenant, agent, approval))
    with pytest.raises(IntegrityError):
        async with app_session(tenant) as db:
            db.add(_signal(tenant, agent, approval))
            await db.flush()


async def test_a_domains_suggestion_is_stored(app_session: AppSessionFactory) -> None:
    tenant, agent = uuid.uuid4(), uuid.uuid4()
    row = _suggestion(tenant, agent, tier="outward")
    row.pattern = "domains"
    row.bound = None
    async with app_session(tenant) as db:
        db.add(row)
        await db.flush()
    assert "domains" in m.learning.SUGGESTION_PATTERNS


async def test_a_signal_keeps_its_recipient_domains(app_session: AppSessionFactory) -> None:
    tenant, agent = uuid.uuid4(), uuid.uuid4()
    signal = _signal(tenant, agent, uuid.uuid4())
    signal.recipient_domains = {"domains": ["partner.de"]}
    async with app_session(tenant) as db:
        db.add(signal)
    async with app_session(tenant) as db:
        got = (
            await db.execute(select(m.RuleSignal).where(m.RuleSignal.agent_id == agent))
        ).scalar_one()
        assert got.recipient_domains == {"domains": ["partner.de"]}

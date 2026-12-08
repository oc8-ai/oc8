"""`AgentGuardrailRuleStatus` maps onto the table migration 0161 creates:
one row per rule version, `detail` defaults to `{}`, and a second row for
the same rule version is refused."""

from __future__ import annotations

import uuid

import pytest
from sqlalchemy.exc import IntegrityError

from oc8 import models as m
from tests.conftest import AppSessionFactory

pytestmark = pytest.mark.asyncio


async def test_one_row_per_rule_version(app_session: AppSessionFactory) -> None:
    tenant_id, agent_id = uuid.uuid4(), uuid.uuid4()
    async with app_session(tenant_id) as db:
        db.add_all(
            [
                m.AgentGuardrailRuleStatus(
                    tenant_id=tenant_id,
                    agent_id=agent_id,
                    rule_id="r1",
                    rule_hash=h,
                    check="pending",
                )
                for h in ("h1", "h2")
            ]
        )
        await db.flush()
        row = (
            await db.execute(
                m.AgentGuardrailRuleStatus.__table__.select().where(
                    m.AgentGuardrailRuleStatus.rule_hash == "h1"
                )
            )
        ).one()
        assert row.detail == {}
        assert row.effective_since is None

    with pytest.raises(IntegrityError):
        async with app_session(tenant_id) as db:
            db.add(
                m.AgentGuardrailRuleStatus(
                    tenant_id=tenant_id,
                    agent_id=agent_id,
                    rule_id="r1",
                    rule_hash="h1",
                    check="checkable",
                )
            )
            await db.flush()

"""A run's approval decisions and expiries are in the audit trail under that
run: `approval.<decision>` and `approval.expire` name the run (and its chat)
in `resource`, so `/audit?run_id=` lists them next to the run's tool calls."""

from __future__ import annotations

import datetime as dt
import uuid

import pytest
from sqlalchemy import select

from oc8 import models as m
from oc8.api.v1.audit import _filtered
from oc8.approvals import decide_approval
from oc8.approvals.service import expire_approval
from tests.approvals.test_tool_allow_rules import _anna, _card, _parked
from tests.audit.helpers import flush_audit
from tests.conftest import AppSessionFactory
from tests.copilot.direct_access_helpers import direct_office

pytestmark = pytest.mark.asyncio


async def _by_run(db, *, run_id: uuid.UUID | None = None, chat: uuid.UUID | None = None):
    stmt = _filtered(
        select(m.AuditEvent),
        category="approval",
        action=None,
        actor_type=None,
        decision=None,
        responsible_type=None,
        from_ts=None,
        to_ts=dt.datetime.now(dt.UTC) + dt.timedelta(minutes=1),
        run_id=run_id,
        chat_session_id=chat,
    )
    return (await db.execute(stmt.order_by(m.AuditEvent.seq))).scalars().all()


async def test_a_decision_and_an_expiry_are_listed_under_their_run(
    app_session: AppSessionFactory, redis_url: str
) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        office = await direct_office(db, tenant)
        decided_run = await _parked(db, office)
        decided = await _card(db, office, decided_run)
        await decide_approval(
            db, decided, decision="reject", tenant_id=tenant, actor=await _anna(db, office)
        )
        expired_run = await _parked(db, office)
        expired = await _card(db, office, expired_run)
        await expire_approval(db, expired)
        await flush_audit(db)
        by_decided = await _by_run(db, run_id=decided_run.id)
        by_expired = await _by_run(db, run_id=expired_run.id)
        by_chat = await _by_run(db, chat=office.session_id)
    assert [(e.action, e.resource["approval_id"]) for e in by_decided] == [
        ("approval.reject", str(decided.id))
    ]
    assert [(e.action, e.resource["approval_id"]) for e in by_expired] == [
        ("approval.expire", str(expired.id))
    ]
    assert {e.action for e in by_chat} == {"approval.reject", "approval.expire"}

"""`agent.guardrails` is behaviour, so it is versioned: a snapshot carries
it, and changing it is an unpublished change until the next publish."""

from __future__ import annotations

import uuid

import pytest

from oc8 import models as m
from oc8.agents.versioning import draft_status, publish_version, snapshot_agent
from tests.conftest import AppSessionFactory

pytestmark = pytest.mark.asyncio

_SET = {
    "schema_version": 1,
    "basic": "vorsichtig",
    "rules": [{"id": "r1", "scope": {"connection": "erp"}, "state": "never"}],
}


async def _draft_agent(app_session: AppSessionFactory) -> m.Agent:
    tenant_id = uuid.uuid4()
    async with app_session(tenant_id) as db:
        dept = m.Department(tenant_id=tenant_id, name="Eng", frame={})
        db.add(dept)
        await db.flush()
        agent = m.Agent(tenant_id=tenant_id, department_id=dept.id, name="Guarded")
        db.add(agent)
        await db.flush()
    return agent


async def test_snapshot_includes_guardrails(app_session: AppSessionFactory) -> None:
    agent = await _draft_agent(app_session)
    async with app_session(agent.tenant_id) as db:
        a = await db.get(m.Agent, agent.id)
        assert a is not None
        assert a.guardrails == {}
        a.guardrails = _SET
        await db.flush()
        snap = await snapshot_agent(db, a)
    assert snap["guardrails"] == _SET


async def test_guardrails_change_is_an_unpublished_change(
    app_session: AppSessionFactory,
) -> None:
    agent = await _draft_agent(app_session)
    async with app_session(agent.tenant_id) as db:
        a = await db.get(m.Agent, agent.id)
        assert a is not None
        await publish_version(db, a, note="v1", origin="system")
        assert (await draft_status(db, a)).dirty is False
        a.guardrails = _SET
        await db.flush()
        status = await draft_status(db, a)
        assert status.dirty is True
        assert status.changed_fields == (
            "guardrails.basic",
            "guardrails.rules",
            "guardrails.schema_version",
        )

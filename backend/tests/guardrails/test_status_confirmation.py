"""Status is not content (ruling I2): a rule saved and published while its
check is pending, then checked in the background, keeps a person's
confirmation -- the status flip from pending to checkable is no edit."""

from __future__ import annotations

from typing import Any

import pytest
from sqlalchemy import select

from oc8 import models as m
from oc8.agents.versioning import publish_version
from oc8.connections.access import unconfirmed_reason
from oc8.connections.access_write import write_tool_access
from oc8.guardrails.legacy import guardrails_json
from oc8.guardrails.model import parse_guardrails
from oc8.guardrails.status import refresh_statuses, upsert_statuses
from tests.conftest import AppSessionFactory
from tests.connections.helpers import credential_row, member
from tests.factories import _make_agent

pytestmark = pytest.mark.asyncio

RW: dict[str, Any] = {"enabled": True, "read": True, "modify": True}
LIMIT = {
    "id": "cap",
    "scope": {"connection": "t"},
    "state": None,
    "limit": {"max": 5, "per": "day"},
    "accepted": True,
}


async def _reason(
    app_session: AppSessionFactory, agent: m.Agent, anna: Any, cred: Any
) -> str | None:
    async with app_session(agent.tenant_id) as db:
        live = await db.get(m.Agent, agent.id)
        row = await db.scalar(
            select(m.AgentToolAccess).where(
                m.AgentToolAccess.agent_id == agent.id, m.AgentToolAccess.tool_key == "t"
            )
        )
        assert live is not None and row is not None
        return await unconfirmed_reason(
            db, row, live, "t", cred, anna, version_id=live.current_version_id
        )


async def test_status_flip_keeps_the_confirmation(app_session: AppSessionFactory) -> None:
    agent = await _make_agent(
        app_session, guardrails={"schema_version": 1, "basic": "ausgewogen", "rules": []}
    )
    tenant = agent.tenant_id
    anna = await member(app_session, tenant, "anna@acme.test", name="Anna")
    cred = await credential_row(app_session, tenant, owner=anna)
    async with app_session(tenant) as db:
        dept = await db.get(m.Department, agent.department_id)
        live = await db.get(m.Agent, agent.id)
        assert dept is not None and live is not None
        dept.frame = {"tools": {"t": dict(RW)}}
        # The manifest row the catalog reads the connection's actions from.
        db.add(
            m.McpConnection(
                tenant_id=tenant,
                name="t",
                server_url="",
                transport="stdio",
                config={},
                scopes={"read": ["t_read"], "modify": ["t_write"]},
            )
        )
        await db.flush()
        await write_tool_access(
            db,
            agent=live,
            tool_key="t",
            mode="fixed",
            oauth_connection_id=None,
            credential_id=cred,
            set_by_member_id=anna,
            set_with_manage=False,
            actor_type="operator",
            actor_id=anna,
        )
    assert await _reason(app_session, agent, anna, cred) is None

    # Someone else saves a tightening rule and publishes it while its check
    # is still pending.
    async with app_session(tenant) as db:
        live = await db.get(m.Agent, agent.id)
        assert live is not None
        gs = parse_guardrails({"schema_version": 1, "rules": [LIMIT]}, strict=True)
        live.guardrails = guardrails_json(gs)
        await upsert_statuses(db, agent=live, gs=gs, catalog=[], member_id=None)
        await publish_version(db, live, origin="system")
    async with app_session(tenant) as db:
        [row] = (await db.execute(select(m.AgentGuardrailRuleStatus))).scalars().all()
        assert (row.check, row.effective_since) == ("pending", None)
    assert await _reason(app_session, agent, anna, cred) is None

    # The background check passes: the status flips and the rule takes effect.
    async with app_session(tenant) as db:
        assert await refresh_statuses(db, tenant_id=tenant, agent_id=agent.id) == ["cap"]
    async with app_session(tenant) as db:
        [row] = (await db.execute(select(m.AgentGuardrailRuleStatus))).scalars().all()
        assert row.check == "checkable" and row.effective_since is not None
    assert await _reason(app_session, agent, anna, cred) is None

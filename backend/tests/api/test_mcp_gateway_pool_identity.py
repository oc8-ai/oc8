"""The gateway hands the pool the identity a call acts as: the person the run
acts for, the agent's department and the access right. Two people never share
a session, so the pool must be told who each call is for."""

from __future__ import annotations

import uuid
from typing import Any

import pytest

from oc8 import models as m
from oc8.agent import mcp_pool
from tests.api.test_mcp_gateway import _FakeMcp, _rpc, _seed, _token
from tests.conftest import AppSessionFactory

pytestmark = pytest.mark.asyncio


async def test_gateway_calls_pass_the_runs_identity_to_the_pool(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[dict[str, Any]] = []

    async def fake_call(connection_id: uuid.UUID, **kwargs: Any) -> str:
        seen.append(kwargs)
        return "ok"

    monkeypatch.setattr("oc8.agent.mcp_client.McpSession", _FakeMcp)
    monkeypatch.setattr(mcp_pool, "call", fake_call)
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        agent_id, run_id, _task = await _seed(db, tenant)
        member = m.OrgMember(
            tenant_id=tenant,
            subject="anna@acme.test",
            subject_uuid=uuid.uuid4(),
            display_name="Anna",
            email="anna@acme.test",
        )
        db.add(member)
        await db.flush()
        run = await db.get(m.AgentRun, run_id)
        agent = await db.get(m.Agent, agent_id)
        assert run is not None and agent is not None
        run.context = {**run.context, "on_behalf_of": str(member.id)}
        acting, department = member.id, agent.department_id

    code, body = await _rpc(
        _token(tenant, agent_id, run_id),
        "tools/call",
        {"name": "search_records", "arguments": {"model": "crm.lead"}},
    )
    assert code == 200, body
    assert body["result"]["isError"] is False, body
    [kwargs] = seen
    assert kwargs["reusable"] is True
    assert kwargs["identity"] == mcp_pool.SessionIdentity(acting, department, "modify")

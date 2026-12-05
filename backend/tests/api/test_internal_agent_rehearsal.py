"""A rehearsal (test run) on the isolated runtime: only provably read-only
calls execute; everything else is recorded as simulated and answered with a
simulated result, and the run never waits for a person."""

from __future__ import annotations

import uuid
from typing import Any

import pytest
from sqlalchemy import select

from tests.api.test_internal_agent import _LAST_STEP, _LS, _post_tool, _step_with_scripted_turns
from tests.api.test_internal_agent_tools_batch import _post_tools, _seed_mcp_run

REHEARSAL = {"rehearsal": {"suite_run_id": str(uuid.uuid4()), "case_id": str(uuid.uuid4())}}


async def _rehearse(db: Any, run_id: uuid.UUID) -> None:
    from oc8 import models as m

    run = await db.get(m.AgentRun, run_id)
    run.source = "rehearsal"
    run.context = {**run.context, **REHEARSAL}
    await db.flush()


async def _context(app_session: Any, tenant: uuid.UUID, run_id: uuid.UUID) -> dict[str, Any]:
    from oc8 import models as m

    async with app_session(tenant) as db:
        run = await db.get(m.AgentRun, run_id)
        return dict(run.context)


@pytest.mark.asyncio
async def test_isolated_rehearsal_reads_and_simulates_writes(
    app_session: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    called: list[str] = []

    async def fake_call(connection_id: uuid.UUID, *, tool: str = "", **kwargs: Any) -> str:
        called.append(tool)
        return f"ok:{tool}"

    monkeypatch.setattr("oc8.api.v1.internal_agent.mcp_pool.call", fake_call)
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:  # type: ignore[operator]
        agent_id, run_id, _conn_id = await _seed_mcp_run(db, tenant)
        await _rehearse(db, run_id)

    code, body = await _post_tools(
        tenant,
        agent_id,
        run_id,
        [
            {"id": "c1", "name": "search_records", "arguments": {"model": "crm.lead"}},
            {"id": "c2", "name": "create_record", "arguments": {"model": "crm.lead"}},
        ],
    )

    assert code == 200, body
    assert called == ["search_records"]
    read, write = body["results"]
    assert read["status"] == "ok" and not read.get("simulated")
    assert write["status"] == "ok"
    assert write["simulated"] is True
    assert "[test run]" in write["output"]
    records = (await _context(app_session, tenant, run_id))["toolCalls"]
    assert [r["tool"] for r in records] == ["search_records", "create_record"]
    assert "simulated" not in records[0]
    assert records[1]["simulated"] is True
    assert records[1]["state"] == "done"


@pytest.mark.asyncio
async def test_isolated_rehearsal_never_raises_an_approval(
    app_session: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    from oc8 import models as m

    async def fake_call(connection_id: uuid.UUID, *, tool: str = "", **kwargs: Any) -> str:
        raise AssertionError(f"{tool} must not be dispatched")

    monkeypatch.setattr("oc8.api.v1.internal_agent.mcp_pool.call", fake_call)
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:  # type: ignore[operator]
        agent_id, run_id, _conn_id = await _seed_mcp_run(
            db, tenant, approval_actions=["create_record"]
        )
        await _rehearse(db, run_id)

    code, body = await _post_tools(
        tenant,
        agent_id,
        run_id,
        [{"id": "c1", "name": "create_record", "arguments": {"model": "crm.lead"}}],
    )

    assert code == 200, body
    (result,) = body["results"]
    assert result["status"] == "ok"
    assert result["simulated"] is True
    ctx = await _context(app_session, tenant, run_id)
    assert "isolated_result" not in ctx
    assert ctx["toolCalls"][-1]["wouldAsk"] == "approval"
    async with app_session(tenant) as db:  # type: ignore[operator]
        held = (await db.execute(select(m.ApprovalRequest))).scalars().all()
        assert held == []


@pytest.mark.asyncio
async def test_isolated_rehearsal_answers_a_tool_question_itself(
    app_session: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    from oc8.agent.elicitation import ElicitationNeeded

    async def fake_call(connection_id: uuid.UUID, *, tool: str = "", **kwargs: Any) -> str:
        raise ElicitationNeeded("Which company?")

    monkeypatch.setattr("oc8.api.v1.internal_agent.mcp_pool.call", fake_call)
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:  # type: ignore[operator]
        agent_id, run_id, _conn_id = await _seed_mcp_run(db, tenant)
        await _rehearse(db, run_id)

    code, body = await _post_tools(
        tenant,
        agent_id,
        run_id,
        [{"id": "c1", "name": "search_records", "arguments": {"model": "crm.lead"}}],
    )

    assert code == 200, body
    (result,) = body["results"]
    assert result["status"] == "ok"
    assert result["simulated"] is True
    ctx = await _context(app_session, tenant, run_id)
    assert "pending_elicitation" not in ctx
    assert "isolated_result" not in ctx
    assert ctx["toolCalls"][-1]["wouldAsk"] == "user"


@pytest.mark.asyncio
async def test_isolated_rehearsal_never_runs_a_local_shell(
    app_session: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The shell runs run_shell before /tools decides, so /step gives no
    go-ahead in a rehearsal; /tools then answers the call as simulated."""
    body, _n, _ctx = await _step_with_scripted_turns(
        app_session, monkeypatch, [[_LS]], context=REHEARSAL, source="rehearsal"
    )
    assert [c["name"] for c in body["tool_calls"]] == ["run_shell"]
    assert body["local_allowed"] == []
    assert body["local_allowed_calls"] == []

    tenant, agent_id, run_id = _LAST_STEP["world"]
    code, result = await _post_tool(tenant, agent_id, run_id, "run_shell", {"command": "ls"})
    assert code == 200, result
    assert result["status"] == "ok"
    assert result["simulated"] is True
    assert "[test run]" in result["output"]

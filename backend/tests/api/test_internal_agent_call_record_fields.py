"""`step`, `state`, `connection` on the ISOLATED runtime's call records
(run step timeline, Task 5), including the parked call this runtime never
recorded at all.

Helpers (`_agent_token`, `_mcp_backed_run`, `_post_tool`) are imported from
`tests/api/test_internal_agent.py` rather than duplicated here, so they can't
drift from that file's own copies.
"""

from __future__ import annotations

import asyncio
import uuid
from typing import Any

import pytest

from oc8 import models as m
from oc8.agent import mcp_pool
from oc8.agent.harness.call_phases import PHASES
from oc8.agent.mcp_pool import CallTiming
from oc8.runtime.step_record import REQUIRED_CALL_KEYS
from tests.api.test_internal_agent import _mcp_backed_run, _post_tool
from tests.api.test_internal_agent_tools_batch import _post_tools, _seed_mcp_run
from tests.conftest import AppSessionFactory

pytestmark = pytest.mark.asyncio


async def test_a_dispatched_call_records_step_state_and_connection(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    class _Session:
        tools: list[Any] = []

        def __init__(self, *a: Any, **kw: Any) -> None:
            pass

        async def __aenter__(self) -> Any:
            return self

        async def __aexit__(self, *a: Any) -> None:
            return None

        async def call(self, name: str, arguments: dict[str, Any]) -> str:
            return "created id=1"

    monkeypatch.setattr("oc8.agent.mcp_client.McpSession", _Session)

    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        agent_id, run_id = await _mcp_backed_run(db, tenant)
        run = await db.get(m.AgentRun, run_id)
        assert run is not None
        run.context = {**run.context, "steps": 2}
        await db.commit()

    code, body = await _post_tool(
        tenant,
        agent_id,
        run_id,
        "create_record",
        {"model": "sale.order", "values": {"partner_id": 7}},
    )
    assert code == 200, body

    async with app_session(tenant) as db:
        run = await db.get(m.AgentRun, run_id)
        assert run is not None
        entry = run.context["toolCalls"][-1]

    assert REQUIRED_CALL_KEYS <= set(entry)
    assert entry["state"] == "done"
    assert entry["step"] == 2
    assert entry["connection"] == "odoo"


async def test_a_denied_call_is_denied_and_carries_the_reason(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    class _Never:
        tools: list[Any] = []

        def __init__(self, *a: Any, **kw: Any) -> None:
            pass

        async def __aenter__(self) -> Any:
            return self

        async def __aexit__(self, *a: Any) -> None:
            return None

        async def call(self, name: str, arguments: dict[str, Any]) -> str:
            raise AssertionError("a denied call must never reach the tool server")

    monkeypatch.setattr("oc8.agent.mcp_client.McpSession", _Never)

    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        # modify=False -> the frame denies create_record outright.
        agent_id, run_id = await _mcp_backed_run(db, tenant, modify=False)
        await db.commit()

    code, body = await _post_tool(
        tenant,
        agent_id,
        run_id,
        "create_record",
        {"model": "sale.order", "values": {"partner_id": 7}},
    )
    assert code == 200, body
    assert body["status"] == "denied", body

    async with app_session(tenant) as db:
        run = await db.get(m.AgentRun, run_id)
        assert run is not None
        entry = run.context["toolCalls"][-1]

    assert entry["state"] == "denied"
    assert "startedAt" not in entry
    assert entry["reason"]


# ------------------------------------------------------------ call phases


class _PhaseBridge:
    """A bridge behind the real pool: a call takes `arguments["delay"]`
    seconds (else 10 ms); the class keeps the most calls in flight at once."""

    inflight = 0
    max_inflight = 0

    def __init__(self, *a: Any, **kw: Any) -> None:
        self.tools: list[Any] = []

    async def __aenter__(self) -> _PhaseBridge:
        return self

    async def __aexit__(self, *a: Any) -> None:
        return None

    async def ping(self) -> None:
        return None

    async def call(self, tool: str, arguments: dict[str, Any]) -> str:
        cls = _PhaseBridge
        cls.inflight += 1
        cls.max_inflight = max(cls.max_inflight, cls.inflight)
        try:
            await asyncio.sleep(float(arguments.get("delay", 0.01)))
        finally:
            cls.inflight -= 1
        return f"ok:{tool}"


@pytest.fixture
async def phase_pool(monkeypatch: pytest.MonkeyPatch) -> Any:
    """The real pool over `_PhaseBridge`."""
    monkeypatch.setattr("oc8.agent.mcp_client.McpSession", _PhaseBridge)
    _PhaseBridge.inflight = _PhaseBridge.max_inflight = 0
    await mcp_pool.close_all()
    yield mcp_pool
    await mcp_pool.close_all()


async def _live_calls(app_session: AppSessionFactory, tenant: uuid.UUID, run_id: uuid.UUID) -> Any:
    async with app_session(tenant) as db:
        run = await db.get(m.AgentRun, run_id)
        assert run is not None
        return run.context["toolCalls"]


def _assert_phases_tile(call: dict[str, Any]) -> None:
    assert set(call["phases"]) == set(PHASES)
    assert all(isinstance(ms, int) and ms >= 0 for ms in call["phases"].values())
    assert call["sessionUse"] in ("reused", "opened", "waited")
    assert call["durationMs"] == sum(call["phases"].values())


async def test_a_dispatched_call_records_its_phases(
    app_session: AppSessionFactory, phase_pool: Any
) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        agent_id, run_id = await _mcp_backed_run(db, tenant)
        await db.commit()

    code, body = await _post_tool(
        tenant,
        agent_id,
        run_id,
        "create_record",
        {"model": "sale.order", "values": {"partner_id": 7}, "delay": 0.05},
    )
    assert code == 200, body

    call = (await _live_calls(app_session, tenant, run_id))[-1]
    _assert_phases_tile(call)
    assert call["sessionUse"] == "opened", "the first call of the connection opens its session"
    assert call["phases"]["call"] >= 40, call["phases"]
    # Durations nest under `phases`; nothing of the launch rides along.
    assert not set(PHASES) & set(call)
    assert not {"env", "headers", "launch"} & set(call)
    assert "retries" not in call and "throttled" not in call


async def test_a_prefetched_read_records_its_phases_too(
    app_session: AppSessionFactory, phase_pool: Any
) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        agent_id, run_id, _conn_id = await _seed_mcp_run(db, tenant, parallel_tool_calls=True)
        await db.commit()

    code, body = await _post_tools(
        tenant,
        agent_id,
        run_id,
        [
            {
                "id": f"c{i}",
                "name": "search_records",
                "arguments": {"model": model, "delay": 0.05},
            }
            for i, model in enumerate(("crm.lead", "res.partner"), start=1)
        ],
    )
    assert code == 200, body
    assert [r["status"] for r in body["results"]] == ["ok", "ok"]
    assert _PhaseBridge.max_inflight == 2, "both reads were prefetched together"

    calls = await _live_calls(app_session, tenant, run_id)
    assert len(calls) == 2
    for call in calls:
        _assert_phases_tile(call)
        assert call["phases"]["call"] >= 40, call["phases"]
        assert call["limit"] >= 1


async def test_a_prefetched_reads_wait_for_a_slot_is_in_its_duration(
    app_session: AppSessionFactory, phase_pool: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One read at a time: the second waits for the first. That wait is part
    of its duration (as `prepare`), so `durationMs` is close to its wall."""
    monkeypatch.setattr("oc8.api.v1.internal_agent._read_parallel_limit", lambda: 1)
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        agent_id, run_id, _conn_id = await _seed_mcp_run(db, tenant, parallel_tool_calls=True)
        await db.commit()

    code, body = await _post_tools(
        tenant,
        agent_id,
        run_id,
        [
            {
                "id": f"c{i}",
                "name": "search_records",
                "arguments": {"model": model, "delay": 0.1},
            }
            for i, model in enumerate(("crm.lead", "res.partner"), start=1)
        ],
    )
    assert code == 200, body
    assert _PhaseBridge.max_inflight == 1

    _first, second = await _live_calls(app_session, tenant, run_id)
    _assert_phases_tile(second)
    assert second["phases"]["call"] >= 90, second["phases"]
    assert second["phases"]["prepare"] >= 90, "its wait for the first read"
    assert second["durationMs"] >= 190, second["phases"]


async def test_a_call_whose_session_never_opened_says_no_session_use(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The bridge fails to start: the call got no session, so the live log
    does not claim it "opened" one."""

    class _Broken(_PhaseBridge):
        async def __aenter__(self) -> _PhaseBridge:
            raise RuntimeError("bridge failed to start")

    monkeypatch.setattr("oc8.agent.mcp_client.McpSession", _Broken)
    await mcp_pool.close_all()
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        agent_id, run_id = await _mcp_backed_run(db, tenant)
        await db.commit()

    try:
        code, body = await _post_tool(
            tenant, agent_id, run_id, "create_record", {"model": "sale.order", "values": {}}
        )
    finally:
        await mcp_pool.close_all()
    assert code == 200, body
    assert "ERROR" in str(body.get("output", "")), body

    call = (await _live_calls(app_session, tenant, run_id))[-1]
    assert call["sessionUse"] is None, call


async def test_a_refused_call_records_no_phases(
    app_session: AppSessionFactory, phase_pool: Any
) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        # modify=False -> the frame denies create_record outright.
        agent_id, run_id = await _mcp_backed_run(db, tenant, modify=False)
        await db.commit()

    code, body = await _post_tool(
        tenant,
        agent_id,
        run_id,
        "create_record",
        {"model": "sale.order", "values": {"partner_id": 7}},
    )
    assert code == 200, body
    assert body["status"] == "denied", body

    call = (await _live_calls(app_session, tenant, run_id))[-1]
    assert "phases" not in call and "durationMs" not in call
    assert "sessionUse" not in call


async def test_a_throttled_call_says_how_often_it_was_retried(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def throttled_call(connection_id: uuid.UUID, **kwargs: Any) -> str:
        timing: CallTiming = kwargs["timing"]
        timing.session = "reused"
        timing.limit_at_start = 4
        timing.throttled = True
        timing.retries = 2
        return "ok"

    monkeypatch.setattr("oc8.api.v1.internal_agent.mcp_pool.call", throttled_call)
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        agent_id, run_id, _conn_id = await _seed_mcp_run(db, tenant)
        await db.commit()

    code, body = await _post_tools(
        tenant,
        agent_id,
        run_id,
        [{"id": "c1", "name": "search_records", "arguments": {"model": "crm.lead"}}],
    )
    assert code == 200, body

    call = (await _live_calls(app_session, tenant, run_id))[-1]
    _assert_phases_tile(call)
    assert call["sessionUse"] == "reused"
    assert call["limit"] == 4
    assert call["retries"] == 2
    assert call["throttled"] is True


async def test_a_dispatched_call_meters_its_phases_through_the_commit(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch, phase_pool: Any
) -> None:
    recorded: list[tuple[dict[str, int], str]] = []

    def record(phases: Any, *, path: str) -> None:
        recorded.append((dict(phases), path))

    monkeypatch.setattr("oc8.api.v1.internal_agent.record_tool_phases", record)
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        agent_id, run_id = await _mcp_backed_run(db, tenant)
        await db.commit()

    code, body = await _post_tool(
        tenant,
        agent_id,
        run_id,
        "create_record",
        {"model": "sale.order", "values": {"partner_id": 7}},
    )
    assert code == 200, body

    call = (await _live_calls(app_session, tenant, run_id))[-1]
    ((metered, path),) = recorded
    assert path == "isolated"
    assert set(metered) == set(PHASES)
    # The metric's `after` runs on through the commit; the stored row cannot.
    assert metered["after"] >= call["phases"]["after"]
    assert {k: v for k, v in metered.items() if k != "after"} == {
        k: v for k, v in call["phases"].items() if k != "after"
    }

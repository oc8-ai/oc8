"""A system disconnected by an administrator stays unreachable when the work
passes to another run: the new run gets the system's id, which finds a
disconnected one too, and so what the handing run knew of it."""

from __future__ import annotations

import uuid
from typing import Any

import pytest
from sqlalchemy import select

from oc8 import models as m
from oc8.agent import mcp_pool, mcp_warm
from oc8.agent.control_tools import _create_delegation
from oc8.agent.engine import RunResult
from oc8.api.v1.run import run_to_dto
from oc8.connections.tool_connection import CONNECTED_KEY, note_connected
from oc8.modelrouter import CompletionResult, ToolCall, Usage, chunk_from_result
from oc8.runtime.adapter import Oc8AgentRuntime
from oc8.runtime.executor import execute_run, wake_parent_for
from oc8.runtime.queue import RunMessage
from oc8.runtime.repository import RunRepository
from tests.conftest import AppSessionFactory
from tests.data_rights.gates import GATES, READ_INVOICES, Gate, custom
from tests.data_rights.rights import NOBODY_ASKED, World

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("shipped_capas", "redis_url")]

READ = ("search_records", READ_INVOICES)
NO_ACCESS = "You don't have access to this."


@pytest.fixture(params=GATES)
async def gate(
    request: pytest.FixtureRequest,
    app_session: AppSessionFactory,
    monkeypatch: pytest.MonkeyPatch,
) -> Any:
    await mcp_pool.close_all()
    yield Gate(request.param, World(app_session), monkeypatch)
    await mcp_pool.close_all()


async def _delegates(gate: Gate) -> uuid.UUID:
    """The run hands its work on; the sub-run waits in the queue."""
    helper = await gate.new_agent(gate.team)
    async with gate.world.app_session(gate.world.tenant) as db:
        run = await db.get_one(m.AgentRun, gate.run_id)
        sub = await _create_delegation(
            db,
            tenant_id=gate.world.tenant,
            task=await db.get_one(m.Task, run.task_id),
            executing_run=run,
            target=await db.get_one(m.Agent, helper.id),
            task_text="look it up",
            mcp_conn=await db.get_one(m.McpConnection, gate.conn.id),
        )
        assert sub.context["mcp_connection_id"] == str(gate.conn.id)
        return sub.id


async def _ends(gate: Gate) -> uuid.UUID:
    """The sub-run ends; the wake-up of its lead waits in the queue."""
    async with gate.world.app_session(gate.world.tenant) as db:
        run = await db.get_one(m.AgentRun, gate.run_id)
        run.state = "done"
        wake_id = await wake_parent_for(
            db,
            RunRepository(db),
            run,
            parent_task_id=uuid.UUID(run.context["parent_task_id"]),
            sub_task_label="look it up",
            delegation_depth=1,
            output="found it",
            succeeded=True,
            restricted=False,
            mcp_connection_id=gate.conn.id,
        )
        assert wake_id is not None
        wake = await db.get_one(m.AgentRun, wake_id)
        assert wake.context["mcp_connection_id"] == str(gate.conn.id)
        return wake_id


async def _starts(gate: Gate, run_id: uuid.UUID) -> None:
    """The executor takes the queued run up."""
    async with gate.world.app_session(gate.world.tenant) as db:
        run = await db.get_one(m.AgentRun, run_id)
        task = m.Task(
            tenant_id=gate.world.tenant,
            department_id=gate.team,
            assigned_agent_id=run.agent_id,
            title="look it up",
            state="in_progress",
            delegation_depth=int(run.context["delegation_depth"]),
        )
        db.add(task)
        await db.flush()
        run.state, run.task_id = "running", task.id
        run.context = {
            **run.context,
            **NOBODY_ASKED,
            "tool_file_arguments": {},
            "tool_file_connections": [gate.conn.name],
        }
        await db.flush()
        await note_connected(db, run)
    gate.run_id = run_id


async def _connected(gate: Gate, connected: bool) -> None:
    await gate.world.change(m.McpConnection, gate.conn.id, connected=connected)


async def _hands_over(gate: Gate, how: str, when: str) -> None:
    """The work passes on, and the system is disconnected `when`."""
    await gate.office()
    gate.run_id = await gate.scheduled()
    if how == "wake_up":
        await _starts(gate, await _delegates(gate))
    if when == "before":
        await _connected(gate, False)
    new = await (_ends(gate) if how == "wake_up" else _delegates(gate))
    if when == "queued":
        await _connected(gate, False)
    await _starts(gate, new)


@pytest.mark.parametrize("when", ["before", "queued"])
@pytest.mark.parametrize("how", ["delegation", "wake_up"])
async def test_a_disconnected_system_stays_unreachable_for_the_next_run(
    gate: Gate, how: str, when: str
) -> None:
    await _hands_over(gate, how, when)
    refused = await gate.call(*READ)
    assert gate.bridge.calls == []
    assert NO_ACCESS in refused.text
    # Connected again, it is called again.
    await _connected(gate, True)
    await gate.next_leg()
    assert "INV-1" in (await gate.call(*READ)).text


@pytest.mark.parametrize("how", ["delegation", "wake_up"])
async def test_a_shipped_tool_never_connected_is_called_by_the_next_run_too(
    gate: Gate, how: str
) -> None:
    await gate.office()
    await _connected(gate, False)
    gate.run_id = await gate.scheduled()
    await _starts(gate, await _delegates(gate))
    if how == "wake_up":
        await _starts(gate, await _ends(gate))
    result = await gate.call(*READ)
    assert "INV-1" in result.text
    assert not result.context.get(CONNECTED_KEY)


async def test_a_disconnected_system_stays_unreachable_two_runs_on(gate: Gate) -> None:
    """Neither the sub-run nor the wake-up ever had it connected."""
    await gate.office()
    gate.run_id = await gate.scheduled()
    await _connected(gate, False)
    await _starts(gate, await _delegates(gate))
    await _starts(gate, await _ends(gate))
    refused = await gate.call(*READ)
    assert gate.bridge.calls == []
    assert NO_ACCESS in refused.text


async def test_the_next_run_is_told_of_the_system_it_gets_only(gate: Gate) -> None:
    """Another one the handing run lost is none of its business: nothing is
    held back for it, and no answer names either."""
    await gate.office()
    gate.run_id = await gate.scheduled()
    other = custom(gate.world.tenant)
    other.connected, other.department_id = True, gate.team
    await gate.world.system(other)
    async with gate.world.app_session(gate.world.tenant) as db:
        await note_connected(db, await db.get_one(m.AgentRun, gate.run_id), [other])
    await gate.world.change(m.McpConnection, other.id, connected=False)
    await _starts(gate, await _delegates(gate))
    result = await gate.call(*READ)
    assert "INV-1" in result.text
    assert result.context[CONNECTED_KEY] == [str(gate.conn.id)]
    async with gate.world.app_session(gate.world.tenant) as db:
        shown = run_to_dto(await db.get_one(m.AgentRun, gate.run_id)).model_dump_json()
    assert str(gate.conn.id) not in shown and str(other.id) not in shown


@pytest.mark.parametrize("ends", ["done", "fails"])
async def test_the_executor_passes_on_that_the_system_was_connected(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch, ends: str
) -> None:
    """Whole runs: the lead delegates, a server added by hand is disconnected
    while the sub-run works, and the lead is woken. None of them names the
    system itself: each gets its department's."""
    gate = Gate("engine", World(app_session), monkeypatch)
    await gate.office(conn=custom(gate.world.tenant), is_team_lead=True)
    tenant = gate.world.tenant
    helper = await gate.new_agent(gate.team)
    await gate.world.change(m.AgentRun, gate.run_id, state="done")
    async with app_session(tenant) as db:
        lead_run = await RunRepository(db).create(
            tenant_id=tenant,
            agent_id=gate.agent.id,
            context={"task": "bill them", **NOBODY_ASKED},
            source="cron",
        )
        lead_run_id = lead_run.id

    async def run(run_id: uuid.UUID, runtime: Any) -> None:
        message = RunMessage(
            run_id=str(run_id), tenant_id=str(tenant), entry_id="0-0", redelivered=False
        )
        await execute_run(message, runtime=runtime)

    async def next_run(*known: uuid.UUID) -> uuid.UUID:
        async with app_session(tenant) as db:
            new = select(m.AgentRun.id).where(
                m.AgentRun.state == "queued", m.AgentRun.id.not_in(known)
            )
            return (await db.scalars(new)).one()

    turns: list[list[ToolCall]] = []
    answers: dict[str, str] = {}

    def stream(*_a: Any, messages: Any = (), **_kw: Any) -> Any:
        answers.update({x.tool_call_id: str(x.content) for x in messages if x.role == "tool"})

        async def _gen() -> Any:
            calls = turns.pop(0) if turns else []
            yield chunk_from_result(
                CompletionResult(
                    text="" if calls else "done",
                    tool_calls=calls,
                    usage=Usage(tokens_in=1, tokens_out=1),
                    stop_reason="tool_use" if calls else "stop",
                    provider="fake",
                    model="fake",
                )
            )

        return _gen()

    monkeypatch.setattr("oc8.agent.engine.stream_completion_with_fallback", stream)
    delegate = {"agent_id": str(helper.id), "task_text": "bill them"}
    turns.append([ToolCall(id="1", name="delegate_task", arguments=delegate)])
    await run(lead_run_id, Oc8AgentRuntime())
    sub_run_id = await next_run(lead_run_id)

    class Works:
        """Another runtime, which has asked for no system yet."""

        async def execute(self, db: Any, **kw: Any) -> RunResult:
            assert kw["mcp_conn"].id == gate.conn.id
            await gate.world.change(m.McpConnection, gate.conn.id, connected=False)
            if ends == "fails":
                raise RuntimeError("no")
            return RunResult(uuid.uuid4(), kw["agent"].id, "done", "ok", [], 1)

    await run(sub_run_id, Works())
    wake_id = await next_run(lead_run_id, sub_run_id)
    turns.append([ToolCall(id="2", name=READ[0], arguments=dict(READ[1]))])
    await run(wake_id, Oc8AgentRuntime())
    await mcp_warm.close_all()
    async with app_session(tenant) as db:
        wake = await db.get_one(m.AgentRun, wake_id)
        assert wake.context["mcp_connection_id"] == str(gate.conn.id)
    assert gate.bridge.calls == []
    assert NO_ACCESS in answers["2"]

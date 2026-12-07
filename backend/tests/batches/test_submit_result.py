"""The submit_result control tool, the batch run context and the one-time nudge."""

from __future__ import annotations

import uuid
from typing import Any

import pytest
from sqlalchemy import select

from oc8 import models as m
from oc8.agent.control_tools import execute_control_tool, offered_tools, submit_result_tool
from oc8.agent.harness.pipeline import Harness
from oc8.agent.harness.stages.d_result import RESULT_REMINDER
from oc8.agent.rehearsal import decide
from oc8.authz.pdp import Decision, Effect
from oc8.batches.context import (
    BATCH_KEY,
    RESULT_KEY,
    batch_context,
    batch_label,
    batch_of,
    row_label,
)
from oc8.batches.template import ResultColumn
from oc8.modelrouter import ToolCall
from tests.conftest import AppSessionFactory

COLUMNS = [ResultColumn("Score", "1 to 5", "number"), ResultColumn("Why", "reason")]


def _batch(tenant: uuid.UUID, agent_id: uuid.UUID) -> m.AgentBatch:
    return m.AgentBatch(
        id=uuid.uuid4(),
        tenant_id=tenant,
        agent_id=agent_id,
        created_by=uuid.uuid4(),
        name="Leads Q1",
        instruction="Rate {{Company}}",
        columns=["Company"],
        result_columns=[
            {"name": "Score", "description": "1 to 5", "type": "number"},
            {"name": "Why", "description": "reason"},
        ],
        token_cap=1000,
        source_key="k",
        source_filename="f.csv",
        source_content_type="text/csv",
    )


def _row(tenant: uuid.UUID, batch: m.AgentBatch, **kw: Any) -> m.AgentBatchRow:
    return m.AgentBatchRow(
        id=uuid.uuid4(), tenant_id=tenant, batch_id=batch.id, row_index=kw.pop("row_index", 36),
        input={"Company": "Acme"}, **kw,
    )  # fmt: skip


def _ctx() -> dict[str, Any]:
    tenant = uuid.uuid4()
    batch = _batch(tenant, uuid.uuid4())
    return batch_context(batch=batch, row=_row(tenant, batch))


def test_batch_context_round_trips() -> None:
    tenant = uuid.uuid4()
    batch = _batch(tenant, uuid.uuid4())
    row = _row(tenant, batch)
    ctx = batch_context(batch=batch, row=row)
    assert ctx["task"] == (
        "Rate Acme\n\nWhen you are done, call submit_result once with the result for this row."
    )
    ref = batch_of(ctx)
    assert ref is not None
    assert (ref.batch_id, ref.row_id, ref.row_index) == (batch.id, row.id, 36)
    assert ref.label == "Batch 'Leads Q1', row 37" == batch_label(ctx)
    assert ref.result_columns[0] == ResultColumn("Score", "1 to 5", "number")
    assert row_label("x", 3, rehearsal=True) == "test row"


@pytest.mark.parametrize(
    "bad",
    [None, "x", {}, {"batch_id": "nope"}, {"batch_id": str(uuid.uuid4())}],
)
def test_batch_of_is_none_on_malformed_values(bad: Any) -> None:
    assert batch_of({BATCH_KEY: bad}) is None
    assert batch_of(None) is None
    ctx = batch_context(
        batch=_batch(uuid.uuid4(), uuid.uuid4()),
        row=_row(uuid.uuid4(), _batch(uuid.uuid4(), uuid.uuid4())),
    )
    ctx[BATCH_KEY]["result_columns"] = [{"name": 5}]
    assert batch_of(ctx) is None


def test_offered_only_with_a_batch_context() -> None:
    agent = m.Agent(id=uuid.uuid4(), tenant_id=uuid.uuid4(), department_id=uuid.uuid4())
    common: dict[str, Any] = {"assigned_skills": [], "active_skills": [], "mcp_tools": []}
    assert "submit_result" not in {
        t.name for t in offered_tools(agent, **common, submit_result=None)
    }
    ctx = batch_context(
        batch=_batch(agent.tenant_id, agent.id),
        row=_row(agent.tenant_id, _batch(agent.tenant_id, agent.id)),
    )
    tool = submit_result_tool(batch_of(ctx))
    assert tool is not None
    offered = {t.name: t for t in offered_tools(agent, **common, submit_result=tool)}
    assert offered["submit_result"].parameters["required"] == ["Score", "Why"]
    assert submit_result_tool(None) is None


def test_a_batch_row_is_never_offered_delegate_task() -> None:
    """A row's work must end in its own run: a sub-task's outcome reaches the
    lead in another run, and a retried row would hand it out again."""
    lead = m.Agent(
        id=uuid.uuid4(), tenant_id=uuid.uuid4(), department_id=uuid.uuid4(), is_team_lead=True
    )
    common: dict[str, Any] = {"assigned_skills": [], "active_skills": [], "mcp_tools": []}
    assert "delegate_task" in {t.name for t in offered_tools(lead, **common)}
    tool = submit_result_tool(batch_of(_ctx()))
    offered = {t.name for t in offered_tools(lead, **common, submit_result=tool)}
    assert "submit_result" in offered
    assert "delegate_task" not in offered


def test_a_batch_row_is_never_offered_notify_owner() -> None:
    """A batch notifies once, when it ends: no row tells the person itself."""
    agent = m.Agent(id=uuid.uuid4(), tenant_id=uuid.uuid4(), department_id=uuid.uuid4())
    common: dict[str, Any] = {"assigned_skills": [], "active_skills": [], "mcp_tools": []}
    assert "notify_owner" in {t.name for t in offered_tools(agent, **common)}
    tool = submit_result_tool(batch_of(_ctx()))
    offered = {t.name for t in offered_tools(agent, **common, submit_result=tool)}
    assert "submit_result" in offered
    assert "notify_owner" not in offered


async def _call(db: Any, tenant: Any, agent: Any, task: Any, run: Any, args: dict[str, Any]) -> str:
    out = await execute_control_tool(
        db, tenant_id=tenant, agent=agent, task=task,
        tc=ToolCall(id="1", name="submit_result", arguments=args),
        decision=Decision(Effect.ALLOW), assigned_skills=[], active_skills=[],
        mcp_conn=None, originating_operator=None, run_id=run.id, pinned=None,
    )  # fmt: skip
    assert out is not None
    return out.output


async def test_valid_call_is_recorded(app_session: AppSessionFactory) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        ctx = await _setup(db, tenant, batch=True)
        agent, task, run = ctx
        out = await _call(db, tenant, agent, task, run, {"Score": 3, "Why": "fits"})
        assert out == "Result recorded."
        await db.refresh(run)
        assert run.context[RESULT_KEY] == {"Score": 3, "Why": "fits"}
        out = await _call(db, tenant, agent, task, run, {"Score": 4, "Why": "better"})
        await db.refresh(run)
        assert run.context[RESULT_KEY] == {"Score": 4, "Why": "better"}


async def test_invalid_call_records_nothing(app_session: AppSessionFactory) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        agent, task, run = await _setup(db, tenant, batch=True)
        out = await _call(db, tenant, agent, task, run, {"Score": "high", "Why": "x"})
        assert out.startswith("ERROR:")
        await db.refresh(run)
        assert RESULT_KEY not in run.context


async def test_outside_a_batch_is_refused(app_session: AppSessionFactory) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        agent, task, run = await _setup(db, tenant, batch=False)
        out = await _call(db, tenant, agent, task, run, {"Score": 3, "Why": "x"})
        assert out == "ERROR: submit_result is only available in a batch run"


async def _setup(db: Any, tenant: uuid.UUID, *, batch: bool) -> tuple[Any, Any, Any]:
    dept = m.Department(tenant_id=tenant, name="Ops", frame={})
    db.add(dept)
    await db.flush()
    agent = m.Agent(tenant_id=tenant, department_id=dept.id, name="A")
    db.add(agent)
    await db.flush()
    task = m.Task(tenant_id=tenant, department_id=dept.id, title="t", assigned_agent_id=agent.id)
    db.add(task)
    await db.flush()
    ctx: dict[str, Any] = {}
    if batch:
        b = _batch(tenant, agent.id)
        ctx = batch_context(batch=b, row=_row(tenant, b))
    run = m.AgentRun(
        tenant_id=tenant, agent_id=agent.id, source="batch" if batch else "manual",
        state="running", context=ctx,
    )  # fmt: skip
    db.add(run)
    await db.flush()
    return agent, task, run


def test_one_nudge_then_finish() -> None:
    harness = Harness()
    first = harness.may_finish([], result_missing=True)
    assert not first.ok and first.reminder == RESULT_REMINDER
    ctx: dict[str, Any] = {}
    harness.state.store(ctx)
    again = Harness.from_run_context(ctx)
    assert again.state.result_rounds == 1
    assert again.may_finish([], result_missing=True).ok
    assert Harness().may_finish([], result_missing=False).ok


def test_submit_result_runs_in_a_rehearsal() -> None:
    assert decide("submit_result", tier="read", is_control=True) is None


async def _call_tool(
    db: Any, tenant: Any, agent: Any, task: Any, run: Any, name: str, args: dict[str, Any]
) -> str:
    out = await execute_control_tool(
        db, tenant_id=tenant, agent=agent, task=task,
        tc=ToolCall(id="1", name=name, arguments=args),
        decision=Decision(Effect.ALLOW), assigned_skills=[], active_skills=[],
        mcp_conn=None, originating_operator=None, run_id=run.id, pinned=None,
    )  # fmt: skip
    assert out is not None
    return out.output


async def test_a_batch_row_cannot_delegate_even_unoffered(app_session: AppSessionFactory) -> None:
    """Not offering delegate_task is not the enforcement: a call made anyway
    (a model that guessed the name) is refused, and no sub-run starts."""
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        agent, task, run = await _setup(db, tenant, batch=True)
        agent.is_team_lead = True
        other = m.Agent(tenant_id=tenant, department_id=agent.department_id, name="B")
        db.add(other)
        await db.flush()
        out = await _call_tool(
            db, tenant, agent, task, run, "delegate_task",
            {"agent_id": str(other.id), "task_text": "Rate Acme"},
        )  # fmt: skip
        assert out == "ERROR: delegate_task is not available in a batch run"
        runs = (await db.execute(select(m.AgentRun.id))).scalars().all()
        assert runs == [run.id]


async def test_a_batch_row_cannot_notify_its_owner_even_unoffered(
    app_session: AppSessionFactory,
) -> None:
    """A batch notifies once, when it ends: a row's notify_owner call made
    anyway is refused and nobody is notified."""
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        agent, task, run = await _setup(db, tenant, batch=True)
        out = await _call_tool(
            db,
            tenant,
            agent,
            task,
            run,
            "notify_owner",
            {"title": "Row 37", "text": "Row 37 is done"},
        )
        assert out == "ERROR: notify_owner is not available in a batch run"
        assert (await db.execute(select(m.MemberNotification))).first() is None

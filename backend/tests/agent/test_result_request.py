"""A run whose context asks for a structured result (`result_request`), batch
row or not: it is offered submit_result, stores the values under the request's
own key, is nudged once without them, and never delegates or notifies."""

from __future__ import annotations

import uuid
from typing import Any

import pytest
from sqlalchemy import select
from tests.conftest import AppSessionFactory
from tests.factories import _make_agent

from oc8 import models as m
from oc8.agent.control_tools import execute_control_tool, offered_tools, submit_result_tool
from oc8.agent.harness.stages.d_result import RESULT_REMINDER
from oc8.agent.result_request import (
    RESULT_REQUEST_KEY,
    ResultRequest,
    request_context,
    result_request_of,
)
from oc8.authz.pdp import Decision, Effect
from oc8.batches.context import BATCH_KEY, RESULT_KEY, batch_context
from oc8.batches.template import ResultColumn
from oc8.collab.flow_context import FLOW_STAGE_KEY
from oc8.modelrouter import CompletionResult, ToolCall, Usage, chunk_from_result
from oc8.runtime.intake import enqueue_run

COLUMNS = [ResultColumn("Score", "1 to 5", "number"), ResultColumn("Why", "reason")]


def _flow_ctx() -> dict[str, Any]:
    return {
        "task": "Rate Acme",
        RESULT_REQUEST_KEY: request_context(
            COLUMNS, label="Flow 'Leads', stage rate", result_key="result"
        ),
    }


# -- the context value ----------------------------------------------------------


def test_request_round_trips() -> None:
    req = result_request_of(_flow_ctx())
    assert req == ResultRequest(
        columns=COLUMNS, label="Flow 'Leads', stage rate", result_key="result"
    )


@pytest.mark.parametrize(
    "bad",
    [
        None,
        "x",
        {},
        {"columns": [], "label": "x", "result_key": "result"},
        {"columns": [{"name": 5}], "label": "x", "result_key": "result"},
        {"columns": [{"name": "A"}], "label": 3, "result_key": "result"},
        {"columns": [{"name": "A"}], "label": "x", "result_key": ""},
    ],
)
def test_malformed_request_is_none(bad: Any) -> None:
    assert result_request_of({RESULT_REQUEST_KEY: bad}) is None
    assert result_request_of(None) is None


def _batch_ctx() -> dict[str, Any]:
    tenant = uuid.uuid4()
    batch = m.AgentBatch(
        id=uuid.uuid4(), tenant_id=tenant, agent_id=uuid.uuid4(), created_by=uuid.uuid4(),
        name="Leads Q1", instruction="Rate {{Company}}", columns=["Company"],
        result_columns=[
            {"name": "Score", "description": "1 to 5", "type": "number"},
            {"name": "Why", "description": "reason"},
        ],
        token_cap=1000, source_key="k", source_filename="f.csv", source_content_type="text/csv",
    )  # fmt: skip
    row = m.AgentBatchRow(
        id=uuid.uuid4(), tenant_id=tenant, batch_id=batch.id, row_index=36,
        input={"Company": "Acme"},
    )  # fmt: skip
    return batch_context(batch=batch, row=row)


def test_batch_context_writes_a_request_for_the_batch_result() -> None:
    ctx = _batch_ctx()
    assert RESULT_REQUEST_KEY in ctx
    assert result_request_of(ctx) == ResultRequest(
        columns=COLUMNS, label="Batch 'Leads Q1', row 37", result_key=RESULT_KEY
    )


def test_a_batch_row_started_before_the_request_key_still_has_one() -> None:
    """A row's run enqueued by an older release carries `batch` only."""
    ctx = _batch_ctx()
    del ctx[RESULT_REQUEST_KEY]
    assert result_request_of(ctx) == ResultRequest(
        columns=COLUMNS, label="Batch 'Leads Q1', row 37", result_key=RESULT_KEY
    )


@pytest.mark.parametrize("key", ["task", "context", "error", "batch", "x"])
def test_a_result_key_outside_the_known_ones_is_no_request(key: str) -> None:
    """`submit_result` writes under the request's key: only the two keys a
    result belongs under may be named, never one the run's context uses for
    something else."""
    ctx = {RESULT_REQUEST_KEY: request_context(COLUMNS, label="x", result_key=key)}
    assert result_request_of(ctx) is None


def test_result_request_wins_over_the_batch_ref() -> None:
    ctx = _batch_ctx()
    ctx[RESULT_REQUEST_KEY] = request_context(
        COLUMNS[:1], label="Flow 'Leads', stage rate", result_key="result"
    )
    assert result_request_of(ctx) == ResultRequest(
        columns=COLUMNS[:1], label="Flow 'Leads', stage rate", result_key="result"
    )


def test_the_tool_names_the_request_not_a_row() -> None:
    req = result_request_of(_flow_ctx())
    tool = submit_result_tool(req)
    assert tool is not None
    assert "row" not in tool.description
    assert "Flow 'Leads', stage rate" in tool.description
    assert tool.parameters["required"] == ["Score", "Why"]
    assert submit_result_tool(None) is None


LIST_COLUMNS = [
    ResultColumn(
        "positions",
        "the lines",
        "list",
        item_fields=(ResultColumn("article", "name"), ResultColumn("qty", "", "number")),
    )
]


def test_list_request_round_trips_and_offers_an_array() -> None:
    ctx = {RESULT_REQUEST_KEY: request_context(LIST_COLUMNS, label="x", result_key="result")}
    req = result_request_of(ctx)
    assert req is not None and req.columns == LIST_COLUMNS
    tool = submit_result_tool(req)
    assert tool is not None
    prop = tool.parameters["properties"]["positions"]
    assert prop["type"] == "array"
    assert prop["maxItems"] == 200
    assert prop["items"]["required"] == ["article", "qty"]
    assert prop["items"]["properties"]["qty"]["type"] == "number"


# -- the control tool -------------------------------------------------------------


async def _setup(db: Any, tenant: uuid.UUID, ctx: dict[str, Any]) -> tuple[Any, Any, Any]:
    dept = m.Department(tenant_id=tenant, name="Ops", frame={})
    db.add(dept)
    await db.flush()
    agent = m.Agent(tenant_id=tenant, department_id=dept.id, name="A", is_team_lead=True)
    db.add(agent)
    await db.flush()
    task = m.Task(tenant_id=tenant, department_id=dept.id, title="t", assigned_agent_id=agent.id)
    db.add(task)
    await db.flush()
    run = m.AgentRun(
        tenant_id=tenant, agent_id=agent.id, source="flow", state="running", context=ctx
    )
    db.add(run)
    await db.flush()
    return agent, task, run


async def _call(db: Any, tenant: Any, agent: Any, task: Any, run: Any, name: str, args: Any) -> str:
    out = await execute_control_tool(
        db, tenant_id=tenant, agent=agent, task=task,
        tc=ToolCall(id="1", name=name, arguments=args),
        decision=Decision(Effect.ALLOW), assigned_skills=[], active_skills=[],
        mcp_conn=None, originating_operator=None, run_id=run.id, pinned=None,
    )  # fmt: skip
    assert out is not None
    return out.output


async def test_flow_style_request_offers_submit_result_and_stores_under_result_key(
    app_session: AppSessionFactory,
) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        agent, task, run = await _setup(db, tenant, _flow_ctx())
        common: dict[str, Any] = {"assigned_skills": [], "active_skills": [], "mcp_tools": []}
        tool = submit_result_tool(result_request_of(run.context))
        assert "submit_result" in {
            t.name for t in offered_tools(agent, **common, submit_result=tool)
        }

        out = await _call(db, tenant, agent, task, run, "submit_result", {"Score": 3, "Why": "ok"})
        assert out == "Result recorded."
        await db.refresh(run)
        assert run.context["result"] == {"Score": 3, "Why": "ok"}
        assert RESULT_KEY not in run.context

        out = await _call(db, tenant, agent, task, run, "submit_result", {"Score": "x", "Why": "a"})
        assert out.startswith("ERROR:")
        await db.refresh(run)
        assert run.context["result"] == {"Score": 3, "Why": "ok"}


async def test_delegate_and_notify_owner_refused_with_result_request(
    app_session: AppSessionFactory,
) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        agent, task, run = await _setup(db, tenant, _flow_ctx())
        common: dict[str, Any] = {"assigned_skills": [], "active_skills": [], "mcp_tools": []}
        tool = submit_result_tool(result_request_of(run.context))
        offered = {t.name for t in offered_tools(agent, **common, submit_result=tool)}
        assert "delegate_task" not in offered
        assert "notify_owner" not in offered

        other = m.Agent(tenant_id=tenant, department_id=agent.department_id, name="B")
        db.add(other)
        await db.flush()
        out = await _call(
            db, tenant, agent, task, run, "delegate_task",
            {"agent_id": str(other.id), "task_text": "Rate Acme"},
        )  # fmt: skip
        assert out.startswith("ERROR: delegate_task is not available")
        assert (await db.execute(select(m.AgentRun.id))).scalars().all() == [run.id]

        out = await _call(
            db, tenant, agent, task, run, "notify_owner", {"title": "Done", "text": "Done"}
        )
        assert out.startswith("ERROR: notify_owner is not available")
        assert (await db.execute(select(m.MemberNotification))).first() is None


# -- the engine -------------------------------------------------------------------


class _Scripted:
    """Answers each call with the next scripted reply; records what it saw."""

    def __init__(self, replies: list[CompletionResult]) -> None:
        self.replies = replies
        self.requests: list[Any] = []

    async def complete(self, req: Any) -> CompletionResult:
        self.requests.append(req)
        return self.replies[min(len(self.requests), len(self.replies)) - 1]

    async def stream(self, req: Any) -> Any:
        yield chunk_from_result(await self.complete(req))

    def reminders(self) -> int:
        return sum(
            1
            for msg in self.requests[-1].messages
            if msg.role == "user" and msg.content == RESULT_REMINDER
        )


def _reply(text: str, calls: list[ToolCall]) -> CompletionResult:
    return CompletionResult(
        text=text,
        tool_calls=calls,
        usage=Usage(tokens_in=5, tokens_out=5),
        stop_reason="tool_use" if calls else "end_turn",
        provider="ollama",
        model="m",
    )


async def _run_flow_stage(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch, router: _Scripted
) -> dict[str, Any]:
    from oc8.agent.engine import run_agent

    monkeypatch.setattr("oc8.agent.engine.get_model_router", lambda: router)
    agent = await _make_agent(app_session, status="idle")
    async with app_session(agent.tenant_id) as db:
        live = await db.get(m.Agent, agent.id)
        assert live is not None
        run = m.AgentRun(
            tenant_id=agent.tenant_id, agent_id=agent.id, source="flow", state="running",
            context=_flow_ctx(),
        )  # fmt: skip
        db.add(run)
        await db.flush()
        await run_agent(
            db, agent=live, task_text="Rate Acme", tenant_id=agent.tenant_id, run_id=run.id
        )
        fresh = await db.get(m.AgentRun, run.id, populate_existing=True)
        assert fresh is not None
        return dict(fresh.context)


@pytest.mark.usefixtures("redis_url")
async def test_missing_result_nudges_once_for_result_request(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    router = _Scripted([_reply("Acme looks fine.", [])])
    ctx = await _run_flow_stage(app_session, monkeypatch, router)
    assert "submit_result" in [t.name for t in router.requests[0].tools]
    assert len(router.requests) == 2
    assert router.reminders() == 1
    assert "result" not in ctx


@pytest.mark.usefixtures("redis_url")
async def test_a_submitted_result_needs_no_nudge(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    submit = ToolCall(id="r1", name="submit_result", arguments={"Score": 4, "Why": "fits"})
    router = _Scripted([_reply("", [submit]), _reply("Rated Acme.", [])])
    ctx = await _run_flow_stage(app_session, monkeypatch, router)
    assert router.reminders() == 0
    assert ctx["result"] == {"Score": 4, "Why": "fits"}


# -- intake -----------------------------------------------------------------------


class _Queue:
    async def enqueue(self, **_k: Any) -> None:
        return None


@pytest.mark.parametrize(
    ("source", "kept"),
    [
        ("manual", False),
        ("chat", False),
        ("webhook", False),
        ("flow", True),
        ("batch", True),
        ("rehearsal", True),
    ],
)
async def test_intake_strips_result_request_for_untrusted_sources(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch, source: str, kept: bool
) -> None:
    monkeypatch.setattr("oc8.runtime.intake.get_run_queue", lambda: _Queue())
    agent = await _make_agent(app_session)
    ctx = {**_flow_ctx(), FLOW_STAGE_KEY: {"flow_run_id": str(uuid.uuid4()), "stage_id": "rate"}}
    async with app_session(agent.tenant_id) as db:
        run, _ = await enqueue_run(
            db, tenant_id=agent.tenant_id, agent_id=agent.id, context=ctx, source=source
        )
    assert (RESULT_REQUEST_KEY in run.context) is kept
    assert (FLOW_STAGE_KEY in run.context) is kept
    assert run.context["task"] == "Rate Acme"


async def test_intake_keeps_stripping_batch_keys_from_a_flow(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A flow stage asks for a result of its own: it never names a batch row."""
    monkeypatch.setattr("oc8.runtime.intake.get_run_queue", lambda: _Queue())
    agent = await _make_agent(app_session)
    async with app_session(agent.tenant_id) as db:
        run, _ = await enqueue_run(
            db, tenant_id=agent.tenant_id, agent_id=agent.id,
            context={**_batch_ctx(), "batch_result": {"Score": 5}}, source="flow",
        )  # fmt: skip
    assert BATCH_KEY not in run.context
    assert RESULT_KEY not in run.context

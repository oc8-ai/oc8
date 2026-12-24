"""For-each stages: a flow stage runs a named agent once per item of a list,
as a batch the flow creates and owns. Rows run one after another; a failed
row is retried up to the stage's `retries`, a row running past its
`timeout_minutes` is stopped; the token cap ends the stage failed; budget
and organisation pauses resume by themselves; the batch's end settles the
stage with a result table. A scripted model stands in for the real one."""

from __future__ import annotations

import asyncio
import csv
import io
import uuid
from typing import Any

import pytest
from sqlalchemy import func, select, update

from oc8 import models as m
from oc8.api.v1.agent_batches import _withheld_rows
from oc8.batches import driver
from oc8.batches.export import ExportRow, export_rows
from oc8.collab import flow_agent_stage
from oc8.collab.flow_context import stage_state
from oc8.collab.flow_engine import FLOW_CANCELLED_KIND, FLOW_TIMEOUT_KIND, cancel_flow_run
from oc8.collab.flow_for_each_stage import TABLE_ROWS, TABLE_TEXT_CHARS
from oc8.config import get_settings
from oc8.runtime.executor import execute_run
from oc8.runtime.queue import RunMessage
from oc8.runtime.states import RunState
from oc8.schemas.requests import MAX_BATCH_TOKEN_CAP
from tests.batches.test_driver import (
    _BUDGET_PAUSED,
    _UNPAUSED,
    _end,
    _notifications,
    _rows,
    _runs,
    _set_agent,
)
from tests.batches.test_end_to_end import _says, _Scripted, _submits
from tests.collab.test_flow_agent_stage import (
    _age_transitions,
    _agent_stage,
    _cancellations,
    _count_starts,
    _flow_run,
    _reload,
    _set_context,
    _spec,
    _stage_run,
    _starter,
    _starts_with_the_commit,
    _transition,
)
from tests.conftest import AppSessionFactory
from tests.factories import _make_agent

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("redis_url")]


def _for_each(
    stage_id: str, agent_id: uuid.UUID, items: str, instruction: str, **body: Any
) -> dict[str, Any]:
    extra = {k: body.pop(k) for k in ("after", "after_all") if k in body}
    return {
        "id": stage_id,
        "kind": "for_each",
        "for_each": {
            "agent_id": str(agent_id),
            "items": items,
            "instruction": instruction,
            "result_fields": [{"name": "price", "type": "number"}],
            **body,
        },
        **extra,
    }


async def _idle() -> None:
    """Wait for every background record, start and settle, and every one they
    scheduled in turn."""
    while driver._recording or flow_agent_stage._pending:
        await asyncio.gather(
            *list(driver._recording), *list(flow_agent_stage._pending), return_exceptions=True
        )


async def _start(
    app_session: AppSessionFactory,
    *stages: Any,
    seat: bool = True,
    **context: Any,
) -> tuple[m.Agent, m.OrgMember, m.FlowRun]:
    """A published agent, a starter, and a started flow whose stages are
    built by `stages`, each a callable taking the agent's id."""
    agent = await _make_agent(app_session, status="idle")
    built = [build(agent.id) for build in stages]
    async with app_session(agent.tenant_id) as db:
        member = await _starter(db, agent, seat=seat)
        run = await _flow_run(
            db, agent, _spec(agent.department_id, *built), started_by=member.id, **context
        )
    await _idle()
    return agent, member, await _reload(app_session, run)


async def _batch_of(app_session: AppSessionFactory, run: m.FlowRun, stage_id: str) -> Any:
    raw = stage_state(run, stage_id).get("batch_id")
    assert raw is not None, stage_state(run, stage_id)
    async with app_session(run.tenant_id) as db:
        return await db.get(m.AgentBatch, uuid.UUID(raw))


async def _end_and_settle(app_session: AppSessionFactory, run: m.AgentRun, **kw: Any) -> None:
    await _end(app_session, run, **kw)
    await _idle()


async def _sweep(app_session: AppSessionFactory, tenant_id: uuid.UUID) -> None:
    async with app_session(tenant_id) as db:
        await driver.sweep_batches(db)
    await _idle()


async def _execute(run: m.AgentRun) -> None:
    await execute_run(
        RunMessage(
            run_id=str(run.id), tenant_id=str(run.tenant_id), entry_id="0-0", redelivered=False
        )
    )
    await _idle()


def _check(**body: Any) -> Any:
    """A for-each stage `check` over the start key `leads`."""
    return lambda agent_id: _for_each("check", agent_id, "leads", "Rate {{item}}", **body)


async def test_for_each_runs_each_item_and_collects_table(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    positions = [{"article": "Bolt", "qty": 12}, {"article": "Nut", "qty": 3}]
    router = _Scripted(
        [
            _submits({"positions": positions}),
            _says("Listed."),
            _submits({"price": 5}),
            _says("Checked."),
            _submits({"price": 7}),
            _says("Checked."),
        ]
    )
    monkeypatch.setattr("oc8.agent.engine.get_model_router", lambda: router)
    monkeypatch.setattr(get_settings(), "agent_isolation", False, raising=False)

    def assess(agent_id: uuid.UUID) -> dict[str, Any]:
        stage = _agent_stage("assess", agent_id)
        stage["agent"]["result_fields"] = [
            {
                "name": "positions",
                "type": "list",
                "item_fields": [
                    {"name": "article", "type": "string"},
                    {"name": "qty", "type": "number"},
                ],
            }
        ]
        return stage

    agent, member, run = await _start(
        app_session,
        assess,
        lambda agent_id: _for_each(
            "check",
            agent_id,
            "stages.assess.result.positions",
            "Check {{item.article}} x {{item.qty}} for {{customer}}",
            after="assess.completed",
        ),
        customer="ACME",
    )
    await _execute(await _stage_run(app_session, run, "assess"))
    run = await _reload(app_session, run)
    check = stage_state(run, "check")
    assert check["status"] == "running"
    assert check["items_count"] == 2

    batch = await _batch_of(app_session, run, "check")
    assert batch.flow_run_id == run.id
    assert batch.flow_stage_id == "check"
    assert batch.created_by == member.id
    assert batch.name.endswith("', stage check") and batch.name.startswith("Flow 'Deals ")
    assert batch.instruction == "{{task}}"
    assert batch.columns == ["task", "article", "qty"]
    # 400k tokens per item by default: a tool-using agent needs 150k-200k.
    assert batch.token_cap == 2 * 400_000
    assert batch.status == "running"
    rows = await _rows(app_session, agent.tenant_id, batch.id, rehearsal=False)
    assert [r.input for r in rows] == [
        {"task": "Check Bolt x 12 for ACME", "article": "Bolt", "qty": "12"},
        {"task": "Check Nut x 3 for ACME", "article": "Nut", "qty": "3"},
    ]
    # No rehearsal: the first row runs at once.
    assert [r.status for r in rows] == ["running", "queued"]

    for _ in range(2):
        (live,) = [
            r for r in await _runs(app_session, agent.tenant_id) if r.state == RunState.QUEUED.value
        ]
        assert live.context["task"].startswith("Check ")
        await _execute(live)

    run = await _reload(app_session, run)
    check = stage_state(run, "check")
    assert check["status"] == "completed", check
    assert check["result"] == {
        "done": 2,
        "failed": 0,
        "total": 2,
        "batch_id": str(batch.id),
        "rows": [
            {
                "item": {"article": "Bolt", "qty": 12},
                "result": {"price": 5},
                "status": "done",
                "error": None,
            },
            {
                "item": {"article": "Nut", "qty": 3},
                "result": {"price": 7},
                "status": "done",
                "error": None,
            },
        ],
        "truncated": False,
    }
    assert run.status == "completed"
    # The flow tells the starter; its batch does not.
    assert await _notifications(app_session, agent.tenant_id, "batch.finished") == []
    assert len(await _notifications(app_session, agent.tenant_id, "flow.finished")) == 1


async def test_item_retry_and_timeout(app_session: AppSessionFactory) -> None:
    agent, _member, run = await _start(
        app_session, _check(retries=1, timeout_minutes=30), leads=["a", "b"]
    )
    batch = await _batch_of(app_session, run, "check")
    (first,) = await _runs(app_session, agent.tenant_id)

    # A failed attempt with one retry left: the row starts again, on a fresh key.
    await _end_and_settle(
        app_session, first, state=RunState.FAILED, extra={"error": "The model is unavailable"}
    )
    rows = await _rows(app_session, agent.tenant_id, batch.id, rehearsal=False)
    assert (rows[0].status, rows[0].attempts, rows[0].error) == (
        "running",
        2,
        "The model is unavailable",
    )
    assert rows[1].status == "queued"
    second = (await _runs(app_session, agent.tenant_id))[1]
    assert second.idempotency_key == f"batch:{batch.id}:{rows[0].id}:2"

    # The second attempt runs past its time limit: stopped, counted as failed,
    # with no attempts left; the next item starts.
    await _transition(app_session, second, RunState.RUNNING)
    await _idle()
    await _age_transitions(app_session, second, 29)
    await _sweep(app_session, agent.tenant_id)
    assert await _cancellations(app_session, agent.tenant_id) == {}
    await _age_transitions(app_session, second, 2)
    await _sweep(app_session, agent.tenant_id)
    assert await _cancellations(app_session, agent.tenant_id) == {second.id: FLOW_TIMEOUT_KIND}
    rows = await _rows(app_session, agent.tenant_id, batch.id, rehearsal=False)
    assert (rows[0].status, rows[0].error) == ("failed", "Timed out after 30 minutes")
    assert rows[1].status == "running"
    # A second sweep counts nothing twice.
    await _sweep(app_session, agent.tenant_id)
    assert len(await _cancellations(app_session, agent.tenant_id)) == 1

    # The stopped run winds down late: its end changes nothing.
    await _end_and_settle(app_session, second, state=RunState.INTERRUPTED)
    rows = await _rows(app_session, agent.tenant_id, batch.id, rehearsal=False)
    assert (rows[0].status, rows[1].status) == ("failed", "running")

    third = (await _runs(app_session, agent.tenant_id))[2]
    await _end_and_settle(app_session, third, result={"price": 3})
    run = await _reload(app_session, run)
    check = stage_state(run, "check")
    assert check["status"] == "failed"
    assert check["error"] == "1 of 2 items failed"
    assert (check["result"]["done"], check["result"]["failed"]) == (1, 1)
    assert check["result"]["rows"][0]["error"] == "Timed out after 30 minutes"
    assert run.status == "failed"
    assert len(await _runs(app_session, agent.tenant_id)) == 3


async def test_an_item_tried_again_keeps_its_last_error_from_who_may_not_see_it(
    app_session: AppSessionFactory,
) -> None:
    """The error is the first try's, whose run the row no longer names."""
    agent, member, run = await _start(app_session, _check(retries=1), leads=["a", "b"])
    batch = await _batch_of(app_session, run, "check")
    (first,) = await _runs(app_session, agent.tenant_id)
    read = {"data_areas": ["odoo_mcp/primary:accounting"], "data_areas_unasked": True}
    await _end_and_settle(
        app_session, first, state=RunState.FAILED, extra={"error": "owes 4711", **read}
    )
    async with app_session(agent.tenant_id) as db:
        rows = await _rows(app_session, agent.tenant_id, batch.id, rehearsal=False)
        assert (rows[0].status, rows[0].error) == ("running", "owes 4711")
        assert rows[0].agent_run_id not in (None, first.id)
        # The second item has no run yet: what its flow holds decides.
        hidden = await _withheld_rows(db, batch, rows, member_id=member.id)
        assert hidden == {rows[0].id, rows[1].id}


async def test_a_stage_after_a_failed_one_inherits_what_the_items_earlier_tries_read(
    app_session: AppSessionFactory,
) -> None:
    """It is told the table, whose error is the first try's."""
    agent, member, run = await _start(
        app_session,
        _check(retries=1),
        lambda agent_id: _agent_stage("handle", agent_id, after="check.failed"),
        leads=["a"],
    )
    batch = await _batch_of(app_session, run, "check")
    (first,) = await _runs(app_session, agent.tenant_id)
    read = {"data_areas": ["odoo_mcp/primary:accounting"], "data_areas_unasked": True}
    await _end_and_settle(
        app_session, first, state=RunState.FAILED, extra={"error": "owes 4711", **read}
    )
    async with app_session(agent.tenant_id) as db:
        live = await db.get_one(m.AgentBatch, batch.id)
        await driver.cancel(db, live, member_id=member.id, principal=None)
    await _idle()
    run = await _reload(app_session, run)
    check = stage_state(run, "check")
    assert check["status"] == "failed"
    assert check["result"]["rows"][0]["error"] == "owes 4711"
    handle = await _stage_run(app_session, run, "handle")
    assert handle.context.get("data_areas") == read["data_areas"]
    assert handle.context["data_areas_unasked"] is True


async def test_manual_batch_rows_never_retry_by_themselves(app_session: AppSessionFactory) -> None:
    from tests.batches.test_driver import _setup
    from tests.batches.test_driver import _start as start_batch

    agent, _member_id, batch_id = await _setup(app_session, 2)
    await start_batch(app_session, agent, batch_id)
    (run,) = await _runs(app_session, agent.tenant_id)
    await _end_and_settle(app_session, run, state=RunState.FAILED, extra={"error": "x"})
    rows = await _rows(app_session, agent.tenant_id, batch_id, rehearsal=False)
    assert [r.status for r in rows] == ["failed", "running"]


async def test_token_cap_ends_stage_failed_with_partial_table(
    app_session: AppSessionFactory,
) -> None:
    agent, _member, run = await _start(
        app_session,
        _check(max_tokens_per_item=50_000),
        lambda agent_id: _agent_stage("handle", uuid.uuid4(), after="check.failed"),
        leads=["a", "b", "c"],
    )
    batch = await _batch_of(app_session, run, "check")
    # The stage's own tokens per item, times its items.
    assert batch.token_cap == 3 * 50_000
    (first,) = await _runs(app_session, agent.tenant_id)
    await _end_and_settle(app_session, first, result={"price": 1}, tokens=150_001)

    batch = await _batch_of(app_session, run, "check")
    assert (batch.status, batch.error, batch.pause_reason) == (
        "failed",
        driver.TOKEN_CAP_REACHED,
        None,
    )
    rows = await _rows(app_session, agent.tenant_id, batch.id, rehearsal=False)
    assert [r.status for r in rows] == ["done", "skipped", "skipped"]
    run = await _reload(app_session, run)
    check = stage_state(run, "check")
    assert check["status"] == "failed"
    assert check["error"] == "token cap reached"
    table = check["result"]
    assert (table["done"], table["failed"], table["total"]) == (1, 0, 3)
    assert [r["status"] for r in table["rows"]] == ["done", "skipped", "skipped"]
    assert table["rows"][0]["result"] == {"price": 1}
    # The failure path fired (its agent does not exist, so it failed too).
    assert stage_state(run, "handle")["status"] == "failed"
    assert len(await _runs(app_session, agent.tenant_id)) == 1


async def test_items_from_start_json_string(app_session: AppSessionFactory) -> None:
    agent, _member, run = await _start(
        app_session,
        lambda agent_id: _for_each("check", agent_id, "leads", "Rate {{item.name}} ({{region}})"),
        leads='[{"name": "Acme", "vip": true}, {"name": "Globex", "vip": null}]',
        region="EU",
    )
    batch = await _batch_of(app_session, run, "check")
    rows = await _rows(app_session, agent.tenant_id, batch.id, rehearsal=False)
    assert [r.input for r in rows] == [
        {"task": "Rate Acme (EU)", "name": "Acme", "vip": "true"},
        {"task": "Rate Globex (EU)", "name": "Globex", "vip": ""},
    ]
    assert batch.columns == ["task", "name", "vip"]
    (first,) = await _runs(app_session, agent.tenant_id)
    assert first.context["task"].startswith("Rate Acme (EU)")


async def test_table_keeps_each_item_as_typed(app_session: AppSessionFactory) -> None:
    """The batch's rows hold texts (for the Batch tab and the export); the
    table later stages read keeps each item as the start data typed it."""
    agent, _member, run = await _start(
        app_session,
        lambda agent_id: _for_each("check", agent_id, "leads", "Rate {{item.name}}"),
        leads='[{"name": "Acme", "score": 100, "vip": true}, {"name": "Globex", "score": 2.5}]',
    )
    batch = await _batch_of(app_session, run, "check")
    rows = await _rows(app_session, agent.tenant_id, batch.id, rehearsal=False)
    assert rows[0].input == {"task": "Rate Acme", "name": "Acme", "score": "100", "vip": "true"}
    (first,) = await _runs(app_session, agent.tenant_id)
    await _end_and_settle(app_session, first, result={"price": 1})
    (second,) = [r for r in await _runs(app_session, agent.tenant_id) if r.id != first.id]
    await _end_and_settle(app_session, second, result={"price": 2})
    run = await _reload(app_session, run)
    check = stage_state(run, "check")
    assert check["status"] == "completed", check
    assert [r["item"] for r in check["result"]["rows"]] == [
        {"name": "Acme", "score": 100, "vip": True},
        {"name": "Globex", "score": 2.5},
    ]


@pytest.mark.parametrize(
    ("leads", "message"),
    [
        ("[oops", "The start value 'leads' is not a valid JSON list"),
        ("[]", "The list at 'leads' has no items"),
        ('{"a": 1}', "The items at 'leads' are not a list"),
        ([{"a": [1]}], "Item 1 of 'leads' is not flat: field 'a' holds a list or an object"),
        (["a", {"b": "c"}], "The items at 'leads' mix texts and objects"),
        ([1, 2], "Item 1 of 'leads' is neither a text nor an object"),
        (["x"] * 1001, "The list at 'leads' has 1001 items; at most 1000 are allowed"),
        (["x" * 2001], "The instruction for item 1 is 2006 characters long"),
        (None, "There are no items at 'leads'"),
    ],
)
async def test_bad_items_fail_the_stage_readably(
    app_session: AppSessionFactory, leads: Any, message: str
) -> None:
    context = {} if leads is None else {"leads": leads}
    agent, _member, run = await _start(app_session, _check(), **context)
    check = stage_state(run, "check")
    assert check["status"] == "failed"
    assert check["error"].startswith(message), check["error"]
    assert "batch_id" not in check
    async with app_session(agent.tenant_id) as db:
        assert await db.scalar(select(func.count()).select_from(m.AgentBatch)) == 0


async def test_items_of_a_failed_source_stage_fail_readably(app_session: AppSessionFactory) -> None:
    def assess(agent_id: uuid.UUID) -> dict[str, Any]:
        stage = _agent_stage("assess", agent_id)
        stage["agent"]["result_fields"] = [
            {"name": "positions", "type": "list", "item_fields": [{"name": "article"}]}
        ]
        return stage

    _agent, _member, run = await _start(
        app_session,
        assess,
        lambda agent_id: _for_each(
            "check",
            agent_id,
            "stages.assess.result.positions",
            "Check {{item.article}}",
            after=["assess.completed", "assess.failed"],
        ),
        customer="ACME",
    )
    assess_run = await _stage_run(app_session, run, "assess")
    await _set_context(app_session, assess_run, error="boom")
    await _transition(app_session, assess_run, RunState.RUNNING, RunState.FAILED)
    await _idle()
    run = await _reload(app_session, run)
    check = stage_state(run, "check")
    assert check["status"] == "failed"
    assert check["error"] == "The items come from stage 'assess', which ended as failed"


async def test_for_each_reach_refused_at_fire(app_session: AppSessionFactory) -> None:
    agent, _member, run = await _start(app_session, _check(), seat=False, leads=["a"])
    check = stage_state(run, "check")
    assert check["status"] == "failed"
    assert "may not start the agent" in check["error"]
    assert run.status == "failed"
    async with app_session(agent.tenant_id) as db:
        assert await db.scalar(select(func.count()).select_from(m.AgentBatch)) == 0
    assert await _runs(app_session, agent.tenant_id) == []


async def test_budget_paused_flow_batch_resumes_when_lifted(
    app_session: AppSessionFactory,
) -> None:
    agent, _member, run = await _start(app_session, _check(), leads=["a", "b"])
    batch = await _batch_of(app_session, run, "check")
    (first,) = await _runs(app_session, agent.tenant_id)
    await _set_agent(app_session, agent, **_BUDGET_PAUSED)
    await _end_and_settle(app_session, first, result={"price": 1})
    batch = await _batch_of(app_session, run, "check")
    assert (batch.status, batch.pause_reason) == ("paused", driver.AGENT_PAUSED)

    # Still paused for its budget: the sweep leaves it.
    await _sweep(app_session, agent.tenant_id)
    batch = await _batch_of(app_session, run, "check")
    assert batch.status == "paused"
    assert stage_state(await _reload(app_session, run), "check")["status"] == "running"

    # The budget is raised: the next sweep runs it on, nobody resumes it.
    await _set_agent(app_session, agent, **_UNPAUSED)
    await _sweep(app_session, agent.tenant_id)
    batch = await _batch_of(app_session, run, "check")
    assert (batch.status, batch.pause_reason) == ("running", None)
    second = (await _runs(app_session, agent.tenant_id))[1]
    await _end_and_settle(app_session, second, result={"price": 2})
    run = await _reload(app_session, run)
    assert stage_state(run, "check")["status"] == "completed"
    assert run.status == "completed"


async def test_tenant_paused_flow_batch_resumes(app_session: AppSessionFactory) -> None:
    agent, _member, run = await _start(app_session, _check(), leads=["a", "b"])
    batch = await _batch_of(app_session, run, "check")
    async with app_session(agent.tenant_id) as db:
        await db.execute(
            update(m.AgentBatch)
            .where(m.AgentBatch.id == batch.id)
            .values(status="paused", pause_reason=driver.TENANT_INACTIVE)
        )
    (first,) = await _runs(app_session, agent.tenant_id)
    await _end_and_settle(app_session, first, result={"price": 1})
    assert (await _batch_of(app_session, run, "check")).status == "paused"
    await _sweep(app_session, agent.tenant_id)
    assert (await _batch_of(app_session, run, "check")).status == "running"
    assert len(await _runs(app_session, agent.tenant_id)) == 2


async def test_flow_batch_takes_no_manual_pause_resume_or_retry(
    app_session: AppSessionFactory,
) -> None:
    agent, _member, run = await _start(app_session, _check(), leads=["a"])
    batch = await _batch_of(app_session, run, "check")
    for action in (driver.pause, driver.resume, driver.retry_failed):
        async with app_session(agent.tenant_id) as db:
            live = await db.get(m.AgentBatch, batch.id)
            assert live is not None
            with pytest.raises(driver.BatchStateError) as info:
                await action(db, live)
            assert info.value.status == driver.FLOW_BATCH


async def test_cancel_stops_the_flow_batch(app_session: AppSessionFactory) -> None:
    agent, _member, run = await _start(
        app_session,
        _check(),
        lambda agent_id: _agent_stage("handle", agent_id, after="check.failed"),
        leads=["a", "b"],
    )
    batch = await _batch_of(app_session, run, "check")
    (first,) = await _runs(app_session, agent.tenant_id)

    async with app_session(agent.tenant_id) as db:
        live = await db.get(m.FlowRun, run.id, with_for_update=True)
        assert live is not None
        await cancel_flow_run(db, live)
    await _idle()

    batch = await _batch_of(app_session, run, "check")
    assert (batch.status, batch.cancelled_by) == ("cancelled", None)
    rows = await _rows(app_session, agent.tenant_id, batch.id, rehearsal=False)
    assert [r.status for r in rows] == ["skipped", "skipped"]
    assert await _cancellations(app_session, agent.tenant_id) == {first.id: FLOW_CANCELLED_KIND}

    # The run winds down; nothing records, starts or fires afterwards.
    await _end_and_settle(app_session, first, state=RunState.INTERRUPTED)
    await _sweep(app_session, agent.tenant_id)
    async with app_session(agent.tenant_id) as db:
        await flow_agent_stage.sweep_flow_agent_stages(db)
    await _idle()
    run = await _reload(app_session, run)
    assert run.status == "cancelled"
    assert stage_state(run, "check")["status"] == "skipped"
    assert "handle" not in run.context["stages"]
    assert [r.id for r in await _runs(app_session, agent.tenant_id)] == [first.id]
    assert await _runs(app_session, agent.tenant_id, "flow") == []
    assert await _notifications(app_session, agent.tenant_id, "batch.finished") == []
    assert await _notifications(app_session, agent.tenant_id, "flow.finished") == []


async def test_large_table_is_truncated_in_context_and_exported_whole(
    app_session: AppSessionFactory,
) -> None:
    leads = [f"{i:03d} " + "x" * 600 for i in range(300)]
    agent, _member, run = await _start(app_session, _check(), leads=leads)
    batch = await _batch_of(app_session, run, "check")
    # 300 x 400k is over any batch's ceiling: capped at it.
    assert batch.token_cap == MAX_BATCH_TOKEN_CAP
    (first,) = await _runs(app_session, agent.tenant_id)
    # Every other row ran already; the first one ends last.
    async with app_session(agent.tenant_id) as db:
        await db.execute(
            update(m.AgentBatchRow)
            .where(m.AgentBatchRow.batch_id == batch.id, m.AgentBatchRow.row_index > 0)
            .values(status="done", result={"price": 2, "note": "y" * 900}, attempts=1)
        )
    await _end_and_settle(app_session, first, result={"price": 1})

    run = await _reload(app_session, run)
    check = stage_state(run, "check")
    assert check["status"] == "completed"
    table = check["result"]
    assert (table["done"], table["failed"], table["total"]) == (300, 0, 300)
    assert table["truncated"] is True
    assert len(table["rows"]) == TABLE_ROWS
    assert table["rows"][0]["item"] == leads[0][:TABLE_TEXT_CHARS]
    assert table["rows"][1]["result"]["note"] == "y" * TABLE_TEXT_CHARS
    assert table["rows"][49]["item"].startswith("049 ")

    # The batch keeps every row in full, and its export has them all.
    rows = await _rows(app_session, agent.tenant_id, batch.id, rehearsal=False)
    data = export_rows(
        columns=list(batch.columns),
        result_columns=[str(c["name"]) for c in batch.result_columns],
        rows=[
            ExportRow(
                input=dict(r.input), result=r.result, status=r.status, error=r.error, run_url=None
            )
            for r in rows
        ],
        fmt="csv",
    )
    exported = list(csv.reader(io.StringIO(data.decode("utf-8-sig"))))
    assert exported[0] == ["task", "item", "price", "Status", "Error", "Run"]
    assert len(exported) == 301
    assert [line[1] for line in exported[1:]] == leads


# ------------------------------------------------------------ review fixes


@pytest.mark.parametrize(
    ("leads", "message"),
    [
        ('["a\\u0000b"]', "Item 1 of 'leads' contains a NUL character"),
        ('[{"a\\u0000": "x"}]', "Item 1 of 'leads' contains a NUL character"),
        ('[{"a": "x\\u0000"}]', "Item 1 of 'leads' contains a NUL character"),
        ("[" * 100_000 + "]" * 100_000, "The start value 'leads' is not a valid JSON list"),
        ([{"": "x"}], "Item 1 has a field without a name"),
        ([{"Status": "x"}], "Item 1 has a field named 'Status', which is reserved"),
        ([{"task": "x"}], "Item 1 has a field named 'task', which is reserved"),
        ([{"k" * 101: "x"}], "Item 1 has a field name longer than 100 characters"),
        ([{f"f{i}": "" for i in range(51)}], "The items have more than 50 different fields"),
        ([{"a": "x" * 2001}], "Item 1's 'a' is 2001 characters long; at most 2000 are allowed"),
        (["x" * 2001], "Item 1's 'item' is 2001 characters long"),
        ([{"price": 1}], 'Result column name "price" is already in use.'),
    ],
)
async def test_items_that_cannot_be_columns_fail_the_stage_readably(
    app_session: AppSessionFactory, leads: Any, message: str
) -> None:
    agent, _member, run = await _start(
        app_session,
        lambda agent_id: _for_each("check", agent_id, "leads", "Rate one"),
        leads=leads,
    )
    check = stage_state(run, "check")
    assert check["status"] == "failed"
    assert check["error"].startswith(message), check["error"]
    async with app_session(agent.tenant_id) as db:
        assert await db.scalar(select(func.count()).select_from(m.AgentBatch)) == 0


async def test_an_unexpected_start_error_fails_the_stage_once(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    from oc8.collab import flow_for_each_stage

    async def broken(*_a: Any, **_kw: Any) -> Any:
        raise RuntimeError("secret detail")

    monkeypatch.setattr("oc8.batches.service.create_batch", broken)
    agent, _member, run = await _start(app_session, _check(), leads=["a"])
    check = stage_state(run, "check")
    assert check["status"] == "failed"
    assert check["error"] == flow_for_each_stage.COULD_NOT_START
    assert run.status == "failed"
    # Nothing is left for the sweep to try again.
    async with app_session(agent.tenant_id) as db:
        await flow_for_each_stage.sweep_flow_for_each_stages(db)
    await _idle()
    assert stage_state(await _reload(app_session, run), "check") == check


async def test_archiving_the_agent_fails_the_stage(app_session: AppSessionFactory) -> None:
    import datetime as dt

    agent, _member, run = await _start(app_session, _check(), leads=["a", "b"])
    await _set_agent(app_session, agent, deleted_at=dt.datetime.now(dt.UTC))
    async with app_session(agent.tenant_id) as db:
        await driver.end_archived_agent_batches(db, agent_id=agent.id)
    await _idle()
    run = await _reload(app_session, run)
    check = stage_state(run, "check")
    assert (check["status"], check["error"]) == ("failed", driver.AGENT_ARCHIVED)
    assert check["result"]["total"] == 2


async def test_a_deleted_creator_fails_the_stage(app_session: AppSessionFactory) -> None:
    import datetime as dt

    agent, member, run = await _start(app_session, _check(), leads=["a", "b"])
    async with app_session(agent.tenant_id) as db:
        await db.execute(
            update(m.OrgMember)
            .where(m.OrgMember.id == member.id)
            .values(deleted_at=dt.datetime.now(dt.UTC))
        )
    (first,) = await _runs(app_session, agent.tenant_id)
    await _end_and_settle(app_session, first, result={"price": 1})
    run = await _reload(app_session, run)
    check = stage_state(run, "check")
    assert (check["status"], check["error"]) == ("failed", driver.NO_CREATOR)
    assert (check["result"]["done"], check["result"]["failed"]) == (1, 1)


async def test_cancelling_from_the_batch_tab_fails_the_stage(
    app_session: AppSessionFactory,
) -> None:
    agent, member, run = await _start(app_session, _check(), leads=["a", "b"])
    batch = await _batch_of(app_session, run, "check")
    async with app_session(agent.tenant_id) as db:
        live = await db.get(m.AgentBatch, batch.id)
        assert live is not None
        await driver.cancel(db, live, member_id=member.id, principal=None)
    await _idle()
    run = await _reload(app_session, run)
    check = stage_state(run, "check")
    assert (check["status"], check["error"]) == ("failed", "The batch was cancelled")
    assert run.status == "failed"
    assert await _notifications(app_session, agent.tenant_id, "batch.finished") == []


async def test_revoked_reach_stops_the_next_item(app_session: AppSessionFactory) -> None:
    from sqlalchemy import delete

    agent, member, run = await _start(app_session, _check(), leads=["a", "b", "c"])
    batch = await _batch_of(app_session, run, "check")
    async with app_session(agent.tenant_id) as db:
        await db.execute(
            delete(m.OrgMemberDepartment).where(m.OrgMemberDepartment.member_id == member.id)
        )
    (first,) = await _runs(app_session, agent.tenant_id)
    await _end_and_settle(app_session, first, result={"price": 1})
    rows = await _rows(app_session, agent.tenant_id, batch.id, rehearsal=False)
    assert [r.status for r in rows] == ["done", "failed", "skipped"]
    assert len(await _runs(app_session, agent.tenant_id)) == 1
    run = await _reload(app_session, run)
    check = stage_state(run, "check")
    assert check["status"] == "failed"
    assert "may not start the agent" in check["error"]


async def test_the_sweep_settles_a_stage_whose_batch_end_was_lost(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    from oc8.collab import flow_for_each_stage

    agent, _member, run = await _start(app_session, _check(), leads=["a"])
    monkeypatch.setattr(flow_for_each_stage, "schedule_batch_end", lambda **_kw: None)
    (first,) = await _runs(app_session, agent.tenant_id)
    await _end_and_settle(app_session, first, result={"price": 1})
    assert (await _batch_of(app_session, run, "check")).status == "completed"
    assert stage_state(await _reload(app_session, run), "check")["status"] == "running"

    async with app_session(agent.tenant_id) as db:
        await flow_for_each_stage.sweep_flow_for_each_stages(db)
    await _idle()
    run = await _reload(app_session, run)
    assert stage_state(run, "check")["status"] == "completed"
    assert run.status == "completed"


async def test_a_stage_starts_with_the_commit_not_with_a_savepoint(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    from oc8.collab import flow_for_each_stage

    agent = await _make_agent(app_session, status="idle")
    started = _count_starts(monkeypatch, flow_for_each_stage)
    await _starts_with_the_commit(app_session, agent, _check()(agent.id), started)


async def test_the_sweep_restarts_a_lost_start(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    import datetime as dt

    from oc8.collab import flow_for_each_stage

    with monkeypatch.context() as patched:
        patched.setattr(flow_for_each_stage, "schedule_start", lambda **_kw: None)
        agent, _member, run = await _start(app_session, _check(), leads=["a"])
    assert "batch_id" not in stage_state(run, "check")

    # Within the grace period the sweep leaves it.
    async with app_session(agent.tenant_id) as db:
        await flow_for_each_stage.sweep_flow_for_each_stages(db)
    assert "batch_id" not in stage_state(await _reload(app_session, run), "check")

    async with app_session(agent.tenant_id) as db:
        live = await db.get(m.FlowRun, run.id)
        assert live is not None
        stages = dict(live.context["stages"])
        past = dt.datetime.now(dt.UTC) - dt.timedelta(minutes=5)
        stages["check"] = {**stages["check"], "fired_at": past.isoformat()}
        live.context = {**live.context, "stages": stages}
    async with app_session(agent.tenant_id) as db:
        await flow_for_each_stage.sweep_flow_for_each_stages(db)
    await _idle()
    run = await _reload(app_session, run)
    assert (await _batch_of(app_session, run, "check")).status == "running"
    assert len(await _runs(app_session, agent.tenant_id)) == 1


async def test_the_sweep_fails_a_stage_whose_batch_is_gone(app_session: AppSessionFactory) -> None:
    from sqlalchemy import delete

    from oc8.collab import flow_for_each_stage

    agent, _member, run = await _start(app_session, _check(), leads=["a"])
    batch = await _batch_of(app_session, run, "check")
    async with app_session(agent.tenant_id) as db:
        await db.execute(delete(m.AgentBatchRow).where(m.AgentBatchRow.batch_id == batch.id))
        await db.execute(delete(m.AgentBatch).where(m.AgentBatch.id == batch.id))
    async with app_session(agent.tenant_id) as db:
        await flow_for_each_stage.sweep_flow_for_each_stages(db)
    await _idle()
    check = stage_state(await _reload(app_session, run), "check")
    assert (check["status"], check["error"]) == ("failed", flow_for_each_stage.BATCH_GONE)


@pytest.mark.parametrize(("length", "status"), [(5000, "running"), (12_001, "failed")])
async def test_a_stage_after_a_for_each_may_render_a_longer_instruction(
    app_session: AppSessionFactory, length: int, status: str
) -> None:
    def summary(agent_id: uuid.UUID) -> dict[str, Any]:
        stage = _agent_stage("summary", agent_id, after="check.completed")
        stage["agent"]["instruction"] = "{{notes}}"
        return stage

    agent, _member, run = await _start(
        app_session, _check(), summary, leads=["a"], notes="x" * length
    )
    (first,) = await _runs(app_session, agent.tenant_id)
    await _end_and_settle(app_session, first, result={"price": 1})
    state = stage_state(await _reload(app_session, run), "summary")
    assert state["status"] == status, state
    if status == "failed":
        assert state["error"] == (
            f"The instruction is {length} characters long; at most 12000 are allowed"
        )


async def test_a_subscription_model_bound_mid_batch_stops_a_triggered_flows_next_item(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The manual-only backstop is asked before every item of a flow a
    trigger started, not once per stage."""
    import base64

    from oc8 import config
    from oc8.collab.flow_context import TRIGGER_ID_KEY
    from oc8.credentials.service import create_credential

    monkeypatch.setattr(
        config.get_settings(),
        "secret_kek",
        base64.b64encode(bytes(range(32))).decode(),
        raising=False,
    )
    agent, _member, run = await _start(
        app_session, _check(), leads=["a", "b", "c"], **{TRIGGER_ID_KEY: str(uuid.uuid4())}
    )
    batch = await _batch_of(app_session, run, "check")
    async with app_session(agent.tenant_id) as db:
        cred = await create_credential(
            db,
            tenant_id=agent.tenant_id,
            name=f"cg-{uuid.uuid4().hex[:8]}",
            credential_type="openai_chatgpt_subscription",
            field_values={"oauth_connection_id": str(uuid.uuid4())},
        )
        mc = m.ModelConfig(
            tenant_id=agent.tenant_id,
            provider="openai_chatgpt",
            model="gpt-5",
            credential_id=cred.id,
        )
        db.add(mc)
        await db.flush()
        live = await db.get(m.Agent, agent.id)
        assert live is not None
        live.model_config_id = mc.id
    (first,) = await _runs(app_session, agent.tenant_id)
    await _end_and_settle(app_session, first, result={"price": 1})

    rows = await _rows(app_session, agent.tenant_id, batch.id, rehearsal=False)
    assert [r.status for r in rows] == ["done", "failed", "skipped"]
    assert len(await _runs(app_session, agent.tenant_id)) == 1
    check = stage_state(await _reload(app_session, run), "check")
    assert check["status"] == "failed"
    assert "personal ChatGPT subscription" in check["error"]

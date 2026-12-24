"""Agent stages: a flow stage runs a named agent as the member who started the
flow and records the run's structured result on the flow run. The run is
enqueued after the flow's transaction commits; its end is recorded by the run
repository's hook, and housekeeping catches up on a lost enqueue or a missed
run end. A scripted model stands in for the real one."""

from __future__ import annotations

import asyncio
import datetime as dt
import uuid
from typing import Any

import pytest
from sqlalchemy import select, text, update
from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m
from oc8.authz.permissions import RUN_START
from oc8.batches import driver
from oc8.collab import flow_agent_stage
from oc8.collab.flow_context import (
    FLOW_SOURCE,
    STARTER_TOKEN_ROLE_KEY,
    flow_stage_of,
    stage_state,
)
from oc8.collab.flow_engine import start_flow_run
from oc8.collab.flow_spec import parse_flow_spec
from oc8.config import get_settings
from oc8.runtime.executor import execute_run
from oc8.runtime.queue import RunMessage
from oc8.runtime.repository import RunRepository
from oc8.runtime.states import RunState
from tests.batches.test_driver import _end, _runs
from tests.batches.test_driver import _setup as _batch_setup
from tests.batches.test_driver import _start as _batch_start
from tests.batches.test_end_to_end import _says, _Scripted, _submits
from tests.conftest import AppSessionFactory
from tests.factories import _make_agent

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("redis_url")]


def _agent_stage(stage_id: str, agent_id: uuid.UUID, **extra: Any) -> dict[str, Any]:
    return {
        "id": stage_id,
        "kind": "agent",
        "agent": {
            "agent_id": str(agent_id),
            "instruction": "Estimate the deal for {{customer}}",
            "result_fields": [{"name": "amount", "type": "number"}],
        },
        **extra,
    }


def _spec(dept_id: uuid.UUID, *stages: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": f"flow-{uuid.uuid4().hex[:8]}",
        "version": "1.0.0",
        "trigger": {"event": "deal.opened", "from_department_id": str(dept_id)},
        "stages": list(stages),
    }


async def _starter(
    db: Any, agent: m.Agent, *, seat: bool = True, flow_manage: bool = False
) -> m.OrgMember:
    """A member whose role may start runs, seated in the agent's department;
    with `flow_manage`, that seat manages the department's flows and their
    triggers (as a trigger's creator must)."""
    role = m.Role(tenant_id=agent.tenant_id, name=f"r-{uuid.uuid4().hex[:8]}", kind="human")
    db.add(role)
    await db.flush()
    db.add(m.RolePermission(tenant_id=agent.tenant_id, role_id=role.id, permission=RUN_START))
    member = m.OrgMember(
        tenant_id=agent.tenant_id,
        subject="anna",
        subject_uuid=uuid.uuid4(),
        display_name="Anna",
        role_id=role.id,
    )
    db.add(member)
    await db.flush()
    if seat:
        db.add(
            m.OrgMemberDepartment(
                tenant_id=agent.tenant_id,
                member_id=member.id,
                department_id=agent.department_id,
                seat_role="dept_viewer",
                flow_manage=flow_manage,
            )
        )
        await db.flush()
    return member


async def _flow_run(
    db: Any,
    agent: m.Agent,
    spec_dict: dict[str, Any],
    *,
    started_by: uuid.UUID | None,
    **context: Any,
) -> m.FlowRun:
    flow = m.Flow(tenant_id=agent.tenant_id, name=f"Deals {uuid.uuid4().hex[:6]}")
    db.add(flow)
    await db.flush()
    version = m.FlowVersion(
        tenant_id=agent.tenant_id,
        flow_id=flow.id,
        semver="1.0.0",
        spec=spec_dict,
        artifact_hash=b"\x00" * 32,
    )
    db.add(version)
    await db.flush()
    flow.current_version_id = version.id
    return await start_flow_run(
        db,
        tenant_id=agent.tenant_id,
        flow_version=version,
        spec=parse_flow_spec(spec_dict),
        context=context,
        started_by=started_by,
    )


async def _reload(app_session: AppSessionFactory, run: m.FlowRun) -> m.FlowRun:
    async with app_session(run.tenant_id) as db:
        fresh = await db.get(m.FlowRun, run.id)
        assert fresh is not None
        return fresh


async def _start_one(
    app_session: AppSessionFactory, *stages_after: dict[str, Any], **context: Any
) -> tuple[m.Agent, m.OrgMember, m.FlowRun]:
    """A published agent, a starter who may run it, and a started flow whose
    first stage `rate` runs the agent; its run is enqueued."""
    agent = await _make_agent(app_session, status="idle")
    async with app_session(agent.tenant_id) as db:
        member = await _starter(db, agent)
        spec = _spec(agent.department_id, _agent_stage("rate", agent.id), *stages_after)
        run = await _flow_run(
            db, agent, spec, started_by=member.id, **{"customer": "ACME", **context}
        )
    await flow_agent_stage.wait_idle()
    return agent, member, await _reload(app_session, run)


async def _stage_run(app_session: AppSessionFactory, run: m.FlowRun, stage_id: str) -> m.AgentRun:
    run_id = stage_state(run, stage_id).get("run_id")
    assert run_id is not None, stage_state(run, stage_id)
    async with app_session(run.tenant_id) as db:
        agent_run = await db.get(m.AgentRun, uuid.UUID(run_id))
        assert agent_run is not None
        return agent_run


async def _execute(agent_run: m.AgentRun) -> None:
    await execute_run(
        RunMessage(
            run_id=str(agent_run.id),
            tenant_id=str(agent_run.tenant_id),
            entry_id="0-0",
            redelivered=False,
        )
    )
    await flow_agent_stage.wait_idle()


async def _transition(
    app_session: AppSessionFactory, agent_run: m.AgentRun, *states: RunState
) -> None:
    async with app_session(agent_run.tenant_id) as db:
        live = await db.get(m.AgentRun, agent_run.id)
        assert live is not None
        repo = RunRepository(db)
        for state in states:
            await repo.transition(live, state)
            await db.commit()
            await db.execute(
                text("SELECT set_config('app.tenant_id', :t, true)"),
                {"t": str(agent_run.tenant_id)},
            )
    await flow_agent_stage.wait_idle()


async def _set_context(
    app_session: AppSessionFactory, agent_run: m.AgentRun, **values: Any
) -> None:
    async with app_session(agent_run.tenant_id) as db:
        current = await db.get(m.AgentRun, agent_run.id)
        assert current is not None
        await db.execute(
            update(m.AgentRun)
            .where(m.AgentRun.id == agent_run.id)
            .values(context={**(current.context or {}), **values})
        )


async def test_agent_stage_result_travels_to_next_stage_condition(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    router = _Scripted([_submits({"amount": 500}), _says("Estimated.")])
    monkeypatch.setattr("oc8.agent.engine.get_model_router", lambda: router)
    monkeypatch.setattr(get_settings(), "agent_isolation", False, raising=False)
    _agent, _member, run = await _start_one(
        app_session,
        {
            "id": "big",
            "kind": "handoff",
            "handoff": {"type": "x", "to_department_id": str(uuid.uuid4())},
            "after": "rate.completed",
            "condition": "$.stages.rate.result.amount < 100",
        },
        _agent_stage(
            "review",
            uuid.uuid4(),
            after="rate.completed",
            condition="$.stages.rate.result.amount > 100",
        ),
    )
    assert stage_state(run, "rate")["status"] == "running"
    await _execute(await _stage_run(app_session, run, "rate"))

    assert "submit_result" in [t.name for t in router.requests[0].tools]
    run = await _reload(app_session, run)
    assert stage_state(run, "rate")["status"] == "completed"
    assert stage_state(run, "rate")["result"] == {"amount": 500}
    assert stage_state(run, "big")["status"] == "skipped"
    # The condition read the result: `review` fired (and failed readably,
    # its agent does not exist), `big` did not.
    assert stage_state(run, "review")["status"] == "failed"
    assert "does not exist" in stage_state(run, "review")["error"]


async def test_agent_stage_returns_a_list_result(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    positions = [{"article": "Bolt", "quantity": 12}, {"article": "Nut", "quantity": 3}]
    router = _Scripted([_submits({"positions": positions}), _says("Listed.")])
    monkeypatch.setattr("oc8.agent.engine.get_model_router", lambda: router)
    monkeypatch.setattr(get_settings(), "agent_isolation", False, raising=False)
    agent = await _make_agent(app_session, status="idle")
    stage = _agent_stage("assess", agent.id)
    stage["agent"]["result_fields"] = [
        {
            "name": "positions",
            "type": "list",
            "item_fields": [
                {"name": "article", "type": "string"},
                {"name": "quantity", "type": "number"},
            ],
        }
    ]
    async with app_session(agent.tenant_id) as db:
        member = await _starter(db, agent)
        run = await _flow_run(
            db, agent, _spec(agent.department_id, stage), started_by=member.id, customer="ACME"
        )
    await flow_agent_stage.wait_idle()
    run = await _reload(app_session, run)
    await _execute(await _stage_run(app_session, run, "assess"))

    (tool,) = [t for t in router.requests[0].tools if t.name == "submit_result"]
    assert tool.parameters["properties"]["positions"]["type"] == "array"
    run = await _reload(app_session, run)
    assert stage_state(run, "assess")["status"] == "completed"
    assert stage_state(run, "assess")["result"] == {"positions": positions}


async def test_agent_stage_without_result_fails_after_one_reminder(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    router = _Scripted([_says("The deal looks fine.")])
    monkeypatch.setattr("oc8.agent.engine.get_model_router", lambda: router)
    monkeypatch.setattr(get_settings(), "agent_isolation", False, raising=False)
    _agent, _member, run = await _start_one(app_session)
    await _execute(await _stage_run(app_session, run, "rate"))

    assert len(router.requests) == 2
    assert router.reminders() == 1
    run = await _reload(app_session, run)
    assert stage_state(run, "rate")["status"] == "failed"
    assert stage_state(run, "rate")["error"] == flow_agent_stage.NO_RESULT
    assert run.status == "failed"


async def test_agent_stage_fails_readably_when_its_agent_is_archived(
    app_session: AppSessionFactory,
) -> None:
    agent = await _make_agent(app_session, status="idle")
    async with app_session(agent.tenant_id) as db:
        member = await _starter(db, agent)
        spec = _spec(
            agent.department_id,
            _agent_stage("rate", agent.id),
            _agent_stage("fallback", agent.id, after="rate.failed"),
        )
        run = await _flow_run(db, agent, spec, started_by=member.id)
        # Archived between the flow's start and the stage's firing.
        live = await db.get(m.Agent, agent.id)
        assert live is not None
        live.deleted_at = dt.datetime.now(dt.UTC)
    await flow_agent_stage.wait_idle()

    run = await _reload(app_session, run)
    assert stage_state(run, "rate")["status"] == "failed"
    assert stage_state(run, "rate")["error"] == f"The agent '{agent.name}' was archived"
    # `<id>.failed` was followed, and failed the same way.
    assert stage_state(run, "fallback")["status"] == "failed"
    assert run.status == "failed"
    assert await _runs(app_session, agent.tenant_id, FLOW_SOURCE) == []


async def test_agent_stage_fails_readably_when_its_agent_is_the_assistant(
    app_session: AppSessionFactory,
) -> None:
    agent = await _make_agent(app_session, status="idle")
    async with app_session(agent.tenant_id) as db:
        member = await _starter(db, agent)
        spec = _spec(agent.department_id, _agent_stage("rate", agent.id))
        run = await _flow_run(db, agent, spec, started_by=member.id)
        live = await db.get(m.Agent, agent.id)
        assert live is not None
        live.is_tenant_assistant = True
    await flow_agent_stage.wait_idle()

    run = await _reload(app_session, run)
    assert stage_state(run, "rate")["status"] == "failed"
    assert stage_state(run, "rate")["error"] == "Oscar cannot run as a flow stage"


async def test_agent_stage_fails_when_starter_lost_reach(
    app_session: AppSessionFactory,
) -> None:
    agent = await _make_agent(app_session, status="idle")
    async with app_session(agent.tenant_id) as db:
        member = await _starter(db, agent, seat=False)
        spec = _spec(agent.department_id, _agent_stage("rate", agent.id))
        run = await _flow_run(db, agent, spec, started_by=member.id)
        gone = await _flow_run(db, agent, spec, started_by=None)
    await flow_agent_stage.wait_idle()

    run = await _reload(app_session, run)
    assert stage_state(run, "rate")["status"] == "failed"
    assert stage_state(run, "rate")["error"] == (
        f"The member who started the flow may not start the agent '{agent.name}'"
    )
    assert run.status == "failed"
    gone = await _reload(app_session, gone)
    assert stage_state(gone, "rate")["error"] == "The flow run has no member who started it"
    assert await _runs(app_session, agent.tenant_id, FLOW_SOURCE) == []


async def test_agent_stage_run_is_pinned_and_acts_as_starter(
    app_session: AppSessionFactory,
) -> None:
    agent, member, run = await _start_one(app_session)
    agent_run = await _stage_run(app_session, run, "rate")
    flow = await _flow_name(app_session, run)

    assert agent_run.source == FLOW_SOURCE
    assert agent_run.agent_id == agent.id
    assert agent_run.agent_version_id == agent.current_version_id
    assert agent_run.idempotency_key == f"flow:{run.id}:rate"
    ctx = agent_run.context
    assert ctx["on_behalf_of"] == str(member.id)
    assert ctx["originating_operator"] == "anna"
    assert ctx["task"].startswith("Estimate the deal for ACME")
    assert ctx["task"].endswith(flow_agent_stage.FINISH_LINE)
    assert ctx["flow_stage"] == {"flow_run_id": str(run.id), "stage_id": "rate", "attempt": 1}
    assert ctx["result_request"]["label"] == f"Flow '{flow}', stage rate"
    assert ctx["result_request"]["result_key"] == "result"
    assert [c["name"] for c in ctx["result_request"]["columns"]] == ["amount"]


async def _flow_name(app_session: AppSessionFactory, run: m.FlowRun) -> str:
    async with app_session(run.tenant_id) as db:
        name = await db.scalar(
            select(m.Flow.name)
            .join(m.FlowVersion, m.FlowVersion.flow_id == m.Flow.id)
            .where(m.FlowVersion.id == run.flow_version_id)
        )
        assert name is not None
        return name


async def test_agent_stage_instruction_over_the_limit_fails(
    app_session: AppSessionFactory,
) -> None:
    _agent, _member, run = await _start_one(app_session, customer="x" * 2100)
    assert stage_state(run, "rate")["status"] == "failed"
    assert "2000" in stage_state(run, "rate")["error"]


async def test_waiting_agent_stage_records_nothing_until_terminal(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    _agent, _member, run = await _start_one(app_session)
    agent_run = await _stage_run(app_session, run, "rate")
    recorded: list[uuid.UUID] = []
    real = flow_agent_stage.schedule_record

    def spy(*, tenant_id: uuid.UUID, run_id: uuid.UUID) -> None:
        recorded.append(run_id)
        real(tenant_id=tenant_id, run_id=run_id)

    monkeypatch.setattr(flow_agent_stage, "schedule_record", spy)
    await _transition(app_session, agent_run, RunState.RUNNING, RunState.WAITING_FOR_INPUT)
    assert recorded == []
    assert stage_state(await _reload(app_session, run), "rate")["status"] == "running"

    await _set_context(app_session, agent_run, result={"amount": 7})
    await _transition(app_session, agent_run, RunState.RUNNING, RunState.DONE)
    assert recorded == [agent_run.id]
    run = await _reload(app_session, run)
    assert stage_state(run, "rate")["status"] == "completed"
    assert stage_state(run, "rate")["result"] == {"amount": 7}
    assert run.status == "completed"


async def test_failed_agent_stage_run_records_its_error(
    app_session: AppSessionFactory,
) -> None:
    _agent, _member, run = await _start_one(app_session)
    agent_run = await _stage_run(app_session, run, "rate")
    await _set_context(app_session, agent_run, error="The model is unavailable")
    await _transition(app_session, agent_run, RunState.RUNNING, RunState.FAILED)
    run = await _reload(app_session, run)
    assert stage_state(run, "rate")["status"] == "failed"
    assert stage_state(run, "rate")["error"] == "The model is unavailable"

    _agent, _member, other = await _start_one(app_session)
    stopped = await _stage_run(app_session, other, "rate")
    await _transition(app_session, stopped, RunState.INTERRUPTED)
    other = await _reload(app_session, other)
    assert stage_state(other, "rate")["error"] == "The stage's run was stopped"


async def test_failed_stage_keeps_the_reason_its_run_ended_with(
    app_session: AppSessionFactory,
) -> None:
    """A run that used its whole answer budget fails with that sentence as its
    `output`, not as `error`: the stage used to read only `error` and said
    nothing but "The stage's run failed". It now keeps the reason, as a line
    and as a code the UI words; a raw error repr never becomes a code."""
    from oc8.modelrouter.sampling import budget_exhausted_message

    _agent, _member, run = await _start_one(app_session)
    agent_run = await _stage_run(app_session, run, "rate")
    await _set_context(app_session, agent_run, output=budget_exhausted_message(8192))
    await _transition(app_session, agent_run, RunState.RUNNING, RunState.FAILED)
    rate = stage_state(await _reload(app_session, run), "rate")
    assert rate["status"] == "failed"
    assert rate["failure"] == {"code": "answer_budget", "tokens": 8192}
    assert rate["error"] == (
        "The stage's run ran out of its token budget (8,192) before it answered"
    )

    # A run out of its token limit ends DONE with no result: said so too.
    _agent, _member, limited = await _start_one(app_session)
    limited_run = await _stage_run(app_session, limited, "rate")
    await _set_context(app_session, limited_run, output="Reached token limit.")
    await _transition(app_session, limited_run, RunState.RUNNING, RunState.DONE)
    assert stage_state(await _reload(app_session, limited), "rate")["failure"] == {
        "code": "token_limit"
    }

    # Nothing to go on: the generic line, and no code.
    _agent, _member, bare = await _start_one(app_session)
    bare_run = await _stage_run(app_session, bare, "rate")
    await _set_context(app_session, bare_run, error="RuntimeError('boom')")
    await _transition(app_session, bare_run, RunState.RUNNING, RunState.FAILED)
    bare_state = stage_state(await _reload(app_session, bare), "rate")
    assert bare_state["failure"] is None
    assert bare_state["error"] == "RuntimeError('boom')"


async def test_a_retried_attempt_keeps_its_failure_code(app_session: AppSessionFactory) -> None:
    from oc8.modelrouter.sampling import budget_exhausted_message

    _agent, run = await _start_with(app_session, retries=1)
    first = await _stage_run(app_session, run, "rate")
    await _set_context(app_session, first, output=budget_exhausted_message(4096))
    await _transition(app_session, first, RunState.RUNNING, RunState.FAILED)
    rate = stage_state(await _reload(app_session, run), "rate")
    assert rate["status"] == "running"
    assert rate["last_attempt_failure"] == {"code": "answer_budget", "tokens": 4096}


async def test_sweep_records_a_missed_run_end(app_session: AppSessionFactory) -> None:
    agent, _member, run = await _start_one(app_session)
    agent_run = await _stage_run(app_session, run, "rate")
    # The run ends without the hook (a worker died after committing).
    await _end(app_session, agent_run, extra={"result": {"amount": 3}}, record=False)
    assert stage_state(await _reload(app_session, run), "rate")["status"] == "running"

    async with app_session(agent.tenant_id) as db:
        await flow_agent_stage.sweep_flow_agent_stages(db)
    run = await _reload(app_session, run)
    assert stage_state(run, "rate")["status"] == "completed"
    assert stage_state(run, "rate")["result"] == {"amount": 3}
    assert run.status == "completed"


def _count_starts(monkeypatch: pytest.MonkeyPatch, module: Any) -> list[str]:
    """The stages `module` schedules a start of; none is really started."""
    started: list[str] = []
    monkeypatch.setattr(
        module,
        "schedule_start",
        lambda *, tenant_id, flow_run_id, stage_id: started.append(stage_id),
    )
    return started


async def _starts_with_the_commit(
    app_session: AppSessionFactory, agent: m.Agent, stage: dict[str, Any], started: list[str]
) -> None:
    """`stage`, the first of its flow, is started by the commit of the
    transaction that fired it, once: not by a savepoint's release, and not at
    all after a rollback."""
    spec = _spec(agent.department_id, stage)
    async with app_session(agent.tenant_id) as db:
        await _flow_run(db, agent, spec, started_by=None)
        async with db.begin_nested():
            pass
        assert started == []
        await db.commit()
        assert started == [stage["id"]]
        await db.execute(text("SELECT 1"))
        await db.commit()
        assert started == [stage["id"]]

    started.clear()
    async with app_session(agent.tenant_id) as db:
        await _flow_run(db, agent, spec, started_by=None)
        await db.rollback()
        await db.execute(text("SELECT 1"))
        await db.commit()
    assert started == []


async def test_a_stage_starts_with_the_commit_not_with_a_savepoint(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    agent = await _make_agent(app_session, status="idle")
    started = _count_starts(monkeypatch, flow_agent_stage)
    await _starts_with_the_commit(app_session, agent, _agent_stage("rate", agent.id), started)


async def test_a_commit_without_an_event_loop_leaves_the_start_to_the_sweep(
    caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    def no_loop(**_kw: Any) -> None:
        asyncio.get_running_loop()

    monkeypatch.setattr(flow_agent_stage, "schedule_start", no_loop)
    db = AsyncSession()
    flow_agent_stage._after_commit_start(
        db, tenant_id=uuid.uuid4(), flow_run_id=uuid.uuid4(), stage_id="rate"
    )

    def commit() -> None:
        db.sync_session.begin()
        db.sync_session.commit()

    await asyncio.to_thread(commit)  # a thread has no running loop
    assert "could not schedule stage rate" in caplog.text


async def test_sweep_restarts_a_stage_whose_enqueue_was_lost(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    lost: list[str] = []
    monkeypatch.setattr(
        flow_agent_stage,
        "schedule_start",
        lambda *, tenant_id, flow_run_id, stage_id: lost.append(stage_id),
    )
    agent, _member, run = await _start_one(app_session)
    assert lost == ["rate"]
    assert stage_state(run, "rate").get("run_id") is None

    # Within the grace period the sweep leaves the stage alone.
    async with app_session(agent.tenant_id) as db:
        await flow_agent_stage.sweep_flow_agent_stages(db)
    assert stage_state(await _reload(app_session, run), "rate").get("run_id") is None

    async with app_session(agent.tenant_id) as db:
        live = await db.get(m.FlowRun, run.id)
        assert live is not None
        stages = dict(live.context["stages"])
        old = (dt.datetime.now(dt.UTC) - dt.timedelta(minutes=3)).isoformat()
        stages["rate"] = {**stages["rate"], "fired_at": old}
        live.context = {**live.context, "stages": stages}
    for _ in range(2):  # idempotent: the run's key dedups a second start
        async with app_session(agent.tenant_id) as db:
            await flow_agent_stage.sweep_flow_agent_stages(db)

    run = await _reload(app_session, run)
    assert stage_state(run, "rate")["status"] == "running"
    runs = await _runs(app_session, agent.tenant_id, FLOW_SOURCE)
    assert len(runs) == 1
    assert stage_state(run, "rate")["run_id"] == str(runs[0].id)


async def test_flow_stage_run_sends_no_run_failed(app_session: AppSessionFactory) -> None:
    agent, _member, run = await _start_one(app_session)
    agent_run = await _stage_run(app_session, run, "rate")
    await _transition(app_session, agent_run, RunState.RUNNING, RunState.FAILED)
    async with app_session(agent.tenant_id) as db:
        sent = (
            (
                await db.execute(
                    select(m.MemberNotification).where(m.MemberNotification.kind == "run.failed")
                )
            )
            .scalars()
            .all()
        )
    assert sent == []
    assert stage_state(await _reload(app_session, run), "rate")["status"] == "failed"


async def test_approval_raised_by_a_stage_run_carries_the_stage_label(
    app_session: AppSessionFactory,
) -> None:
    from oc8.approvals.service import raise_approval

    agent, _member, run = await _start_one(app_session)
    agent_run = await _stage_run(app_session, run, "rate")
    flow = await _flow_name(app_session, run)
    async with app_session(agent.tenant_id) as db:
        approval = await raise_approval(
            db,
            tenant_id=agent.tenant_id,
            agent_id=agent.id,
            action_type="send_mail",
            title="Send mail",
            payload={"run_id": str(agent_run.id)},
        )
    assert approval.title == f"Flow '{flow}', stage rate: Send mail"


async def test_batch_hook_still_records_rows(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The run-end dispatcher still sends a batch row's run to the batch
    driver, and never to the flow."""
    batch_recorded: list[uuid.UUID] = []
    flow_recorded: list[uuid.UUID] = []
    monkeypatch.setattr(
        driver, "schedule_record", lambda *, tenant_id, run_id: batch_recorded.append(run_id)
    )
    monkeypatch.setattr(
        flow_agent_stage,
        "schedule_record",
        lambda *, tenant_id, run_id: flow_recorded.append(run_id),
    )
    agent, _member_id, batch_id = await _batch_setup(app_session, 1)
    await _batch_start(app_session, agent, batch_id)
    (batch_run,) = await _runs(app_session, agent.tenant_id)
    await _transition(app_session, batch_run, RunState.RUNNING, RunState.DONE)
    assert batch_recorded == [batch_run.id]
    assert flow_recorded == []


async def test_agent_stage_runs_for_role_less_starter_with_token_role(
    app_session: AppSessionFactory,
) -> None:
    """A member without an assigned role holds what their token's role grants:
    the role captured at start lets their stage run; without it, it fails
    closed."""
    agent = await _make_agent(app_session, status="idle")
    async with app_session(agent.tenant_id) as db:
        member = m.OrgMember(tenant_id=agent.tenant_id, subject="ben", subject_uuid=uuid.uuid4())
        db.add(member)
        await db.flush()
        spec = _spec(agent.department_id, _agent_stage("rate", agent.id))
        with_role = await _flow_run(
            db,
            agent,
            spec,
            started_by=member.id,
            **{STARTER_TOKEN_ROLE_KEY: "operator", "customer": "ACME"},
        )
        without = await _flow_run(db, agent, spec, started_by=member.id, customer="ACME")
    await flow_agent_stage.wait_idle()

    with_role = await _reload(app_session, with_role)
    assert stage_state(with_role, "rate")["status"] == "running"
    agent_run = await _stage_run(app_session, with_role, "rate")
    assert agent_run.context["on_behalf_of"] == str(member.id)
    assert STARTER_TOKEN_ROLE_KEY not in agent_run.context
    without = await _reload(app_session, without)
    assert stage_state(without, "rate")["status"] == "failed"
    assert "may not start" in stage_state(without, "rate")["error"]


async def test_agent_stage_fails_when_starter_left(app_session: AppSessionFactory) -> None:
    agent = await _make_agent(app_session, status="idle")
    async with app_session(agent.tenant_id) as db:
        member = await _starter(db, agent)
        spec = _spec(agent.department_id, _agent_stage("rate", agent.id))
        run = await _flow_run(db, agent, spec, started_by=member.id)
        # The starter leaves between the flow's start and the stage's firing.
        member.deleted_at = dt.datetime.now(dt.UTC)
    await flow_agent_stage.wait_idle()

    run = await _reload(app_session, run)
    assert stage_state(run, "rate")["status"] == "failed"
    assert stage_state(run, "rate")["error"] == flow_agent_stage.STARTER_GONE
    assert run.status == "failed"


async def test_agent_stage_fails_when_its_flow_version_vanished(
    app_session: AppSessionFactory,
) -> None:
    agent = await _make_agent(app_session, status="idle")
    async with app_session(agent.tenant_id) as db:
        member = await _starter(db, agent)
        spec = _spec(agent.department_id, _agent_stage("rate", agent.id))
        run = await _flow_run(db, agent, spec, started_by=member.id)
        version = await db.get(m.FlowVersion, run.flow_version_id)
        await db.delete(version)
    await flow_agent_stage.wait_idle()

    run = await _reload(app_session, run)
    assert stage_state(run, "rate")["status"] == "failed"
    assert stage_state(run, "rate")["error"] == flow_agent_stage.VERSION_GONE
    assert run.status == "failed"


async def test_reach_check_names_a_pending_hire_agent(app_session: AppSessionFactory) -> None:
    agent = await _make_agent(app_session, status="idle")
    async with app_session(agent.tenant_id) as db:
        live = await db.get(m.Agent, agent.id)
        assert live is not None
        live.status = "pending_approval"
        member = await _starter(db, agent)
        reasons = await flow_agent_stage.check_start_reach(
            db, member_id=member.id, agent_ids=[agent.id]
        )
    assert reasons == [f"The agent '{agent.name}' is awaiting hire approval"]


async def test_invalid_stored_spec_fails_the_stage_once(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    lost: list[str] = []
    monkeypatch.setattr(
        flow_agent_stage,
        "schedule_start",
        lambda *, tenant_id, flow_run_id, stage_id: lost.append(stage_id),
    )
    agent, _member, run = await _start_one(app_session)
    assert lost == ["rate"]
    async with app_session(agent.tenant_id) as db:
        # The stored spec stops parsing, and the stage's start is due.
        await db.execute(
            update(m.FlowVersion)
            .where(m.FlowVersion.id == run.flow_version_id)
            .values(spec={"broken": True})
        )
        live = await db.get(m.FlowRun, run.id)
        assert live is not None
        stages = dict(live.context["stages"])
        old = (dt.datetime.now(dt.UTC) - dt.timedelta(minutes=3)).isoformat()
        stages["rate"] = {**stages["rate"], "fired_at": old}
        live.context = {**live.context, "stages": stages}
    async with app_session(agent.tenant_id) as db:
        await flow_agent_stage.sweep_flow_agent_stages(db)

    run = await _reload(app_session, run)
    assert stage_state(run, "rate")["status"] == "failed"
    assert stage_state(run, "rate")["error"].startswith("The flow's spec is invalid")
    assert run.status == "failed"
    # Settled: a later sweep finds nothing to retry.
    retried: list[str] = []
    real = flow_agent_stage._start_stage

    async def spy(db: Any, **kw: Any) -> None:
        retried.append(kw["stage_id"])
        await real(db, **kw)

    monkeypatch.setattr(flow_agent_stage, "_start_stage", spy)
    async with app_session(agent.tenant_id) as db:
        await flow_agent_stage.sweep_flow_agent_stages(db)
    assert retried == []


async def test_invalid_stored_spec_stops_the_other_stage_runs(
    app_session: AppSessionFactory,
) -> None:
    from oc8.collab.flow_engine import FLOW_CANCELLED_KIND

    agent = await _make_agent(app_session, status="idle")
    async with app_session(agent.tenant_id) as db:
        member = await _starter(db, agent)
        spec = _spec(
            agent.department_id, _agent_stage("rate", agent.id), _agent_stage("other", agent.id)
        )
        run = await _flow_run(db, agent, spec, started_by=member.id, customer="ACME")
    await flow_agent_stage.wait_idle()
    run = await _reload(app_session, run)
    other = await _stage_run(app_session, run, "other")
    async with app_session(agent.tenant_id) as db:
        # The stored spec stops parsing, and `rate` lost its start (no run,
        # fired long ago): the sweep restarts it and hits the broken spec.
        await db.execute(
            update(m.FlowVersion)
            .where(m.FlowVersion.id == run.flow_version_id)
            .values(spec={"broken": True})
        )
        live = await db.get(m.FlowRun, run.id)
        assert live is not None
        stages = dict(live.context["stages"])
        old = (dt.datetime.now(dt.UTC) - dt.timedelta(minutes=3)).isoformat()
        rate = {k: v for k, v in stages["rate"].items() if k != "run_id"}
        stages["rate"] = {**rate, "fired_at": old}
        live.context = {**live.context, "stages": stages}
    async with app_session(agent.tenant_id) as db:
        await flow_agent_stage.sweep_flow_agent_stages(db)

    run = await _reload(app_session, run)
    assert stage_state(run, "rate")["status"] == "failed"
    assert run.status == "failed"
    # the other stage is stopped and its run cancelled, not left running
    assert stage_state(run, "other")["status"] == "skipped"
    async with app_session(agent.tenant_id) as db:
        stop = (
            await db.execute(select(m.RunCancellation).where(m.RunCancellation.run_id == other.id))
        ).scalar_one()
        assert stop.cancellation_kind == FLOW_CANCELLED_KIND


async def test_late_start_after_the_flow_stopped_is_cancelled_as_flow_cancelled(
    app_session: AppSessionFactory,
) -> None:
    from oc8.collab.flow_engine import FLOW_CANCELLED_KIND

    agent, _member, run = await _start_one(app_session)
    agent_run = await _stage_run(app_session, run, "rate")
    async with app_session(agent.tenant_id) as db:
        live = await db.get(m.FlowRun, run.id)
        assert live is not None
        # The flow stopped while the run was being created: nobody stopped it.
        live.status = "cancelled"
        stages = dict(live.context["stages"])
        stages["rate"] = {k: v for k, v in stages["rate"].items() if k != "run_id"}
        live.context = {**live.context, "stages": stages}
    async with app_session(agent.tenant_id) as db:
        await flow_agent_stage._stamp(
            db, flow_run_id=run.id, stage_id="rate", agent_run_id=agent_run.id
        )
    async with app_session(agent.tenant_id) as db:
        stop = (
            await db.execute(
                select(m.RunCancellation).where(m.RunCancellation.run_id == agent_run.id)
            )
        ).scalar_one()
        assert stop.cancellation_kind == FLOW_CANCELLED_KIND


def _wrap_enqueue(
    monkeypatch: pytest.MonkeyPatch,
    *,
    before: Any = None,
    after: Any = None,
) -> list[uuid.UUID]:
    """Wrap the real `enqueue_run`: `before(context)` runs ahead of it, while
    the start is under way and no run exists; `after(run)` once its run is
    committed. Returns the ids of the runs it enqueued, one per call."""
    from oc8.runtime import intake

    real = intake.enqueue_run
    calls: list[uuid.UUID] = []

    async def wrapped(db: Any, **kwargs: Any) -> Any:
        if before is not None:
            await before(kwargs["tenant_id"], kwargs["context"])
        agent_run, published = await real(db, **kwargs)
        calls.append(agent_run.id)
        if after is not None:
            await after(agent_run)
        return agent_run, published

    monkeypatch.setattr(intake, "enqueue_run", wrapped)
    return calls


async def test_flow_cancelled_while_its_stage_run_is_enqueued_stops_that_run(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    from oc8.collab.flow_engine import FLOW_CANCELLED_KIND, cancel_flow_run

    async def cancel_the_flow(tenant_id: uuid.UUID, context: dict[str, Any]) -> None:
        # The start found the stage running; the flow is cancelled before its
        # run exists, so cancelling finds no run to stop.
        ref = flow_stage_of(context)
        assert ref is not None
        async with app_session(tenant_id) as db:
            live = await db.get(m.FlowRun, ref.flow_run_id, with_for_update=True)
            assert live is not None
            await cancel_flow_run(db, live)

    calls = _wrap_enqueue(monkeypatch, before=cancel_the_flow)
    agent, _member, run = await _start_one(app_session)

    (agent_run_id,) = calls
    assert run.status == "cancelled"
    assert stage_state(run, "rate")["status"] == "skipped"
    # The start noted the run on the stage and stopped it as the flow's.
    assert stage_state(run, "rate")["run_id"] == str(agent_run_id)
    async with app_session(agent.tenant_id) as db:
        stop = (
            await db.execute(
                select(m.RunCancellation).where(m.RunCancellation.run_id == agent_run_id)
            )
        ).scalar_one()
    assert stop.cancellation_kind == FLOW_CANCELLED_KIND
    assert len(await _runs(app_session, agent.tenant_id, FLOW_SOURCE)) == 1


async def test_enqueue_failing_after_commit_adopts_the_committed_run(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def fail_after_commit(_agent_run: m.AgentRun) -> None:
        # Committed, then publishing to the queue fails.
        raise ConnectionError("queue unavailable")

    calls = _wrap_enqueue(monkeypatch, after=fail_after_commit)
    agent, _member, run = await _start_one(app_session)

    (agent_run_id,) = calls  # enqueued once, never retried
    rate = stage_state(run, "rate")
    # Not failed: the start found the run by its key and noted it.
    assert rate["status"] == "running"
    assert rate.get("error") is None
    assert rate["run_id"] == str(agent_run_id)
    assert run.status == "running"
    runs = await _runs(app_session, agent.tenant_id, FLOW_SOURCE)
    assert [r.id for r in runs] == [agent_run_id]
    async with app_session(agent.tenant_id) as db:
        stopped = await db.scalar(
            select(m.RunCancellation.id).where(m.RunCancellation.run_id == agent_run_id)
        )
    assert stopped is None


# ------------------------------------------------------- retries and timeouts


async def _start_with(
    app_session: AppSessionFactory, **agent_fields: Any
) -> tuple[m.Agent, m.FlowRun]:
    """`_start_one` with extra fields on the `rate` stage's agent body
    (`retries`, `timeout_minutes`)."""
    agent = await _make_agent(app_session, status="idle")
    stage = _agent_stage("rate", agent.id)
    stage["agent"].update(agent_fields)
    async with app_session(agent.tenant_id) as db:
        member = await _starter(db, agent)
        run = await _flow_run(
            db, agent, _spec(agent.department_id, stage), started_by=member.id, customer="ACME"
        )
    await flow_agent_stage.wait_idle()
    return agent, await _reload(app_session, run)


async def _fail_run(app_session: AppSessionFactory, agent_run: m.AgentRun, error: str) -> None:
    await _set_context(app_session, agent_run, error=error)
    await _transition(app_session, agent_run, RunState.RUNNING, RunState.FAILED)


async def _age_transitions(
    app_session: AppSessionFactory, agent_run: m.AgentRun, minutes: int
) -> None:
    """Move every recorded state change of `agent_run` `minutes` into the past."""
    async with app_session(agent_run.tenant_id) as db:
        await db.execute(
            update(m.RunStateTransition)
            .where(m.RunStateTransition.run_id == agent_run.id)
            .values(at=m.RunStateTransition.at - dt.timedelta(minutes=minutes))
        )


async def _sweep(app_session: AppSessionFactory, tenant_id: uuid.UUID) -> None:
    async with app_session(tenant_id) as db:
        await flow_agent_stage.sweep_flow_agent_stages(db)
    await flow_agent_stage.wait_idle()


async def _cancellations(app_session: AppSessionFactory, tenant_id: uuid.UUID) -> dict[Any, str]:
    async with app_session(tenant_id) as db:
        rows = (await db.execute(select(m.RunCancellation))).scalars().all()
        return {row.run_id: row.cancellation_kind for row in rows}


async def test_attempt1_key_unchanged_for_inflight_runs(app_session: AppSessionFactory) -> None:
    agent, run = await _start_with(app_session, retries=2)
    agent_run = await _stage_run(app_session, run, "rate")
    assert agent_run.idempotency_key == f"flow:{run.id}:rate"
    assert agent_run.context["flow_stage"]["attempt"] == 1
    assert stage_state(run, "rate")["attempt"] == 1

    # A run started by 0.61 names no attempt, nor does its stage: it is
    # attempt 1 and its end still settles the stage.
    async with app_session(agent.tenant_id) as db:
        live = await db.get(m.FlowRun, run.id)
        assert live is not None
        stages = dict(live.context["stages"])
        stages["rate"] = {k: v for k, v in stages["rate"].items() if k != "attempt"}
        live.context = {**live.context, "stages": stages}
    ref = dict(agent_run.context["flow_stage"])
    del ref["attempt"]
    await _set_context(app_session, agent_run, flow_stage=ref, result={"amount": 4})
    await _transition(app_session, agent_run, RunState.RUNNING, RunState.DONE)
    run = await _reload(app_session, run)
    assert stage_state(run, "rate")["status"] == "completed"
    assert stage_state(run, "rate")["result"] == {"amount": 4}


async def test_no_retries_behaves_as_before(app_session: AppSessionFactory) -> None:
    agent, run = await _start_with(app_session)
    agent_run = await _stage_run(app_session, run, "rate")
    await _transition(app_session, agent_run, RunState.RUNNING)
    # Without a timeout a long run is left alone.
    await _age_transitions(app_session, agent_run, 60 * 24 * 3)
    await _sweep(app_session, agent.tenant_id)
    assert await _cancellations(app_session, agent.tenant_id) == {}

    await _set_context(app_session, agent_run, error="The model is unavailable")
    await _transition(app_session, agent_run, RunState.FAILED)
    run = await _reload(app_session, run)
    assert stage_state(run, "rate")["status"] == "failed"
    assert stage_state(run, "rate")["error"] == "The model is unavailable"
    assert stage_state(run, "rate")["attempt"] == 1
    assert run.status == "failed"
    assert len(await _runs(app_session, agent.tenant_id, FLOW_SOURCE)) == 1


async def test_failed_attempt_retries_then_fails(app_session: AppSessionFactory) -> None:
    agent, run = await _start_with(app_session, retries=1)
    first = await _stage_run(app_session, run, "rate")
    await _fail_run(app_session, first, "The model is unavailable")

    run = await _reload(app_session, run)
    rate = stage_state(run, "rate")
    assert rate["status"] == "running"
    assert rate["attempt"] == 2
    # The failure is kept as the last attempt's; `error` waits for the end.
    assert rate["last_attempt_error"] == "The model is unavailable"
    assert "error" not in rate
    assert run.status == "running"
    # Whose error that is stays known: what it read decides who may see it.
    assert rate["earlier_attempts"] == [{"run_id": str(first.id)}]
    second = await _stage_run(app_session, run, "rate")
    assert second.id != first.id
    assert second.idempotency_key == f"flow:{run.id}:rate:2"
    assert second.context["flow_stage"]["attempt"] == 2
    # The instruction is rendered again for the new attempt.
    assert "ACME" in second.context["task"]

    await _transition(app_session, second, RunState.RUNNING, RunState.DONE)  # no result
    run = await _reload(app_session, run)
    assert stage_state(run, "rate")["status"] == "failed"
    assert stage_state(run, "rate")["error"] == flow_agent_stage.NO_RESULT
    assert stage_state(run, "rate")["attempt"] == 2
    assert run.status == "failed"
    assert len(await _runs(app_session, agent.tenant_id, FLOW_SOURCE)) == 2


@pytest.mark.parametrize("retries", [0, 1])
async def test_a_run_that_ends_before_its_start_is_noted_is_known_as_it_settles(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch, retries: int
) -> None:
    """What settling sends out asks which runs the flow holds. The late note then
    changes nothing, nor does housekeeping."""
    settle, note = flow_agent_stage._settle_attempt, flow_agent_stage._stamp
    known: list[Any] = []
    ended: list[uuid.UUID] = []

    async def settling(db: AsyncSession, *, flow_run_id: uuid.UUID, **kw: Any) -> None:
        held = await db.get(m.FlowRun, flow_run_id, populate_existing=True)
        known.append(stage_state(held, "rate").get("run_id"))
        await settle(db, flow_run_id=flow_run_id, **kw)

    async def late(db: AsyncSession, *, agent_run_id: uuid.UUID, **kw: Any) -> None:
        if not ended:
            ended.append(agent_run_id)
            async with app_session(agent.tenant_id) as other:
                live = await other.get_one(m.AgentRun, agent_run_id)
                live.state = RunState.FAILED.value
                live.context = {**live.context, "error": "The model is unavailable"}
                await other.flush()
                await flow_agent_stage.record_agent_run(other, live)
        await note(db, agent_run_id=agent_run_id, **kw)

    monkeypatch.setattr(flow_agent_stage, "_settle_attempt", settling)
    monkeypatch.setattr(flow_agent_stage, "_stamp", late)
    agent = await _make_agent(app_session, status="idle")
    stage = _agent_stage("rate", agent.id)
    stage["agent"]["retries"] = retries
    async with app_session(agent.tenant_id) as db:
        member = await _starter(db, agent)
        spec = _spec(agent.department_id, stage)
        run = await _flow_run(db, agent, spec, started_by=member.id, customer="ACME")
    await flow_agent_stage.wait_idle()
    await _sweep(app_session, agent.tenant_id)
    rate = stage_state(await _reload(app_session, run), "rate")
    assert known == [str(ended[0])]
    if retries:
        assert (rate["status"], rate["attempt"]) == ("running", 2)
        assert rate["earlier_attempts"] == [{"run_id": str(ended[0])}]
        assert rate["run_id"] not in (None, str(ended[0]))
    else:
        assert (rate["status"], rate["run_id"]) == ("failed", str(ended[0]))


async def test_timeout_cancels_and_retries(app_session: AppSessionFactory) -> None:
    from oc8.collab.flow_engine import FLOW_TIMEOUT_KIND

    agent, run = await _start_with(app_session, retries=1, timeout_minutes=30)
    first = await _stage_run(app_session, run, "rate")
    await _transition(app_session, first, RunState.RUNNING)
    # Not yet due.
    await _age_transitions(app_session, first, 29)
    await _sweep(app_session, agent.tenant_id)
    assert await _cancellations(app_session, agent.tenant_id) == {}

    await _age_transitions(app_session, first, 2)
    await _sweep(app_session, agent.tenant_id)
    assert await _cancellations(app_session, agent.tenant_id) == {first.id: FLOW_TIMEOUT_KIND}
    run = await _reload(app_session, run)
    rate = stage_state(run, "rate")
    assert rate["status"] == "running"
    assert rate["attempt"] == 2
    assert rate["last_attempt_error"] == "Timed out after 30 minutes"
    assert "error" not in rate
    assert rate["timed_out_run_id"] == str(first.id)
    second = await _stage_run(app_session, run, "rate")
    assert second.idempotency_key == f"flow:{run.id}:rate:2"

    # The second attempt times out too: no attempts left, the stage fails.
    await _transition(app_session, second, RunState.RUNNING)
    await _age_transitions(app_session, second, 31)
    await _sweep(app_session, agent.tenant_id)
    assert (await _cancellations(app_session, agent.tenant_id))[second.id] == FLOW_TIMEOUT_KIND
    run = await _reload(app_session, run)
    assert stage_state(run, "rate")["status"] == "failed"
    assert stage_state(run, "rate")["error"] == "Timed out after 30 minutes"
    assert run.status == "failed"


async def test_stale_attempt_result_is_ignored(app_session: AppSessionFactory) -> None:
    agent, run = await _start_with(app_session, retries=1, timeout_minutes=5)
    first = await _stage_run(app_session, run, "rate")
    await _transition(app_session, first, RunState.RUNNING)
    await _age_transitions(app_session, first, 6)
    await _sweep(app_session, agent.tenant_id)
    run = await _reload(app_session, run)
    second = await _stage_run(app_session, run, "rate")
    assert second.id != first.id

    # Attempt 1 winds down after attempt 2 started; its result is not used.
    await _set_context(app_session, first, result={"amount": 1})
    await _transition(app_session, first, RunState.DONE)
    run = await _reload(app_session, run)
    rate = stage_state(run, "rate")
    assert rate["status"] == "running"
    assert rate["attempt"] == 2
    assert rate["run_id"] == str(second.id)
    assert "result" not in rate
    # Recording it again (the sweep's catch-up path) changes nothing either.
    async with app_session(agent.tenant_id) as db:
        stale = await db.get(m.AgentRun, first.id)
        assert stale is not None
        await flow_agent_stage.record_agent_run(db, stale)
    assert stage_state(await _reload(app_session, run), "rate")["attempt"] == 2

    await _set_context(app_session, second, result={"amount": 9})
    await _transition(app_session, second, RunState.RUNNING, RunState.DONE)
    run = await _reload(app_session, run)
    assert stage_state(run, "rate")["status"] == "completed"
    assert stage_state(run, "rate")["result"] == {"amount": 9}
    assert run.status == "completed"


async def test_waiting_for_input_does_not_count_toward_timeout(
    app_session: AppSessionFactory,
) -> None:
    agent, run = await _start_with(app_session, timeout_minutes=30)
    agent_run = await _stage_run(app_session, run, "rate")
    await _transition(app_session, agent_run, RunState.RUNNING, RunState.WAITING_FOR_INPUT)
    # Someone takes two hours to answer.
    await _age_transitions(app_session, agent_run, 120)
    await _sweep(app_session, agent.tenant_id)
    assert await _cancellations(app_session, agent.tenant_id) == {}

    # Answered: the run is running again, its clock starts afresh.
    await _transition(app_session, agent_run, RunState.RUNNING)
    await _sweep(app_session, agent.tenant_id)
    assert await _cancellations(app_session, agent.tenant_id) == {}
    rate = stage_state(await _reload(app_session, run), "rate")
    assert rate["status"] == "running"
    assert rate["attempt"] == 1
    assert rate["run_id"] == str(agent_run.id)


async def test_timeout_sweep_is_idempotent(app_session: AppSessionFactory) -> None:
    agent, run = await _start_with(app_session, retries=1, timeout_minutes=10)
    first = await _stage_run(app_session, run, "rate")
    await _transition(app_session, first, RunState.RUNNING)
    await _age_transitions(app_session, first, 11)
    for _ in range(3):
        await _sweep(app_session, agent.tenant_id)

    run = await _reload(app_session, run)
    rate = stage_state(run, "rate")
    assert rate["attempt"] == 2
    assert rate["status"] == "running"
    assert list(await _cancellations(app_session, agent.tenant_id)) == [first.id]
    assert len(await _runs(app_session, agent.tenant_id, FLOW_SOURCE)) == 2
    async with app_session(agent.tenant_id) as db:
        cancels = (
            await db.execute(
                select(m.AuditEvent).where(
                    m.AuditEvent.action == "run.cancel",
                    m.AuditEvent.resource["run_id"].astext == str(first.id),
                )
            )
        ).all()
    assert len(cancels) == 1

    # The marker holds even if the stage names the timed-out run again (a
    # sweep that read the stage before the retry was recorded).
    async with app_session(agent.tenant_id) as db:
        live = await db.get(m.FlowRun, run.id)
        assert live is not None
        stages = dict(live.context["stages"])
        stages["rate"] = {**stages["rate"], "run_id": str(first.id), "attempt": 1}
        live.context = {**live.context, "stages": stages}
    await _sweep(app_session, agent.tenant_id)
    assert stage_state(await _reload(app_session, run), "rate")["attempt"] == 1


async def test_timed_out_error_reads_grammatically() -> None:
    assert flow_agent_stage.timed_out_error(1) == "Timed out after 1 minute"
    assert flow_agent_stage.timed_out_error(30) == "Timed out after 30 minutes"


async def test_run_that_ends_at_the_deadline_keeps_its_result(
    app_session: AppSessionFactory,
) -> None:
    agent, run = await _start_with(app_session, retries=1, timeout_minutes=10)
    agent_run = await _stage_run(app_session, run, "rate")
    await _transition(app_session, agent_run, RunState.RUNNING)
    await _age_transitions(app_session, agent_run, 11)
    # The run finishes as the sweep is about to time it out: its end is
    # committed, not yet recorded on the stage.
    await _end(app_session, agent_run, extra={"result": {"amount": 5}}, record=False)
    async with app_session(agent.tenant_id) as db:
        timed_out = await flow_agent_stage._time_out(
            db, flow_run_id=run.id, stage_id="rate", run_id=agent_run.id, minutes=10
        )
    assert timed_out is False
    assert await _cancellations(app_session, agent.tenant_id) == {}

    await _sweep(app_session, agent.tenant_id)
    run = await _reload(app_session, run)
    rate = stage_state(run, "rate")
    assert rate["status"] == "completed"
    assert rate["result"] == {"amount": 5}
    assert rate["attempt"] == 1
    assert await _cancellations(app_session, agent.tenant_id) == {}


async def test_cancelling_the_flow_stops_both_attempts(app_session: AppSessionFactory) -> None:
    from oc8.collab.flow_engine import FLOW_CANCELLED_KIND, FLOW_TIMEOUT_KIND, cancel_flow_run

    agent = await _make_agent(app_session, status="idle")
    stage = _agent_stage("rate", agent.id)
    stage["agent"].update(retries=2, timeout_minutes=5)
    fallback = _agent_stage("fallback", agent.id, after="rate.failed")
    async with app_session(agent.tenant_id) as db:
        member = await _starter(db, agent)
        run = await _flow_run(
            db,
            agent,
            _spec(agent.department_id, stage, fallback),
            started_by=member.id,
            customer="ACME",
        )
    await flow_agent_stage.wait_idle()
    run = await _reload(app_session, run)
    first = await _stage_run(app_session, run, "rate")
    await _transition(app_session, first, RunState.RUNNING)
    await _age_transitions(app_session, first, 6)
    await _sweep(app_session, agent.tenant_id)
    run = await _reload(app_session, run)
    second = await _stage_run(app_session, run, "rate")
    await _transition(app_session, second, RunState.RUNNING)
    # Attempt 1 is still winding down (asked to stop, not stopped yet).
    async with app_session(agent.tenant_id) as db:
        assert (await db.get(m.AgentRun, first.id)).state == RunState.RUNNING.value  # type: ignore[union-attr]

    async with app_session(agent.tenant_id) as db:
        live = await db.get(m.FlowRun, run.id, with_for_update=True)
        assert live is not None
        await cancel_flow_run(db, live)
    await flow_agent_stage.wait_idle()
    assert await _cancellations(app_session, agent.tenant_id) == {
        first.id: FLOW_TIMEOUT_KIND,
        second.id: FLOW_CANCELLED_KIND,
    }

    # Both runs end; nothing records, retries or fires afterwards.
    await _transition(app_session, first, RunState.INTERRUPTED)
    await _transition(app_session, second, RunState.INTERRUPTED)
    await _sweep(app_session, agent.tenant_id)
    run = await _reload(app_session, run)
    assert run.status == "cancelled"
    assert stage_state(run, "rate")["status"] == "skipped"
    assert stage_state(run, "rate")["attempt"] == 2
    assert stage_state(run, "fallback").get("status") in (None, "pending", "skipped")
    assert len(await _runs(app_session, agent.tenant_id, FLOW_SOURCE)) == 2

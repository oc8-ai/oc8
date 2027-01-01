"""Finished-events: `core/agent_run.finished` and `core/flow_run.finished`
start a flow once another run ends. They are fed by an after-commit hook on
the run's ending and backed by a housekeeping sweep over the recorded endings,
both made exactly-once by the flow run's `trigger_key`."""

from __future__ import annotations

import datetime as dt
import uuid
from typing import Any

import pytest
from sqlalchemy import func, select, text, update

from oc8 import models as m
from oc8.agent.rehearsal import REHEARSAL_SOURCE
from oc8.authz.permissions import ORG_ADMIN, RUN_START
from oc8.automation.catalogue import list_automation_events
from oc8.batches.context import BATCH_SOURCE
from oc8.collab import flow_agent_stage, flow_finished
from oc8.collab.flow_context import FLOW_SOURCE, TRIGGER_DEPTH_KEY, stage_state
from oc8.collab.flow_engine import cancel_flow_run, end_run
from oc8.collab.flow_finished import (
    AGENT_RUN_FINISHED,
    FLOW_RUN_FINISHED,
    TEXT_LIMIT,
    finished_config_refusal,
    finished_trigger_refusal,
)
from oc8.collab.flow_triggers import (
    MAX_TRIGGER_DEPTH,
    SOURCE_NOT_VISIBLE,
    TOO_DEEP,
    TRIGGER_PAUSED_KIND,
)
from oc8.data_rights.touched import FLOW_AREAS_KEY, OUTSIDE_WORDS
from oc8.runtime.repository import RunRepository
from oc8.runtime.states import RunState
from oc8.triggers.service import InvalidTriggerConfig, add_flow_trigger, create_trigger
from tests.collab.test_flow_agent_stage import _agent_stage, _spec, _starter
from tests.conftest import AppSessionFactory
from tests.factories import _make_agent

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("redis_url")]


# ------------------------------------------------------------------ helpers


async def _flow(db: Any, agent: m.Agent, name: str = "Deals") -> m.Flow:
    """A published flow whose one stage `rate` runs `agent`."""
    flow = m.Flow(tenant_id=agent.tenant_id, name=f"{name} {uuid.uuid4().hex[:6]}")
    db.add(flow)
    await db.flush()
    version = m.FlowVersion(
        tenant_id=agent.tenant_id,
        flow_id=flow.id,
        semver="1.0.0",
        spec=_spec(agent.department_id, _agent_stage("rate", agent.id)),
        artifact_hash=b"\x00" * 32,
    )
    db.add(version)
    await db.flush()
    flow.current_version_id = version.id
    return flow


def _trigger_row(
    agent: m.Agent, member: m.OrgMember, flow: m.Flow, event_type: str, **config: Any
) -> m.Trigger:
    return m.Trigger(
        tenant_id=agent.tenant_id,
        flow_id=flow.id,
        kind="event",
        event_source="core",
        event_type=event_type,
        created_by_member_id=member.id,
        event_config=config,
    )


async def _reader(db: Any, agent: m.Agent) -> m.OrgMember:
    """`_starter` made an organisation admin: may also read every agent's
    runs and every flow (`run:view` is held by a built-in role only)."""
    member = await _starter(db, agent)
    role = m.Role(tenant_id=agent.tenant_id, name=ORG_ADMIN, builtin=True, kind="human")
    db.add(role)
    await db.flush()
    member.role_id = role.id
    await db.flush()
    return member


async def _demote(app_session: AppSessionFactory, member: m.OrgMember) -> None:
    """The member keeps starting runs, but no longer reads them or flows."""
    async with app_session(member.tenant_id) as db:
        role = m.Role(tenant_id=member.tenant_id, name=f"r-{uuid.uuid4().hex[:8]}", kind="human")
        db.add(role)
        await db.flush()
        db.add(m.RolePermission(tenant_id=member.tenant_id, role_id=role.id, permission=RUN_START))
        live = await db.get(m.OrgMember, member.id)
        assert live is not None
        live.role_id = role.id


async def _setup(
    app_session: AppSessionFactory, event_type: str = AGENT_RUN_FINISHED, **config: Any
) -> tuple[m.Agent, m.OrgMember, m.Flow, m.Flow, m.Trigger]:
    """Agent X, a member who may run it, flow A (runs X) with a trigger on
    `event_type`, and flow B (also runs X) to finish runs of. By default the
    trigger listens on X's finished runs; for `flow_run.finished` on B's."""
    agent = await _make_agent(app_session, status="idle")
    async with app_session(agent.tenant_id) as db:
        member = await _reader(db, agent)
        target = await _flow(db, agent, "Target")
        source = await _flow(db, agent, "Source")
        if event_type == AGENT_RUN_FINISHED:
            config = {"source_agent_id": str(agent.id), **config}
        else:
            config = {"source_flow_id": str(source.id), **config}
        trigger = _trigger_row(agent, member, target, event_type, **config)
        await add_flow_trigger(db, trigger)
    return agent, member, target, source, trigger


async def _rebind(db: Any, tenant_id: uuid.UUID) -> None:
    await db.execute(text("SELECT set_config('app.tenant_id', :t, true)"), {"t": str(tenant_id)})


async def _settle() -> None:
    for _ in range(3):
        await flow_finished.wait_idle()
        await flow_agent_stage.wait_idle()


async def _agent_run(
    app_session: AppSessionFactory,
    agent: m.Agent,
    *,
    source: str = "manual",
    end: RunState = RunState.DONE,
    **context: Any,
) -> m.AgentRun:
    """A run of `agent` from `source`, taken to `end` through the repository
    (each step committed, as the executor does)."""
    async with app_session(agent.tenant_id) as db:
        repo = RunRepository(db)
        run = await repo.create(
            tenant_id=agent.tenant_id, agent_id=agent.id, context=context, source=source
        )
        await db.commit()
        await _rebind(db, agent.tenant_id)
        for state in (RunState.RUNNING, end):
            await repo.transition(run, state)
            await db.commit()
            await _rebind(db, agent.tenant_id)
    await _settle()
    return run


async def _flow_run(
    app_session: AppSessionFactory,
    flow: m.Flow,
    status: str = "completed",
    **context: Any,
) -> m.FlowRun:
    """A run of `flow` that ends `status` through the engine's `end_run`
    (`cancelled`: through a cancel)."""
    async with app_session(flow.tenant_id) as db:
        live = await db.get(m.Flow, flow.id)
        assert live is not None and live.current_version_id is not None
        run = m.FlowRun(
            tenant_id=flow.tenant_id,
            flow_version_id=live.current_version_id,
            status="running",
            context=context,
        )
        db.add(run)
        await db.commit()
        await _rebind(db, flow.tenant_id)
        if status == "cancelled":
            await cancel_flow_run(db, run)
        else:
            await end_run(db, run, status)
    await _settle()
    return run


async def _started(app_session: AppSessionFactory, trigger: m.Trigger) -> list[m.FlowRun]:
    async with app_session(trigger.tenant_id) as db:
        return list(
            (
                await db.execute(
                    select(m.FlowRun)
                    .where(m.FlowRun.started_by_trigger_id == trigger.id)
                    .order_by(m.FlowRun.created_at)
                )
            ).scalars()
        )


async def _sweep(app_session: AppSessionFactory, tenant_id: uuid.UUID, **kwargs: Any) -> int:
    later = dt.datetime.now(dt.UTC) + dt.timedelta(minutes=5)
    async with app_session(tenant_id) as db:
        fired = await flow_finished.sweep_finished_triggers(
            db, tenant_id, now=kwargs.get("now", later)
        )
    await _settle()
    return fired


def _lose_hooks(monkeypatch: pytest.MonkeyPatch) -> None:
    """The process dies between the commit and the hook: nothing is spawned."""
    monkeypatch.setattr(flow_finished, "_spawn", lambda coro: coro.close())


# ------------------------------------------------------------------ catalogue


async def test_the_catalogue_lists_both_finished_events_with_their_settings() -> None:
    events = {(e.source, e.type): e for e in list_automation_events()}
    agent = events[("core", AGENT_RUN_FINISHED)]
    flow = events[("core", FLOW_RUN_FINISHED)]
    assert [f.key for f in agent.config] == ["source_agent_id", "outcome"]
    assert [f.key for f in flow.config] == ["source_flow_id", "status", "condition"]
    assert agent.flow_only and flow.flow_only
    assert dict(agent.config[1].options).keys() == {"any", "completed", "failed"}
    assert dict(flow.config[1].options).keys() == {"any", "completed", "failed", "rejected"}


# ------------------------------------------------------------------ config


async def test_config_refusals() -> None:
    flow_id = uuid.uuid4()
    other = str(uuid.uuid4())

    def agent(**config: Any) -> str | None:
        return finished_config_refusal(AGENT_RUN_FINISHED, config, flow_id=flow_id)

    def flow(**config: Any) -> str | None:
        return finished_config_refusal(FLOW_RUN_FINISHED, config, flow_id=flow_id)

    assert agent(source_agent_id=other) is None
    assert agent(source_agent_id=other, outcome="failed") is None
    assert agent()
    assert agent(source_agent_id="nope")
    assert agent(source_agent_id=other, outcome="rejected")
    assert agent(source_agent_id=other, condition="$.a == 1")
    assert flow(source_flow_id=other, status="rejected") is None
    assert flow(source_flow_id=other, condition="$.score > 3") is None
    for bad in ("$.score", "$.score >> 3", "score > 3", "$.a == two words", "$.a == $.b"):
        assert flow(source_flow_id=other, condition=bad)
    # A flow never triggers itself.
    assert flow(source_flow_id=str(flow_id))
    # Start data rides along; anything else is refused.
    assert agent(source_agent_id=other, startData={"fixed": {"a": 1}}) is None
    assert agent(source_agent_id=other, colour="red")


async def test_saving_refuses_a_flow_that_triggers_itself(app_session: AppSessionFactory) -> None:
    agent = await _make_agent(app_session, status="idle")
    async with app_session(agent.tenant_id) as db:
        member = await _reader(db, agent)
        flow = await _flow(db, agent)
        trigger = _trigger_row(agent, member, flow, FLOW_RUN_FINISHED, source_flow_id=str(flow.id))
        with pytest.raises(InvalidTriggerConfig):
            await add_flow_trigger(db, trigger)


async def test_saving_refuses_a_source_of_another_tenant(app_session: AppSessionFactory) -> None:
    stranger = await _make_agent(app_session, status="idle")
    agent = await _make_agent(app_session, status="idle")
    async with app_session(agent.tenant_id) as db:
        member = await _reader(db, agent)
        flow = await _flow(db, agent)
        trigger = _trigger_row(
            agent, member, flow, AGENT_RUN_FINISHED, source_agent_id=str(stranger.id)
        )
        with pytest.raises(InvalidTriggerConfig):
            await add_flow_trigger(db, trigger)


async def test_a_hidden_source_flow_is_refused_like_a_missing_one(
    app_session: AppSessionFactory,
) -> None:
    """A trigger on a flow the creator may not see is refused in the same
    words as one on a flow that does not exist: the refusal never tells that
    a flow exists in another department."""
    agent = await _make_agent(app_session, status="idle")
    async with app_session(agent.tenant_id) as db:
        stranger = await _starter(db, agent, seat=False)
        target = await _flow(db, agent, "Target")
        hidden = await _flow(db, agent, "Hidden")
        on_hidden = _trigger_row(
            agent, stranger, target, FLOW_RUN_FINISHED, source_flow_id=str(hidden.id)
        )
        on_missing = _trigger_row(
            agent, stranger, target, FLOW_RUN_FINISHED, source_flow_id=str(uuid.uuid4())
        )
        hidden_refusal = await finished_trigger_refusal(db, on_hidden)
        missing_refusal = await finished_trigger_refusal(db, on_missing)
        assert hidden_refusal is not None
        assert hidden_refusal == missing_refusal


async def test_an_agent_cannot_listen_on_a_finished_event(app_session: AppSessionFactory) -> None:
    agent = await _make_agent(app_session, status="idle")
    async with app_session(agent.tenant_id) as db:
        with pytest.raises(InvalidTriggerConfig):
            await create_trigger(
                db,
                tenant_id=agent.tenant_id,
                agent_id=agent.id,
                kind="event",
                task_text="go",
                event_source="core",
                event_type=AGENT_RUN_FINISHED,
            )


# ------------------------------------------------------------------ agent runs


async def test_a_finished_agent_run_starts_the_flow_with_its_result(
    app_session: AppSessionFactory,
) -> None:
    agent, member, _target, _source, trigger = await _setup(app_session)
    run = await _agent_run(app_session, agent, result={"amount": 3}, output="Rated.")
    [started] = await _started(app_session, trigger)
    assert started.trigger_key == f"agent_run:{run.id}:{trigger.id}"
    assert started.started_by == member.id
    assert started.context["event"] == {"amount": 3}
    assert started.context[TRIGGER_DEPTH_KEY] == 1


async def test_the_started_flow_holds_what_the_run_read(app_session: AppSessionFactory) -> None:
    agent, _member, _target, _source, trigger = await _setup(app_session)
    mark = {"data_areas": ["odoo_mcp/odoo:accounting"], "data_areas_unasked": True}
    async with app_session(agent.tenant_id) as db:
        told_by = m.AgentRun(
            tenant_id=agent.tenant_id,
            agent_id=agent.id,
            state="done",
            source="rehearsal",
            says_private_words=True,
        )
        told_by.context = dict(mark)
        db.add(told_by)
        await db.flush()
        parent = str(told_by.id)
    await _agent_run(app_session, agent, result={"amount": 3}, parent_run_id=parent)
    [started] = await _started(app_session, trigger)
    # And, as nobody is known to have asked for it, maybe an outsider's words.
    held = [OUTSIDE_WORDS, *mark["data_areas"]]
    assert started.context[FLOW_AREAS_KEY] == {
        **mark,
        "data_areas": held,
        # The run above does not say which agent read it.
        "data_areas_read_by": [f"{uuid.UUID(int=0)} {entry}" for entry in mark["data_areas"]],
        "agents": [str(agent.id)],
        "says_private_words": True,
        "says_knowledge": True,
    }


async def test_without_a_result_the_payload_names_the_run_and_its_text(
    app_session: AppSessionFactory,
) -> None:
    agent, _member, _target, _source, trigger = await _setup(app_session)
    run = await _agent_run(app_session, agent, output="x" * (TEXT_LIMIT + 50))
    [started] = await _started(app_session, trigger)
    assert started.context["event"] == {
        "run_id": str(run.id),
        "agent_id": str(agent.id),
        "state": "completed",
        "text": "x" * TEXT_LIMIT,
    }


async def test_a_restricted_run_hands_on_no_result_and_no_text(
    app_session: AppSessionFactory,
) -> None:
    agent, _member, _target, _source, trigger = await _setup(app_session)
    run = await _agent_run(
        app_session,
        agent,
        result={"salary": 90000},
        output="The salary is 90000.",
        contains_restricted=True,
    )
    [started] = await _started(app_session, trigger)
    assert started.context["event"] == {
        "run_id": str(run.id),
        "agent_id": str(agent.id),
        "state": "completed",
        "restricted": True,
    }


async def test_the_outcome_filter(app_session: AppSessionFactory) -> None:
    agent, _member, _target, _source, trigger = await _setup(app_session, outcome="failed")
    await _agent_run(app_session, agent, output="fine")
    assert await _started(app_session, trigger) == []
    failed = await _agent_run(app_session, agent, end=RunState.FAILED, error="boom")
    [started] = await _started(app_session, trigger)
    assert started.context["event"]["state"] == "failed"
    assert started.context["event"]["text"] == "boom"
    assert started.trigger_key == f"agent_run:{failed.id}:{trigger.id}"


async def test_an_interrupted_run_never_fires(app_session: AppSessionFactory) -> None:
    agent, _member, _target, _source, trigger = await _setup(app_session)
    await _agent_run(app_session, agent, end=RunState.INTERRUPTED)
    assert await _started(app_session, trigger) == []
    assert await _sweep(app_session, agent.tenant_id) == 0
    assert await _started(app_session, trigger) == []


@pytest.mark.parametrize("source", [REHEARSAL_SOURCE, BATCH_SOURCE, FLOW_SOURCE])
async def test_runs_from_excluded_sources_never_fire(
    app_session: AppSessionFactory, source: str
) -> None:
    agent, _member, _target, _source, trigger = await _setup(app_session)
    await _agent_run(app_session, agent, source=source, output="done")
    assert await _started(app_session, trigger) == []
    assert await _sweep(app_session, agent.tenant_id) == 0
    assert await _started(app_session, trigger) == []


async def test_review_focus_2_the_flow_s_own_stage_run_does_not_fire_again(
    app_session: AppSessionFactory,
) -> None:
    """X finishes -> A starts -> A runs X in a stage -> that run ends: A is
    not started a second time, by the hook nor by the sweep."""
    agent, _member, _target, _source, trigger = await _setup(app_session)
    await _agent_run(app_session, agent, result={"amount": 1})
    [started] = await _started(app_session, trigger)
    stage_run_id = stage_state(started, "rate").get("run_id")
    if stage_run_id is None:
        async with app_session(agent.tenant_id) as db:
            fresh = await db.get(m.FlowRun, started.id)
            assert fresh is not None
            stage_run_id = stage_state(fresh, "rate").get("run_id")
    assert stage_run_id is not None
    async with app_session(agent.tenant_id) as db:
        stage_run = await db.get(m.AgentRun, uuid.UUID(stage_run_id))
        assert stage_run is not None and stage_run.source == FLOW_SOURCE
        await db.execute(
            update(m.AgentRun)
            .where(m.AgentRun.id == stage_run.id)
            .values(context={**stage_run.context, "result": {"amount": 2}})
        )
        repo = RunRepository(db)
        for state in (RunState.RUNNING, RunState.DONE):
            await repo.transition(stage_run, state)
            await db.commit()
            await _rebind(db, agent.tenant_id)
    await _settle()
    async with app_session(agent.tenant_id) as db:
        fresh = await db.get(m.FlowRun, started.id)
        assert fresh is not None and fresh.status == "completed"
    assert len(await _started(app_session, trigger)) == 1
    await _sweep(app_session, agent.tenant_id)
    assert len(await _started(app_session, trigger)) == 1


async def test_review_focus_4_a_lost_hook_is_caught_by_the_sweep_once(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    agent, _member, _target, _source, trigger = await _setup(app_session)
    _lose_hooks(monkeypatch)
    run = await _agent_run(app_session, agent, result={"amount": 3})
    assert await _started(app_session, trigger) == []
    # Within the grace the hook still has its chance: the sweep leaves it.
    assert await _sweep(app_session, agent.tenant_id, now=dt.datetime.now(dt.UTC)) == 0
    assert await _sweep(app_session, agent.tenant_id) == 1
    assert await _sweep(app_session, agent.tenant_id) == 0
    [started] = await _started(app_session, trigger)
    assert started.trigger_key == f"agent_run:{run.id}:{trigger.id}"


async def test_the_sweep_after_a_hook_that_did_fire_starts_nothing_more(
    app_session: AppSessionFactory,
) -> None:
    agent, _member, _target, _source, trigger = await _setup(app_session)
    await _agent_run(app_session, agent, result={"amount": 3})
    assert len(await _started(app_session, trigger)) == 1
    await _sweep(app_session, agent.tenant_id)
    assert len(await _started(app_session, trigger)) == 1


async def test_the_sweep_does_not_catch_up_runs_from_before_the_trigger(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    agent, _member, _target, _source, trigger = await _setup(app_session)
    _lose_hooks(monkeypatch)
    run = await _agent_run(app_session, agent, result={"amount": 3})
    async with app_session(agent.tenant_id) as db:
        await db.execute(
            update(m.RunStateTransition)
            .where(m.RunStateTransition.run_id == run.id)
            .values(at=m.RunStateTransition.at - dt.timedelta(days=1))
        )
    assert await _sweep(app_session, agent.tenant_id) == 0
    assert await _started(app_session, trigger) == []


async def test_a_skipped_fire_is_not_retried_by_the_sweep(
    app_session: AppSessionFactory,
) -> None:
    agent, _member, target, _source, trigger = await _setup(app_session)
    async with app_session(agent.tenant_id) as db:
        live = await db.get(m.Flow, target.id)
        assert live is not None
        live.archived_at = dt.datetime.now(dt.UTC)
    await _agent_run(app_session, agent, result={"amount": 3})
    assert await _started(app_session, trigger) == []
    async with app_session(agent.tenant_id) as db:
        live = await db.get(m.Flow, target.id)
        assert live is not None
        live.archived_at = None
    assert await _sweep(app_session, agent.tenant_id) == 0
    assert await _started(app_session, trigger) == []


# ------------------------------------------------------------------ flow runs


async def test_a_finished_flow_run_starts_the_flow_with_its_context(
    app_session: AppSessionFactory,
) -> None:
    _agent, _member, _target, source, trigger = await _setup(app_session, FLOW_RUN_FINISHED)
    run = await _flow_run(
        app_session,
        source,
        kunde="ACME",
        stages={"rate": {"status": "completed", "result": {"amount": 3}}},
        __starter_token_role="admin",
    )
    [started] = await _started(app_session, trigger)
    assert started.trigger_key == f"flow_run:{run.id}:{trigger.id}"
    assert started.context["event"] == {
        "flow_run_id": str(run.id),
        "flow_id": str(source.id),
        "flow_name": source.name,
        "status": "completed",
        "context": {"kunde": "ACME"},
        "stages": {"rate": "completed"},
    }
    assert started.context[TRIGGER_DEPTH_KEY] == 1


async def test_the_status_filter_and_a_cancel(app_session: AppSessionFactory) -> None:
    _agent, _member, _target, source, trigger = await _setup(
        app_session, FLOW_RUN_FINISHED, status="rejected"
    )
    await _flow_run(app_session, source, "completed")
    await _flow_run(app_session, source, "cancelled")
    assert await _started(app_session, trigger) == []
    await _flow_run(app_session, source, "rejected")
    [started] = await _started(app_session, trigger)
    assert started.context["event"]["status"] == "rejected"


async def test_a_cancelled_flow_never_fires(app_session: AppSessionFactory) -> None:
    _agent, _member, _target, source, trigger = await _setup(app_session, FLOW_RUN_FINISHED)
    await _flow_run(app_session, source, "cancelled")
    assert await _sweep(app_session, source.tenant_id) == 0
    assert await _started(app_session, trigger) == []


async def test_the_condition_on_the_final_context(app_session: AppSessionFactory) -> None:
    _agent, _member, _target, source, trigger = await _setup(
        app_session, FLOW_RUN_FINISHED, condition="$.stages.rate.result.amount > 2"
    )
    await _flow_run(
        app_session, source, stages={"rate": {"status": "completed", "result": {"amount": 1}}}
    )
    assert await _started(app_session, trigger) == []
    await _flow_run(
        app_session, source, stages={"rate": {"status": "completed", "result": {"amount": 5}}}
    )
    assert len(await _started(app_session, trigger)) == 1


async def test_the_condition_never_reads_engine_keys(app_session: AppSessionFactory) -> None:
    _agent, _member, _target, source, trigger = await _setup(app_session, FLOW_RUN_FINISHED)
    condition = "$.__starter_token_role == admin"
    assert finished_config_refusal(
        FLOW_RUN_FINISHED,
        {"source_flow_id": str(source.id), "condition": condition},
        flow_id=trigger.flow_id,
    )
    # Stored past the save check: still never read.
    async with app_session(source.tenant_id) as db:
        live = await db.get(m.Trigger, trigger.id)
        assert live is not None
        live.event_config = {**live.event_config, "condition": condition}
    await _flow_run(app_session, source, __starter_token_role="admin")
    assert await _started(app_session, trigger) == []


async def test_the_chain_stops_at_depth_five(app_session: AppSessionFactory) -> None:
    _agent, _member, _target, source, trigger = await _setup(app_session, FLOW_RUN_FINISHED)
    await _flow_run(app_session, source, **{TRIGGER_DEPTH_KEY: MAX_TRIGGER_DEPTH - 1})
    [started] = await _started(app_session, trigger)
    assert started.context[TRIGGER_DEPTH_KEY] == MAX_TRIGGER_DEPTH
    await _flow_run(app_session, source, **{TRIGGER_DEPTH_KEY: MAX_TRIGGER_DEPTH})
    assert len(await _started(app_session, trigger)) == 1
    async with app_session(source.tenant_id) as db:
        live = await db.get(m.Trigger, trigger.id)
        assert live is not None and live.last_skip_reason == TOO_DEEP


async def test_a_flow_never_triggers_itself_even_if_stored(
    app_session: AppSessionFactory,
) -> None:
    agent = await _make_agent(app_session, status="idle")
    async with app_session(agent.tenant_id) as db:
        member = await _reader(db, agent)
        flow = await _flow(db, agent)
        # Written past the save check, as an older row or a direct write might.
        trigger = _trigger_row(agent, member, flow, FLOW_RUN_FINISHED, source_flow_id=str(flow.id))
        db.add(trigger)
    await _flow_run(app_session, flow)
    assert await _sweep(app_session, agent.tenant_id) == 0
    assert await _started(app_session, trigger) == []


async def test_a_lost_flow_hook_is_caught_by_the_sweep_once(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    _agent, _member, _target, source, trigger = await _setup(app_session, FLOW_RUN_FINISHED)
    _lose_hooks(monkeypatch)
    run = await _flow_run(app_session, source)
    assert await _started(app_session, trigger) == []
    assert await _sweep(app_session, source.tenant_id) == 1
    assert await _sweep(app_session, source.tenant_id) == 0
    [started] = await _started(app_session, trigger)
    assert started.trigger_key == f"flow_run:{run.id}:{trigger.id}"


async def test_a_large_flow_context_is_left_out_of_the_payload(
    app_session: AppSessionFactory,
) -> None:
    _agent, _member, _target, source, trigger = await _setup(app_session, FLOW_RUN_FINISHED)
    await _flow_run(app_session, source, blob="y" * 40_000)
    [started] = await _started(app_session, trigger)
    event = started.context["event"]
    assert event["context"] == {} and event["context_truncated"] is True


# ------------------------------------------------------------------ who may read


@pytest.mark.parametrize("event_type", [AGENT_RUN_FINISHED, FLOW_RUN_FINISHED])
async def test_saving_refuses_a_creator_who_cannot_see_the_source_runs(
    app_session: AppSessionFactory, event_type: str
) -> None:
    agent = await _make_agent(app_session, status="idle")
    async with app_session(agent.tenant_id) as db:
        # May start the flow's agents, but read neither the agent's runs nor
        # the flows'.
        member = await _starter(db, agent)
        target = await _flow(db, agent, "Target")
        source = await _flow(db, agent, "Source")
        config = (
            {"source_agent_id": str(agent.id)}
            if event_type == AGENT_RUN_FINISHED
            else {"source_flow_id": str(source.id)}
        )
        with pytest.raises(InvalidTriggerConfig, match="may not see"):
            await add_flow_trigger(db, _trigger_row(agent, member, target, event_type, **config))


async def test_saving_refuses_a_trigger_without_a_creator(app_session: AppSessionFactory) -> None:
    agent = await _make_agent(app_session, status="idle")
    async with app_session(agent.tenant_id) as db:
        member = await _reader(db, agent)
        target = await _flow(db, agent)
        trigger = _trigger_row(
            agent, member, target, AGENT_RUN_FINISHED, source_agent_id=str(agent.id)
        )
        trigger.created_by_member_id = None
        with pytest.raises(InvalidTriggerConfig):
            await add_flow_trigger(db, trigger)


async def _paused_notices(app_session: AppSessionFactory, trigger: m.Trigger) -> int:
    async with app_session(trigger.tenant_id) as db:
        return int(
            await db.scalar(
                select(func.count())
                .select_from(m.MemberNotification)
                .where(
                    m.MemberNotification.kind == TRIGGER_PAUSED_KIND,
                    m.MemberNotification.subject_id == trigger.id,
                )
            )
            or 0
        )


async def test_a_creator_who_lost_run_reach_pauses_the_trigger(
    app_session: AppSessionFactory,
) -> None:
    agent, member, _target, _source, trigger = await _setup(app_session)
    await _demote(app_session, member)
    run = await _agent_run(app_session, agent, result={"amount": 3})
    assert await _started(app_session, trigger) == []
    async with app_session(agent.tenant_id) as db:
        live = await db.get(m.Trigger, trigger.id)
        assert live is not None
        assert live.enabled is False and live.last_skip_reason == SOURCE_NOT_VISIBLE
    notices = await _paused_notices(app_session, trigger)
    assert notices >= 1
    # Given back and switched on again: the sweep does not replay the ending
    # the pause skipped, and nobody is told twice.
    async with app_session(agent.tenant_id) as db:
        live_member = await db.get(m.OrgMember, member.id)
        assert live_member is not None
        live_member.role_id = member.role_id
        live = await db.get(m.Trigger, trigger.id)
        assert live is not None
        live.enabled = True
    assert await _sweep(app_session, agent.tenant_id) == 0
    assert await _started(app_session, trigger) == []
    assert await _paused_notices(app_session, trigger) == notices
    assert run.id is not None


async def test_a_creator_who_lost_flow_view_pauses_the_trigger(
    app_session: AppSessionFactory,
) -> None:
    _agent, member, _target, source, trigger = await _setup(app_session, FLOW_RUN_FINISHED)
    await _demote(app_session, member)
    await _flow_run(app_session, source)
    assert await _started(app_session, trigger) == []
    async with app_session(source.tenant_id) as db:
        live = await db.get(m.Trigger, trigger.id)
        assert live is not None
        assert live.enabled is False and live.last_skip_reason == SOURCE_NOT_VISIBLE


async def test_a_chat_run_with_the_agent_never_fires(app_session: AppSessionFactory) -> None:
    """Another member's private chat with the agent never feeds the flow,
    by the hook nor by the sweep."""
    agent, _member, _target, _source, trigger = await _setup(app_session)
    await _agent_run(
        app_session, agent, source="chat", chat_session_id=str(uuid.uuid4()), output="hi"
    )
    # A run carrying a chat session is a chat turn whatever its source says.
    await _agent_run(app_session, agent, chat_session_id=str(uuid.uuid4()), output="hi")
    assert await _started(app_session, trigger) == []
    assert await _sweep(app_session, agent.tenant_id) == 0
    assert await _started(app_session, trigger) == []


# ------------------------------------------------------------------ a flow's tree


async def _finish(app_session: AppSessionFactory, run: m.AgentRun, **context: Any) -> None:
    """Take a queued run to done through the repository, as the executor does."""
    async with app_session(run.tenant_id) as db:
        live = await db.get(m.AgentRun, run.id)
        assert live is not None
        if context:
            await db.execute(
                update(m.AgentRun)
                .where(m.AgentRun.id == run.id)
                .values(context={**(live.context or {}), **context})
            )
        repo = RunRepository(db)
        for state in (RunState.RUNNING, RunState.DONE):
            await repo.transition(live, state)
            await db.commit()
            await _rebind(db, run.tenant_id)
    await _settle()


async def _stage_run_of(app_session: AppSessionFactory, flow_run: m.FlowRun) -> m.AgentRun:
    async with app_session(flow_run.tenant_id) as db:
        fresh = await db.get(m.FlowRun, flow_run.id)
        assert fresh is not None
        run_id = stage_state(fresh, "rate").get("run_id")
        assert run_id is not None
        stage_run = await db.get(m.AgentRun, uuid.UUID(run_id))
        assert stage_run is not None
        return stage_run


async def _task_of(db: Any, run: m.AgentRun, agent: m.Agent) -> m.Task:
    task = m.Task(
        tenant_id=run.tenant_id,
        department_id=agent.department_id,
        assigned_agent_id=agent.id,
        title="Rate",
    )
    db.add(task)
    await db.flush()
    return task


async def test_review_focus_2_a_delegated_sub_run_of_the_listened_agent_does_not_restart_the_flow(
    app_session: AppSessionFactory,
) -> None:
    """Flow A listens on X and runs Y; Y delegates to X; X's sub-run ends:
    A is not started again, by the hook nor by the sweep."""
    from oc8.agent.control_tools import _create_delegation

    x = await _make_agent(app_session, status="idle")
    y = await _make_agent(app_session, status="idle", tenant_id=x.tenant_id, name="Helper")
    async with app_session(x.tenant_id) as db:
        member = await _reader(db, x)
        target = await _flow(db, y, "Target")
        trigger = _trigger_row(x, member, target, AGENT_RUN_FINISHED, source_agent_id=str(x.id))
        await add_flow_trigger(db, trigger)
    await _agent_run(app_session, x, result={"amount": 1})
    [started] = await _started(app_session, trigger)
    stage_run = await _stage_run_of(app_session, started)
    assert stage_run.agent_id == y.id
    async with app_session(x.tenant_id) as db:
        delegating = await db.get(m.AgentRun, stage_run.id)
        assert delegating is not None
        live_x = await db.get(m.Agent, x.id)
        assert live_x is not None
        sub = await _create_delegation(
            db,
            tenant_id=x.tenant_id,
            task=await _task_of(db, delegating, y),
            executing_run=delegating,
            target=live_x,
            task_text="Look it up",
            mcp_conn=None,
        )
    assert sub.source == "delegation"
    await _finish(app_session, sub, result={"amount": 2})
    assert len(await _started(app_session, trigger)) == 1
    await _sweep(app_session, x.tenant_id)
    assert len(await _started(app_session, trigger)) == 1


async def test_review_focus_2_a_wake_up_within_the_flow_does_not_restart_it(
    app_session: AppSessionFactory,
) -> None:
    """A's stage run of X delegates to Y; Y ends and X is woken; the wake-up
    is a run of X that ends: A is not started again."""
    from oc8.agent.control_tools import _create_delegation
    from oc8.runtime.executor import _maybe_wake_parent

    agent, _member, _target, _source, trigger = await _setup(app_session)
    helper = await _make_agent(app_session, status="idle", tenant_id=agent.tenant_id, name="Helper")
    await _agent_run(app_session, agent, result={"amount": 1})
    [started] = await _started(app_session, trigger)
    stage_run = await _stage_run_of(app_session, started)
    async with app_session(agent.tenant_id) as db:
        delegating = await db.get(m.AgentRun, stage_run.id)
        live_helper = await db.get(m.Agent, helper.id)
        assert delegating is not None and live_helper is not None
        task = await _task_of(db, delegating, agent)
        sub = await _create_delegation(
            db,
            tenant_id=agent.tenant_id,
            task=task,
            executing_run=delegating,
            target=live_helper,
            task_text="Look it up",
            mcp_conn=None,
        )
        # The executor's wake-up, here without the keys handed over: it reads
        # them off the finished sub-run.
        wake_id = await _maybe_wake_parent(
            db,
            repo=RunRepository(db),
            tenant_id=agent.tenant_id,
            parent_task_id=task.id,
            delegation_depth=1,
            finished_agent_id=helper.id,
            sub_task_label="Look it up",
            output="found",
            succeeded=True,
            mcp_conn=None,
            finished_run_id=sub.id,
        )
        assert wake_id is not None
        wake = await db.get(m.AgentRun, wake_id)
        assert wake is not None and wake.agent_id == agent.id
    await _finish(app_session, wake, result={"amount": 3})
    assert len(await _started(app_session, trigger)) == 1
    await _sweep(app_session, agent.tenant_id)
    assert len(await _started(app_session, trigger)) == 1


async def test_an_approval_follow_up_within_the_flow_stays_in_its_tree(
    app_session: AppSessionFactory,
) -> None:
    from oc8.agent.decision_followup import _carried_from_asking_run
    from oc8.collab.flow_context import FLOW_ROOT_KEY

    agent, _member, _target, _source, trigger = await _setup(app_session)
    await _agent_run(app_session, agent, result={"amount": 1})
    [started] = await _started(app_session, trigger)
    stage_run = await _stage_run_of(app_session, started)
    assert stage_run.context[FLOW_ROOT_KEY] == str(started.id)
    async with app_session(agent.tenant_id) as db:
        approval = m.ApprovalRequest(
            tenant_id=agent.tenant_id,
            agent_id=agent.id,
            action_type="choice",
            payload={"run_id": str(stage_run.id)},
        )
        carried = await _carried_from_asking_run(db, approval, "")
    assert carried[FLOW_ROOT_KEY] == str(started.id)
    assert carried[TRIGGER_DEPTH_KEY] == 1


# ------------------------------------------------------------------ the sweep's cursor


async def test_an_ending_that_commits_late_is_not_passed_by_the_cursor(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Run A ends first but commits late; run B ends and commits after it.
    The sweep in between must not move past A: once A commits, both start."""
    agent, _member, _target, _source, trigger = await _setup(app_session)
    _lose_hooks(monkeypatch)
    async with app_session(agent.tenant_id) as late:
        repo = RunRepository(late)
        run_a = await repo.create(
            tenant_id=agent.tenant_id, agent_id=agent.id, context={"output": "a"}
        )
        await late.commit()
        await _rebind(late, agent.tenant_id)
        await repo.transition(run_a, RunState.RUNNING)
        await late.commit()
        await _rebind(late, agent.tenant_id)
        await repo.transition(run_a, RunState.DONE)
        await late.flush()
        # A is written, not committed. B ends and commits.
        run_b = await _agent_run(app_session, agent, output="b")
        assert await _sweep(app_session, agent.tenant_id) == 0
        assert await _started(app_session, trigger) == []
    # A commits as its session closes.
    assert await _sweep(app_session, agent.tenant_id) == 2
    keys = {r.trigger_key for r in await _started(app_session, trigger)}
    assert keys == {f"agent_run:{run_a.id}:{trigger.id}", f"agent_run:{run_b.id}:{trigger.id}"}


async def test_the_sweep_resumes_however_long_housekeeping_was_down(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    agent, _member, _target, _source, _trigger = await _setup(app_session)
    _lose_hooks(monkeypatch)
    await _agent_run(app_session, agent, output="a")
    hours_later = dt.datetime.now(dt.UTC) + dt.timedelta(hours=3)
    assert await _sweep(app_session, agent.tenant_id, now=hours_later) == 1


async def test_the_sweep_takes_a_bounded_share_each_tick(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    agent, _member, _target, _source, _trigger = await _setup(app_session)
    _lose_hooks(monkeypatch)
    monkeypatch.setattr(flow_finished, "SWEEP_TRIGGER_LIMIT", 2)
    for n in range(3):
        await _agent_run(app_session, agent, output=str(n))
    # The flood cap (5 open runs) is not reached by 3 runs.
    assert await _sweep(app_session, agent.tenant_id) == 2
    assert await _sweep(app_session, agent.tenant_id) == 1
    assert await _sweep(app_session, agent.tenant_id) == 0


async def test_a_later_write_to_a_finished_flow_run_does_not_bring_it_back(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A flow run that ended before the trigger existed, written to again
    afterwards (its `updated_at` moves on), is not news."""
    _agent, _member, _target, source, trigger = await _setup(app_session, FLOW_RUN_FINISHED)
    _lose_hooks(monkeypatch)
    run = await _flow_run(app_session, source)
    async with app_session(source.tenant_id) as db:
        live = await db.get(m.FlowRun, run.id)
        assert live is not None and live.finished_at is not None
        finished_at = live.finished_at
        # Ended a day before the trigger was made; touched again just now.
        live.finished_at = finished_at - dt.timedelta(days=1)
        live.context = {**live.context, "note": "seen"}
    async with app_session(source.tenant_id) as db:
        live = await db.get(m.FlowRun, run.id)
        assert live is not None and live.updated_at > live.finished_at + dt.timedelta(hours=1)
    assert await _sweep(app_session, source.tenant_id) == 0
    assert await _started(app_session, trigger) == []


async def test_a_flow_run_records_when_it_finished_once(app_session: AppSessionFactory) -> None:
    _agent, _member, _target, source, _trigger = await _setup(app_session, FLOW_RUN_FINISHED)
    run = await _flow_run(app_session, source)
    async with app_session(source.tenant_id) as db:
        live = await db.get(m.FlowRun, run.id)
        assert live is not None and live.finished_at is not None
        first = live.finished_at
        await end_run(db, live, "completed")
    async with app_session(source.tenant_id) as db:
        live = await db.get(m.FlowRun, run.id)
        assert live is not None and live.finished_at == first


async def test_switching_a_finished_trigger_on_again_does_not_catch_up(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    from oc8.triggers.service import update_trigger

    agent, _member, _target, _source, trigger = await _setup(app_session)
    async with app_session(agent.tenant_id) as db:
        live = await db.get(m.Trigger, trigger.id)
        assert live is not None
        live.enabled = False
    _lose_hooks(monkeypatch)
    await _agent_run(app_session, agent, output="while off")
    async with app_session(agent.tenant_id) as db:
        live = await db.get(m.Trigger, trigger.id)
        assert live is not None
        await update_trigger(db, live, enabled=True)
    assert await _sweep(app_session, agent.tenant_id) == 0
    assert await _started(app_session, trigger) == []


@pytest.mark.parametrize("event_type", [AGENT_RUN_FINISHED, FLOW_RUN_FINISHED])
async def test_the_listener_lookup_matches_the_partial_index(
    app_session: AppSessionFactory, event_type: str
) -> None:
    """The lookup writes the index's key and predicate inline (a bound key
    or type would never match a partial expression index), and they are the
    ones migration 0180 indexed. (On a test-sized table the planner may
    still prefer the tenant index; matching is what makes it usable.)"""
    from sqlalchemy.dialects import postgresql

    from oc8.collab.flow_finished import _listening

    key, index = (
        ("source_agent_id", "ix_trigger_core_source_agent")
        if event_type == AGENT_RUN_FINISHED
        else ("source_flow_id", "ix_trigger_core_source_flow")
    )
    compiled = _listening(event_type, uuid.uuid4()).compile(dialect=postgresql.dialect())
    inline = {b.value for b in compiled.binds.values() if b.literal_execute}
    assert {"core", event_type, key} <= inline
    agent = await _make_agent(app_session, status="idle")
    async with app_session(agent.tenant_id) as db:
        indexdef = await db.scalar(
            text("SELECT indexdef FROM pg_indexes WHERE indexname = :n"), {"n": index}
        )
    assert indexdef is not None
    assert f"(event_config ->> '{key}'::text)" in indexdef
    assert f"(event_source = 'core'::text) AND (event_type = '{event_type}'::text)" in indexdef


async def test_a_failing_lookup_never_fails_the_ending(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    agent, _member, _target, _source, trigger = await _setup(app_session)

    async def broken(*_a: Any, **_k: Any) -> bool:
        raise RuntimeError("lookup broke")

    monkeypatch.setattr(flow_finished, "listened", broken)
    run = await _agent_run(app_session, agent, output="done")
    async with app_session(agent.tenant_id) as db:
        live = await db.get(m.AgentRun, run.id)
        assert live is not None and live.state == RunState.DONE.value
    assert await _started(app_session, trigger) == []
    monkeypatch.undo()
    assert await _sweep(app_session, agent.tenant_id) == 1

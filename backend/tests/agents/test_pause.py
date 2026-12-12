"""A real pause: a paused agent is started by nothing automatic -- no schedule,
webhook, event, Copilot follow-up, batch or flow stage -- and stays paused
through a person's own run of it. Resume lifts a person's pause only."""

from __future__ import annotations

import asyncio
import datetime as dt
import uuid
from typing import Any

import pytest
from asgi_lifespan import LifespanManager
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select, update

from oc8 import models as m
from oc8.agent.assistant import get_or_create_assistant
from oc8.agent.control_tools import _delegate
from oc8.agents.pause import AGENT_PAUSED, apply_lifecycle
from oc8.auth import get_identity_provider
from oc8.batches.driver import BatchUnavailable, start
from oc8.collab.flow_agent_stage import _agent_refusal
from oc8.collab.intake import route_to_team_lead
from oc8.copilot.capabilities import apply_operation
from oc8.copilot.followups import fire_followup
from oc8.events.types import InboundEvent
from oc8.main import create_app
from oc8.metering import set_budget, trigger_budget_hard_stop
from oc8.metering.usage import record_usage
from oc8.modelrouter import ToolCall
from oc8.runtime.executor import execute_run
from oc8.runtime.states import RunState
from oc8.triggers.handler import handle_inbound_event
from oc8.triggers.scheduler import run_scheduler_tick
from oc8.triggers.service import create_trigger
from tests.api.test_webhooks_endpoint import _webhook_trigger
from tests.batches.test_driver import _setup as _batch_setup
from tests.collab.test_handoff_intake import _department as _handoff_department
from tests.collab.test_handoff_intake import _handoff
from tests.conftest import AppSessionFactory
from tests.copilot.test_followups import _world as _followup_world
from tests.runtime.test_turn_locks import _message, _office_with_queued_runs, _ThinkingRuntime

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("redis_url")]


def _headers(tenant: uuid.UUID) -> dict[str, str]:
    token = get_identity_provider().mint(tenant_id=tenant, subject="op", role="org_admin")
    return {"Authorization": f"Bearer {token}"}


async def _org_agent(app_session: AppSessionFactory, **values: Any) -> tuple[uuid.UUID, uuid.UUID]:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        db.add(m.Organization(id=tenant, slug=f"t-{tenant.hex[:10]}", name="T"))
        dept = m.Department(tenant_id=tenant, name="Ops", frame={})
        db.add(dept)
        await db.flush()
        agent = m.Agent(
            tenant_id=tenant, department_id=dept.id, name="Rep", status="idle", **values
        )
        db.add(agent)
        await db.flush()
        return tenant, agent.id


async def _agent(app_session: AppSessionFactory, tenant: uuid.UUID, agent_id: uuid.UUID) -> m.Agent:
    async with app_session(tenant) as db:
        agent = await db.get(m.Agent, agent_id)
        assert agent is not None
        return agent


async def _lifecycle(tenant: uuid.UUID, agent_id: uuid.UUID, action: str) -> Any:
    app = create_app()
    async with LifespanManager(app):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
            return await c.post(
                f"/api/v1/agents/{agent_id}/lifecycle",
                json={"action": action},
                headers=_headers(tenant),
            )


async def _pause(app_session: AppSessionFactory, tenant: uuid.UUID, agent_id: uuid.UUID) -> None:
    async with app_session(tenant) as db:
        agent = await db.get(m.Agent, agent_id)
        assert agent is not None
        apply_lifecycle(agent, "pause")
        await db.flush()


async def _runs(app_session: AppSessionFactory, tenant: uuid.UUID) -> list[m.AgentRun]:
    async with app_session(tenant) as db:
        return list((await db.execute(select(m.AgentRun))).scalars().all())


# ------------------------------------------------------------- pause / resume


async def test_pause_records_a_manual_pause_and_resume_lifts_it(
    app_session: AppSessionFactory,
) -> None:
    tenant, agent_id = await _org_agent(app_session)
    r = await _lifecycle(tenant, agent_id, "pause")
    assert r.status_code == 200, r.text
    # The agent page's Pausieren/Fortsetzen reads these, not the display status.
    assert (r.json()["paused"], r.json()["pauseReason"]) == (True, "manual")
    agent = await _agent(app_session, tenant, agent_id)
    assert (agent.status, agent.pause_reason) == ("paused", "manual")
    assert agent.paused_at is not None

    r = await _lifecycle(tenant, agent_id, "start")
    assert r.status_code == 200, r.text
    assert (r.json()["paused"], r.json()["pauseReason"]) == (False, None)
    agent = await _agent(app_session, tenant, agent_id)
    assert (agent.status, agent.pause_reason, agent.paused_at) == ("idle", None, None)

    async with app_session(tenant) as db:
        events = (
            (
                await db.execute(
                    select(m.AuditEvent)
                    .where(m.AuditEvent.action.in_(("agent.pause", "agent.start")))
                    .order_by(m.AuditEvent.seq)
                )
            )
            .scalars()
            .all()
        )
    assert [(e.action, e.resource["pause_reason"]) for e in events] == [
        ("agent.pause", "manual"),
        ("agent.start", None),
    ]


async def test_stop_pauses_like_pause(app_session: AppSessionFactory) -> None:
    tenant, agent_id = await _org_agent(app_session)
    r = await _lifecycle(tenant, agent_id, "stop")
    assert r.status_code == 200, r.text
    agent = await _agent(app_session, tenant, agent_id)
    assert (agent.status, agent.pause_reason) == ("stopped", "manual")


async def test_resume_leaves_a_budget_pause_alone(app_session: AppSessionFactory) -> None:
    tenant, agent_id = await _org_agent(
        app_session, pause_reason="budget", paused_at=dt.datetime.now(tz=dt.UTC)
    )
    async with app_session(tenant) as db:
        await db.execute(update(m.Agent).where(m.Agent.id == agent_id).values(status="paused"))

    r = await _lifecycle(tenant, agent_id, "start")
    assert r.status_code == 409, r.text
    assert r.json()["detail"]["error"] == "budget_paused"
    agent = await _agent(app_session, tenant, agent_id)
    assert (agent.status, agent.pause_reason) == ("paused", "budget")

    # The agent page tells a budget pause apart from a person's.
    app = create_app()
    async with LifespanManager(app):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
            detail = await c.get(f"/api/v1/agents/{agent_id}", headers=_headers(tenant))
    assert detail.status_code == 200, detail.text
    assert (detail.json()["paused"], detail.json()["pauseReason"]) == (True, "budget")


async def test_a_persons_pause_takes_a_budget_pause_over(app_session: AppSessionFactory) -> None:
    """A person's pause always wins: pausing a budget-paused agent makes the
    pause theirs, and their resume frees it (its next run re-checks the budget)."""
    tenant, agent_id = await _org_agent(
        app_session, pause_reason="budget", paused_at=dt.datetime.now(tz=dt.UTC)
    )
    async with app_session(tenant) as db:
        await db.execute(update(m.Agent).where(m.Agent.id == agent_id).values(status="paused"))

    r = await _lifecycle(tenant, agent_id, "pause")
    assert r.status_code == 200, r.text
    agent = await _agent(app_session, tenant, agent_id)
    assert (agent.status, agent.pause_reason) == ("paused", "manual")

    r = await _lifecycle(tenant, agent_id, "start")
    assert r.status_code == 200, r.text
    agent = await _agent(app_session, tenant, agent_id)
    assert (agent.status, agent.pause_reason) == ("idle", None)


async def test_the_budget_never_overwrites_or_lifts_a_persons_pause(
    app_session: AppSessionFactory,
) -> None:
    tenant, agent_id = await _org_agent(app_session)
    async with app_session(tenant) as db:
        dept_id = (await db.get(m.Agent, agent_id)).department_id  # type: ignore[union-attr]
        await set_budget(
            db, tenant_id=tenant, department_id=dept_id, soft_limit_tokens=None,
            hard_limit_tokens=100,
        )  # fmt: skip
        await record_usage(
            db, tenant_id=tenant, department_id=dept_id, agent_id=agent_id,
            request_id=uuid.uuid4(), provider="p", model="m", tokens_in=200, tokens_out=0,
        )  # fmt: skip
    await _pause(app_session, tenant, agent_id)

    # A person's own run of the paused agent breaches the budget.
    async with app_session(tenant) as db:
        agent = await db.get(m.Agent, agent_id)
        assert agent is not None
        await trigger_budget_hard_stop(db, tenant_id=tenant, breaching_agent=agent)
    agent = await _agent(app_session, tenant, agent_id)
    assert (agent.status, agent.pause_reason) == ("paused", "manual")

    # Raising the budget resumes budget pauses only.
    async with app_session(tenant) as db:
        await set_budget(
            db, tenant_id=tenant, department_id=agent.department_id, soft_limit_tokens=None,
            hard_limit_tokens=None,
        )  # fmt: skip
    agent = await _agent(app_session, tenant, agent_id)
    assert (agent.status, agent.pause_reason) == ("paused", "manual")


async def test_the_copilots_lifecycle_change_is_audited_like_the_routes(
    app_session: AppSessionFactory,
) -> None:
    tenant, agent_id = await _org_agent(app_session)
    async with app_session(tenant) as db:
        await apply_operation(
            db,
            tenant_id=tenant,
            data={"type": "agent.lifecycle.set", "agentId": str(agent_id), "action": "pause"},
        )
    agent = await _agent(app_session, tenant, agent_id)
    assert (agent.status, agent.pause_reason) == ("paused", "manual")
    async with app_session(tenant) as db:
        (event,) = (
            (await db.execute(select(m.AuditEvent).where(m.AuditEvent.action == "agent.pause")))
            .scalars()
            .all()
        )
    assert event.category == "copilot"
    assert event.resource["pause_reason"] == "manual"


# ----------------------------------------------------------------- schedules


async def test_a_due_schedule_of_a_paused_agent_is_skipped_and_not_caught_up(
    app_session: AppSessionFactory,
) -> None:
    tenant, agent_id = await _org_agent(app_session)
    async with app_session(tenant) as db:
        trigger = await create_trigger(
            db,
            tenant_id=tenant,
            agent_id=agent_id,
            kind="cron",
            task_text="daily",
            cron_expression="0 9 * * *",
        )
        trigger.next_run_at = dt.datetime.now(tz=dt.UTC) - dt.timedelta(seconds=1)
        trigger_id = trigger.id
    await _pause(app_session, tenant, agent_id)

    await run_scheduler_tick()

    assert await _runs(app_session, tenant) == []
    async with app_session(tenant) as db:
        t = await db.get(m.Trigger, trigger_id)
        assert t is not None
        assert t.last_skip_reason == AGENT_PAUSED
        assert t.next_run_at is not None and t.next_run_at > dt.datetime.now(tz=dt.UTC)
        assert t.last_run_at is None
        assert t.enabled is True
        agent = await db.get(m.Agent, agent_id)
        assert agent is not None
        apply_lifecycle(agent, "start")

    # Resumed: nothing is caught up; the schedule fires at its next time.
    await run_scheduler_tick()
    assert await _runs(app_session, tenant) == []

    async with app_session(tenant) as db:
        await db.execute(
            update(m.Trigger)
            .where(m.Trigger.id == trigger_id)
            .values(next_run_at=dt.datetime.now(tz=dt.UTC) - dt.timedelta(seconds=1))
        )
    await run_scheduler_tick()
    assert len(await _runs(app_session, tenant)) == 1
    async with app_session(tenant) as db:
        t = await db.get(m.Trigger, trigger_id)
        assert t is not None and t.last_skip_reason is None


# ------------------------------------------------------------ webhook, events


async def test_a_webhook_to_a_paused_agent_starts_nothing(app_session: AppSessionFactory) -> None:
    tenant = uuid.uuid4()
    agent_id, token, _ = await _webhook_trigger(app_session, tenant)
    await _pause(app_session, tenant, agent_id)

    app = create_app()
    async with LifespanManager(app):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
            r = await c.post(f"/api/v1/webhooks/{token}", json={"x": 1})
    assert r.status_code == 202, r.text
    assert r.json() == {"status": "skipped", "reason": AGENT_PAUSED}
    assert await _runs(app_session, tenant) == []
    async with app_session(tenant) as db:
        (t,) = (await db.execute(select(m.Trigger))).scalars().all()
        assert t.enabled is True and t.last_skip_reason == AGENT_PAUSED


async def test_a_pushed_event_for_a_paused_agent_starts_nothing(
    app_session: AppSessionFactory,
) -> None:
    tenant, agent_id = await _org_agent(app_session)
    async with app_session(tenant) as db:
        trigger = await create_trigger(
            db,
            tenant_id=tenant,
            agent_id=agent_id,
            kind="event",
            task_text="on push",
            event_source="github",
            event_type="push",
        )
        trigger_id = trigger.id
    await _pause(app_session, tenant, agent_id)

    await handle_inbound_event(InboundEvent(source="github", type="push", payload={}))

    assert await _runs(app_session, tenant) == []
    async with app_session(tenant) as db:
        t = await db.get(m.Trigger, trigger_id)
        assert t is not None and t.last_skip_reason == AGENT_PAUSED


async def test_a_polled_trigger_of_a_paused_agent_is_not_polled(
    app_session: AppSessionFactory,
) -> None:
    """Nothing is read while paused, and the position is dropped: once
    resumed, the trigger starts from a fresh baseline -- what happened while
    paused is not news."""
    from oc8.events.sources import _poll_trigger

    tenant, agent_id = await _org_agent(app_session)
    async with app_session(tenant) as db:
        trigger = m.Trigger(
            tenant_id=tenant,
            agent_id=agent_id,
            kind="event",
            task_text="on new lead",
            event_source="crm",
            event_type="lead.created",
            enabled=True,
        )
        db.add(trigger)
        await db.flush()
        db.add(
            m.EventSourceCursor(
                tenant_id=tenant, trigger_id=trigger.id, failures=0, cursor={"since": "x"}
            )
        )
        trigger_id = trigger.id
    await _pause(app_session, tenant, agent_id)

    assert await _poll_trigger(tenant, trigger_id, 60.0) == 0

    async with app_session(tenant) as db:
        t = await db.get(m.Trigger, trigger_id)
        assert t is not None and t.last_skip_reason == AGENT_PAUSED
        row = (
            await db.execute(
                select(m.EventSourceCursor).where(m.EventSourceCursor.trigger_id == trigger_id)
            )
        ).scalar_one()
        assert row.cursor is None
        assert row.next_poll_at is not None and row.next_poll_at > dt.datetime.now(tz=dt.UTC)


# ---------------------------------------------------------------- follow-ups


async def test_a_copilot_followup_of_a_paused_agent_is_skipped(
    app_session: AppSessionFactory,
) -> None:
    """A one-shot follow-up is spent, like a schedule's fire: it does not
    fire straight after the resume."""
    tenant, _member_id, _session_id, _r_id, t_id = await _followup_world(app_session)
    async with app_session(tenant) as db:
        assistant = await get_or_create_assistant(db, tenant_id=tenant)
        apply_lifecycle(assistant, "pause")
        await db.flush()
        trigger = await db.get(m.Trigger, t_id)
        assert trigger is not None and trigger.kind == "once"
        assert await fire_followup(db, trigger, tenant_id=tenant) == AGENT_PAUSED
    assert await _runs(app_session, tenant) == []
    async with app_session(tenant) as db:
        t = await db.get(m.Trigger, t_id)
        assert t is not None and t.last_skip_reason == AGENT_PAUSED
        assert t.enabled is False


# ------------------------------------------------------ delegation, handoffs


async def test_a_delegation_to_a_paused_agent_is_refused(app_session: AppSessionFactory) -> None:
    tenant, worker_id = await _org_agent(app_session)
    await _pause(app_session, tenant, worker_id)
    async with app_session(tenant) as db:
        worker = await db.get(m.Agent, worker_id)
        assert worker is not None
        lead = m.Agent(tenant_id=tenant, department_id=worker.department_id, name="Lead")
        db.add(lead)
        await db.flush()
        task = m.Task(tenant_id=tenant, department_id=lead.department_id, title="t")
        db.add(task)
        await db.flush()
        out, sub_id = await _delegate(
            db, tenant_id=tenant, agent=lead, task=task, mcp_conn=None, run_id=None,
            tc=ToolCall(
                id="d", name="delegate_task",
                arguments={"agent_id": str(worker_id), "task_text": "job"},
            ),
        )  # fmt: skip
    assert (out, sub_id) == ("ERROR: The agent 'Rep' is paused.", None)
    assert await _runs(app_session, tenant) == []


async def test_a_handoff_to_a_paused_lead_waits_in_the_backlog(
    app_session: AppSessionFactory,
) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        dept, lead = await _handoff_department(db, tenant, with_lead=True)
        assert lead is not None
        apply_lifecycle(lead, "pause")
        handoff = await _handoff(db, tenant, dept, {"kunde": "Acme"})
        task_id = await route_to_team_lead(db, handoff, tenant_id=tenant)
        assert task_id is not None
    async with app_session(tenant) as db:
        task = await db.get(m.Task, task_id)
        assert task is not None and task.state == "backlog"
        lines = (
            (await db.execute(select(m.ActivityEvent).where(m.ActivityEvent.agent_id == lead.id)))
            .scalars()
            .all()
        )
        assert [line.message for line in lines] == [
            "Sina: Handoff: sales.deal.won waits in the backlog -- the agent is paused"
        ]
    assert await _runs(app_session, tenant) == []


async def test_resuming_a_paused_lead_starts_its_parked_handoff_once(
    app_session: AppSessionFactory, redis_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from oc8.agents.pause import set_lifecycle
    from oc8.runtime.queue import RunQueue

    queue = RunQueue(redis_url, key=f"test:{uuid.uuid4()}")
    monkeypatch.setattr("oc8.runtime.intake.get_run_queue", lambda: queue)
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        dept, lead = await _handoff_department(db, tenant, with_lead=True)
        assert lead is not None
        lead_id = lead.id
        apply_lifecycle(lead, "pause")
        handoff = await _handoff(db, tenant, dept, {"kunde": "Acme"})
        task_id = await route_to_team_lead(db, handoff, tenant_id=tenant)
        handoff_id = handoff.id
    for _ in range(2):  # resuming twice starts it once
        async with app_session(tenant) as db:
            lead = await db.get(m.Agent, lead_id)
            assert lead is not None
            await set_lifecycle(
                db, lead, "start", tenant_id=tenant, actor_id=None, category="admin"
            )
    runs = await _runs(app_session, tenant)
    assert [(r.source, r.idempotency_key, r.task_id) for r in runs] == [
        ("handoff", f"handoff:{handoff_id}", task_id)
    ]
    assert "Acme" in runs[0].context["task"]
    async with app_session(tenant) as db:
        task = await db.get(m.Task, task_id)
        assert task is not None and task.state == "in_progress"
        assert "parked_for_paused_lead" not in task.payload, "started: no longer parked"
    message = await queue.dequeue(timeout=5)
    assert message is not None and message["run_id"] == str(runs[0].id)
    assert await queue.dequeue(timeout=0.5) is None
    await queue.close()


# ------------------------------------------------------------- batch, flows


async def test_a_batch_of_a_paused_agent_is_refused(app_session: AppSessionFactory) -> None:
    agent, _member_id, batch_id = await _batch_setup(app_session, 2)
    await _pause(app_session, agent.tenant_id, agent.id)
    async with app_session(agent.tenant_id) as db:
        batch = await db.get(m.AgentBatch, batch_id)
        live = await db.get(m.Agent, agent.id)
        assert batch is not None and live is not None
        with pytest.raises(BatchUnavailable) as refused:
            await start(db, batch=batch, agent=live)
        assert refused.value.reason == "paused"
        await db.rollback()
    assert await _runs(app_session, agent.tenant_id) == []


async def test_a_flow_stage_of_a_paused_agent_is_refused(app_session: AppSessionFactory) -> None:
    tenant, agent_id = await _org_agent(app_session)
    await _pause(app_session, tenant, agent_id)
    async with app_session(tenant) as db:
        agent = await db.get(m.Agent, agent_id)
        assert await _agent_refusal(db, agent, agent_id) == "The agent 'Rep' is paused"


# ------------------------------------------------------------- a person's run


async def test_a_persons_run_of_a_paused_agent_runs_and_it_stays_paused(
    app_session: AppSessionFactory,
) -> None:
    tenant = uuid.uuid4()
    agent_id, (run_id,) = await _office_with_queued_runs(app_session, tenant, 1)
    await _pause(app_session, tenant, agent_id)

    runtime = _ThinkingRuntime()
    runtime.release.set()
    await asyncio.wait_for(execute_run(_message(run_id, tenant), runtime=runtime), timeout=30)

    async with app_session(tenant) as db:
        run = await db.get(m.AgentRun, run_id)
        assert run is not None and run.state == RunState.DONE.value
    agent = await _agent(app_session, tenant, agent_id)
    assert (agent.status, agent.pause_reason) == ("paused", "manual")


# ----------------------------------------------- runs queued before the pause


async def _queued_run_of_paused_agent(
    app_session: AppSessionFactory, source: str, **context: Any
) -> tuple[uuid.UUID, uuid.UUID, uuid.UUID]:
    """A run queued (with `source`) while the agent was still free, then the pause."""
    tenant = uuid.uuid4()
    agent_id, (run_id,) = await _office_with_queued_runs(app_session, tenant, 1)
    async with app_session(tenant) as db:
        run = await db.get(m.AgentRun, run_id)
        assert run is not None
        run.source = source
        run.context = {**run.context, **context}
        await db.flush()
    await _pause(app_session, tenant, agent_id)
    return tenant, agent_id, run_id


class _NeverRuntime:
    async def execute(self, db: Any, **kw: Any) -> Any:
        raise AssertionError("a queued automatic run of a paused agent must not start")


@pytest.mark.parametrize("source", ["webhook", "cron", "event", "delegation", "handoff", "flow"])
async def test_a_queued_automatic_run_of_a_paused_agent_ends_agent_paused(
    app_session: AppSessionFactory, source: str
) -> None:
    tenant, agent_id, run_id = await _queued_run_of_paused_agent(app_session, source)
    await asyncio.wait_for(
        execute_run(_message(run_id, tenant), runtime=_NeverRuntime()),  # type: ignore[arg-type]
        timeout=30,
    )
    async with app_session(tenant) as db:
        run = await db.get(m.AgentRun, run_id)
        assert run is not None
        assert run.state == RunState.INTERRUPTED.value
        assert run.context["cancellation_kind"] == AGENT_PAUSED
        paused_events = select(m.AuditEvent).where(m.AuditEvent.action == "run.agent_paused")
        events = (await db.execute(paused_events)).scalars().all()
        assert [e.resource["run_id"] for e in events] == [str(run_id)]
    agent = await _agent(app_session, tenant, agent_id)
    assert (agent.status, agent.pause_reason) == ("paused", "manual")


async def test_a_queued_copilot_followup_of_a_paused_agent_ends_agent_paused(
    app_session: AppSessionFactory,
) -> None:
    tenant, _agent_id, run_id = await _queued_run_of_paused_agent(
        app_session, "chat", followup={"trigger_id": str(uuid.uuid4())}
    )
    await asyncio.wait_for(
        execute_run(_message(run_id, tenant), runtime=_NeverRuntime()),  # type: ignore[arg-type]
        timeout=30,
    )
    async with app_session(tenant) as db:
        run = await db.get(m.AgentRun, run_id)
        assert run is not None and run.context["cancellation_kind"] == AGENT_PAUSED


@pytest.mark.parametrize("source", ["manual", "chat", "decision"])
async def test_a_queued_persons_run_of_a_paused_agent_still_runs(
    app_session: AppSessionFactory, source: str
) -> None:
    tenant, agent_id, run_id = await _queued_run_of_paused_agent(app_session, source)
    runtime = _ThinkingRuntime()
    runtime.release.set()
    await asyncio.wait_for(execute_run(_message(run_id, tenant), runtime=runtime), timeout=30)
    async with app_session(tenant) as db:
        run = await db.get(m.AgentRun, run_id)
        assert run is not None and run.state == RunState.DONE.value
    agent = await _agent(app_session, tenant, agent_id)
    assert (agent.status, agent.pause_reason) == ("paused", "manual")


async def test_a_resumed_webhook_run_of_a_paused_agent_still_runs(
    app_session: AppSessionFactory,
) -> None:
    """A run that already started and parked (an approval, a question) is
    re-queued by a person's answer: that is not an automatic start."""
    tenant, _agent_id, run_id = await _queued_run_of_paused_agent(app_session, "webhook")
    async with app_session(tenant) as db:
        now = dt.datetime.now(dt.UTC)
        db.add_all(
            [
                m.RunStateTransition(
                    tenant_id=tenant, run_id=run_id, from_state="queued", to_state="running", at=now
                ),
                m.RunStateTransition(
                    tenant_id=tenant,
                    run_id=run_id,
                    from_state="waiting_for_approval",
                    to_state="queued",
                    at=now,
                ),
            ]
        )
        await db.flush()
    runtime = _ThinkingRuntime()
    runtime.release.set()
    await asyncio.wait_for(execute_run(_message(run_id, tenant), runtime=runtime), timeout=30)
    async with app_session(tenant) as db:
        run = await db.get(m.AgentRun, run_id)
        assert run is not None and run.state == RunState.DONE.value


async def test_the_budgets_resume_starts_a_handoff_parked_on_its_lead(
    app_session: AppSessionFactory, redis_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from oc8.metering.budget import resume_budget_scope
    from oc8.runtime.queue import RunQueue

    queue = RunQueue(redis_url, key=f"test:{uuid.uuid4()}")
    monkeypatch.setattr("oc8.runtime.intake.get_run_queue", lambda: queue)
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        dept, lead = await _handoff_department(db, tenant, with_lead=True)
        assert lead is not None
        lead.status, lead.pause_reason = "paused", "budget"
        handoff = await _handoff(db, tenant, dept, {"kunde": "Acme"})
        task_id = await route_to_team_lead(db, handoff, tenant_id=tenant)
    assert await _runs(app_session, tenant) == []
    async with app_session(tenant) as db:
        assert await resume_budget_scope(db, tenant_id=tenant, department_id=None) == 1
    runs = await _runs(app_session, tenant)
    assert [(r.source, r.task_id) for r in runs] == [("handoff", task_id)]
    await queue.close()


async def _parked_handoff(
    app_session: AppSessionFactory, tenant: uuid.UUID
) -> tuple[uuid.UUID, uuid.UUID, uuid.UUID]:
    """A handoff routed to a paused lead: (department, lead, task)."""
    async with app_session(tenant) as db:
        dept, lead = await _handoff_department(db, tenant, with_lead=True)
        assert lead is not None
        apply_lifecycle(lead, "pause")
        handoff = await _handoff(db, tenant, dept, {"kunde": "Acme"})
        task_id = await route_to_team_lead(db, handoff, tenant_id=tenant)
        assert task_id is not None
        return dept.id, lead.id, task_id


async def _resume(app_session: AppSessionFactory, tenant: uuid.UUID, agent_id: uuid.UUID) -> None:
    from oc8.agents.pause import set_lifecycle

    async with app_session(tenant) as db:
        agent = await db.get(m.Agent, agent_id)
        assert agent is not None
        await set_lifecycle(db, agent, "start", tenant_id=tenant, actor_id=None, category="admin")


async def test_resume_leaves_a_backlog_handoff_task_the_pause_did_not_park(
    app_session: AppSessionFactory, redis_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A person put the lead's handoff task back in the backlog on purpose:
    the resume does not start it."""
    monkeypatch.setattr("oc8.runtime.intake.get_run_queue", lambda: _NoQueue())
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        dept, lead = await _handoff_department(db, tenant, with_lead=True)
        assert lead is not None
        lead_id = lead.id
        handoff = await _handoff(db, tenant, dept, {"kunde": "Acme"})
        task = m.Task(
            tenant_id=tenant, department_id=dept.id, assigned_agent_id=lead.id,
            title="Handoff: sales.deal.won", state="backlog",
        )  # fmt: skip
        db.add(task)
        await db.flush()
        handoff.target_task_id = task.id
        apply_lifecycle(lead, "pause")
    await _resume(app_session, tenant, lead_id)
    assert await _runs(app_session, tenant) == []


async def test_resume_does_not_start_a_parked_handoff_of_an_agent_no_longer_lead(
    app_session: AppSessionFactory, redis_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("oc8.runtime.intake.get_run_queue", lambda: _NoQueue())
    tenant = uuid.uuid4()
    dept_id, lead_id, _task_id = await _parked_handoff(app_session, tenant)
    async with app_session(tenant) as db:
        dept = await db.get(m.Department, dept_id)
        assert dept is not None
        dept.team_lead_agent_id = None
    await _resume(app_session, tenant, lead_id)
    assert await _runs(app_session, tenant) == []


async def test_starting_an_agent_that_was_not_paused_starts_no_parked_handoff(
    app_session: AppSessionFactory, redis_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Only a resume from a pause picks parked work up."""
    monkeypatch.setattr("oc8.runtime.intake.get_run_queue", lambda: _NoQueue())
    tenant = uuid.uuid4()
    _dept_id, lead_id, _task_id = await _parked_handoff(app_session, tenant)
    async with app_session(tenant) as db:
        lead = await db.get(m.Agent, lead_id)
        assert lead is not None
        lead.status, lead.pause_reason, lead.paused_at = "idle", None, None
    await _resume(app_session, tenant, lead_id)
    assert await _runs(app_session, tenant) == []


class _NoQueue:
    async def enqueue(self, *, run_id: uuid.UUID, tenant_id: uuid.UUID) -> None:
        raise AssertionError("nothing may be published")


class _RecordingQueue:
    def __init__(self) -> None:
        self.enqueued: list[uuid.UUID] = []

    async def enqueue(self, *, run_id: uuid.UUID, tenant_id: uuid.UUID) -> None:
        self.enqueued.append(run_id)


async def test_a_handoff_run_a_pause_ended_is_parked_and_started_again_on_resume(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Routed while the lead was free, paused before its run started: the run
    ends `agent_paused`, the task goes back to the backlog parked, and the
    resume starts exactly one new run on it -- the first key is spent."""
    queue = _RecordingQueue()
    monkeypatch.setattr("oc8.runtime.intake.get_run_queue", lambda: queue)
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        db.add(m.Organization(id=tenant, slug=f"t-{tenant.hex[:10]}", name="T"))
        dept, lead = await _handoff_department(db, tenant, with_lead=True)
        assert lead is not None
        lead_id = lead.id
        handoff = await _handoff(db, tenant, dept, {"kunde": "Acme"})
        handoff_id = handoff.id
        task_id = await route_to_team_lead(db, handoff, tenant_id=tenant)
    (first,) = await _runs(app_session, tenant)
    assert first.idempotency_key == f"handoff:{handoff_id}"
    await _pause(app_session, tenant, lead_id)

    await asyncio.wait_for(
        execute_run(_message(first.id, tenant), runtime=_NeverRuntime()),  # type: ignore[arg-type]
        timeout=30,
    )
    async with app_session(tenant) as db:
        ended = await db.get(m.AgentRun, first.id)
        task = await db.get(m.Task, task_id)
        assert ended is not None and ended.context["cancellation_kind"] == AGENT_PAUSED
        assert task is not None and task.state == "backlog"
        assert task.payload.get("parked_for_paused_lead") is True
        lines = (
            (await db.execute(select(m.ActivityEvent).where(m.ActivityEvent.agent_id == lead_id)))
            .scalars()
            .all()
        )
        assert any("waits in the backlog" in line.message for line in lines)

    queue.enqueued.clear()
    await _resume(app_session, tenant, lead_id)
    await _resume(app_session, tenant, lead_id)
    runs = [r for r in await _runs(app_session, tenant) if r.id != first.id]
    assert [(r.source, r.task_id, r.state) for r in runs] == [("handoff", task_id, "queued")]
    assert runs[0].idempotency_key == f"handoff:{handoff_id}:resume:1"
    assert queue.enqueued == [runs[0].id]
    async with app_session(tenant) as db:
        task = await db.get(m.Task, task_id)
        assert task is not None and task.state == "in_progress"
        assert "parked_for_paused_lead" not in task.payload


async def test_a_delegation_a_paused_agent_drops_wakes_its_lead(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The lead learns the sub-task did not happen, as for a failed one, and
    does not wait for an answer that never comes."""
    queue = _RecordingQueue()
    monkeypatch.setattr("oc8.runtime.intake.get_run_queue", lambda: queue)
    tenant, worker_id = await _org_agent(app_session)
    async with app_session(tenant) as db:
        worker = await db.get(m.Agent, worker_id)
        assert worker is not None
        lead = m.Agent(
            tenant_id=tenant, department_id=worker.department_id, name="Lead", status="idle"
        )
        db.add(lead)
        await db.flush()
        parent = m.Task(
            tenant_id=tenant, department_id=lead.department_id, assigned_agent_id=lead.id,
            title="Elternaufgabe", state="in_progress",
        )  # fmt: skip
        db.add(parent)
        await db.flush()
        sub = m.Task(
            tenant_id=tenant, department_id=lead.department_id, assigned_agent_id=worker.id,
            title="Teilaufgabe", state="in_progress", parent_task_id=parent.id,
            delegation_depth=1,
        )  # fmt: skip
        db.add(sub)
        await db.flush()
        run = m.AgentRun(
            tenant_id=tenant, agent_id=worker.id, task_id=sub.id, source="delegation",
            context={
                "task": "Angebot prüfen",
                "parent_task_id": str(parent.id),
                "delegation_depth": 1,
            },
        )  # fmt: skip
        db.add(run)
        await db.flush()
        lead_id, run_id = lead.id, run.id
    await _pause(app_session, tenant, worker_id)

    await asyncio.wait_for(
        execute_run(_message(run_id, tenant), runtime=_NeverRuntime()),  # type: ignore[arg-type]
        timeout=30,
    )
    wakes = [r for r in await _runs(app_session, tenant) if r.agent_id == lead_id]
    assert len(wakes) == 1
    assert "failed" in wakes[0].context["task"]
    assert "agent is paused" in wakes[0].context["task"]
    assert queue.enqueued == [wakes[0].id]

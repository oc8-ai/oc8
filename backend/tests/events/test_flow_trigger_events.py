"""A capa event starts a flow: a flow trigger listens through one agent's
login (`Trigger.agent_id`), polled or pushed, and starts its flow with the
event's payload under a key of the flow's own (`event_key(flow_id=...)`), so
the same delivery seen twice starts one run, and the agent's own triggers on
the event fire as before, neither suppressing the other. A paused listening
agent does not hold the flow back: the flow runs stages of its own."""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from datetime import UTC, datetime
from typing import Any

import pytest
from sqlalchemy import select

from oc8 import models as m
from oc8.events import sources, webhooks
from oc8.events.sources import poll_tick
from oc8.runtime.queue import RunQueue
from oc8.triggers.service import create_trigger
from tests.collab.test_flow_agent_stage import _agent_stage, _spec, _starter
from tests.conftest import AppSessionFactory
from tests.events.polled import (
    FakePoller,
    Polled,
    baseline_then,
    event,
    polled_setup,
    register,
    use_kek,
)
from tests.events.test_webhook_sources import (
    EVENT_TYPE as PUSHED_TYPE,
)
from tests.events.test_webhook_sources import (
    Pushed,
    _body,
    _http,
    _post,
    _url,
)
from tests.events.test_webhook_sources import (
    _setup as pushed_setup,
)
from tests.events.test_webhook_sources import (
    _trigger as agent_push_trigger,
)
from tests.factories import _make_agent

pytestmark = pytest.mark.asyncio

START_DATA = {"map": {"nummer": "$.event.id"}}


@pytest.fixture(autouse=True)
def _kek(monkeypatch: pytest.MonkeyPatch) -> None:
    use_kek(monkeypatch)


@pytest.fixture(autouse=True)
def _queue(redis_url: str, monkeypatch: pytest.MonkeyPatch) -> None:
    queue = RunQueue(redis_url, key=f"test:{uuid.uuid4()}")
    monkeypatch.setattr("oc8.runtime.intake.get_run_queue", lambda: queue)


@pytest.fixture(autouse=True)
def _own_sources() -> Iterator[None]:
    saved_pollers = dict(sources._POLLERS)
    saved_sources = dict(webhooks._SOURCES)
    yield
    sources._POLLERS.clear()
    sources._POLLERS.update(saved_pollers)
    webhooks._SOURCES.clear()
    webhooks._SOURCES.update(saved_sources)


@pytest.fixture(autouse=True)
def _behind_a_trusted_proxy(monkeypatch: pytest.MonkeyPatch) -> None:
    from oc8.config import get_settings

    monkeypatch.setattr(get_settings(), "trusted_proxies", "127.0.0.1/32")
    monkeypatch.setattr(get_settings(), "trusted_proxy_hops", 1)


async def _flow(
    app_session: AppSessionFactory, tenant: uuid.UUID, listener: uuid.UUID | None = None
) -> tuple[uuid.UUID, uuid.UUID]:
    """A published flow in `tenant` whose stage runs an agent its creator may
    start, and a second stage running `listener` (a capa event's listening
    agent is one of the flow's agents), moved into that agent's department
    and published; (flow id, creator id)."""
    stage_agent = await _make_agent(app_session, tenant_id=tenant, status="idle")
    async with app_session(tenant) as db:
        member = await _starter(db, stage_agent, flow_manage=True)
        stages = [_agent_stage("rate", stage_agent.id)]
        if listener is not None:
            from oc8.agents.versioning import publish_version

            row = await db.get(m.Agent, listener)
            assert row is not None
            row.department_id = stage_agent.department_id
            if row.current_version_id is None:
                await publish_version(db, row, origin="system")
            stages.append({**_agent_stage("hear", listener), "after": "rate.completed"})
        flow = m.Flow(tenant_id=tenant, name=f"Mail {uuid.uuid4().hex[:6]}")
        db.add(flow)
        await db.flush()
        version = m.FlowVersion(
            tenant_id=tenant,
            flow_id=flow.id,
            semver="1.0.0",
            spec=_spec(stage_agent.department_id, *stages),
            artifact_hash=b"\x00" * 32,
            department_id=stage_agent.department_id,
        )
        db.add(version)
        await db.flush()
        flow.current_version_id = version.id
        return flow.id, member.id


async def _flow_listener(
    app_session: AppSessionFactory,
    tenant: uuid.UUID,
    *,
    agent_id: uuid.UUID,
    source: str,
    event_type: str,
    credential_id: uuid.UUID,
    config: dict[str, Any] | None = None,
) -> m.Trigger:
    """A flow trigger listening through `agent_id`'s login, as the flow's
    trigger routes will create it."""
    flow_id, creator = await _flow(app_session, tenant, listener=agent_id)
    async with app_session(tenant) as db:
        trigger = await create_trigger(
            db,
            tenant_id=tenant,
            agent_id=agent_id,
            kind="event",
            task_text="unused",
            event_source=source,
            event_type=event_type,
            event_target_credential_id=credential_id,
            event_config=config,
        )
        trigger.flow_id = flow_id
        trigger.task_text = None
        trigger.created_by_member_id = creator
        trigger.event_config = {**(trigger.event_config or {}), "startData": START_DATA}
        await db.flush()
        return trigger


async def _flow_runs(app_session: AppSessionFactory, trigger: m.Trigger) -> list[m.FlowRun]:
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


async def _agent_runs(
    app_session: AppSessionFactory, tenant: uuid.UUID, agent_id: uuid.UUID
) -> list[m.AgentRun]:
    async with app_session(tenant) as db:
        return list(
            (await db.execute(select(m.AgentRun).where(m.AgentRun.agent_id == agent_id))).scalars()
        )


async def _due(app_session: AppSessionFactory, tenant: uuid.UUID, *ids: uuid.UUID) -> None:
    async with app_session(tenant) as db:
        for row in (
            await db.execute(
                select(m.EventSourceCursor).where(m.EventSourceCursor.trigger_id.in_(ids))
            )
        ).scalars():
            row.next_poll_at = None


async def _pause(app_session: AppSessionFactory, tenant: uuid.UUID, agent_id: uuid.UUID) -> None:
    async with app_session(tenant) as db:
        agent = await db.get(m.Agent, agent_id)
        assert agent is not None
        agent.pause_reason = "manual"
        agent.paused_at = datetime.now(tz=UTC)


async def _polled_listener(app_session: AppSessionFactory) -> tuple[Polled, m.Trigger]:
    polled = await polled_setup(app_session)
    register(polled, FakePoller(baseline_then(lambda _c: [event(1), event(2)])))
    trigger = await _flow_listener(
        app_session,
        polled.tenant,
        agent_id=polled.agent_id,
        source=polled.source,
        event_type=polled.event_type,
        credential_id=polled.credential_id,
    )
    return polled, trigger


# ------------------------------------------------------------------ polled


async def test_a_polled_event_starts_the_flow_once(app_session: AppSessionFactory) -> None:
    """Review focus 1: the same poll delivery seen twice is one run."""
    polled, trigger = await _polled_listener(app_session)
    await poll_tick()  # baseline
    await _due(app_session, polled.tenant, trigger.id)
    await poll_tick()

    runs = await _flow_runs(app_session, trigger)
    assert sorted(r.context["nummer"] for r in runs) == [1, 2]
    assert all(r.context["event"]["folder"] == "in" for r in runs)
    assert all(r.trigger_key and ":flow:" in r.trigger_key for r in runs)
    # The listening agent itself is not started.
    assert await _agent_runs(app_session, polled.tenant, polled.agent_id) == []

    # The source hands the same two events over again (a lost cursor write).
    async with app_session(polled.tenant) as db:
        row = await db.scalar(
            select(m.EventSourceCursor).where(m.EventSourceCursor.trigger_id == trigger.id)
        )
        assert row is not None
        row.cursor = {"pos": 5}
        row.next_poll_at = None
    await poll_tick()
    assert len(await _flow_runs(app_session, trigger)) == 2


async def test_an_agent_trigger_and_a_flow_trigger_on_one_event_both_fire(
    app_session: AppSessionFactory,
) -> None:
    """Their keys differ: neither counts the other's fire as its own."""
    polled, flow_trigger = await _polled_listener(app_session)
    async with app_session(polled.tenant) as db:
        own = await create_trigger(
            db,
            tenant_id=polled.tenant,
            agent_id=polled.agent_id,
            kind="event",
            task_text="Handle it",
            event_source=polled.source,
            event_type=polled.event_type,
            event_target_credential_id=polled.credential_id,
        )
    await poll_tick()  # baselines
    await _due(app_session, polled.tenant, flow_trigger.id, own.id)
    await poll_tick()

    assert len(await _flow_runs(app_session, flow_trigger)) == 2
    assert len(await _agent_runs(app_session, polled.tenant, polled.agent_id)) == 2


async def test_a_paused_listening_agent_skips_the_event_and_keeps_the_trigger_on(
    app_session: AppSessionFactory,
) -> None:
    """The listener is one of the flow's stages: paused, the event still
    reaches the flow's start, which skips it for now as `agent_paused`; the
    trigger stays on and nobody is told, as for any paused stage agent."""
    polled, trigger = await _polled_listener(app_session)
    await poll_tick()  # baseline
    await _pause(app_session, polled.tenant, polled.agent_id)
    await _due(app_session, polled.tenant, trigger.id)
    await poll_tick()

    assert await _flow_runs(app_session, trigger) == []
    async with app_session(polled.tenant) as db:
        row = await db.get(m.Trigger, trigger.id)
        assert row is not None and row.last_skip_reason == "agent_paused"
        assert row.enabled is True
        told = await db.scalar(
            select(m.MemberNotification.id).where(m.MemberNotification.subject_id == trigger.id)
        )
        assert told is None


# ------------------------------------------------------------------ pushed


async def _pushed_listener(app_session: AppSessionFactory) -> tuple[Pushed, m.Trigger]:
    pushed, _fake = await pushed_setup(app_session)
    trigger = await _flow_listener(
        app_session,
        pushed.tenant,
        agent_id=pushed.agent_id,
        source=pushed.source,
        event_type=PUSHED_TYPE,
        credential_id=pushed.credential_id,
    )
    return pushed, trigger


async def test_a_pushed_event_starts_the_flow_once(app_session: AppSessionFactory) -> None:
    pushed, trigger = await _pushed_listener(app_session)

    async with _http() as http:
        first = await _post(http, _url(pushed), _body({"id": "a-1", "text": "hello"}))
        again = await _post(http, _url(pushed), _body({"id": "a-1", "text": "hello"}))

    assert first.status_code == 200 and again.status_code == 200
    runs = await _flow_runs(app_session, trigger)
    assert len(runs) == 1
    assert runs[0].context["event"] == {"id": "a-1", "text": "hello"}
    assert runs[0].context["nummer"] == "a-1"
    assert await _agent_runs(app_session, pushed.tenant, pushed.agent_id) == []


async def test_a_pushed_event_starts_the_agent_and_the_flow_listening_through_it(
    app_session: AppSessionFactory,
) -> None:
    pushed, trigger = await _pushed_listener(app_session)
    await agent_push_trigger(app_session, pushed)

    async with _http() as http:
        await _post(http, _url(pushed), _body({"id": "a-1", "text": "hello"}))

    assert len(await _flow_runs(app_session, trigger)) == 1
    assert len(await _agent_runs(app_session, pushed.tenant, pushed.agent_id)) == 1


async def test_a_paused_listening_agent_skips_the_push_and_keeps_the_trigger_on(
    app_session: AppSessionFactory,
) -> None:
    pushed, trigger = await _pushed_listener(app_session)
    own = await agent_push_trigger(app_session, pushed)
    await _pause(app_session, pushed.tenant, pushed.agent_id)

    async with _http() as http:
        await _post(http, _url(pushed), _body({"id": "a-1", "text": "hello"}))

    # The push reached the flow's start, which skips it while the agent is
    # paused: the trigger stays on.
    assert await _flow_runs(app_session, trigger) == []
    async with app_session(pushed.tenant) as db:
        flow_row = await db.get(m.Trigger, trigger.id)
        assert flow_row is not None and flow_row.last_skip_reason == "agent_paused"
        assert flow_row.enabled is True
    # The agent's own trigger is held, as before.
    assert await _agent_runs(app_session, pushed.tenant, pushed.agent_id) == []
    async with app_session(pushed.tenant) as db:
        row = await db.get(m.Trigger, own)
        assert row is not None and row.last_skip_reason == "agent_paused"

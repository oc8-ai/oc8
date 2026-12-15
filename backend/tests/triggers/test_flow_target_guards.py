"""A trigger with a `flow_id` reaches code written for agent triggers: the
scheduler, the agent's trigger list and routes, retiring an agent, the
polled-settings checks, confirmations. None of it may start the agent, lose
the row or trip over its missing `agent_id` / `task_text`, and agent
triggers keep behaving as before."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import select

from oc8 import models as m
from oc8.agents.retire import AGENT_MISSING, retire_agent
from oc8.connections.access import trigger_fingerprint
from oc8.copilot.capabilities import also_active_trigger_kinds
from oc8.events.sources import PollResult, _already_fired, _due_trigger_ids
from oc8.events.types import InboundEvent
from oc8.runtime.cancellation import AGENT_ARCHIVED
from oc8.triggers.handler import handle_inbound_event
from oc8.triggers.scheduler import run_scheduler_tick
from oc8.triggers.service import (
    create_trigger,
    get_trigger,
    list_triggers_for_agent,
    settings_refusal,
    update_trigger,
)
from tests.conftest import AppSessionFactory
from tests.events.polled import FakePoller, Polled, polled_setup, register, use_kek
from tests.triggers.test_scheduler import _agent, _new_tenant_with_org

pytestmark = pytest.mark.asyncio

START_DATA = {"map": {"kunde": "$.event.from"}, "fixed": {"quelle": "mail"}}


async def _flow(app_session: AppSessionFactory, tenant: uuid.UUID) -> uuid.UUID:
    async with app_session(tenant) as db:
        flow = m.Flow(tenant_id=tenant, name=f"F {uuid.uuid4().hex[:6]}")
        db.add(flow)
        await db.flush()
        return flow.id


async def _flow_cron(app_session: AppSessionFactory, tenant: uuid.UUID) -> m.Trigger:
    flow_id = await _flow(app_session, tenant)
    async with app_session(tenant) as db:
        trigger = m.Trigger(
            tenant_id=tenant,
            flow_id=flow_id,
            kind="cron",
            cron_expression="0 9 * * *",
            next_run_at=datetime.now(tz=UTC) - timedelta(seconds=1),
        )
        db.add(trigger)
        await db.flush()
        return trigger


async def _listener(
    app_session: AppSessionFactory, tenant: uuid.UUID, agent_id: uuid.UUID
) -> m.Trigger:
    """A flow trigger on a pushed event, listening through `agent_id`."""
    flow_id = await _flow(app_session, tenant)
    async with app_session(tenant) as db:
        trigger = m.Trigger(
            tenant_id=tenant,
            flow_id=flow_id,
            agent_id=agent_id,
            kind="event",
            event_source="github",
            event_type="push",
            event_config={"startData": START_DATA},
        )
        db.add(trigger)
        await db.flush()
        return trigger


async def test_the_scheduler_never_starts_an_agent_for_a_flow_schedule(
    app_session: AppSessionFactory,
) -> None:
    """Nor switches it off as one whose agent is gone; its schedule moves on."""
    tenant = await _new_tenant_with_org(app_session)
    trigger = await _flow_cron(app_session, tenant)
    await run_scheduler_tick()
    async with app_session(tenant) as db:
        row = await db.get(m.Trigger, trigger.id)
        assert row is not None
        assert row.enabled is True
        assert row.last_skip_reason not in (AGENT_MISSING, AGENT_ARCHIVED)
        assert row.next_run_at is not None and row.next_run_at > datetime.now(tz=UTC)
        runs = await db.scalar(
            select(m.AgentRun.id).where(m.AgentRun.coalesce_key == f"trigger:{trigger.id}")
        )
        assert runs is None


async def test_an_agents_trigger_list_and_routes_leave_flow_triggers_out(
    app_session: AppSessionFactory,
) -> None:
    tenant = await _new_tenant_with_org(app_session)
    async with app_session(tenant) as db:
        agent_id = await _agent(db, tenant)
        own = await create_trigger(
            db,
            tenant_id=tenant,
            agent_id=agent_id,
            kind="cron",
            task_text="daily",
            cron_expression="0 9 * * *",
        )
    listener = await _listener(app_session, tenant, agent_id)
    async with app_session(tenant) as db:
        assert [t.id for t in await list_triggers_for_agent(db, agent_id=agent_id)] == [own.id]
        assert await get_trigger(db, trigger_id=listener.id) is None
        assert (await get_trigger(db, trigger_id=own.id)) is not None
        # A flow listening through the agent does not start the agent.
        assert await also_active_trigger_kinds(db, agent_id=agent_id, kind="cron") == []


async def test_retiring_an_agent_switches_off_the_flow_triggers_listening_through_it(
    app_session: AppSessionFactory,
) -> None:
    """A hard delete takes the agent's own triggers with it, but not a flow's:
    those stay, switched off, for the flow's editor to re-point."""
    tenant = await _new_tenant_with_org(app_session)
    async with app_session(tenant) as db:
        agent_id = await _agent(db, tenant)
        own = await create_trigger(
            db,
            tenant_id=tenant,
            agent_id=agent_id,
            kind="cron",
            task_text="daily",
            cron_expression="0 9 * * *",
        )
    listener = await _listener(app_session, tenant, agent_id)
    async with app_session(tenant) as db:
        await retire_agent(db, agent_id=agent_id, hard_delete=True, principal=None)
    async with app_session(tenant) as db:
        assert await db.get(m.Trigger, own.id) is None
        row = await db.get(m.Trigger, listener.id)
        assert row is not None and row.enabled is False
        assert row.last_skip_reason == AGENT_MISSING

    archived = await _listener(app_session, tenant, agent_id)
    async with app_session(tenant) as db:
        await retire_agent(db, agent_id=agent_id, hard_delete=False, principal=None)
    async with app_session(tenant) as db:
        row = await db.get(m.Trigger, archived.id)
        assert row is not None and row.enabled is False
        assert row.last_skip_reason == AGENT_ARCHIVED


async def test_a_flow_schedule_has_no_agent_fingerprint(app_session: AppSessionFactory) -> None:
    tenant = await _new_tenant_with_org(app_session)
    trigger = await _flow_cron(app_session, tenant)
    async with app_session(tenant) as db:
        row = await db.get(m.Trigger, trigger.id)
        assert row is not None
        assert await trigger_fingerprint(db, row) is None


async def test_a_flow_run_holding_the_key_counts_as_fired(app_session: AppSessionFactory) -> None:
    tenant = await _new_tenant_with_org(app_session)
    flow_id = await _flow(app_session, tenant)
    key = f"poll:{uuid.uuid4()}"
    assert await _already_fired(tenant, key) is False
    async with app_session(tenant) as db:
        version = m.FlowVersion(
            tenant_id=tenant, flow_id=flow_id, semver="1.0.0", spec={}, artifact_hash=b"\x00"
        )
        db.add(version)
        await db.flush()
        db.add(
            m.FlowRun(
                tenant_id=tenant,
                flow_version_id=version.id,
                status="running",
                current_stages=[],
                context={},
                trigger_key=key,
            )
        )
    assert await _already_fired(tenant, key) is True


# ------------------------------------------------------------------ polled settings


def _never(*_args: Any) -> PollResult:
    raise AssertionError("not polled in these tests")


async def test_a_polled_flow_trigger_keeps_its_start_data_through_the_settings_checks(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`startData` is the flow's, not the capa's: the settings checks neither
    refuse it as an undeclared setting nor drop it on a change."""
    use_kek(monkeypatch)
    polled: Polled = await polled_setup(
        app_session, config=[{"key": "folder", "label": "Folder", "default": "INBOX"}]
    )
    register(polled, FakePoller(_never))
    flow_id = await _flow(app_session, polled.tenant)
    async with app_session(polled.tenant) as db:
        trigger = await create_trigger(
            db,
            tenant_id=polled.tenant,
            agent_id=polled.agent_id,
            kind="event",
            task_text="Handle it",
            event_source=polled.source,
            event_type=polled.event_type,
            event_target_credential_id=polled.credential_id,
            event_config={"folder": "INBOX"},
        )
        # Re-pointed at a flow, as the flow's trigger routes will create it.
        trigger.flow_id = flow_id
        trigger.task_text = None
        trigger.event_config = {"folder": "INBOX", "startData": START_DATA}
        await db.flush()
        assert await settings_refusal(db, trigger) is None
        await update_trigger(db, trigger, event_config={"folder": "Archive"})
        assert trigger.event_config == {"folder": "Archive", "startData": START_DATA}


# ------------------------------------------------------------------ core events


async def test_a_core_event_flow_trigger_without_an_agent_is_never_polled_or_pushed(
    app_session: AppSessionFactory,
) -> None:
    """A flow's finished-event trigger names no listening agent: the CHECK
    admits it, the poller never lists it, a push of the same type starts
    nothing, and the settings and confirmation checks pass it by."""
    tenant = await _new_tenant_with_org(app_session)
    flow_id = await _flow(app_session, tenant)
    async with app_session(tenant) as db:
        trigger = m.Trigger(
            tenant_id=tenant,
            flow_id=flow_id,
            kind="event",
            event_source="core",
            event_type="flow_run.finished",
            event_config={"source_flow_id": str(uuid.uuid4())},
        )
        db.add(trigger)
        await db.flush()
        # Even with a cursor row it is not polled.
        db.add(m.EventSourceCursor(tenant_id=tenant, trigger_id=trigger.id))
    assert trigger.id not in await _due_trigger_ids(tenant)
    await handle_inbound_event(
        InboundEvent(source="core", type="flow_run.finished", payload={}, delivery_id="d1")
    )
    async with app_session(tenant) as db:
        row = await db.get(m.Trigger, trigger.id)
        assert row is not None and row.enabled is True and row.last_skip_reason is None
        assert await settings_refusal(db, row) is None
        assert await trigger_fingerprint(db, row) is None
        runs = await db.scalar(
            select(m.AgentRun.id).where(m.AgentRun.coalesce_key == f"trigger:{trigger.id}")
        )
        assert runs is None

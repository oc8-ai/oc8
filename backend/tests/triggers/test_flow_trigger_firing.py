"""A flow's schedule and webhook start the flow (`oc8.collab.flow_triggers`):
the scheduler fires a due schedule once per slot, the webhook URL hands its
JSON body over as start data and honours an `Idempotency-Key`, and an
organisation that may not run starts nothing."""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from asgi_lifespan import LifespanManager
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select

from oc8 import models as m
from oc8.collab.flow_triggers import start_flow_from_trigger
from oc8.data_rights.asker import AUTOMATIC, OUTSIDE, UNIDENTIFIED, Asker
from oc8.data_rights.touched import FLOW_AREAS_KEY, Mark, flow_mark, mark_of
from oc8.events.types import InboundEvent
from oc8.events.webhooks import MAX_BODY_BYTES
from oc8.main import create_app
from oc8.tenants.activity import set_tenant_activity_gate
from oc8.triggers.handler import handle_inbound_event
from oc8.triggers.scheduler import fire_trigger, run_scheduler_tick
from tests.collab.test_flow_agent_stage import _agent_stage, _spec, _starter
from tests.conftest import AppSessionFactory
from tests.events.polled import organisation
from tests.factories import _make_agent

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("redis_url")]


@pytest.fixture(autouse=True)
def _no_gate() -> AsyncIterator[None]:
    yield
    set_tenant_activity_gate(None)


async def _flow_trigger(
    app_session: AppSessionFactory, kind: str, *, start_data: dict[str, Any] | None = None
) -> m.Trigger:
    """An organisation with a published flow whose one stage runs an agent its
    creator may start, and a `kind` trigger on it that creator set up."""
    agent = await _make_agent(app_session, status="idle")
    await organisation(app_session, agent.tenant_id)
    async with app_session(agent.tenant_id) as db:
        member = await _starter(db, agent, flow_manage=True)
        flow = m.Flow(tenant_id=agent.tenant_id, name=f"Deals {uuid.uuid4().hex[:6]}")
        db.add(flow)
        await db.flush()
        version = m.FlowVersion(
            tenant_id=agent.tenant_id,
            flow_id=flow.id,
            semver="1.0.0",
            spec=_spec(agent.department_id, _agent_stage("rate", agent.id)),
            artifact_hash=b"\x00" * 32,
            department_id=agent.department_id,
        )
        db.add(version)
        await db.flush()
        flow.current_version_id = version.id
        trigger = m.Trigger(
            tenant_id=agent.tenant_id,
            flow_id=flow.id,
            kind=kind,
            created_by_member_id=member.id,
            event_config={"startData": start_data} if start_data is not None else {},
        )
        if kind == "cron":
            trigger.cron_expression = "0 9 * * *"
            trigger.next_run_at = datetime.now(tz=UTC) - timedelta(seconds=1)
        elif kind == "event":
            # An event dispatched to every listener (`handle_inbound_event`),
            # heard through the stage's agent.
            trigger.agent_id = agent.id
            trigger.event_source = "github"
            trigger.event_type = f"push-{uuid.uuid4().hex[:6]}"
        else:
            trigger.webhook_token = f"tok-{uuid.uuid4().hex}"
        db.add(trigger)
        await db.flush()
    return trigger


async def _runs(app_session: AppSessionFactory, trigger: m.Trigger) -> list[m.FlowRun]:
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


async def _row(app_session: AppSessionFactory, trigger: m.Trigger) -> m.Trigger:
    async with app_session(trigger.tenant_id) as db:
        row = await db.get(m.Trigger, trigger.id)
        assert row is not None
        return row


# ------------------------------------------------------------------ schedule


async def test_a_due_flow_schedule_starts_the_flow_once_per_slot(
    app_session: AppSessionFactory,
) -> None:
    trigger = await _flow_trigger(app_session, "cron")
    slot = (await _row(app_session, trigger)).next_run_at
    assert slot is not None

    await run_scheduler_tick()

    runs = await _runs(app_session, trigger)
    assert len(runs) == 1
    assert runs[0].trigger_key == f"cron:{trigger.id}:{slot.isoformat()}"
    assert runs[0].started_by == trigger.created_by_member_id
    row = await _row(app_session, trigger)
    assert row.enabled is True and row.last_run_at is not None
    assert row.next_run_at is not None and row.next_run_at > datetime.now(tz=UTC)

    # The same slot fired again (a second scheduler that read it as due)
    # starts nothing more.
    async with app_session(trigger.tenant_id) as db:
        again = await db.get(m.Trigger, trigger.id)
        assert again is not None
        again.next_run_at = slot
        await db.flush()
        assert await fire_trigger(db, again, tenant_id=trigger.tenant_id) is False
    assert len(await _runs(app_session, trigger)) == 1


async def test_a_flow_schedule_of_an_organisation_that_may_not_run_starts_nothing(
    app_session: AppSessionFactory,
) -> None:
    trigger = await _flow_trigger(app_session, "cron")

    async def gate(tenant_id: uuid.UUID) -> bool:
        return tenant_id != trigger.tenant_id

    set_tenant_activity_gate(gate)
    await run_scheduler_tick()

    assert await _runs(app_session, trigger) == []
    row = await _row(app_session, trigger)
    # Moved on, not caught up once it may run again.
    assert row.next_run_at is not None and row.next_run_at > datetime.now(tz=UTC)
    assert row.last_run_at is None


async def test_a_flow_schedule_whose_flow_cannot_start_moves_on_with_the_reason(
    app_session: AppSessionFactory,
) -> None:
    trigger = await _flow_trigger(app_session, "cron")
    async with app_session(trigger.tenant_id) as db:
        flow = await db.get(m.Flow, trigger.flow_id)
        assert flow is not None
        flow.archived_at = datetime.now(tz=UTC)

    await run_scheduler_tick()

    assert await _runs(app_session, trigger) == []
    row = await _row(app_session, trigger)
    assert row.last_skip_reason == "flow_archived"
    assert row.next_run_at is not None and row.next_run_at > datetime.now(tz=UTC)


# ------------------------------------------------------------------ webhook


async def _post(
    token: str,
    body: bytes | None = None,
    *,
    json: Any = None,
    headers: dict[str, str] | None = None,
) -> tuple[int, dict[str, Any]]:
    app = create_app()
    async with LifespanManager(app):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
            if json is not None:
                r = await c.post(f"/api/v1/webhooks/{token}", json=json, headers=headers or {})
            else:
                r = await c.post(f"/api/v1/webhooks/{token}", content=body, headers=headers or {})
    return r.status_code, r.json()


async def test_a_webhook_body_becomes_the_flows_start_data(app_session: AppSessionFactory) -> None:
    trigger = await _flow_trigger(
        app_session, "webhook", start_data={"map": {"kunde": "$.event.customer.name"}}
    )
    assert trigger.webhook_token is not None
    body = {"customer": {"name": "ACME"}, "amount": 12}

    status, answer = await _post(trigger.webhook_token, json=body)

    assert status == 202 and answer == {"status": "accepted"}
    runs = await _runs(app_session, trigger)
    assert len(runs) == 1
    assert runs[0].context["event"] == body
    assert runs[0].context["kunde"] == "ACME"
    assert runs[0].started_by == trigger.created_by_member_id
    # Without an Idempotency-Key nothing is deduped.
    assert runs[0].trigger_key is None
    await _post(trigger.webhook_token, json=body)
    assert len(await _runs(app_session, trigger)) == 2


@pytest.mark.parametrize("messages", [True, False])
async def test_a_flow_a_webhook_starts_says_whether_somebody_outside_wrote_it(
    app_session: AppSessionFactory, messages: bool
) -> None:
    trigger = await _flow_trigger(app_session, "webhook")
    async with app_session(trigger.tenant_id) as db:
        (await db.get_one(m.Trigger, trigger.id)).carries_messages = messages
    assert trigger.webhook_token is not None
    await _post(trigger.webhook_token, json={"text": "My IBAN is DE99"})
    [run] = await _runs(app_session, trigger)
    async with app_session(trigger.tenant_id) as db:
        held = (await flow_mark(db, run)).entries
    stored = mark_of(run.context.get(FLOW_AREAS_KEY)).entries
    assert stored == held == ({"oc8/outside:words"} if messages else set())


@pytest.mark.parametrize("asker", [OUTSIDE, UNIDENTIFIED, AUTOMATIC])
async def test_every_start_of_a_flow_marks_an_outsiders_words(
    app_session: AppSessionFactory, asker: Asker
) -> None:
    """Whoever calls it, and beside what the caller says was read."""
    trigger = await _flow_trigger(app_session, "event")
    read = Mark(frozenset({"odoo/x:sale"}))
    async with app_session(trigger.tenant_id) as db:
        row = await db.get_one(m.Trigger, trigger.id)
        await start_flow_from_trigger(db, row, {}, None, asker=asker, mark=read)
    [run] = await _runs(app_session, trigger)
    words = {"oc8/outside:words"} if asker.kind == "unidentified" else set()
    assert mark_of(run.context[FLOW_AREAS_KEY]).entries == {"odoo/x:sale"} | words


async def test_a_webhook_retry_with_the_same_idempotency_key_starts_one_run(
    app_session: AppSessionFactory,
) -> None:
    """Review focus 1: the sender's retry of one delivery is one run."""
    trigger = await _flow_trigger(app_session, "webhook")
    assert trigger.webhook_token is not None
    headers = {"Idempotency-Key": "delivery-42"}

    first = await _post(trigger.webhook_token, json={"n": 1}, headers=headers)
    retry = await _post(trigger.webhook_token, json={"n": 1}, headers=headers)
    other = await _post(trigger.webhook_token, json={"n": 2}, headers={"Idempotency-Key": "d-43"})

    assert first == (202, {"status": "accepted"})
    assert retry == (202, {"status": "accepted"})
    assert other[0] == 202
    runs = await _runs(app_session, trigger)
    assert [r.trigger_key for r in runs] == [
        f"webhook:{trigger.id}:delivery-42",
        f"webhook:{trigger.id}:d-43",
    ]


async def test_an_overlong_idempotency_key_is_refused(app_session: AppSessionFactory) -> None:
    trigger = await _flow_trigger(app_session, "webhook")
    assert trigger.webhook_token is not None
    status, _answer = await _post(
        trigger.webhook_token, json={}, headers={"Idempotency-Key": "k" * 300}
    )
    assert status == 400
    assert await _runs(app_session, trigger) == []


async def test_a_flow_webhook_body_past_the_cap_is_refused(app_session: AppSessionFactory) -> None:
    trigger = await _flow_trigger(app_session, "webhook")
    assert trigger.webhook_token is not None
    big = b'{"x": "' + b"a" * MAX_BODY_BYTES + b'"}'
    status, _answer = await _post(
        trigger.webhook_token, big, headers={"Content-Type": "application/json"}
    )
    assert status == 413
    assert await _runs(app_session, trigger) == []


async def test_a_flow_webhook_that_cannot_start_tells_the_trigger_not_the_caller_why(
    app_session: AppSessionFactory,
) -> None:
    trigger = await _flow_trigger(app_session, "webhook")
    assert trigger.webhook_token is not None
    async with app_session(trigger.tenant_id) as db:
        flow = await db.get(m.Flow, trigger.flow_id)
        assert flow is not None
        flow.archived_at = datetime.now(tz=UTC)

    status, answer = await _post(trigger.webhook_token, json={})

    assert (status, answer) == (202, {"status": "skipped"})
    assert (await _row(app_session, trigger)).last_skip_reason == "flow_archived"


async def test_a_flow_webhook_of_an_organisation_that_may_not_run_is_unknown(
    app_session: AppSessionFactory,
) -> None:
    trigger = await _flow_trigger(app_session, "webhook")
    assert trigger.webhook_token is not None

    async def gate(tenant_id: uuid.UUID) -> bool:
        return tenant_id != trigger.tenant_id

    set_tenant_activity_gate(gate)
    status, _answer = await _post(trigger.webhook_token, json={})

    assert status == 404
    assert await _runs(app_session, trigger) == []


# ------------------------------------------------------------------ dispatched event


async def test_a_dispatched_event_starts_each_tenants_flow_once_without_its_payload(
    app_session: AppSessionFactory,
) -> None:
    """The dispatched fan-out reaches every organisation with a matching
    trigger, so a flow learns which event it was, never its content: one
    organisation's push must not become another's start data."""
    ours = await _flow_trigger(app_session, "event")
    theirs = await _flow_trigger(app_session, "event")
    assert ours.event_type is not None
    async with app_session(theirs.tenant_id) as db:
        row = await db.get(m.Trigger, theirs.id)
        assert row is not None
        row.event_type = ours.event_type
    inbound = InboundEvent(
        source="github",
        type=ours.event_type,
        payload={"ref": "main", "secret": "tenant-a-only"},
        delivery_id="d-1",
    )

    await handle_inbound_event(inbound)
    await handle_inbound_event(inbound)

    for trigger in (ours, theirs):
        runs = await _runs(app_session, trigger)
        assert len(runs) == 1
        assert runs[0].context["event"] == {
            "source": "github",
            "type": ours.event_type,
            "delivery_id": "d-1",
        }
        assert "tenant-a-only" not in str(runs[0].context)
        async with app_session(trigger.tenant_id) as db:
            started = await db.scalar(
                select(m.AgentRun.id).where(m.AgentRun.coalesce_key == f"trigger:{trigger.id}")
            )
            assert started is None


async def test_two_triggers_of_one_flow_on_one_delivery_start_it_once(
    app_session: AppSessionFactory,
) -> None:
    """Two of a flow's triggers listen on the same pushed event (say through
    two of its agents): one delivery is one start of the flow."""
    first = await _flow_trigger(app_session, "event")
    async with app_session(first.tenant_id) as db:
        second = m.Trigger(
            tenant_id=first.tenant_id,
            flow_id=first.flow_id,
            kind="event",
            agent_id=first.agent_id,
            event_source=first.event_source,
            event_type=first.event_type,
            created_by_member_id=first.created_by_member_id,
            event_config={},
        )
        db.add(second)
        await db.flush()
    assert first.event_type is not None
    inbound = InboundEvent(source="github", type=first.event_type, payload={}, delivery_id="d-2")

    await handle_inbound_event(inbound)

    async with app_session(first.tenant_id) as db:
        runs = list(
            (
                await db.execute(
                    select(m.FlowRun).where(
                        m.FlowRun.started_by_trigger_id.in_([first.id, second.id])
                    )
                )
            ).scalars()
        )
    assert len(runs) == 1
    assert runs[0].trigger_key == f"github:d-2:flow:{first.flow_id}"


async def test_an_agent_webhook_body_past_the_cap_is_refused_too(
    app_session: AppSessionFactory,
) -> None:
    """The cap holds for every webhook, read before any session opens."""
    from tests.api.test_webhooks_endpoint import _webhook_trigger

    tenant = uuid.uuid4()
    agent_id, token, _headers = await _webhook_trigger(app_session, tenant)
    big = b'{"x": "' + b"a" * MAX_BODY_BYTES + b'"}'
    status, _answer = await _post(token, big, headers={"Content-Type": "application/json"})
    assert status == 413
    async with app_session(tenant) as db:
        started = await db.scalar(select(m.AgentRun.id).where(m.AgentRun.agent_id == agent_id))
    assert started is None


async def test_a_json_null_webhook_body_starts_with_an_empty_event(
    app_session: AppSessionFactory,
) -> None:
    trigger = await _flow_trigger(app_session, "webhook")
    assert trigger.webhook_token is not None
    status, _answer = await _post(
        trigger.webhook_token, b"null", headers={"Content-Type": "application/json"}
    )
    assert status == 202
    (run,) = await _runs(app_session, trigger)
    assert run.context["event"] == {}

"""An event trigger's precondition ("Only start if ..."): saved stripped, at
most 1,000 characters, "" removes it, and only an event trigger a capa polls
or pushes takes one -- through the trigger API and the Copilot alike."""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator, Iterator
from typing import Any

import pytest
from asgi_lifespan import LifespanManager
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select

from oc8 import models as m
from oc8.auth import get_identity_provider
from oc8.copilot.builder import operation_texts
from oc8.copilot.builder_ops import BuilderInvalid, flat_operations
from oc8.copilot.capabilities import TriggerCreate, apply_operation, parse_operations
from oc8.events import sources
from oc8.events.sources import PollResult
from oc8.main import create_app
from oc8.triggers.service import (
    MAX_PRECONDITION_CHARS,
    InvalidTriggerConfig,
    create_trigger,
    update_trigger,
)
from tests.conftest import AppSessionFactory
from tests.events.polled import EVENT_TYPE, FakePoller, Polled, polled_setup, register, use_kek

pytestmark = pytest.mark.asyncio


def _never(*_args: Any) -> PollResult:
    raise AssertionError("not polled in these tests")


@pytest.fixture(autouse=True)
def _kek(monkeypatch: pytest.MonkeyPatch) -> None:
    use_kek(monkeypatch)


@pytest.fixture(autouse=True)
def _own_pollers() -> Iterator[None]:
    saved = dict(sources._POLLERS)
    yield
    sources._POLLERS.clear()
    sources._POLLERS.update(saved)


@pytest.fixture
async def polled(app_session: AppSessionFactory) -> Polled:
    setup = await polled_setup(app_session)
    register(setup, FakePoller(_never))
    return setup


async def _event_trigger(db: Any, polled: Polled, **extra: Any) -> m.Trigger:
    return await create_trigger(
        db,
        tenant_id=polled.tenant,
        agent_id=polled.agent_id,
        kind="event",
        task_text="Sort the mail",
        event_source=polled.source,
        event_type=EVENT_TYPE,
        event_target_credential_id=polled.credential_id,
        **extra,
    )


async def test_precondition_saved_trimmed_and_capped(
    app_session: AppSessionFactory, polled: Polled
) -> None:
    assert MAX_PRECONDITION_CHARS == 1000
    async with app_session(polled.tenant) as db:
        trigger = await _event_trigger(db, polled, precondition="  it is an invoice \n")
        assert trigger.precondition == "it is an invoice"
        trigger_id = trigger.id

    async with app_session(polled.tenant) as db:
        with pytest.raises(InvalidTriggerConfig):
            await _event_trigger(db, polled, precondition="x" * 1001)

    async with app_session(polled.tenant) as db:
        # Exactly the cap, with whitespace around it, is fine.
        trigger = await _event_trigger(db, polled, precondition=f"  {'y' * 1000}  ")
        assert trigger.precondition == "y" * 1000

    async with app_session(polled.tenant) as db:
        trigger = await _event_trigger(db, polled, precondition="   ")
        assert trigger.precondition is None

    async with app_session(polled.tenant) as db:
        with pytest.raises(InvalidTriggerConfig):
            await create_trigger(
                db,
                tenant_id=polled.tenant,
                agent_id=polled.agent_id,
                kind="cron",
                task_text="Daily",
                cron_expression="0 7 * * *",
                precondition="it is Monday",
            )
    async with app_session(polled.tenant) as db:
        with pytest.raises(InvalidTriggerConfig):
            await create_trigger(
                db,
                tenant_id=polled.tenant,
                agent_id=polled.agent_id,
                kind="webhook",
                task_text="Hook",
                precondition="it is Monday",
            )

    # Update: None keeps it, "" removes it, too long is refused.
    async with app_session(polled.tenant) as db:
        trigger = await db.get(m.Trigger, trigger_id)
        assert trigger is not None
        await update_trigger(db, trigger, task_text="Sort it")
        assert trigger.precondition == "it is an invoice"
        with pytest.raises(InvalidTriggerConfig):
            await update_trigger(db, trigger, precondition="z" * 1001)
        assert trigger.precondition == "it is an invoice"
        await update_trigger(db, trigger, precondition=" it is a reminder ")
        assert trigger.precondition == "it is a reminder"
        await update_trigger(db, trigger, precondition="")
        assert trigger.precondition is None

    async with app_session(polled.tenant) as db:
        cron = await create_trigger(
            db,
            tenant_id=polled.tenant,
            agent_id=polled.agent_id,
            kind="cron",
            task_text="Daily",
            cron_expression="0 7 * * *",
        )
        with pytest.raises(InvalidTriggerConfig):
            await update_trigger(db, cron, precondition="it is Monday")
        # Removing one it never had is no change, and allowed.
        await update_trigger(db, cron, precondition="")
        assert cron.precondition is None


# --- the API ------------------------------------------------------------------


@pytest.fixture
async def client() -> AsyncIterator[AsyncClient]:
    app = create_app()
    async with LifespanManager(app):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
            yield c


def _headers(tenant: uuid.UUID) -> dict[str, str]:
    token = get_identity_provider().mint(tenant_id=tenant, subject="dev-user", role="org_admin")
    return {"Authorization": f"Bearer {token}"}


async def test_the_api_saves_shows_and_refuses_a_precondition(
    client: AsyncClient, polled: Polled
) -> None:
    body = {
        "kind": "event",
        "taskText": "Sort the mail",
        "eventSource": polled.source,
        "eventType": EVENT_TYPE,
    }
    url = f"/api/v1/agents/{polled.agent_id}/triggers"
    too_long = await client.post(
        url, json={**body, "precondition": "x" * 1001}, headers=_headers(polled.tenant)
    )
    assert too_long.status_code == 422, too_long.text

    created = await client.post(
        url, json={**body, "precondition": " it is an invoice "}, headers=_headers(polled.tenant)
    )
    assert created.status_code == 201, created.text
    assert created.json()["precondition"] == "it is an invoice"
    trigger_id = created.json()["id"]

    refused = await client.patch(
        f"/api/v1/triggers/{trigger_id}",
        json={"precondition": "y" * 1001},
        headers=_headers(polled.tenant),
    )
    assert refused.status_code == 422, refused.text

    cleared = await client.patch(
        f"/api/v1/triggers/{trigger_id}", json={"precondition": ""}, headers=_headers(polled.tenant)
    )
    assert cleared.status_code == 200, cleared.text
    assert cleared.json()["precondition"] is None

    cron = await client.post(
        url,
        json={
            "kind": "cron",
            "taskText": "Daily",
            "cronExpression": "0 7 * * *",
            "precondition": "it is Monday",
        },
        headers=_headers(polled.tenant),
    )
    assert cron.status_code == 422, cron.text


# --- the Copilot --------------------------------------------------------------


def _operation(polled: Polled, **extra: Any) -> dict[str, Any]:
    return {
        "type": "trigger.create",
        "agentId": str(polled.agent_id),
        "kind": "event",
        "taskText": "Sort the mail",
        "eventSource": polled.source,
        "eventType": EVENT_TYPE,
        **extra,
    }


async def test_copilot_trigger_create_sets_precondition(
    app_session: AppSessionFactory, polled: Polled
) -> None:
    async with app_session(polled.tenant) as db:
        await apply_operation(
            db, tenant_id=polled.tenant, data=_operation(polled, precondition=" it is an invoice ")
        )

    async with app_session(polled.tenant) as db:
        trigger = await db.scalar(select(m.Trigger).where(m.Trigger.agent_id == polled.agent_id))
        assert trigger is not None
        assert trigger.precondition == "it is an invoice"


async def test_the_copilot_is_refused_a_precondition_the_api_refuses(
    app_session: AppSessionFactory, polled: Polled
) -> None:
    # Refused when proposed: the person confirms a card that shows it.
    with pytest.raises(ValueError):
        parse_operations([_operation(polled, precondition="x" * 1001)])
    with pytest.raises(ValueError):
        parse_operations(
            [
                {
                    "type": "trigger.create",
                    "agentId": str(polled.agent_id),
                    "kind": "cron",
                    "taskText": "Daily",
                    "cronExpression": "0 7 * * *",
                    "precondition": "it is Monday",
                }
            ]
        )
    [operation] = parse_operations([_operation(polled, precondition="  ")])
    assert isinstance(operation, TriggerCreate) and operation.precondition is None


async def test_the_precondition_is_read_by_the_secret_gate_and_the_flat_builder() -> None:
    operation = TriggerCreate.model_validate(
        {
            "type": "trigger.create",
            "agentId": str(uuid.uuid4()),
            "kind": "event",
            "taskText": "Sort the mail",
            "eventSource": "mail",
            "eventType": "mail.received",
            "precondition": "it mentions sk-live-123",
        }
    )
    assert "it mentions sk-live-123" in operation_texts(operation)

    ops = flat_operations(
        {
            "departmentId": str(uuid.uuid4()),
            "name": "Sorter",
            "mission": "Sort the mail",
            "eventSource": "mail",
            "eventType": "mail.received",
            "precondition": "it is an invoice",
        },
        frame=None,
    )
    trigger = next(op for op in ops if op["type"] == "trigger.create")
    assert trigger["precondition"] == "it is an invoice"

    with pytest.raises(BuilderInvalid) as refused:
        flat_operations(
            {
                "departmentId": str(uuid.uuid4()),
                "name": "Sorter",
                "mission": "Sort the mail",
                "precondition": "it is an invoice",
            },
            frame=None,
        )
    assert refused.value.code == "precondition_without_event"


async def test_a_raw_precondition_over_4000_characters_is_refused_by_the_schema(
    client: AsyncClient, polled: Polled
) -> None:
    from oc8.schemas.requests import CreateTriggerRequest, UpdateTriggerRequest

    for model in (CreateTriggerRequest, UpdateTriggerRequest):
        assert model.model_fields["precondition"].metadata, model
    resp = await client.post(
        f"/api/v1/agents/{polled.agent_id}/triggers",
        json={
            "kind": "event",
            "taskText": "Sort the mail",
            "eventSource": polled.source,
            "eventType": EVENT_TYPE,
            "precondition": " " * 4001,
        },
        headers=_headers(polled.tenant),
    )
    assert resp.status_code == 422
    with pytest.raises(ValueError):
        parse_operations([_operation(polled, precondition=" " * 4001)])
    # Whitespace within the raw cap is stripped as before.
    [operation] = parse_operations([_operation(polled, precondition=" " * 3999)])
    assert isinstance(operation, TriggerCreate) and operation.precondition is None


async def test_the_copilot_card_shows_the_condition(app_session: AppSessionFactory) -> None:
    import datetime as dt

    from oc8.api.v1.copilot_builder import builder_dto
    from oc8.copilot.builder import load_steps
    from tests.copilot.builder_helpers import builder_office, invoice_checker_ops, propose_as_admin

    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        office = await builder_office(db, tenant)
        ops = [
            *invoice_checker_ops(office),
            {
                "type": "trigger.create",
                "agentRef": "$new",
                "kind": "event",
                "taskText": "Sort the mail",
                "eventSource": "mail",
                "eventType": "mail.received",
                "precondition": "it is an invoice",
            },
        ]
        proposal = await propose_as_admin(
            db, office, ops, now=dt.datetime(2026, 11, 20, 9, 0, tzinfo=dt.UTC)
        )
        steps = await load_steps(db, proposal)
        shown = await builder_dto(
            db, proposal, steps, may_create=True, read_only=False, show_mission=True
        )
        hidden = await builder_dto(
            db, proposal, steps, may_create=False, read_only=True, show_mission=False
        )
    event = next(t for t in shown.triggers if t.kind == "event")
    assert event.precondition == "it is an invoice"
    # Free text like the task: only for whoever may see the mission.
    assert next(t for t in hidden.triggers if t.kind == "event").precondition is None

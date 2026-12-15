"""Review focus 3: a flow a trigger started acts as the trigger's creator for
reach, but its stage runs reach the creator's OWN accounts only when the
creator let the trigger act for them (`acts_for_creator`) and the stage's
agent is the one they confirmed (its fingerprint holds). An anonymous
webhook POST never lends anybody's account. Stage runs carry the trigger
(`trigger_id`), and every personal-account path checks it
(`connections.access.schedule_confirmed`)."""

from __future__ import annotations

import uuid
from typing import Any

import pytest
from sqlalchemy import select

from oc8 import models as m
from oc8.connections.access import (
    ConnectionRequired,
    binding_fingerprint,
    resolve_tool_access,
    trigger_fingerprint,
)
from oc8.connections.acting import TRIGGER_WITHOUT_PERSON, ActingPerson, resolve_acting_person
from oc8.runtime.person import whose_run
from tests.conftest import AppSessionFactory
from tests.connections.test_schedule_confirmation import _world

pytestmark = pytest.mark.asyncio


async def _flow_trigger(
    app_session: AppSessionFactory,
    agent: m.Agent,
    creator: uuid.UUID,
    kind: str,
    *,
    acts_for_creator: bool = False,
) -> uuid.UUID:
    """A trigger on a flow, set up by `creator`; an event trigger listens
    through `agent` and is stamped as its creator saved it."""
    async with app_session(agent.tenant_id) as db:
        flow = m.Flow(tenant_id=agent.tenant_id, name=f"F {uuid.uuid4().hex[:6]}")
        db.add(flow)
        await db.flush()
        trigger = m.Trigger(
            tenant_id=agent.tenant_id,
            flow_id=flow.id,
            kind=kind,
            created_by_member_id=creator,
            acts_for_creator=acts_for_creator,
        )
        if kind == "cron":
            trigger.cron_expression = "0 8 * * *"
        elif kind == "webhook":
            trigger.webhook_token = f"tok-{uuid.uuid4().hex}"
        else:
            trigger.agent_id = agent.id
            trigger.event_source = "github"
            trigger.event_type = "push"
        db.add(trigger)
        await db.flush()
        trigger.access_fingerprint = await trigger_fingerprint(db, trigger)
        return trigger.id


def _stage_context(anna: uuid.UUID, trigger_id: uuid.UUID | None) -> dict[str, Any]:
    """What a flow's agent stage puts on its run (`flow_agent_stage._run_context`)."""
    ctx: dict[str, Any] = {"originating_operator": "anna@acme.test", "on_behalf_of": str(anna)}
    if trigger_id is not None:
        ctx["trigger_id"] = str(trigger_id)
    return ctx


async def _resolve(
    app_session: AppSessionFactory, agent: m.Agent, conn_id: uuid.UUID, context: dict[str, Any]
) -> Any:
    async with app_session(agent.tenant_id) as db:
        run = m.AgentRun(
            tenant_id=agent.tenant_id, agent_id=agent.id, source="flow", context=context
        )
        db.add(run)
        await db.flush()
        conn = await db.get(m.McpConnection, conn_id)
        live = await db.get(m.Agent, agent.id)
        assert conn is not None and live is not None
        return await resolve_tool_access(db, run=run, agent=live, conn=conn)


async def test_a_flow_an_anonymous_webhook_started_never_uses_the_creators_account(
    app_session: AppSessionFactory,
) -> None:
    agent, anna, conn = await _world(app_session)
    # A flow Anna started by hand acts through her own account.
    assert (await _resolve(app_session, agent, conn, _stage_context(anna, None))).on_behalf_of == (
        anna
    )
    for acts in (False, True):
        trigger_id = await _flow_trigger(app_session, agent, anna, "webhook", acts_for_creator=acts)
        with pytest.raises(ConnectionRequired):
            await _resolve(app_session, agent, conn, _stage_context(anna, trigger_id))


async def test_a_flow_schedule_never_uses_the_creators_account(
    app_session: AppSessionFactory,
) -> None:
    """Not even with `acts_for_creator`: a schedule on a flow names no agent
    its creator confirmed."""
    agent, anna, conn = await _world(app_session)
    for acts in (False, True):
        trigger_id = await _flow_trigger(app_session, agent, anna, "cron", acts_for_creator=acts)
        with pytest.raises(ConnectionRequired):
            await _resolve(app_session, agent, conn, _stage_context(anna, trigger_id))


async def test_a_flow_trigger_acts_for_nobody_without_the_creators_say_so(
    app_session: AppSessionFactory,
) -> None:
    """A run carrying only a flow's trigger (a schedule included, unlike an
    agent's) acts for its creator only with `acts_for_creator`, in Python
    and in SQL alike."""
    agent, anna, _conn = await _world(app_session)
    closed = await _flow_trigger(app_session, agent, anna, "cron")
    opened = await _flow_trigger(app_session, agent, anna, "cron", acts_for_creator=True)
    async with app_session(agent.tenant_id) as db:
        for trigger_id, expected, subject in (
            (closed, ActingPerson(None, TRIGGER_WITHOUT_PERSON), None),
            (opened, ActingPerson(anna), "anna@acme.test"),
        ):
            run = m.AgentRun(
                tenant_id=agent.tenant_id,
                agent_id=agent.id,
                source="flow",
                context={"trigger_id": str(trigger_id)},
            )
            db.add(run)
            await db.flush()
            assert await resolve_acting_person(db, run) == expected
            assert (await whose_run(db, run)).person == subject


async def test_a_capa_event_flow_lends_the_account_only_with_say_so_and_to_its_agent(
    app_session: AppSessionFactory,
) -> None:
    agent, anna, conn = await _world(app_session)
    closed = await _flow_trigger(app_session, agent, anna, "event")
    opened = await _flow_trigger(app_session, agent, anna, "event", acts_for_creator=True)

    with pytest.raises(ConnectionRequired):
        await _resolve(app_session, agent, conn, _stage_context(anna, closed))
    access = await _resolve(app_session, agent, conn, _stage_context(anna, opened))
    assert access.on_behalf_of == anna

    # Another agent of the flow is not what Anna confirmed.
    async with app_session(agent.tenant_id) as db:
        other = m.Agent(tenant_id=agent.tenant_id, department_id=agent.department_id, name="B")
        db.add(other)
        await db.flush()
        stage_agent = await db.get(m.Agent, other.id)
    assert stage_agent is not None
    with pytest.raises(ConnectionRequired):
        await _resolve(app_session, stage_agent, conn, _stage_context(anna, opened))

    # Nor the listening agent once it changed since Anna saved the trigger.
    async with app_session(agent.tenant_id) as db:
        live = await db.get(m.Agent, agent.id)
        assert live is not None
        live.current_version_id = uuid.uuid4()
    with pytest.raises(ConnectionRequired):
        await _resolve(app_session, agent, conn, _stage_context(anna, opened))


async def test_a_personal_fixed_binding_is_refused_to_a_webhook_started_flow(
    app_session: AppSessionFactory,
) -> None:
    agent, anna, conn = await _world(app_session)
    async with app_session(agent.tenant_id) as db:
        live = await db.get(m.Agent, agent.id)
        assert live is not None
        annas = await db.scalar(
            select(m.OAuthConnection.id).where(m.OAuthConnection.owner_member_id == anna)
        )
        db.add(
            m.AgentToolAccess(
                tenant_id=agent.tenant_id,
                agent_id=agent.id,
                tool_key="microsoft365",
                mode="fixed",
                oauth_connection_id=annas,
                set_by_member_id=anna,
                binding_fingerprint=await binding_fingerprint(
                    db, live, "microsoft365", version_id=live.current_version_id
                ),
            )
        )
    assert (await _resolve(app_session, agent, conn, _stage_context(anna, None))).on_behalf_of == (
        anna
    )
    trigger_id = await _flow_trigger(app_session, agent, anna, "webhook", acts_for_creator=True)
    with pytest.raises(ConnectionRequired):
        await _resolve(app_session, agent, conn, _stage_context(anna, trigger_id))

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


# ------------------------------------------------------------------ end to end


async def _webhook_flow(
    app_session: AppSessionFactory, stage: Any, start_data: dict[str, Any] | None = None
) -> tuple[m.Agent, uuid.UUID, uuid.UUID, str]:
    """Anna may start the agent and has her own Microsoft account; she set up
    a webhook (no `acts_for_creator`) on a flow whose stage `stage(agent_id)`
    builds. (agent, anna, connection id, webhook token)."""
    from oc8.authz.permissions import RUN_START
    from tests.collab.test_flow_agent_stage import _spec
    from tests.events.polled import organisation

    agent, anna, conn = await _world(app_session)
    tenant = agent.tenant_id
    await organisation(app_session, tenant)
    token = f"tok-{uuid.uuid4().hex}"
    async with app_session(tenant) as db:
        role = m.Role(tenant_id=tenant, name=f"r-{uuid.uuid4().hex[:8]}", kind="human")
        db.add(role)
        await db.flush()
        db.add(m.RolePermission(tenant_id=tenant, role_id=role.id, permission=RUN_START))
        member = await db.get(m.OrgMember, anna)
        assert member is not None
        member.role_id = role.id
        db.add(
            m.OrgMemberDepartment(
                tenant_id=tenant,
                member_id=anna,
                department_id=agent.department_id,
                seat_role="dept_viewer",
                flow_manage=True,
            )
        )
        flow = m.Flow(tenant_id=tenant, name=f"F {uuid.uuid4().hex[:6]}")
        db.add(flow)
        await db.flush()
        version = m.FlowVersion(
            tenant_id=tenant,
            flow_id=flow.id,
            semver="1.0.0",
            spec=_spec(agent.department_id, stage(agent.id)),
            artifact_hash=b"\x00" * 32,
            department_id=agent.department_id,
        )
        db.add(version)
        await db.flush()
        flow.current_version_id = version.id
        db.add(
            m.Trigger(
                tenant_id=tenant,
                flow_id=flow.id,
                kind="webhook",
                webhook_token=token,
                created_by_member_id=anna,
                event_config={"startData": start_data} if start_data else {},
            )
        )
    return agent, anna, conn, token


async def _post_and_settle(token: str, body: dict[str, Any]) -> None:
    from asgi_lifespan import LifespanManager
    from httpx import ASGITransport, AsyncClient

    from oc8.main import create_app
    from tests.collab.test_flow_for_each_stage import _idle

    app = create_app()
    async with LifespanManager(app):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
            r = await c.post(f"/api/v1/webhooks/{token}", json=body)
            assert r.status_code == 202, r.text
            assert r.json() == {"status": "accepted"}
    await _idle()


async def _resolve_run(
    app_session: AppSessionFactory,
    agent: m.Agent,
    conn_id: uuid.UUID,
    source: str,
    *,
    without_trigger: bool = False,
) -> Any:
    """Account selection for the agent's one `source` run, as the runtime
    makes it -- or, for comparison, for the same run without its trigger."""
    async with app_session(agent.tenant_id) as db:
        run = await db.scalar(
            select(m.AgentRun).where(m.AgentRun.agent_id == agent.id, m.AgentRun.source == source)
        )
        assert run is not None, f"no {source} run started"
        if without_trigger:
            run.context = {k: v for k, v in run.context.items() if k != "trigger_id"}
        else:
            assert run.context["trigger_id"]
        conn = await db.get(m.McpConnection, conn_id)
        live = await db.get(m.Agent, agent.id)
        assert conn is not None and live is not None
        try:
            return await resolve_tool_access(db, run=run, agent=live, conn=conn)
        finally:
            await db.rollback()


@pytest.mark.usefixtures("redis_url")
async def test_a_webhook_post_never_lends_the_creators_account_to_an_agent_stage(
    app_session: AppSessionFactory,
) -> None:
    from tests.collab.test_flow_agent_stage import _agent_stage

    agent, anna, conn, token = await _webhook_flow(
        app_session, lambda agent_id: _agent_stage("rate", agent_id)
    )
    await _post_and_settle(token, {"customer": "ACME"})

    with pytest.raises(ConnectionRequired):
        await _resolve_run(app_session, agent, conn, "flow")
    # The same run without its trigger would have used Anna's own account.
    access = await _resolve_run(app_session, agent, conn, "flow", without_trigger=True)
    assert access.on_behalf_of == anna


@pytest.mark.usefixtures("redis_url")
async def test_a_webhook_post_never_lends_the_creators_account_to_a_for_each_item(
    app_session: AppSessionFactory,
) -> None:
    from tests.collab.test_flow_for_each_stage import _for_each

    agent, anna, conn, token = await _webhook_flow(
        app_session,
        lambda agent_id: _for_each("each", agent_id, "rows", "Rate {{item}}"),
        {"map": {"rows": "$.event.rows"}},
    )
    await _post_and_settle(token, {"rows": ["a", "b"]})

    with pytest.raises(ConnectionRequired):
        await _resolve_run(app_session, agent, conn, "batch")
    access = await _resolve_run(app_session, agent, conn, "batch", without_trigger=True)
    assert access.on_behalf_of == anna

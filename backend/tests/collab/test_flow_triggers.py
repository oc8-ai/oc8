"""`start_flow_from_trigger`: the one start every flow trigger goes through.
It refuses an archived or unpublished flow, starts as the trigger's creator
after re-checking their reach (pausing the trigger and telling the creator
and the flow's managers when it is lost), caps a trigger's open runs, starts
each key at most once, and builds the start data from the event."""

from __future__ import annotations

import datetime as dt
import uuid
from typing import Any

import pytest
from sqlalchemy import delete, func, select

from oc8 import models as m
from oc8.authz.permissions import RUN_START
from oc8.collab import flow_agent_stage, flow_triggers
from oc8.collab.flow_context import (
    EVENT_FIELDS_KEY,
    TRIGGER_DEPTH_KEY,
    TRIGGER_ID_KEY,
    stage_state,
)
from oc8.collab.flow_triggers import (
    CREATOR_GONE,
    CREATOR_REACH_LOST,
    CREATOR_TOKEN_ONLY,
    DUPLICATE,
    FLOW_ARCHIVED,
    FLOW_MISSING,
    FLOW_NOT_PUBLISHED,
    MAX_OPEN_RUNS,
    MAX_START_DATA_BYTES,
    MAX_TRIGGER_DEPTH,
    START_DATA_TOO_LARGE,
    TOO_DEEP,
    TOO_MANY_OPEN_RUNS,
    TRIGGER_DISABLED,
    TRIGGER_PAUSED_KIND,
    Skip,
    start_flow_from_trigger,
)
from tests.collab.test_flow_agent_stage import _agent_stage, _spec, _starter
from tests.conftest import AppSessionFactory
from tests.factories import _make_agent

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("redis_url")]


async def _setup(
    app_session: AppSessionFactory,
    *,
    start_data: dict[str, Any] | None = None,
    published: bool = True,
) -> tuple[m.Agent, m.OrgMember, m.Flow, m.Trigger]:
    """A published agent, a member who may start it, a flow of the agent's
    department whose one stage runs it, and a schedule on the flow the member
    created, who manages that department's flows."""
    agent = await _make_agent(app_session, status="idle")
    async with app_session(agent.tenant_id) as db:
        member = await _starter(db, agent, flow_manage=True)
        flow = m.Flow(tenant_id=agent.tenant_id, name=f"Deals {uuid.uuid4().hex[:6]}")
        db.add(flow)
        await db.flush()
        if published:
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
            kind="cron",
            cron_expression="0 * * * *",
            created_by_member_id=member.id,
            event_config={"startData": start_data} if start_data is not None else {},
        )
        db.add(trigger)
        await db.flush()
    return agent, member, flow, trigger


async def _fire(
    app_session: AppSessionFactory,
    trigger: m.Trigger,
    payload: Any = None,
    key: str | None = None,
    depth: int = 0,
) -> m.FlowRun | Skip:
    async with app_session(trigger.tenant_id) as db:
        row = await db.get(m.Trigger, trigger.id)
        assert row is not None
        return await start_flow_from_trigger(db, row, payload, key, depth)


async def _trigger(app_session: AppSessionFactory, trigger: m.Trigger) -> m.Trigger:
    async with app_session(trigger.tenant_id) as db:
        row = await db.get(m.Trigger, trigger.id)
        assert row is not None
        return row


async def _runs(app_session: AppSessionFactory, trigger: m.Trigger) -> list[m.FlowRun]:
    async with app_session(trigger.tenant_id) as db:
        return list(
            (
                await db.execute(
                    select(m.FlowRun).where(m.FlowRun.started_by_trigger_id == trigger.id)
                )
            ).scalars()
        )


# ------------------------------------------------------------------ starting


async def test_starts_the_flow_as_the_creator_with_the_event_as_start_data(
    app_session: AppSessionFactory,
) -> None:
    _agent, member, _flow, trigger = await _setup(
        app_session,
        start_data={"map": {"kunde": "$.event.from"}, "fixed": {"quelle": "mail"}},
    )
    run = await _fire(app_session, trigger, {"from": "a@b.de", "subject": "Offer"}, "cron:t:1", 2)
    assert isinstance(run, m.FlowRun)
    assert run.started_by == member.id
    assert run.started_by_trigger_id == trigger.id
    assert run.trigger_key == "cron:t:1"
    assert run.context["event"] == {"from": "a@b.de", "subject": "Offer"}
    assert run.context["kunde"] == "a@b.de"
    assert run.context["quelle"] == "mail"
    # Only the mapped field came from the event: it is fenced like the event.
    assert run.context[EVENT_FIELDS_KEY] == ["kunde"]
    assert run.context[TRIGGER_DEPTH_KEY] == 2
    assert run.context[TRIGGER_ID_KEY] == str(trigger.id)
    fresh = await _trigger(app_session, trigger)
    assert fresh.last_run_at is not None and fresh.last_skip_reason is None
    assert fresh.enabled is True


async def test_a_skip_reason_is_cleared_by_the_next_real_start(
    app_session: AppSessionFactory,
) -> None:
    _agent, _member, _flow, trigger = await _setup(app_session)
    async with app_session(trigger.tenant_id) as db:
        row = await db.get(m.Trigger, trigger.id)
        assert row is not None
        row.last_skip_reason = TOO_MANY_OPEN_RUNS
    assert isinstance(await _fire(app_session, trigger, {}, None), m.FlowRun)
    assert (await _trigger(app_session, trigger)).last_skip_reason is None


# ------------------------------------------------------------------ the flow


async def test_an_archived_flow_is_refused(app_session: AppSessionFactory) -> None:
    _agent, _member, flow, trigger = await _setup(app_session)
    async with app_session(trigger.tenant_id) as db:
        row = await db.get(m.Flow, flow.id)
        assert row is not None
        row.archived_at = dt.datetime.now(dt.UTC)
    assert await _fire(app_session, trigger, {}, "k") == Skip(FLOW_ARCHIVED)
    assert (await _trigger(app_session, trigger)).last_skip_reason == FLOW_ARCHIVED
    assert await _runs(app_session, trigger) == []


async def test_a_flow_without_a_published_version_is_refused(
    app_session: AppSessionFactory,
) -> None:
    _agent, _member, _flow, trigger = await _setup(app_session, published=False)
    assert await _fire(app_session, trigger, {}, "k") == Skip(FLOW_NOT_PUBLISHED)
    assert (await _trigger(app_session, trigger)).last_skip_reason == FLOW_NOT_PUBLISHED


async def test_a_missing_flow_is_refused(app_session: AppSessionFactory) -> None:
    _agent, _member, flow, trigger = await _setup(app_session, published=False)
    async with app_session(trigger.tenant_id) as db:
        await db.execute(delete(m.Flow).where(m.Flow.id == flow.id))
    assert await _fire(app_session, trigger, {}, "k") == Skip(FLOW_MISSING)


async def test_a_chain_past_the_depth_limit_is_refused(app_session: AppSessionFactory) -> None:
    _agent, _member, _flow, trigger = await _setup(app_session)
    assert isinstance(await _fire(app_session, trigger, {}, None, MAX_TRIGGER_DEPTH), m.FlowRun)
    assert await _fire(app_session, trigger, {}, None, MAX_TRIGGER_DEPTH + 1) == Skip(TOO_DEEP)


# ------------------------------------------------------------------ exactly once


async def test_the_same_key_starts_one_run(app_session: AppSessionFactory) -> None:
    _agent, _member, _flow, trigger = await _setup(app_session)
    first = await _fire(app_session, trigger, {"n": 1}, "webhook:t:abc")
    second = await _fire(app_session, trigger, {"n": 1}, "webhook:t:abc")
    assert isinstance(first, m.FlowRun)
    assert second == Skip(DUPLICATE)
    assert [r.id for r in await _runs(app_session, trigger)] == [first.id]
    # A duplicate is not news on the trigger.
    assert (await _trigger(app_session, trigger)).last_skip_reason is None


async def test_no_key_never_dedupes(app_session: AppSessionFactory) -> None:
    _agent, _member, _flow, trigger = await _setup(app_session)
    assert isinstance(await _fire(app_session, trigger, {}, None), m.FlowRun)
    assert isinstance(await _fire(app_session, trigger, {}, None), m.FlowRun)
    assert len(await _runs(app_session, trigger)) == 2


async def test_a_fire_that_commits_late_still_starts_its_first_stage(
    app_session: AppSessionFactory,
) -> None:
    """The fire starts the flow inside a savepoint. Its release is not the
    commit: a start that early finds no flow run, and the stage would stay
    `running` without a run until housekeeping starts it."""
    _agent, _member, _flow, trigger = await _setup(app_session)
    async with app_session(trigger.tenant_id) as db:
        row = await db.get(m.Trigger, trigger.id)
        assert row is not None
        assert isinstance(await start_flow_from_trigger(db, row, {}, None, 0), m.FlowRun)
        await flow_agent_stage.wait_idle()  # whatever was started before the commit
    await flow_agent_stage.wait_idle()
    (run,) = await _runs(app_session, trigger)
    assert stage_state(run, "rate").get("run_id") is not None


async def test_a_key_taken_after_the_pre_check_is_a_duplicate_in_a_savepoint(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two fires racing past the pre-check: the unique index refuses the
    second inside its savepoint, and the caller's transaction goes on."""
    _agent, _member, _flow, trigger = await _setup(app_session)
    first = await _fire(app_session, trigger, {}, "cron:t:race")
    assert isinstance(first, m.FlowRun)

    async def _never_taken(*_args: Any, **_kwargs: Any) -> bool:
        return False

    monkeypatch.setattr(flow_triggers, "_key_taken", _never_taken)
    async with app_session(trigger.tenant_id) as db:
        row = await db.get(m.Trigger, trigger.id)
        assert row is not None
        assert await start_flow_from_trigger(db, row, {}, "cron:t:race", 0) == Skip(DUPLICATE)
        # Still usable: the savepoint, not the transaction, was rolled back.
        assert await db.scalar(select(func.count()).select_from(m.FlowRun)) is not None
    assert len(await _runs(app_session, trigger)) == 1


# ------------------------------------------------------------------ flood cap


async def test_a_trigger_starts_at_most_its_cap_of_open_runs(
    app_session: AppSessionFactory,
) -> None:
    _agent, _member, _flow, trigger = await _setup(app_session)
    for n in range(MAX_OPEN_RUNS):
        assert isinstance(await _fire(app_session, trigger, {}, f"k{n}"), m.FlowRun)
    assert await _fire(app_session, trigger, {}, "over") == Skip(TOO_MANY_OPEN_RUNS)
    assert (await _trigger(app_session, trigger)).last_skip_reason == TOO_MANY_OPEN_RUNS
    assert (await _trigger(app_session, trigger)).enabled is True
    # One ends: there is room again.
    async with app_session(trigger.tenant_id) as db:
        run = (
            await db.execute(
                select(m.FlowRun).where(m.FlowRun.started_by_trigger_id == trigger.id).limit(1)
            )
        ).scalar_one()
        run.status = "completed"
    assert isinstance(await _fire(app_session, trigger, {}, "again"), m.FlowRun)


# ------------------------------------------------------------------ who starts


async def _manager(app_session: AppSessionFactory, tenant_id: uuid.UUID, role: str) -> uuid.UUID:
    """A member without an assigned role, last seen with token role `role`."""
    async with app_session(tenant_id) as db:
        member = m.OrgMember(
            tenant_id=tenant_id,
            subject=f"s-{uuid.uuid4().hex[:8]}",
            subject_uuid=uuid.uuid4(),
            last_token_role=role,
        )
        db.add(member)
        await db.flush()
        return member.id


async def _told(app_session: AppSessionFactory, trigger: m.Trigger) -> set[uuid.UUID]:
    async with app_session(trigger.tenant_id) as db:
        return set(
            (
                await db.execute(
                    select(m.MemberNotification.member_id).where(
                        m.MemberNotification.kind == TRIGGER_PAUSED_KIND,
                        m.MemberNotification.subject_id == trigger.id,
                    )
                )
            ).scalars()
        )


async def test_lost_reach_skips_pauses_and_tells_the_creator_and_flow_managers(
    app_session: AppSessionFactory,
) -> None:
    _agent, member, _flow, trigger = await _setup(app_session)
    admin = await _manager(app_session, trigger.tenant_id, "org_admin")
    bystander = await _manager(app_session, trigger.tenant_id, "member")
    async with app_session(trigger.tenant_id) as db:
        await db.execute(
            delete(m.RolePermission).where(
                m.RolePermission.role_id == member.role_id,
                m.RolePermission.permission == RUN_START,
            )
        )
    assert await _fire(app_session, trigger, {}, "k") == Skip(CREATOR_REACH_LOST)
    fresh = await _trigger(app_session, trigger)
    assert fresh.enabled is False and fresh.last_skip_reason == CREATOR_REACH_LOST
    told = await _told(app_session, trigger)
    assert {member.id, admin} <= told and bystander not in told
    assert await _runs(app_session, trigger) == []


async def test_a_creator_who_left_pauses_the_trigger(app_session: AppSessionFactory) -> None:
    _agent, member, _flow, trigger = await _setup(app_session)
    admin = await _manager(app_session, trigger.tenant_id, "org_admin")
    async with app_session(trigger.tenant_id) as db:
        row = await db.get(m.OrgMember, member.id)
        assert row is not None
        row.deleted_at = dt.datetime.now(dt.UTC)
    assert await _fire(app_session, trigger, {}, "k") == Skip(CREATOR_GONE)
    fresh = await _trigger(app_session, trigger)
    assert fresh.enabled is False and fresh.last_skip_reason == CREATOR_GONE
    # The one who left is not told; the managers are.
    assert await _told(app_session, trigger) == {admin}


async def test_a_trigger_without_a_creator_pauses(app_session: AppSessionFactory) -> None:
    _agent, _member, _flow, trigger = await _setup(app_session)
    async with app_session(trigger.tenant_id) as db:
        row = await db.get(m.Trigger, trigger.id)
        assert row is not None
        row.created_by_member_id = None
    assert await _fire(app_session, trigger, {}, "k") == Skip(CREATOR_GONE)
    assert (await _trigger(app_session, trigger)).enabled is False


async def test_a_creator_whose_role_is_only_in_a_token_cannot_fire(
    app_session: AppSessionFactory,
) -> None:
    """No token stands behind a trigger's fire: a creator without an assigned
    role holds nothing here, whatever their last token said."""
    _agent, member, _flow, trigger = await _setup(app_session)
    async with app_session(trigger.tenant_id) as db:
        row = await db.get(m.OrgMember, member.id)
        assert row is not None
        row.role_id = None
        row.last_token_role = "org_admin"
    assert await _fire(app_session, trigger, {}, "k") == Skip(CREATOR_TOKEN_ONLY)
    fresh = await _trigger(app_session, trigger)
    assert fresh.enabled is False and fresh.last_skip_reason == CREATOR_TOKEN_ONLY
    assert member.id in await _told(app_session, trigger)


async def _lose_reach(app_session: AppSessionFactory, member: m.OrgMember) -> None:
    async with app_session(member.tenant_id) as db:
        await db.execute(
            delete(m.RolePermission).where(
                m.RolePermission.role_id == member.role_id,
                m.RolePermission.permission == RUN_START,
            )
        )


async def test_two_fires_after_reach_is_lost_tell_everyone_once(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The second fire finds the trigger paused under its lock: no second
    notice is written, and no second delivery is staged."""
    from oc8.notifications import service

    _agent, member, _flow, trigger = await _setup(app_session)
    admin = await _manager(app_session, trigger.tenant_id, "org_admin")
    await _lose_reach(app_session, member)
    notices: list[Any] = []
    deliveries: list[Any] = []
    real_notify, real_start = service.notify, service._start

    async def _notify(*args: Any, **kwargs: Any) -> None:
        notices.append(kwargs)
        await real_notify(*args, **kwargs)

    def _start(item: Any) -> None:
        deliveries.append(item)
        real_start(item)

    monkeypatch.setattr(service, "notify", _notify)
    monkeypatch.setattr(service, "_start", _start)
    assert await _fire(app_session, trigger, {}, "a") == Skip(CREATOR_REACH_LOST)
    assert await _fire(app_session, trigger, {}, "b") == Skip(TRIGGER_DISABLED)
    assert len(notices) == 1 and len(deliveries) == 1
    assert set(deliveries[0].member_ids) == {member.id, admin}
    fresh = await _trigger(app_session, trigger)
    # The repeat fire keeps the reason the pause gave.
    assert fresh.enabled is False and fresh.last_skip_reason == CREATOR_REACH_LOST


async def test_a_disabled_trigger_starts_nothing(app_session: AppSessionFactory) -> None:
    _agent, _member, _flow, trigger = await _setup(app_session)
    async with app_session(trigger.tenant_id) as db:
        row = await db.get(m.Trigger, trigger.id)
        assert row is not None
        row.enabled = False
    assert await _fire(app_session, trigger, {}, "k") == Skip(TRIGGER_DISABLED)
    assert await _runs(app_session, trigger) == []
    assert (await _trigger(app_session, trigger)).last_skip_reason is None


async def test_a_fire_holding_a_stale_row_sees_the_pause(app_session: AppSessionFactory) -> None:
    """The caller's row is refreshed under the lock: a copy read before
    another fire paused the trigger starts nothing."""
    _agent, _member, _flow, trigger = await _setup(app_session)
    async with app_session(trigger.tenant_id) as db:
        stale = await db.get(m.Trigger, trigger.id)
        assert stale is not None and stale.enabled is True
        async with app_session(trigger.tenant_id) as other:
            row = await other.get(m.Trigger, trigger.id)
            assert row is not None
            row.enabled = False
        assert await start_flow_from_trigger(db, stale, {}, None, 0) == Skip(TRIGGER_DISABLED)
    assert await _runs(app_session, trigger) == []


async def test_another_tenants_flow_manager_is_not_told(app_session: AppSessionFactory) -> None:
    _agent, member, _flow, trigger = await _setup(app_session)
    stranger = await _manager(app_session, uuid.uuid4(), "org_admin")
    await _lose_reach(app_session, member)
    assert await _fire(app_session, trigger, {}, "k") == Skip(CREATOR_REACH_LOST)
    told = await _told(app_session, trigger)
    assert member.id in told and stranger not in told


async def test_start_data_past_the_size_cap_is_skipped(app_session: AppSessionFactory) -> None:
    _agent, _member, _flow, trigger = await _setup(app_session)
    payload = {"body": "x" * MAX_START_DATA_BYTES}
    assert await _fire(app_session, trigger, payload, "big") == Skip(START_DATA_TOO_LARGE)
    fresh = await _trigger(app_session, trigger)
    assert fresh.last_skip_reason == START_DATA_TOO_LARGE and fresh.enabled is True
    assert await _runs(app_session, trigger) == []


# ------------------------------------------------------------------ stage runs


async def test_the_stage_runs_of_a_started_flow_carry_the_trigger(
    app_session: AppSessionFactory,
) -> None:
    """So every personal-account path checks the trigger's own rules
    (`connections.access.schedule_confirmed`), and its chain depth travels."""
    from oc8.collab import flow_agent_stage
    from oc8.collab.flow_context import FLOW_SOURCE

    agent, member, _flow, trigger = await _setup(app_session)
    run = await _fire(app_session, trigger, {}, None, 3)
    assert isinstance(run, m.FlowRun)
    await flow_agent_stage.wait_idle()

    async with app_session(trigger.tenant_id) as db:
        stage_run = await db.scalar(
            select(m.AgentRun).where(
                m.AgentRun.agent_id == agent.id, m.AgentRun.source == FLOW_SOURCE
            )
        )
    assert stage_run is not None
    assert stage_run.context["trigger_id"] == str(trigger.id)
    assert stage_run.context[TRIGGER_DEPTH_KEY] == 3
    assert stage_run.context["on_behalf_of"] == str(member.id)


async def test_a_triggered_flow_never_runs_an_agent_on_a_personal_subscription(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The runtime backstop of the manual-only guard: whatever version a
    triggered run executes, and whenever the model was bound, the stage
    fails readably instead of running unattended on the subscription."""
    import base64

    from oc8 import config
    from oc8.collab import flow_agent_stage
    from oc8.collab.flow_context import stage_state
    from oc8.credentials.service import create_credential

    monkeypatch.setattr(
        config.get_settings(),
        "secret_kek",
        base64.b64encode(bytes(range(32))).decode(),
        raising=False,
    )
    agent, _member, _flow, trigger = await _setup(app_session)
    async with app_session(trigger.tenant_id) as db:
        cred = await create_credential(
            db,
            tenant_id=trigger.tenant_id,
            name=f"cg-{uuid.uuid4().hex[:8]}",
            credential_type="openai_chatgpt_subscription",
            field_values={"oauth_connection_id": str(uuid.uuid4())},
        )
        mc = m.ModelConfig(
            tenant_id=trigger.tenant_id,
            provider="openai_chatgpt",
            model="gpt-5",
            credential_id=cred.id,
        )
        db.add(mc)
        await db.flush()
        live = await db.get(m.Agent, agent.id)
        assert live is not None
        live.model_config_id = mc.id

    run = await _fire(app_session, trigger, {}, None)
    assert isinstance(run, m.FlowRun)
    await flow_agent_stage.wait_idle()

    async with app_session(trigger.tenant_id) as db:
        fresh = await db.get(m.FlowRun, run.id)
        assert fresh is not None
        state = stage_state(fresh, "rate")
        started = await db.scalar(select(func.count()).where(m.AgentRun.agent_id == agent.id))
    assert state["status"] == "failed"
    assert "personal ChatGPT subscription" in state["error"]
    assert started == 0


@pytest.mark.parametrize("empty", [None, "", b""])
async def test_an_empty_event_starts_with_an_empty_object(
    app_session: AppSessionFactory, empty: Any
) -> None:
    _agent, _member, _flow, trigger = await _setup(app_session)
    run = await _fire(app_session, trigger, empty, None)
    assert isinstance(run, m.FlowRun)
    assert run.context["event"] == {}


async def test_a_paused_stage_agent_skips_for_now_and_never_pauses_the_trigger(
    app_session: AppSessionFactory,
) -> None:
    agent, _member, _flow, trigger = await _setup(app_session)
    async with app_session(agent.tenant_id) as db:
        row = await db.get(m.Agent, agent.id)
        assert row is not None
        row.pause_reason = "manual"
        row.paused_at = dt.datetime.now(dt.UTC)
    skipped = await _fire(app_session, trigger, {}, "k:paused")
    assert skipped == Skip(flow_triggers.AGENT_PAUSED)
    fresh = await _trigger(app_session, trigger)
    assert fresh.enabled is True and fresh.last_skip_reason == flow_triggers.AGENT_PAUSED
    assert await _told(app_session, trigger) == set()
    async with app_session(agent.tenant_id) as db:
        row = await db.get(m.Agent, agent.id)
        assert row is not None
        row.pause_reason = None
        row.paused_at = None
    run = await _fire(app_session, trigger, {}, "k:resumed")
    assert isinstance(run, m.FlowRun)


async def _two_stage_setup(
    app_session: AppSessionFactory,
) -> tuple[m.Agent, m.Trigger]:
    """`_setup`, with a second stage running an agent of another department,
    where the creator holds no seat (no reach); returns the first agent."""
    agent, _member, flow, trigger = await _setup(app_session)
    other = await _make_agent(app_session, tenant_id=agent.tenant_id, status="idle")
    async with app_session(agent.tenant_id) as db:
        version = m.FlowVersion(
            tenant_id=agent.tenant_id,
            flow_id=flow.id,
            semver="1.0.1",
            spec=_spec(
                agent.department_id,
                _agent_stage("rate", agent.id),
                {**_agent_stage("check", other.id), "after": "rate.completed"},
            ),
            artifact_hash=b"\x01" * 32,
            department_id=agent.department_id,
        )
        db.add(version)
        await db.flush()
        row = await db.get(m.Flow, flow.id)
        assert row is not None
        row.current_version_id = version.id
        paused = await db.get(m.Agent, agent.id)
        assert paused is not None
        paused.pause_reason = "manual"
        paused.paused_at = dt.datetime.now(dt.UTC)
    return agent, trigger


async def test_a_paused_agent_never_hides_lost_reach_to_another_at_fire(
    app_session: AppSessionFactory,
) -> None:
    _agent, trigger = await _two_stage_setup(app_session)
    skipped = await _fire(app_session, trigger, {}, "k:lost")
    assert skipped == Skip(CREATOR_REACH_LOST)
    fresh = await _trigger(app_session, trigger)
    assert fresh.enabled is False and fresh.last_skip_reason == CREATOR_REACH_LOST


async def test_a_paused_agent_never_hides_lost_reach_to_another_at_enable(
    app_session: AppSessionFactory,
) -> None:
    from oc8.triggers.service import InvalidTriggerConfig, update_trigger

    _agent, trigger = await _two_stage_setup(app_session)
    async with app_session(trigger.tenant_id) as db:
        row = await db.get(m.Trigger, trigger.id)
        assert row is not None
        row.enabled = False
    with pytest.raises(InvalidTriggerConfig, match="may no longer start"):
        async with app_session(trigger.tenant_id) as db:
            row = await db.get(m.Trigger, trigger.id)
            assert row is not None
            await update_trigger(db, row, enabled=True)
    assert (await _trigger(app_session, trigger)).enabled is False


async def test_a_trigger_waiting_only_on_a_paused_agent_may_be_switched_on(
    app_session: AppSessionFactory,
) -> None:
    from oc8.triggers.service import update_trigger

    agent, _member, _flow, trigger = await _setup(app_session)
    async with app_session(agent.tenant_id) as db:
        paused = await db.get(m.Agent, agent.id)
        assert paused is not None
        paused.pause_reason = "manual"
        row = await db.get(m.Trigger, trigger.id)
        assert row is not None
        row.enabled = False
    async with app_session(trigger.tenant_id) as db:
        row = await db.get(m.Trigger, trigger.id)
        assert row is not None
        await update_trigger(db, row, enabled=True)
    assert (await _trigger(app_session, trigger)).enabled is True

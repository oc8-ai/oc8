from __future__ import annotations

import datetime as dt
import uuid

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m
from oc8.agent.assistant import get_or_create_assistant
from oc8.chat.told import restricted_among
from oc8.copilot.followups import (
    cancel_followup,
    catch_up,
    fire_followup,
    max_active_followups,
    schedule_followup,
)
from oc8.copilot.profile import pause, resume
from oc8.copilot.responsibilities import close_responsibility, open_responsibility
from oc8.copilot.schedule import MAX_ACTIVE_FOLLOWUPS, FollowupRejected, FollowupSpec
from oc8.data_rights.pins import words_restricted
from oc8.tenants.activity import set_tenant_activity_gate
from tests.conftest import AppSessionFactory
from tests.copilot.helpers import copilot_seat, once_in_an_hour

SPEC = once_in_an_hour()


async def _world(app_session: AppSessionFactory, *, with_role: bool = True):  # type: ignore[no-untyped-def]
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        assistant = await get_or_create_assistant(db, tenant_id=tenant)
        seat = await copilot_seat(db, tenant, "lisa@example.com", with_role=with_role)
        r = await open_responsibility(
            db,
            tenant_id=tenant,
            member_id=seat.member_id,
            chat_session_id=seat.session_id,
            title="Offsite",
            goal="Keep the offsite on track",
            origin_channel=None,
            run_id=None,
            actor_agent_id=assistant.id,
            member_subject=seat.subject,
        )
        t = await schedule_followup(
            db,
            tenant_id=tenant,
            member_id=seat.member_id,
            responsibility_id=r.id,
            assistant_id=assistant.id,
            spec=SPEC,
            prompt="Check the venue replies",
            member_subject=seat.subject,
        )
        return tenant, seat.member_id, seat.session_id, r.id, t.id


async def planned_in_a_turn(app_session: AppSessionFactory) -> tuple[uuid.UUID, uuid.UUID]:
    """A follow-up that Oscar planned while he answered what the member wrote."""
    tenant, member_id, session_id, r_id, _t_id = await _world(app_session)
    async with app_session(tenant) as db:
        assistant = await get_or_create_assistant(db, tenant_id=tenant)
        turn = m.AgentRun(
            tenant_id=tenant,
            agent_id=assistant.id,
            agent_version_id=assistant.current_version_id,
            source="chat",
            state="done",
            context={
                "chat_session_id": str(session_id),
                "turn_role": "user",
                "for_member": str(member_id),
            },
        )
        db.add(turn)
        await db.flush()
        trigger = await schedule_followup(
            db,
            tenant_id=tenant,
            member_id=member_id,
            responsibility_id=r_id,
            assistant_id=assistant.id,
            spec=SPEC,
            prompt="Check the venue replies",
            member_subject="lisa@example.com",
            run_id=turn.id,
        )
        return tenant, trigger.id


async def test_fire_posts_followup_turn_and_enqueues_chat_run(
    app_session: AppSessionFactory, redis_url: str
) -> None:
    # redis_url: firing publishes the run to the queue.
    tenant, _member_id, session_id, r_id, t_id = await _world(app_session)
    async with app_session(tenant) as db:
        trigger = await db.get(m.Trigger, t_id)
        assert trigger is not None
        assert await fire_followup(db, trigger, tenant_id=tenant) == "fired"
    async with app_session(tenant) as db:
        msgs = (
            (await db.execute(select(m.ChatMessage).where(m.ChatMessage.session_id == session_id)))
            .scalars()
            .all()
        )
        assert [x.role for x in msgs] == ["followup"]
        run = (await db.execute(select(m.AgentRun).where(m.AgentRun.source == "chat"))).scalar_one()
        assert run.context["door"] == "followup"
        assert run.context["followup"]["responsibility_id"] == str(r_id)
        assert run.context["originating_operator"] == "lisa@example.com"
        assert "operator_role" not in run.context
        t = await db.get(m.Trigger, t_id)
        assert t is not None and t.enabled is False  # once-kind is spent


@pytest.mark.parametrize("whose", ["the text", "the title", "neither"])
async def test_a_follow_up_planned_by_a_restricted_run_is_restricted(
    app_session: AppSessionFactory, redis_url: str, whose: str
) -> None:
    """Its words are the turn itself, which no replay withholds from a model elsewhere."""
    tenant, _member_id, session_id, r_id, t_id = await _world(app_session)
    async with app_session(tenant) as db:
        trigger = await db.get_one(m.Trigger, t_id)
        duty = await db.get_one(m.Responsibility, r_id)
        runs = []
        for restricted in (whose == "the text", whose == "the title"):
            run = m.AgentRun(
                tenant_id=tenant,
                agent_id=trigger.agent_id,
                source="chat",
                state="done",
                context={"contains_restricted": restricted},
            )
            db.add(run)
            runs.append(run)
        await db.flush()
        trigger.written_by_run_id, duty.created_by_run_id = runs[0].id, runs[1].id
        planned = {run.id for run in runs}
        await db.flush()
        assert await fire_followup(db, trigger, tenant_id=tenant) == "fired"
    async with app_session(tenant) as db:
        [prompt] = await db.scalars(
            select(m.ChatMessage).where(m.ChatMessage.session_id == session_id)
        )
        [fired] = await db.scalars(select(m.AgentRun).where(m.AgentRun.id.not_in(planned)))
        assert prompt.restricted is (whose != "neither")
        assert bool(fired.context.get("contains_restricted")) is (whose != "neither")


@pytest.mark.parametrize("writer", ["unknown", "gone"])
@pytest.mark.parametrize(
    ("near", "restricted"),
    [
        ("nothing", False),
        ("a message of the chat", True),
        ("a run of the chat", True),
        ("another chat then", True),
        ("another chat later", False),
        ("a harmless run then", False),
        ("a run of nobody's then", True),
        ("a harmless run of nobody's then", False),
    ],
)
async def test_an_older_follow_up_nobody_knows_the_writer_of(
    app_session: AppSessionFactory, redis_url: str, writer: str, near: str, restricted: bool
) -> None:
    """Restricted only where such content was near: it would stop every older one."""
    tenant, member_id, session_id, r_id, t_id = await _world(app_session)
    async with app_session(tenant) as db:
        trigger = await db.get_one(m.Trigger, t_id)
        duty = await db.get_one(m.Responsibility, r_id)
        trigger.event_config = {}
        if writer == "gone":
            trigger.written_by_run_id = duty.created_by_run_id = uuid.uuid4()
        other = m.ChatSession(tenant_id=tenant, agent_id=trigger.agent_id, member_id=member_id)
        db.add(other)
        await db.flush()
        if near == "a message of the chat":
            db.add(
                m.ChatMessage(
                    tenant_id=tenant,
                    session_id=session_id,
                    role="assistant",
                    content="She is ill.",
                    restricted=True,
                )
            )
        elif near != "nothing":
            chat = session_id if near == "a run of the chat" else other.id
            if "nobody" in near:
                chat = uuid.uuid4()  # deleted, and the run does not say who wrote
            then = {"created_at": duty.created_at, "updated_at": trigger.created_at}
            db.add(
                m.AgentRun(
                    tenant_id=tenant,
                    agent_id=trigger.agent_id,
                    source="chat",
                    state="done",
                    context={
                        "chat_session_id": str(chat),
                        **({} if "nobody" in near else {"for_member": str(member_id)}),
                        "contains_restricted": "harmless" not in near,
                    },
                    **(then if near.endswith("then") else {}),
                )
            )
        await db.flush()
        assert await fire_followup(db, trigger, tenant_id=tenant) == "fired"
        prompt = await db.scalar(
            select(m.ChatMessage).where(
                m.ChatMessage.session_id == session_id, m.ChatMessage.role == "followup"
            )
        )
        assert prompt is not None and prompt.restricted is restricted


@pytest.mark.parametrize("restricted", [True, False])
async def test_a_follow_up_keeps_whether_it_holds_restricted_content(
    app_session: AppSessionFactory, redis_url: str, restricted: bool
) -> None:
    """Also when the run that planned it is gone, whatever the chat held since."""
    tenant, member_id, session_id, r_id, t_id = await _world(app_session)
    async with app_session(tenant) as db:
        assistant_id = (await db.get_one(m.Trigger, t_id)).agent_id
        assert assistant_id is not None
        run = m.AgentRun(
            tenant_id=tenant,
            agent_id=assistant_id,
            source="chat",
            state="done",
            context={"contains_restricted": restricted},
        )
        db.add(run)
        await db.flush()
        trigger = await schedule_followup(
            db,
            tenant_id=tenant,
            member_id=member_id,
            responsibility_id=r_id,
            assistant_id=assistant_id,
            spec=SPEC,
            prompt="Ask how Anna is",
            member_subject="lisa@example.com",
            run_id=run.id,
        )
        await db.delete(run)
        if not restricted:
            db.add(
                m.ChatMessage(
                    tenant_id=tenant,
                    session_id=session_id,
                    role="assistant",
                    content="She is ill.",
                    restricted=True,
                )
            )
        await db.flush()
        assert await fire_followup(db, trigger, tenant_id=tenant) == "fired"
        prompt = await db.scalar(
            select(m.ChatMessage).where(
                m.ChatMessage.session_id == session_id, m.ChatMessage.role == "followup"
            )
        )
        assert prompt is not None and prompt.restricted is restricted
        assert await restricted_among(db, [prompt]) == ({prompt.id} if restricted else set())


async def test_without_its_chat_a_plan_goes_by_every_run_that_may_be_the_members(
    app_session: AppSessionFactory,
) -> None:
    tenant, _member_id, _session_id, r_id, t_id = await _world(app_session)
    async with app_session(tenant) as db:
        duty = await db.get_one(m.Responsibility, r_id)
        wrote = [(None, duty.created_at)]
        assert not await words_restricted(db, duty, wrote, chat=uuid.uuid4())
        db.add(
            m.AgentRun(
                tenant_id=tenant,
                agent_id=(await db.get_one(m.Trigger, t_id)).agent_id,
                source="chat",
                state="done",
                context={"chat_session_id": str(uuid.uuid4()), "contains_restricted": True},
            )
        )
        await db.flush()
        assert await words_restricted(db, duty, wrote, chat=uuid.uuid4())


async def _restricted_plan(db: AsyncSession, trigger: m.Trigger, provider: str) -> None:
    """`trigger` holds restricted words, and its chat's model is of `provider`."""
    trigger.event_config = {"holdsRestricted": True}
    agent = await db.get_one(m.Agent, trigger.agent_id)
    agent.model_config_id = None
    agent.presentation = {**(agent.presentation or {}), "provider": provider}
    await db.flush()


async def _end_runs(db: AsyncSession, state: str = "failed") -> None:
    for run in await db.scalars(select(m.AgentRun)):
        run.state = state
    await db.flush()


async def test_a_recurring_follow_up_says_once_that_it_needs_a_local_model(
    app_session: AppSessionFactory, redis_url: str
) -> None:
    tenant, _member_id, session_id, _r_id, t_id = await _world(app_session)
    async with app_session(tenant) as db:
        trigger = await db.get_one(m.Trigger, t_id)
        trigger.kind, trigger.cron_expression = "cron", "*/15 * * * *"
        trigger.timezone = "UTC"
        trigger.ends_at = dt.datetime.now(dt.UTC) + dt.timedelta(days=30)
        await _restricted_plan(db, trigger, "openai_compatible")

    async def fire() -> tuple[str, str | None, int]:
        async with app_session(tenant) as db:
            trigger = await db.get_one(m.Trigger, t_id)
            trigger.next_run_at = dt.datetime.now(dt.UTC) - dt.timedelta(days=1)
            await db.flush()
            outcome = await fire_followup(db, trigger, tenant_id=tenant)
        async with app_session(tenant) as db:
            trigger = await db.get_one(m.Trigger, t_id)
            assert trigger.enabled and trigger.next_run_at is not None
            waits = trigger.next_run_at > dt.datetime.now(dt.UTC)
            assert waits, "the schedule moves on"
            told = await db.scalars(
                select(m.ChatMessage).where(m.ChatMessage.session_id == session_id)
            )
            return outcome, trigger.last_skip_reason, len(list(told))

    needed = "local_model_needed"
    assert await fire() == ("fired", needed, 1)
    assert await fire() == ("busy", "busy", 1)
    async with app_session(tenant) as db:
        await _end_runs(db)
    # Told before: another reason to skip in between does not make it news again.
    assert await fire() == (needed, needed, 1)
    assert await fire() == (needed, needed, 1)
    async with app_session(tenant) as db:
        await _restricted_plan(db, await db.get_one(m.Trigger, t_id), "ollama")
    assert await fire() == ("fired", None, 2)


@pytest.mark.parametrize("provider", ["openai_compatible", "ollama"])
async def test_a_single_follow_up_that_needed_a_local_model_stays_visible_as_not_done(
    app_session: AppSessionFactory, redis_url: str, provider: str
) -> None:
    tenant, _member_id, _session_id, _r_id, t_id = await _world(app_session)
    async with app_session(tenant) as db:
        trigger = await db.get_one(m.Trigger, t_id)
        await _restricted_plan(db, trigger, provider)
        assert await fire_followup(db, trigger, tenant_id=tenant) == "fired"
    async with app_session(tenant) as db:
        trigger = await db.get_one(m.Trigger, t_id)
        reason = None if provider == "ollama" else "local_model_needed"
        assert (trigger.enabled, trigger.last_skip_reason) == (False, reason)


async def test_followup_skips_when_session_busy(app_session: AppSessionFactory) -> None:
    tenant, _member_id, session_id, _, t_id = await _world(app_session)
    async with app_session(tenant) as db:
        assistant = await get_or_create_assistant(db, tenant_id=tenant)
        db.add(
            m.AgentRun(
                tenant_id=tenant,
                agent_id=assistant.id,
                source="chat",
                state="running",
                context={"chat_session_id": str(session_id), "task": "typing"},
            )
        )
        await db.flush()
        trigger = await db.get(m.Trigger, t_id)
        assert trigger is not None
        assert await fire_followup(db, trigger, tenant_id=tenant) == "busy"


async def test_paused_profile_skips_and_resume_catches_up_once(
    app_session: AppSessionFactory, redis_url: str
) -> None:
    # redis_url: firing publishes the run to the queue.
    tenant, member_id, _session_id, _, t_id = await _world(app_session)
    async with app_session(tenant) as db:
        await pause(db, tenant_id=tenant, member_id=member_id)
        trigger = await db.get(m.Trigger, t_id)
        assert trigger is not None
        assert await fire_followup(db, trigger, tenant_id=tenant) == "paused"
    async with app_session(tenant) as db:
        await resume(db, tenant_id=tenant, member_id=member_id)
        assert await catch_up(db, tenant_id=tenant, member_id=member_id) == 1
    async with app_session(tenant) as db:
        assert await catch_up(db, tenant_id=tenant, member_id=member_id) == 0


async def test_member_without_assigned_permission_fails_closed(
    app_session: AppSessionFactory,
) -> None:
    tenant, member_id, _, _, t_id = await _world(app_session)
    async with app_session(tenant) as db:
        # The role was taken away after the follow-up was scheduled.
        member = await db.get(m.OrgMember, member_id)
        assert member is not None
        member.role_id = None
    async with app_session(tenant) as db:
        trigger = await db.get(m.Trigger, t_id)
        assert trigger is not None
        assert await fire_followup(db, trigger, tenant_id=tenant) == "no_permission"
        assert (await db.execute(select(m.AgentRun))).scalars().all() == []


async def test_cap_of_twenty_active_followups(app_session: AppSessionFactory) -> None:
    tenant, member_id, _, r_id, _ = await _world(app_session)
    async with app_session(tenant) as db:
        assistant = await get_or_create_assistant(db, tenant_id=tenant)
        for _ in range(19):
            await schedule_followup(
                db,
                tenant_id=tenant,
                member_id=member_id,
                responsibility_id=r_id,
                assistant_id=assistant.id,
                spec=SPEC,
                prompt="x",
                member_subject="lisa@example.com",
            )
        with pytest.raises(FollowupRejected, match="20"):
            await schedule_followup(
                db,
                tenant_id=tenant,
                member_id=member_id,
                responsibility_id=r_id,
                assistant_id=assistant.id,
                spec=SPEC,
                prompt="x",
                member_subject="lisa@example.com",
            )


async def test_followup_channel_delivery_uses_live_binding(
    app_session: AppSessionFactory, redis_url: str
) -> None:
    # redis_url: firing publishes the run to the queue.
    tenant, member_id, _session_id, r_id, t_id = await _world(app_session)
    async with app_session(tenant) as db:
        r = await db.get(m.Responsibility, r_id)
        assert r is not None
        r.origin_channel = "telegram"
        db.add(
            m.ApprovalChannelBinding(
                tenant_id=tenant,
                channel="telegram",
                user_id=uuid.uuid4(),
                member_id=member_id,
                external_id="4711",
            )
        )
        await db.flush()
        trigger = await db.get(m.Trigger, t_id)
        assert trigger is not None
        await fire_followup(db, trigger, tenant_id=tenant)
    async with app_session(tenant) as db:
        run = (await db.execute(select(m.AgentRun))).scalar_one()
        assert run.context["chat_channel"] == "telegram"
        assert run.context["chat_channel_external_id"] == "4711"
        assert run.context["door"] == "followup"


async def test_followup_channel_falls_back_to_web_when_binding_revoked(
    app_session: AppSessionFactory, redis_url: str
) -> None:
    # redis_url: firing publishes the run to the queue.
    tenant, member_id, _, r_id, t_id = await _world(app_session)
    async with app_session(tenant) as db:
        r = await db.get(m.Responsibility, r_id)
        assert r is not None
        r.origin_channel = "telegram"
        db.add(
            m.ApprovalChannelBinding(
                tenant_id=tenant,
                channel="telegram",
                user_id=uuid.uuid4(),
                member_id=member_id,
                external_id="4711",
                revoked_at=dt.datetime.now(tz=dt.UTC),
            )
        )
        await db.flush()
        trigger = await db.get(m.Trigger, t_id)
        assert trigger is not None
        await fire_followup(db, trigger, tenant_id=tenant)
    async with app_session(tenant) as db:
        run = (await db.execute(select(m.AgentRun))).scalar_one()
        assert "chat_channel" not in run.context


async def test_waiting_and_back(app_session: AppSessionFactory) -> None:
    from oc8.runtime.clarification import request_clarification, resolve_clarification

    tenant, _, session_id, r_id, _ = await _world(app_session)
    async with app_session(tenant) as db:
        assistant = await get_or_create_assistant(db, tenant_id=tenant)
        run = m.AgentRun(
            tenant_id=tenant,
            agent_id=assistant.id,
            source="chat",
            state="running",
            context={
                "chat_session_id": str(session_id),
                "followup": {"responsibility_id": str(r_id)},
            },
        )
        db.add(run)
        await db.flush()
        await request_clarification(db, run=run, question="Which venue?")
        from oc8.copilot.followups import load_responsibility_for_run

        resp = await load_responsibility_for_run(db, run=run)
        assert resp is not None
        resp.state = "waiting"  # what the executor does on park
        await db.flush()
        await resolve_clarification(db, run=run, answer="The lake one", answered_by=None)
        await db.refresh(resp)
        assert resp.state == "active"


# ---- review fix round 1 ----

CRON_SPEC = FollowupSpec(
    "cron", "Europe/Berlin", None, "0 9 * * *", dt.datetime.now(tz=dt.UTC) + dt.timedelta(days=30)
)


async def _recurring_world(app_session: AppSessionFactory):  # type: ignore[no-untyped-def]
    tenant, member_id, _session_id, r_id, _ = await _world(app_session)
    async with app_session(tenant) as db:
        assistant = await get_or_create_assistant(db, tenant_id=tenant)
        t = await schedule_followup(
            db,
            tenant_id=tenant,
            member_id=member_id,
            responsibility_id=r_id,
            assistant_id=assistant.id,
            spec=CRON_SPEC,
            prompt="daily",
            member_subject="lisa@example.com",
        )
        await pause(db, tenant_id=tenant, member_id=member_id)
        trig = await db.get(m.Trigger, t.id)
        assert trig is not None
        assert await fire_followup(db, trig, tenant_id=tenant) == "paused"
        return tenant, member_id, r_id, t.id


async def _assert_stays_ended(app_session, tenant, member_id, t_id) -> None:  # type: ignore[no-untyped-def]
    async with app_session(tenant) as db:
        await resume(db, tenant_id=tenant, member_id=member_id)
        assert await catch_up(db, tenant_id=tenant, member_id=member_id) == 0
        assert (await db.execute(select(m.AgentRun))).scalars().all() == []
        t = await db.get(m.Trigger, t_id)
        assert t is not None and t.enabled is False


async def test_catch_up_does_not_resurrect_a_cancelled_followup(
    app_session: AppSessionFactory,
) -> None:
    tenant, member_id, _, t_id = await _recurring_world(app_session)
    async with app_session(tenant) as db:
        assert await cancel_followup(db, tenant_id=tenant, member_id=member_id, trigger_id=t_id)
    await _assert_stays_ended(app_session, tenant, member_id, t_id)


async def test_catch_up_does_not_resurrect_after_close(app_session: AppSessionFactory) -> None:
    tenant, member_id, r_id, t_id = await _recurring_world(app_session)
    async with app_session(tenant) as db:
        await close_responsibility(
            db,
            tenant_id=tenant,
            member_id=member_id,
            responsibility_id=r_id,
            state="cancelled",
            reason="no longer needed",
            actor_agent_id=None,
            member_subject="lisa@example.com",
        )
    await _assert_stays_ended(app_session, tenant, member_id, t_id)


async def test_once_followup_skipped_busy_stays_scheduled_and_fires_later(
    app_session: AppSessionFactory, redis_url: str
) -> None:
    tenant, _, session_id, _, t_id = await _world(app_session)
    async with app_session(tenant) as db:
        assistant = await get_or_create_assistant(db, tenant_id=tenant)
        busy = m.AgentRun(
            tenant_id=tenant,
            agent_id=assistant.id,
            source="chat",
            state="running",
            context={"chat_session_id": str(session_id), "task": "typing"},
        )
        db.add(busy)
        await db.flush()
        trigger = await db.get(m.Trigger, t_id)
        assert trigger is not None
        assert await fire_followup(db, trigger, tenant_id=tenant) == "busy"
        busy_id = busy.id
    async with app_session(tenant) as db:
        trigger = await db.get(m.Trigger, t_id)
        assert trigger is not None
        assert trigger.enabled is True and trigger.last_skip_reason == "busy"
        run = await db.get(m.AgentRun, busy_id)
        assert run is not None
        run.state = "done"
        await db.flush()
        assert await fire_followup(db, trigger, tenant_id=tenant) == "fired"
        assert trigger.enabled is False and trigger.last_skip_reason is None


async def test_waiting_runs_count_as_busy(app_session: AppSessionFactory) -> None:
    tenant, _, session_id, _, t_id = await _world(app_session)
    async with app_session(tenant) as db:
        assistant = await get_or_create_assistant(db, tenant_id=tenant)
        db.add(
            m.AgentRun(
                tenant_id=tenant,
                agent_id=assistant.id,
                source="chat",
                state="waiting_for_input",
                context={"chat_session_id": str(session_id), "task": "q"},
            )
        )
        await db.flush()
        trigger = await db.get(m.Trigger, t_id)
        assert trigger is not None
        assert await fire_followup(db, trigger, tenant_id=tenant) == "busy"


async def test_soft_deleted_member_is_no_member(app_session: AppSessionFactory) -> None:
    tenant, member_id, _, _, t_id = await _world(app_session)
    async with app_session(tenant) as db:
        member = await db.get(m.OrgMember, member_id)
        assert member is not None
        member.deleted_at = dt.datetime.now(tz=dt.UTC)
        await db.flush()
        trigger = await db.get(m.Trigger, t_id)
        assert trigger is not None
        assert await fire_followup(db, trigger, tenant_id=tenant) == "no_member"
        assert (await db.execute(select(m.AgentRun))).scalars().all() == []


async def test_cron_past_ends_at_is_ended(app_session: AppSessionFactory) -> None:
    tenant, _member_id, _r_id, t_id = await _recurring_world(app_session)
    async with app_session(tenant) as db:
        trigger = await db.get(m.Trigger, t_id)
        assert trigger is not None
        trigger.ends_at = dt.datetime.now(tz=dt.UTC) - dt.timedelta(minutes=1)
        await db.flush()
        assert await fire_followup(db, trigger, tenant_id=tenant) == "ended"
        assert trigger.enabled is False
        assert (await db.execute(select(m.AgentRun))).scalars().all() == []


async def test_door_and_reserved_extra_context(
    app_session: AppSessionFactory, redis_url: str
) -> None:
    from oc8.chat.service import send_message

    tenant, _member_id, session_id, _, _ = await _world(app_session)
    async with app_session(tenant) as db:
        session = await db.get(m.ChatSession, session_id)
        assert session is not None
        _msg, web = await send_message(
            db,
            session=session,
            tenant_id=tenant,
            message="hi",
            originating_operator="lisa@example.com",
            extra_context={"originating_operator": "evil", "door": "x", "keep": 1},
        )
        assert web is not None and web.context["door"] == "web"
        assert web.context["originating_operator"] == "lisa@example.com"
        # An allow-list (Ruling 55): an unknown key is dropped too.
        assert "keep" not in web.context
        web.state = "done"
        await db.flush()
        _msg, tg = await send_message(
            db,
            session=session,
            tenant_id=tenant,
            message="hi",
            originating_operator="lisa@example.com",
            chat_channel="telegram",
            chat_channel_external_id="1",
        )
        assert tg is not None and tg.context["door"] == "messenger"


async def test_a_caller_cannot_inject_server_read_context_keys(
    app_session: AppSessionFactory, redis_url: str
) -> None:
    """`extra_context` is an allow-list (Ruling 55): keys the server reads
    back onto the reply or into behaviour never get through it; `followup`
    reaches a run only through `send_message(followup=)` on a follow-up
    turn."""
    from oc8.chat.service import send_message

    injected: dict[str, object] = {
        "task_images": [{"bucket_key": "other-tenant/x.png", "content_type": "image/png"}],
        "chat_mode": "act",
        "context_kb_ids": [str(uuid.uuid4())],
        "delegation_depth": 0,
        "contains_restricted": False,
        "parts": [{"type": "document_ref", "id": "x"}],
        "rendered_components": [{"component_key": "x", "props": {}}],
        "pending_questions": [{"id": "q"}],
        "followup": {"responsibility_id": str(uuid.uuid4())},
    }
    tenant, _member_id, session_id, _, _ = await _world(app_session)
    async with app_session(tenant) as db:
        session = await db.get(m.ChatSession, session_id)
        assert session is not None
        _msg, web = await send_message(
            db,
            session=session,
            tenant_id=tenant,
            message="hi",
            originating_operator="lisa@example.com",
            extra_context=injected,
            followup={"responsibility_id": "ignored on a user turn"},
        )
        assert web is not None
        for key in injected:
            assert key not in web.context
        web.state = "done"
        await db.flush()
        marker = {"responsibility_id": str(uuid.uuid4()), "trigger_id": str(uuid.uuid4())}
        _msg, fu = await send_message(
            db,
            session=session,
            tenant_id=tenant,
            message="Follow-up",
            originating_operator="lisa@example.com",
            role="followup",
            extra_context=injected,
            followup=marker,
        )
        assert fu is not None
        assert fu.context["followup"] == marker
        for key in injected.keys() - {"followup"}:
            assert key not in fu.context


async def test_failed_vs_quiet_vs_reporting_followup_replies(
    app_session: AppSessionFactory,
) -> None:
    from oc8.chat.service import record_assistant_reply

    tenant, _, session_id, r_id, _ = await _world(app_session)
    async with app_session(tenant) as db:
        assistant = await get_or_create_assistant(db, tenant_id=tenant)
        resp = await db.get(m.Responsibility, r_id)
        assert resp is not None

        async def reply(state: str, reported: bool) -> int:
            run = m.AgentRun(
                tenant_id=tenant,
                agent_id=assistant.id,
                source="chat",
                state=state,
                context={
                    "chat_session_id": str(session_id),
                    "followup": {"responsibility_id": str(r_id)},
                },
            )
            db.add(run)
            await db.flush()
            resp.last_report_run_id = run.id if reported else None
            before = len(
                (
                    await db.execute(
                        select(m.ChatMessage).where(m.ChatMessage.session_id == session_id)
                    )
                )
                .scalars()
                .all()
            )
            await record_assistant_reply(db, run=run, output="out")
            await db.flush()
            after = len(
                (
                    await db.execute(
                        select(m.ChatMessage).where(m.ChatMessage.session_id == session_id)
                    )
                )
                .scalars()
                .all()
            )
            return after - before

        assert await reply("failed", False) == 1
        assert await reply("done", False) == 0
        assert await reply("done", True) == 1


async def test_a_followup_answers_its_member_on_the_account_linked_now(
    app_session: AppSessionFactory,
) -> None:
    from oc8.channels.binding import account_of
    from oc8.runtime.executor import _current_chat_sender

    tenant, member_id, session_id, r_id, _ = await _world(app_session)
    async with app_session(tenant) as db:
        assistant = await get_or_create_assistant(db, tenant_id=tenant)
        binding = m.ApprovalChannelBinding(
            tenant_id=tenant,
            channel="telegram",
            user_id=uuid.uuid4(),
            member_id=member_id,
            external_id="new",
        )
        db.add(binding)
        run = m.AgentRun(
            tenant_id=tenant,
            agent_id=assistant.id,
            source="chat",
            state="done",
            context={
                "chat_session_id": str(session_id),
                "chat_channel": "telegram",
                "chat_channel_external_id": "old",
                "followup": {"responsibility_id": str(r_id)},
            },
        )
        db.add(run)
        await db.flush()
        assert await _current_chat_sender(db, run) == ("telegram", member_id)
        asked = {"tenant_id": tenant, "member_id": member_id, "channel": "telegram"}
        assert await account_of(db, **asked) == "new"
        binding.revoked_at = dt.datetime.now(tz=dt.UTC)
        await db.flush()
        assert await account_of(db, **asked) is None


class _ParkingRuntime:
    """A runtime whose run always parks on a question (ask_user)."""

    async def execute(self, db, **kw):  # type: ignore[no-untyped-def]
        from oc8.agent.engine import RunResult

        return RunResult(
            task_id=uuid.uuid4(),
            agent_id=kw["agent"].id,
            status="waiting_for_input",
            output="Which venue?",
            tool_calls=[],
            steps=1,
        )


async def _park(app_session: AppSessionFactory, source: str) -> tuple[str, str]:
    """Park a run with a followup context; returns the responsibility's state after
    the park and after the question is resolved."""
    from oc8.runtime.clarification import resolve_clarification
    from oc8.runtime.executor import execute_run
    from oc8.runtime.queue import RunMessage

    tenant, _member, session_id, r_id, _t = await _world(app_session)
    async with app_session(tenant) as db:
        assistant = await get_or_create_assistant(db, tenant_id=tenant)
        run = m.AgentRun(
            tenant_id=tenant,
            agent_id=assistant.id,
            source=source,
            state="queued",
            context={
                "task": "x",
                "chat_session_id": str(session_id),
                "followup": {"responsibility_id": str(r_id)},
            },
        )
        db.add(run)
        await db.flush()
        run_id = run.id
        await db.commit()
    await execute_run(
        RunMessage(run_id=str(run_id), tenant_id=str(tenant), entry_id="0-0", redelivered=False),
        runtime=_ParkingRuntime(),
    )
    async with app_session(tenant) as db:
        parked = (await db.get(m.Responsibility, r_id)).state  # type: ignore[union-attr]
    async with app_session(tenant) as db:
        parked_run = await db.get(m.AgentRun, run_id)
        assert parked_run is not None
        await resolve_clarification(db, run=parked_run, answer="the lake", answered_by=None)
        resolved = (await db.get(m.Responsibility, r_id)).state  # type: ignore[union-attr]
    return parked, resolved


async def test_a_chat_followup_park_flips_waiting_and_back(
    app_session: AppSessionFactory, redis_url: str
) -> None:
    parked, resolved = await _park(app_session, "chat")
    assert (parked, resolved) == ("waiting", "active")


async def test_a_delegated_workers_question_leaves_the_responsibility_alone(
    app_session: AppSessionFactory, redis_url: str
) -> None:
    parked, resolved = await _park(app_session, "delegation")
    assert (parked, resolved) == ("active", "active")


async def test_subscription_bound_copilot_cannot_schedule_followups(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    import base64

    from oc8 import config
    from oc8.credentials.service import create_credential

    monkeypatch.setattr(
        config.get_settings(), "secret_kek", base64.b64encode(bytes(range(32))).decode(),
        raising=False,
    )  # fmt: skip
    tenant, member_id, _, r_id, first = await _world(app_session)
    async with app_session(tenant) as db:
        # The first follow-up predates the binding; disable it so only the
        # new one could make the pairing.
        existing = await db.get(m.Trigger, first)
        assert existing is not None
        existing.enabled = False
        cred = await create_credential(
            db, tenant_id=tenant, name=f"cg-{uuid.uuid4().hex[:8]}",
            credential_type="openai_chatgpt_subscription",
            field_values={"oauth_connection_id": str(uuid.uuid4())},
        )  # fmt: skip
        mc = m.ModelConfig(
            tenant_id=tenant, provider="openai_chatgpt", model="gpt-5", credential_id=cred.id
        )
        db.add(mc)
        await db.flush()
        assistant = await get_or_create_assistant(db, tenant_id=tenant)
        assistant.model_config_id = mc.id
        await db.flush()
        with pytest.raises(FollowupRejected, match="personal ChatGPT subscription"):
            await schedule_followup(
                db, tenant_id=tenant, member_id=member_id, responsibility_id=r_id,
                assistant_id=assistant.id, spec=SPEC, prompt="x",
                member_subject="lisa@example.com",
            )  # fmt: skip
        enabled = await db.execute(select(m.Trigger).where(m.Trigger.enabled.is_(True)))
        assert enabled.scalars().all() == []


async def test_member_without_assigned_role_cannot_schedule(
    app_session: AppSessionFactory,
) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        assistant = await get_or_create_assistant(db, tenant_id=tenant)
        seat = await copilot_seat(db, tenant, "tom@example.com", with_role=False)
        r = await open_responsibility(
            db, tenant_id=tenant, member_id=seat.member_id, chat_session_id=seat.session_id,
            title="t", goal="g", origin_channel=None, run_id=None,
            actor_agent_id=assistant.id, member_subject=seat.subject,
        )  # fmt: skip
        with pytest.raises(FollowupRejected, match="assigned role with Oscar access"):
            await schedule_followup(
                db, tenant_id=tenant, member_id=seat.member_id, responsibility_id=r.id,
                assistant_id=assistant.id, spec=SPEC, prompt="x", member_subject=seat.subject,
            )  # fmt: skip
        assert (await db.execute(select(m.Trigger))).scalars().all() == []


async def test_quiet_followup_leaves_no_prompt_but_reporting_and_failed_keep_it(
    app_session: AppSessionFactory, redis_url: str
) -> None:
    from oc8.chat.service import record_assistant_reply

    tenant, _member_id, session_id, r_id, t_id = await _world(app_session)
    outcomes: dict[str, list[str]] = {}
    for label, state, reported in (
        ("quiet", "done", False),
        ("reporting", "done", True),
        ("failed", "failed", False),
    ):
        async with app_session(tenant) as db:
            trigger = await db.get(m.Trigger, t_id)
            assert trigger is not None
            trigger.enabled = True
            for old in (
                await db.execute(select(m.AgentRun).where(m.AgentRun.source == "chat"))
            ).scalars():
                old.state = "done"
            await db.flush()
            assert await fire_followup(db, trigger, tenant_id=tenant) == "fired"
        async with app_session(tenant) as db:
            run = (
                await db.execute(
                    select(m.AgentRun)
                    .where(m.AgentRun.source == "chat")
                    .order_by(m.AgentRun.created_at.desc())
                    .limit(1)
                )
            ).scalar_one()
            prompt = (
                await db.execute(
                    select(m.ChatMessage).where(
                        m.ChatMessage.session_id == session_id,
                        m.ChatMessage.role == "followup",
                        m.ChatMessage.run_id == run.id,
                    )
                )
            ).scalar_one()
            assert prompt.content.startswith("Follow-up for")
            run.state = state
            resp = await db.get(m.Responsibility, r_id)
            assert resp is not None
            resp.last_report_run_id = run.id if reported else None
            await db.flush()
            await record_assistant_reply(db, run=run, output="out")
            await db.flush()
            outcomes[label] = [
                msg.role
                for msg in (
                    await db.execute(
                        select(m.ChatMessage)
                        .where(m.ChatMessage.session_id == session_id)
                        .where(m.ChatMessage.run_id == run.id)
                        .order_by(m.ChatMessage.created_at)
                    )
                ).scalars()
            ]
            await db.commit()
    assert outcomes["quiet"] == []
    assert sorted(outcomes["reporting"]) == ["assistant", "followup"]
    assert sorted(outcomes["failed"]) == ["assistant", "followup"]


async def test_the_tenant_cap_is_enforced(app_session: AppSessionFactory) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        db.add(
            m.Organization(
                id=tenant,
                slug=f"t{tenant.hex[:6]}",
                name="T",
                tier="standard",
                region="eu",
                settings={"copilot_max_active_followups": 2},
            )
        )
        assistant = await get_or_create_assistant(db, tenant_id=tenant)
        seat = await copilot_seat(db, tenant, "lisa@example.com")
        assert await max_active_followups(db, tenant_id=tenant) == 2
        for i in range(3):
            r = await open_responsibility(
                db,
                tenant_id=tenant,
                member_id=seat.member_id,
                chat_session_id=seat.session_id,
                title=f"R{i}",
                goal="Keep it on track",
                origin_channel=None,
                run_id=None,
                actor_agent_id=assistant.id,
                member_subject=seat.subject,
            )
            call = schedule_followup(
                db,
                tenant_id=tenant,
                member_id=seat.member_id,
                responsibility_id=r.id,
                assistant_id=assistant.id,
                spec=SPEC,
                prompt="check",
                member_subject=seat.subject,
            )
            if i < 2:
                await call
            else:
                with pytest.raises(FollowupRejected, match="2 active"):
                    await call


async def test_an_invalid_stored_cap_falls_back_to_the_default(
    app_session: AppSessionFactory,
) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        assert await max_active_followups(db, tenant_id=tenant) == MAX_ACTIVE_FOLLOWUPS
        db.add(
            m.Organization(
                id=tenant,
                slug=f"t{tenant.hex[:6]}",
                name="T",
                tier="standard",
                region="eu",
                settings={"copilot_max_active_followups": 500},
            )
        )
        await db.flush()
        assert await max_active_followups(db, tenant_id=tenant) == MAX_ACTIVE_FOLLOWUPS


def _gate_saying_no_for(tenant: uuid.UUID):  # type: ignore[no-untyped-def]
    async def gate(tenant_id: uuid.UUID) -> bool:
        return tenant_id != tenant

    return gate


async def _turns_and_runs(
    app_session: AppSessionFactory, tenant: uuid.UUID, session_id: uuid.UUID
) -> tuple[list[m.ChatMessage], list[m.AgentRun]]:
    async with app_session(tenant) as db:
        msgs = (
            (await db.execute(select(m.ChatMessage).where(m.ChatMessage.session_id == session_id)))
            .scalars()
            .all()
        )
        runs = (await db.execute(select(m.AgentRun))).scalars().all()
        return list(msgs), list(runs)


async def test_a_followup_of_an_inactive_organisation_is_skipped_quietly(
    app_session: AppSessionFactory, redis_url: str
) -> None:
    tenant, _member_id, session_id, _r_id, t_id = await _world(app_session)
    set_tenant_activity_gate(_gate_saying_no_for(tenant))
    async with app_session(tenant) as db:
        trigger = await db.get(m.Trigger, t_id)
        assert trigger is not None
        assert await fire_followup(db, trigger, tenant_id=tenant) == "tenant_inactive"

    msgs, runs = await _turns_and_runs(app_session, tenant, session_id)
    assert msgs == [], "no follow-up turn lands in the transcript"
    assert runs == []
    async with app_session(tenant) as db:
        t = await db.get(m.Trigger, t_id)
        assert t is not None
        # A one-shot stays due and fires once the organisation may run again.
        assert t.enabled is True and t.last_skip_reason == "tenant_inactive"


async def test_a_followup_refused_by_the_intake_writes_nothing(
    app_session: AppSessionFactory, redis_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The gate can change between fire_followup's own check and the intake's:
    the refusal then rolls the half-written turn back instead of raising."""
    tenant, _member_id, session_id, _r_id, t_id = await _world(app_session)
    set_tenant_activity_gate(_gate_saying_no_for(tenant))

    async def may_run(_tenant_id: uuid.UUID) -> bool:
        return True

    monkeypatch.setattr("oc8.copilot.followups.tenant_may_run", may_run)
    async with app_session(tenant) as db:
        trigger = await db.get(m.Trigger, t_id)
        assert trigger is not None
        assert await fire_followup(db, trigger, tenant_id=tenant) == "tenant_inactive"

    msgs, runs = await _turns_and_runs(app_session, tenant, session_id)
    assert msgs == []
    assert runs == []
    async with app_session(tenant) as db:
        t = await db.get(m.Trigger, t_id)
        assert t is not None
        assert t.enabled is True and t.last_run_at is None


async def test_catch_up_of_an_inactive_organisation_skips_and_catches_nothing_up_later(
    app_session: AppSessionFactory, redis_url: str
) -> None:
    """Resuming while the organisation may not run: each paused follow-up is
    marked inactive (a recurring one moves on), so nothing is caught up once
    it may run again."""
    tenant, member_id, _r_id, t_id = await _recurring_world(app_session)
    set_tenant_activity_gate(_gate_saying_no_for(tenant))
    async with app_session(tenant) as db:
        await resume(db, tenant_id=tenant, member_id=member_id)
        assert await catch_up(db, tenant_id=tenant, member_id=member_id) == 0
    async with app_session(tenant) as db:
        assert (await db.execute(select(m.AgentRun))).scalars().all() == []
        t = await db.get(m.Trigger, t_id)
        assert t is not None
        assert t.enabled is True and t.last_skip_reason == "tenant_inactive"
        assert t.next_run_at is not None and t.next_run_at > dt.datetime.now(tz=dt.UTC)

    set_tenant_activity_gate(None)
    async with app_session(tenant) as db:
        assert await catch_up(db, tenant_id=tenant, member_id=member_id) == 0
        assert (await db.execute(select(m.AgentRun))).scalars().all() == []


async def test_a_followup_remembers_the_copilot_its_member_scheduled_it_for(
    app_session: AppSessionFactory, redis_url: str
) -> None:
    """Its runs act through the member's own accounts only while the Copilot
    is unchanged (connections.access.schedule_confirmed)."""
    from oc8.connections.access import schedule_confirmed, trigger_fingerprint

    tenant, t_id = await planned_in_a_turn(app_session)
    async with app_session(tenant) as db:
        trigger = await db.get_one(m.Trigger, t_id)
        assert trigger.access_fingerprint is not None
        assert trigger.access_fingerprint == await trigger_fingerprint(db, trigger)
        assert await fire_followup(db, trigger, tenant_id=tenant) == "fired"
    async with app_session(tenant) as db:
        run = (
            await db.execute(select(m.AgentRun).where(m.AgentRun.context.has_key("followup")))
        ).scalar_one()
        assert run.context["followup"]["trigger_id"] == str(t_id)
        assert await schedule_confirmed(db, run)

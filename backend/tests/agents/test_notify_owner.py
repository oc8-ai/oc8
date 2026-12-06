"""`notify_owner`: an agent tells its person something through the member
notification -- the bell and the person's bound messengers. Who it reaches is
oc8's choice, never the model's; it is limited per day and deduplicated."""

from __future__ import annotations

import asyncio
import uuid
from typing import Any

import pytest
from sqlalchemy import func, select

from oc8 import models as m
from oc8.agent import notify_owner
from oc8.agent.control_tools import NOTIFY_OWNER, execute_control_tool, offered_tools
from oc8.agent.harness.stages.b_risk_tier import CONTROL_TOOL_TIERS
from oc8.authz.pdp import Decision, Effect
from oc8.channels.dispatch import tell_sender_gated
from oc8.channels.notice import ChannelCapabilities
from oc8.departments.personal import get_or_create_personal_department
from oc8.modelrouter import ToolCall
from oc8.notifications import delivery, service
from tests.conftest import AppSessionFactory

_ARGS = {
    "title": "Reply due today: Weber Bau",
    "text": "Anna Weber wants the delivery date confirmed by 17:00.",
    "link": "https://mail.example.com/msg/1",
}


def _member(tenant: uuid.UUID, name: str = "Ada") -> m.OrgMember:
    subject = f"u-{uuid.uuid4().hex}"
    return m.OrgMember(
        tenant_id=tenant, subject=subject, subject_uuid=uuid.uuid4(), display_name=name
    )


async def _world(
    db: Any,
    tenant: uuid.UUID,
    *,
    personal: bool = True,
    managers: int = 0,
    context: dict[str, Any] | None = None,
) -> tuple[m.Agent, m.Task, m.AgentRun, list[uuid.UUID]]:
    """An agent with a run. `personal`: in Ada's personal department. Else a
    standard department with `managers` agent managers (and one plain seat)."""
    owner = _member(tenant)
    db.add(owner)
    await db.flush()
    if personal:
        dept = await get_or_create_personal_department(db, member=owner)
    else:
        dept = m.Department(tenant_id=tenant, name="Sales")
        db.add(dept)
        await db.flush()
    people = [owner.id] if personal else []
    if not personal:
        for i in range(managers + 1):
            seat_holder = _member(tenant, f"M{i}")
            db.add(seat_holder)
            await db.flush()
            db.add(
                m.OrgMemberDepartment(
                    tenant_id=tenant,
                    member_id=seat_holder.id,
                    department_id=dept.id,
                    seat_role="dept_viewer",
                    agent_manage=i < managers,
                )
            )
            if i < managers:
                people.append(seat_holder.id)
    agent = m.Agent(
        tenant_id=tenant,
        department_id=dept.id,
        name="Mail assistant",
        status="running",
        definition={},
        presentation={},
        narrowing={},
    )
    db.add(agent)
    await db.flush()
    task = m.Task(
        tenant_id=tenant,
        department_id=dept.id,
        assigned_agent_id=agent.id,
        title="Deadline check",
        state="in_progress",
        delegation_depth=0,
    )
    db.add(task)
    run = m.AgentRun(tenant_id=tenant, agent_id=agent.id, state="running", context=context or {})
    db.add(run)
    await db.flush()
    return agent, task, run, people


async def _call(
    db: Any, tenant: uuid.UUID, agent: m.Agent, task: m.Task, run: m.AgentRun, **args: Any
) -> str:
    outcome = await execute_control_tool(
        db,
        tenant_id=tenant,
        agent=agent,
        task=task,
        tc=ToolCall(id="c1", name="notify_owner", arguments=args),
        decision=Decision(Effect.ALLOW),
        assigned_skills=[],
        active_skills=[],
        mcp_conn=None,
        originating_operator=None,
        run_id=run.id,
    )
    assert outcome is not None
    return outcome.output


async def _rows(db: Any) -> list[m.MemberNotification]:
    return list(
        (
            await db.execute(
                select(m.MemberNotification).where(m.MemberNotification.kind == "agent.message")
            )
        ).scalars()
    )


# ------------------------------------------------------------------ offering


def _agent(**kw: Any) -> m.Agent:
    return m.Agent(
        id=uuid.uuid4(),
        tenant_id=uuid.uuid4(),
        department_id=uuid.uuid4(),
        name="A",
        definition={},
        presentation={},
        narrowing={},
        **kw,
    )


def test_every_agent_but_the_assistant_is_offered_it() -> None:
    def names(agent: m.Agent) -> list[str]:
        tools = offered_tools(agent, assigned_skills=[], active_skills=[], mcp_tools=[])
        return [t.name for t in tools]

    assert "notify_owner" in names(_agent())
    assert "notify_owner" not in names(_agent(is_tenant_assistant=True))


def test_it_needs_no_approval_and_names_nobody() -> None:
    assert CONTROL_TOOL_TIERS["notify_owner"] == "read"
    # The model has no way to address a notification.
    assert set(NOTIFY_OWNER.parameters["properties"]) == {"title", "text", "link", "urgency"}


# ------------------------------------------------------------------ validation


@pytest.mark.parametrize(
    ("change", "word"),
    [
        ({"title": ""}, "`title` is required"),
        ({"title": "x" * 121}, "at most 120"),
        ({"text": "x" * 1001}, "at most 1000"),
        ({"link": "javascript:alert(1)"}, "`link` must be"),
        ({"link": "//evil.example.com/x"}, "`link` must be"),
        ({"link": "ftp://example.com"}, "`link` must be"),
        ({"urgency": "panic"}, "`urgency`"),
    ],
)
def test_a_bad_argument_is_refused_in_words_the_model_can_act_on(
    change: dict[str, str], word: str
) -> None:
    with pytest.raises(notify_owner.NotifyRefused, match=word.replace("(", r"\(")):
        notify_owner.parse({**_ARGS, **change})


def test_an_oc8_path_and_a_web_url_are_links() -> None:
    assert notify_owner.parse({**_ARGS, "link": "/agents/1?tab=live"}).link
    assert notify_owner.parse({**_ARGS, "link": "https://example.com/a"}).link
    assert notify_owner.parse({**_ARGS, "link": ""}).link == ""


# ------------------------------------------------------------------ recipients


@pytest.mark.asyncio
async def test_a_personal_agent_notifies_its_owner_in_the_bell(
    app_session: AppSessionFactory,
) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        agent, task, run, people = await _world(db, tenant)
        output = await _call(db, tenant, agent, task, run, **_ARGS, urgency="high")
        assert output.startswith("Sent"), output
        (row,) = await _rows(db)
        assert row.member_id == people[0]
        assert row.title == {"en": f"Urgent: {_ARGS['title']}", "de": f"Dringend: {_ARGS['title']}"}
        assert row.body["en"] == f"{_ARGS['text']}\n{_ARGS['link']}"
        # The bell opens oc8 paths only: a web link goes to the agent's Live tab.
        assert row.link == f"/agents/{agent.id}?tab=live"
    # The audit event is written to the chain at commit.
    async with app_session(tenant) as db:
        event = (
            await db.execute(
                select(m.AuditEvent).where(m.AuditEvent.action == "agent.notified_person")
            )
        ).scalar_one()
        # A personal agent's trail keeps no content, not even the title.
        assert "title" not in event.resource
        assert _ARGS["text"] not in str(event.resource)
    while service._background_tasks:
        await asyncio.gather(*list(service._background_tasks))


@pytest.mark.asyncio
async def test_a_standard_agent_audits_the_title_but_never_the_text(
    app_session: AppSessionFactory,
) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        agent, task, run, people = await _world(db, tenant, personal=False, managers=1)
        assert (await _call(db, tenant, agent, task, run, **_ARGS)).startswith("Sent")
    async with app_session(tenant) as db:
        event = (
            await db.execute(
                select(m.AuditEvent).where(m.AuditEvent.action == "agent.notified_person")
            )
        ).scalar_one()
        assert event.resource["title"] == _ARGS["title"]
        assert event.resource["member_ids"] == [str(people[0])]
        assert _ARGS["text"] not in str(event.resource)
    while service._background_tasks:
        await asyncio.gather(*list(service._background_tasks))


@pytest.mark.asyncio
async def test_a_run_for_a_person_notifies_that_person_not_the_managers(
    app_session: AppSessionFactory,
) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        requester = _member(tenant, "Bea")
        db.add(requester)
        await db.flush()
        agent, task, run, managers = await _world(
            db, tenant, personal=False, managers=1, context={"on_behalf_of": str(requester.id)}
        )
        assert (await _call(db, tenant, agent, task, run, **_ARGS)).startswith("Sent")
        assert [r.member_id for r in await _rows(db)] == [requester.id]
        assert managers[0] != requester.id


@pytest.mark.asyncio
async def test_with_nobody_to_tell_it_is_refused(app_session: AppSessionFactory) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        agent, task, run, _ = await _world(db, tenant, personal=False, managers=0)
        output = await _call(db, tenant, agent, task, run, **_ARGS)
        assert output.startswith("ERROR: Nobody to notify"), output
        assert await _rows(db) == []


@pytest.mark.asyncio
async def test_the_assistant_is_refused(app_session: AppSessionFactory) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        agent, task, run, _ = await _world(db, tenant)
        agent.is_tenant_assistant = True
        output = await _call(db, tenant, agent, task, run, **_ARGS)
        assert output.startswith("ERROR"), output
        assert await _rows(db) == []


# ------------------------------------------------------------------ limits


@pytest.mark.asyncio
async def test_the_same_message_within_an_hour_is_sent_once(
    app_session: AppSessionFactory,
) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        agent, task, run, _ = await _world(db, tenant)
        assert (await _call(db, tenant, agent, task, run, **_ARGS)).startswith("Sent")
        again = await _call(db, tenant, agent, task, run, **_ARGS)
        assert again.startswith("Already sent"), again
        other = await _call(db, tenant, agent, task, run, **{**_ARGS, "text": "Another one."})
        assert other.startswith("Sent"), other
        assert len(await _rows(db)) == 2


@pytest.mark.asyncio
async def test_at_most_twenty_a_day_per_person(app_session: AppSessionFactory) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        agent, task, run, _ = await _world(db, tenant)
        for i in range(notify_owner.PER_DAY):
            out = await _call(db, tenant, agent, task, run, **{**_ARGS, "text": f"Reminder {i}"})
            assert out.startswith("Sent"), out
        over = await _call(db, tenant, agent, task, run, **{**_ARGS, "text": "One more"})
        assert over.startswith("ERROR: Daily limit of 20"), over
        count = await db.scalar(
            select(func.count())
            .select_from(m.MemberNotification)
            .where(m.MemberNotification.kind == "agent.message")
        )
        assert count == notify_owner.PER_DAY


@pytest.mark.asyncio
async def test_a_denied_call_sends_nothing(app_session: AppSessionFactory) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        agent, task, run, _ = await _world(db, tenant)
        outcome = await execute_control_tool(
            db,
            tenant_id=tenant,
            agent=agent,
            task=task,
            tc=ToolCall(id="c1", name="notify_owner", arguments=_ARGS),
            decision=Decision(Effect.DENY, "not now"),
            assigned_skills=[],
            active_skills=[],
            mcp_conn=None,
            originating_operator=None,
            run_id=run.id,
        )
        assert outcome is not None and outcome.output.startswith("ERROR")
        assert await _rows(db) == []


# ------------------------------------------------------------------ messengers


class _Channel:
    def __init__(self, ceiling: str) -> None:
        self._caps = ChannelCapabilities(max_classification=ceiling)
        self.said: list[tuple[str, str]] = []

    def capabilities(self) -> ChannelCapabilities:
        return self._caps

    async def say(self, external_id: str, text: str) -> None:
        self.said.append((external_id, text))


@pytest.mark.asyncio
async def test_above_the_ceiling_only_the_title_and_link_leave() -> None:
    channel = _Channel("public")
    await tell_sender_gated(
        channel,
        "chat-1",
        "Title\nhttps://x\nSecret text",
        "internal",
        withheld_text="Title\nhttps://x",
    )
    [(_, text)] = channel.said
    assert text.startswith("Title\nhttps://x\n")
    assert "Secret text" not in text


@pytest.mark.asyncio
async def test_cleared_channels_get_everything_and_the_bound_person_hears_it(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """End to end: the call commits, delivery says it on the person's bound
    messenger through the channel's `say`; a channel above its ceiling gets
    the title and link only."""
    cleared, public = _Channel("internal"), _Channel("public")
    bindings: dict[uuid.UUID, str] = {}

    async def _channels_for_tenant(db: Any, *, tenant_id: uuid.UUID) -> dict[str, Any]:
        return {"cleared": cleared, "public": public}

    async def _binding(
        db: Any, *, tenant_id: uuid.UUID, member_id: uuid.UUID, channel: str
    ) -> str | None:
        return bindings.get(member_id)

    async def _no_push(*args: Any, **kwargs: Any) -> None:
        return None

    monkeypatch.setattr("oc8.channels.registry.channels_for_tenant", _channels_for_tenant)
    monkeypatch.setattr("oc8.copilot.followups.live_binding_external_id", _binding)
    monkeypatch.setattr(delivery, "send_push_to_members", _no_push)
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        agent, task, run, people = await _world(db, tenant)
        bindings[people[0]] = "ext-ada"
        assert (await _call(db, tenant, agent, task, run, **_ARGS)).startswith("Sent")
    while service._background_tasks:
        await asyncio.gather(*list(service._background_tasks))
    [(who, full)] = cleared.said
    assert who == "ext-ada"
    assert _ARGS["title"] in full and _ARGS["text"] in full and _ARGS["link"] in full
    [(_, redacted)] = public.said
    assert _ARGS["title"] in redacted and _ARGS["link"] in redacted
    assert _ARGS["text"] not in redacted

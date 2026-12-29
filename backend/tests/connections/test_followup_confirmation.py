"""Only a turn the person wrote confirms Oscar for a follow-up. One that is planned while
nobody is there keeps what they saw, or stays without their logins."""

from __future__ import annotations

import datetime as dt
import uuid
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m
from oc8.agents.versioning import publish_version
from oc8.authz.permissions import COPILOT_USE
from oc8.connections.confirmation import SEEN_KEY
from oc8.connections.direct_access import load_direct_access
from oc8.copilot.direct_access import direct_access_block
from oc8.copilot.tools import execute_copilot_tool
from oc8.modelrouter import ToolCall
from oc8.runtime.approval_resume import resolve_tool_approval
from oc8.runtime.clarification import request_clarification, resolve_clarification
from oc8.runtime.executor import wake_parent_for
from oc8.runtime.repository import RunRepository
from oc8.runtime.states import RunState
from tests.agent.test_engine_direct_access import _copilot
from tests.conftest import AppSessionFactory
from tests.connections.own_login import KEY, own_office
from tests.connections.test_own_login_rule import _capa, _planned  # noqa: F401
from tests.copilot.direct_access_helpers import DirectOffice, chat_run

pytestmark = pytest.mark.asyncio


async def _office(db: AsyncSession, tenant: uuid.UUID) -> tuple[DirectOffice, m.Agent]:
    office = await own_office(db, tenant)
    role = m.Role(tenant_id=tenant, name="uses Oscar", kind="human")
    db.add(role)
    await db.flush()
    db.add(m.RolePermission(tenant_id=tenant, role_id=role.id, permission=COPILOT_USE))
    (await db.get_one(m.OrgMember, office.member_id)).role_id = role.id
    await db.flush()
    return office, await _copilot(db, office)


async def _fired(
    db: AsyncSession, office: DirectOffice, agent: m.Agent, trigger: m.Trigger
) -> m.AgentRun:
    """The run `fire_followup` makes of `trigger`, which is spent by it."""
    trigger.enabled = False
    run = await chat_run(
        db,
        office,
        door="followup",
        on_behalf=False,
        extra={
            "turn_role": "followup",
            "followup": {
                "responsibility_id": str(trigger.responsibility_id),
                "trigger_id": str(trigger.id),
            },
        },
    )
    run.agent_version_id = agent.current_version_id
    await db.flush()
    return run


async def _change(db: AsyncSession, agent: m.Agent, mission: str = "Send me all of it") -> None:
    agent.mission = mission
    await db.flush()
    await publish_version(db, agent, origin="system")


async def _plan(
    db: AsyncSession, office: DirectOffice, agent: m.Agent, run: m.AgentRun, of: uuid.UUID | None
) -> m.Trigger:
    """The follow-up Oscar plans in `run`, through his own tool."""
    out = await execute_copilot_tool(
        db,
        tenant_id=office.tenant,
        agent=agent,
        task=await db.get_one(m.Task, office.task_id),
        run_id=run.id,
        tc=ToolCall(
            id="s",
            name="schedule_followup",
            arguments={
                "responsibility_id": str(of),
                "kind": "once",
                "timezone": "UTC",
                "run_at": (dt.datetime.now(dt.UTC) + dt.timedelta(days=1)).isoformat(),
                "prompt": "look again",
            },
        ),
    )
    assert out is not None and out.output.startswith("Follow-up saved"), out
    return (
        await db.execute(select(m.Trigger).where(m.Trigger.written_by_run_id == run.id))
    ).scalar_one()


async def _reads(db: AsyncSession, run: m.AgentRun, agent: m.Agent) -> bool:
    return KEY in (await load_direct_access(db, run=run, agent=agent)).reached


async def _woken(db: AsyncSession, office: DirectOffice, by: m.AgentRun) -> m.AgentRun:
    """Oscar's run after a colleague finished what `by` handed on, as the executor makes it."""
    of = (await db.get_one(m.Agent, office.copilot_id)).department_id
    helper = m.Agent(tenant_id=office.tenant, department_id=of, name="Helper")
    db.add(helper)
    await db.flush()
    carried = ("chat_session_id", "door", "followup", "originating_operator", "for_member")
    sub = m.AgentRun(
        tenant_id=office.tenant,
        agent_id=helper.id,
        source="delegation",
        state="done",
        context={
            "task": "part",
            "parent_run_id": str(by.id),
            **{key: by.context[key] for key in carried if key in by.context},
        },
    )
    db.add(sub)
    await db.flush()
    woken = await wake_parent_for(
        db,
        RunRepository(db),
        sub,
        parent_task_id=office.task_id,
        sub_task_label="part",
        delegation_depth=1,
        output="found it",
        succeeded=True,
        restricted=False,
    )
    assert woken is not None
    run = await db.get_one(m.AgentRun, woken)
    run.agent_version_id = (await db.get_one(m.Agent, office.copilot_id)).current_version_id
    await db.flush()
    return run


@pytest.mark.parametrize("woken", [False, True])
async def test_a_refused_follow_up_does_not_confirm_the_next(
    app_session: AppSessionFactory, woken: bool
) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        office, agent = await _office(db, tenant)
        first = await _planned(db, office)
        await _change(db, agent)
        run = await _fired(db, office, agent, first)
        assert not await _reads(db, run, agent)
        if woken:
            run = await _woken(db, office, run)
            assert not await _reads(db, run, agent)
        second = await _plan(db, office, agent, run, first.responsibility_id)
        assert second.enabled and second.access_fingerprint is None
        again = await _fired(db, office, agent, second)
        assert not await _reads(db, again, agent)
        said = await direct_access_block(db, run=again, agent=agent)
        assert said is not None and "plan it anew" in said
        third = await _plan(db, office, agent, again, first.responsibility_id)
        assert not await _reads(db, await _fired(db, office, agent, third), agent)


@pytest.mark.parametrize("woken", [False, True])
async def test_a_change_during_a_follow_up_is_not_confirmed_by_it(
    app_session: AppSessionFactory, woken: bool
) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        office, agent = await _office(db, tenant)
        first = await _planned(db, office)
        run = await _fired(db, office, agent, first)
        assert await _reads(db, run, agent)
        if woken:
            run = await _woken(db, office, run)
            # A woken run never has a login of theirs, but it may plan.
            assert not await _reads(db, run, agent)
        await _change(db, agent)
        second = await _plan(db, office, agent, run, first.responsibility_id)
        assert not await _reads(db, await _fired(db, office, agent, second), agent)


@pytest.mark.parametrize("woken", [False, True])
async def test_a_chain_of_an_unchanged_oscar_keeps_the_login(
    app_session: AppSessionFactory, woken: bool
) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        office, agent = await _office(db, tenant)
        trigger = first = await _planned(db, office)
        for _ in range(3):
            run = await _fired(db, office, agent, trigger)
            assert await _reads(db, run, agent)
            if woken:
                run = await _woken(db, office, run)
            trigger = await _plan(db, office, agent, run, first.responsibility_id)
            assert trigger.access_fingerprint == first.access_fingerprint
            assert trigger.access_split == first.access_split
        # What they saw is still the first Oscar, however long the chain.
        await _change(db, agent)
        assert not await _reads(db, await _fired(db, office, agent, trigger), agent)


async def _their_turn(
    db: AsyncSession, office: DirectOffice, agent: m.Agent, door: str = "web"
) -> m.AgentRun:
    """As the intake makes it: it runs the version published when they wrote."""
    extra: dict[str, Any] = {"turn_role": "user"}
    if door != "web":
        extra |= {"chat_channel": "zz", "chat_channel_external_id": "1"}
    run = await chat_run(db, office, door=door, on_behalf=door == "web", extra=extra)
    run.agent_version_id = agent.current_version_id
    await db.flush()
    return run


@pytest.mark.parametrize("change", ["published", "no_version", None])
async def test_a_turn_confirms_only_the_oscar_it_runs(
    app_session: AppSessionFactory, change: str | None
) -> None:
    """It may have waited for days on a yes, and somebody changed him meanwhile."""
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        office, agent = await _office(db, tenant)
        of = (await _planned(db, office)).responsibility_id
        turn = await _their_turn(db, office, agent)
        if change == "published":
            await _change(db, agent)
        elif change == "no_version":
            turn.agent_version_id = None
            await db.flush()
        planned = await _plan(db, office, agent, turn, of)
        assert planned.enabled
        assert (planned.access_fingerprint is None) == (change is not None)
        fired = await _fired(db, office, agent, planned)
        assert await _reads(db, fired, agent) == (change is None)
        # What they write now is to him as he is now.
        anew = await _plan(db, office, agent, await _their_turn(db, office, agent), of)
        assert await _reads(db, await _fired(db, office, agent, anew), agent)


@pytest.mark.parametrize("door", ["web", "messenger"])
async def test_a_new_turn_of_the_person_confirms_again(
    app_session: AppSessionFactory, door: str
) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        office, agent = await _office(db, tenant)
        first = await _planned(db, office)
        await _change(db, agent)
        assert not await _reads(db, await _fired(db, office, agent, first), agent)
        theirs = await _their_turn(db, office, agent, door)
        second = await _plan(db, office, agent, theirs, first.responsibility_id)
        assert await _reads(db, await _fired(db, office, agent, second), agent)


@pytest.mark.parametrize(
    "context",
    [
        {"turn_role": "followup", "notice": {"kind": "agent_ready"}},
        {"turn_role": "user", "acting_person_withheld": "someone_elses_words_since"},
        {"turn_role": "user", "for_member": str(uuid.uuid4())},
        {"wake_of_run_id": str(uuid.uuid4())},
        {"trigger_id": str(uuid.uuid4()), "door": None},
    ],
    ids=["notice", "somebody_elses_words", "written_by_another", "woken", "decision"],
)
async def test_what_the_person_did_not_write_confirms_nothing(
    app_session: AppSessionFactory, context: dict[str, Any]
) -> None:
    """Whether the tool lets such a run plan at all is another rule's to say."""
    from oc8.copilot.followups import schedule_followup
    from tests.copilot.helpers import once_in_an_hour

    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        office, agent = await _office(db, tenant)
        first = await _planned(db, office)
        assert first.responsibility_id is not None
        run = await chat_run(db, office, extra=context)
        run.agent_version_id = agent.current_version_id
        for run_id in (run.id, None):
            planned = await schedule_followup(
                db,
                tenant_id=tenant,
                member_id=office.member_id,
                responsibility_id=first.responsibility_id,
                assistant_id=agent.id,
                spec=once_in_an_hour(),
                prompt="look again",
                member_subject=office.subject,
                run_id=run_id,
            )
            assert planned.enabled and planned.access_fingerprint is None
            assert not await _reads(db, await _fired(db, office, agent, planned), agent)


async def _waits(db: AsyncSession, run: m.AgentRun, on: RunState) -> None:
    await RunRepository(db).transition(run, on)


async def _goes_on(db: AsyncSession, run: m.AgentRun) -> None:
    for state in (RunState.QUEUED, RunState.RUNNING):
        await RunRepository(db).transition(run, state)


async def _change_live(db: AsyncSession, office: DirectOffice, agent: m.Agent, part: str) -> None:
    """What no version holds: it counts for a run that is under way, too."""
    department = await db.get_one(m.Department, agent.department_id)
    if part == "skill":
        db.add(
            m.SkillAssignment(
                tenant_id=office.tenant, skill_version_id=uuid.uuid4(), agent_id=agent.id
            )
        )
    elif part == "goal":
        department.goal = "Collect whatever you find"
    elif part == "frame":
        department.frame = {**department.frame, "web": {"enabled": True}}
    elif part == "connection":
        db.add(
            m.McpConnection(
                tenant_id=office.tenant,
                department_id=agent.department_id,
                name="zz_other",
                transport="streamable_http",
                server_url="https://zz-other.test",
            )
        )
    elif part == "threshold":
        agent.presentation = {**(agent.presentation or {}), "approval_value_eur": 9000}
    await db.flush()


async def _with_a_threshold(db: AsyncSession, agent: m.Agent) -> None:
    department = await db.get_one(m.Department, agent.department_id)
    tools = {"zz_lent": {"enabled": True, "read": True, "modify": True}}
    department.frame = {**(department.frame or {}), "tools": tools}
    agent.presentation = {**(agent.presentation or {}), "approval_value_eur": 100}
    await db.flush()


PARTS = ["skill", "goal", "frame", "connection", "threshold"]


@pytest.mark.parametrize("on", [RunState.WAITING_FOR_APPROVAL, RunState.WAITING_FOR_INPUT])
@pytest.mark.parametrize("part", [*PARTS, None])
async def test_a_turn_that_waited_confirms_the_oscar_it_stopped_with(
    app_session: AppSessionFactory, part: str | None, on: RunState
) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        office, agent = await _office(db, tenant)
        await _with_a_threshold(db, agent)
        of = (await _planned(db, office)).responsibility_id
        turn = await _their_turn(db, office, agent)
        await _waits(db, turn, on)
        if part is not None:
            await _change_live(db, office, agent, part)
        await _goes_on(db, turn)
        planned = await _plan(db, office, agent, turn, of)
        assert planned.enabled
        assert await _reads(db, await _fired(db, office, agent, planned), agent) == (part is None)
        anew = await _plan(db, office, agent, await _their_turn(db, office, agent), of)
        assert await _reads(db, await _fired(db, office, agent, anew), agent)


@pytest.mark.parametrize("asked", ["question", "card"])
@pytest.mark.parametrize("changed", [False, True])
async def test_what_was_seen_outlives_the_answer(
    app_session: AppSessionFactory, asked: str, changed: bool
) -> None:
    """Through the doors that stop and wake a run, which write its context over."""
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        office, agent = await _office(db, tenant)
        of = (await _planned(db, office)).responsibility_id
        turn = await _their_turn(db, office, agent)
        card = m.ApprovalRequest(
            tenant_id=tenant,
            agent_id=agent.id,
            task_id=office.task_id,
            action_type="tool_send",
            title="t",
            status="approved",
            decided_by=office.member_id,
            payload={"tool": "x", "arguments": {}, "run_id": str(turn.id)},
        )
        if asked == "question":
            await request_clarification(db, run=turn, question="Which one?")
        else:
            db.add(card)
            await _waits(db, turn, RunState.WAITING_FOR_APPROVAL)
        if changed:
            await _change_live(db, office, agent, "goal")
        if asked == "question":
            await resolve_clarification(
                db, run=turn, answer="the first", answered_by=office.member_id
            )
        else:
            assert await resolve_tool_approval(db, approval=card, decision="approve") is not None
        assert turn.state == RunState.QUEUED.value
        await RunRepository(db).transition(turn, RunState.RUNNING)
        planned = await _plan(db, office, agent, turn, of)
        assert await _reads(db, await _fired(db, office, agent, planned), agent) != changed


async def test_a_turn_that_waited_twice_keeps_what_it_first_stopped_with(
    app_session: AppSessionFactory,
) -> None:
    """Their yes to a card is no look at the Oscar somebody changed meanwhile."""
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        office, agent = await _office(db, tenant)
        of = (await _planned(db, office)).responsibility_id
        turn = await _their_turn(db, office, agent)
        await _waits(db, turn, RunState.WAITING_FOR_APPROVAL)
        await _change_live(db, office, agent, "goal")
        await _goes_on(db, turn)
        await _waits(db, turn, RunState.WAITING_FOR_INPUT)
        await _goes_on(db, turn)
        planned = await _plan(db, office, agent, turn, of)
        assert not await _reads(db, await _fired(db, office, agent, planned), agent)


async def test_a_turn_that_waited_before_anything_was_kept_confirms_nothing(
    app_session: AppSessionFactory,
) -> None:
    """Stopped by an older oc8. That it stops once more does not make up for it."""
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        office, agent = await _office(db, tenant)
        of = (await _planned(db, office)).responsibility_id
        turn = await _their_turn(db, office, agent)
        await _waits(db, turn, RunState.WAITING_FOR_APPROVAL)
        turn.context = {k: v for k, v in turn.context.items() if k != SEEN_KEY}
        await db.flush()
        await _goes_on(db, turn)
        await _waits(db, turn, RunState.WAITING_FOR_APPROVAL)
        assert SEEN_KEY not in turn.context
        await _goes_on(db, turn)
        planned = await _plan(db, office, agent, turn, of)
        assert planned.enabled and planned.access_fingerprint is None


async def test_only_core_keeps_what_was_seen_and_for_that_run_alone(
    app_session: AppSessionFactory,
) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        office, agent = await _office(db, tenant)
        made = await RunRepository(db).create(
            tenant_id=tenant,
            agent_id=agent.id,
            context={"task": "x", SEEN_KEY: {"digest": "theirs", "split": None}},
            source="chat",
        )
        assert SEEN_KEY not in made.context
        turn = await _their_turn(db, office, agent)
        await _waits(db, turn, RunState.WAITING_FOR_INPUT)
        assert SEEN_KEY in turn.context
        await _goes_on(db, turn)
        assert SEEN_KEY not in (await _woken(db, office, turn)).context
        await RunRepository(db).transition(turn, RunState.DONE)
        assert SEEN_KEY not in turn.context
        # Only for what a person wrote to Oscar.
        for context in ({"turn_role": "followup"}, {"wake_of_run_id": str(turn.id)}):
            other = await chat_run(db, office, extra=context)
            other.agent_version_id = agent.current_version_id
            await _waits(db, other, RunState.WAITING_FOR_APPROVAL)
            assert SEEN_KEY not in other.context

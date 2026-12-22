"""Whose data rights a run works under. Naming somebody who did not ask lends
their rights away; calling a person's run automatic lifts the limit. So every
rule is tested with the run it must NOT match as well, and where a run is
started from another one, through the code that really starts it."""

from __future__ import annotations

import datetime as dt
import uuid
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m
from oc8.agent.control_tools import MAX_DELEGATION_DEPTH, _create_delegation
from oc8.agent.decision_followup import carry_out_decision
from oc8.agent_tests.suites import start_suite
from oc8.auth import Principal
from oc8.collab import flow_agent_stage
from oc8.collab.flow_context import TRIGGER_ID_KEY
from oc8.collab.flow_engine import start_flow_run
from oc8.collab.flow_spec import parse_flow_spec
from oc8.collab.handoff import creator_id
from oc8.collab.intake import route_to_team_lead, start_parked_handoffs
from oc8.connections.acting import ACTING_PERSON_WITHHELD, SOMEONE_ELSES_WORDS
from oc8.conversations.log import CONVERSATION_COALESCE_PREFIX
from oc8.data_rights.asker import AUTOMATIC, UNIDENTIFIED, Asker, resolve_asker
from oc8.runtime.approval_resume import resolve_tool_approval
from oc8.runtime.executor import _act_as_rehearsing_member, wake_parent_for
from oc8.runtime.intake import enqueue_run
from oc8.runtime.person import SEVERAL_PEOPLE
from oc8.runtime.repository import RunRepository
from oc8.workspace.tasks import create_task
from tests.batches.test_driver import _runs
from tests.batches.test_driver import _setup as _batch_setup
from tests.batches.test_driver import _start as _batch_start
from tests.collab.test_flow_agent_stage import _agent_stage, _spec, _starter
from tests.conftest import AppSessionFactory
from tests.connections.helpers import member
from tests.factories import _make_agent
from tests.workspace.test_tasks import _actor

pytestmark = pytest.mark.asyncio


class _Queue:
    async def enqueue(self, *, run_id: uuid.UUID, tenant_id: uuid.UUID) -> None:
        return None


@pytest.fixture(autouse=True)
def _no_queue(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("oc8.runtime.intake.get_run_queue", _Queue)


def person(member_id: uuid.UUID) -> Asker:
    return Asker("person", member_id)


async def _task(
    db: AsyncSession, tenant: uuid.UUID, department: uuid.UUID, agent: uuid.UUID
) -> m.Task:
    task = m.Task(
        tenant_id=tenant,
        department_id=department,
        assigned_agent_id=agent,
        title="job",
        state="in_progress",
    )
    db.add(task)
    await db.flush()
    return task


async def _run(
    app_session: AppSessionFactory,
    agent: m.Agent,
    source: str,
    context: dict[str, Any] | None = None,
    *,
    coalesce_key: str | None = None,
) -> m.AgentRun:
    """A run as its enqueue site leaves it, working a task of its agent."""
    async with app_session(agent.tenant_id) as db:
        task = await _task(db, agent.tenant_id, agent.department_id, agent.id)
        run = m.AgentRun(
            tenant_id=agent.tenant_id,
            agent_id=agent.id,
            task_id=task.id,
            source=source,
            context=context or {},
            coalesce_key=coalesce_key,
        )
        db.add(run)
        await db.flush()
        return run


async def _ask(app_session: AppSessionFactory, run: m.AgentRun) -> Asker:
    async with app_session(run.tenant_id) as db:
        row = await db.get(m.AgentRun, run.id)
        assert row is not None
        return await resolve_asker(db, row)


async def _chat(
    app_session: AppSessionFactory, agent: m.Agent, owner: uuid.UUID, **context: Any
) -> dict[str, Any]:
    async with app_session(agent.tenant_id) as db:
        session = m.ChatSession(tenant_id=agent.tenant_id, agent_id=agent.id, member_id=owner)
        db.add(session)
        await db.flush()
        return {"chat_session_id": str(session.id), **context}


async def _trigger(
    app_session: AppSessionFactory, agent: m.Agent, creator: uuid.UUID, kind: str = "cron"
) -> str:
    fields: dict[str, dict[str, Any]] = {
        "cron": {"cron_expression": "0 7 * * *"},
        "event": {"event_source": "src", "event_type": "message"},
        "webhook": {"webhook_token": uuid.uuid4().hex},
    }
    async with app_session(agent.tenant_id) as db:
        row = m.Trigger(
            tenant_id=agent.tenant_id,
            agent_id=agent.id,
            kind=kind,
            task_text="t",
            created_by_member_id=creator,
            **fields[kind],
        )
        db.add(row)
        await db.flush()
        return str(row.id)


async def _colleague(app_session: AppSessionFactory, agent: m.Agent) -> m.Agent:
    async with app_session(agent.tenant_id) as db:
        row = m.Agent(tenant_id=agent.tenant_id, department_id=agent.department_id, name="Worker")
        db.add(row)
        await db.flush()
        return row


async def _delegate(
    app_session: AppSessionFactory, parent: m.AgentRun, target: m.Agent
) -> m.AgentRun:
    """`parent`'s sub-run, through the code that creates every delegation."""
    async with app_session(parent.tenant_id) as db:
        run = await db.get(m.AgentRun, parent.id)
        agent = await db.get(m.Agent, target.id)
        assert run is not None and agent is not None
        if run.task_id is None:  # the engine opens one when the run starts
            run.task_id = (await _task(db, run.tenant_id, agent.department_id, run.agent_id)).id
        task = await db.get(m.Task, run.task_id)
        assert task is not None
        sub = await _create_delegation(
            db,
            tenant_id=parent.tenant_id,
            task=task,
            executing_run=run,
            target=agent,
            task_text="sub",
            mcp_conn=None,
        )
        sub.task_id = (await _task(db, run.tenant_id, agent.department_id, agent.id)).id
        return sub


async def _wake(app_session: AppSessionFactory, child: m.AgentRun) -> m.AgentRun:
    """The lead's wake-up after `child`, through the executor's own code."""
    async with app_session(child.tenant_id) as db:
        run = await db.get(m.AgentRun, child.id)
        assert run is not None
        wake_id = await wake_parent_for(
            db,
            RunRepository(db),
            run,
            parent_task_id=uuid.UUID(run.context["parent_task_id"]),
            sub_task_label="sub",
            delegation_depth=1,
            output="done",
            succeeded=True,
            restricted=False,
        )
        wake = await db.get(m.AgentRun, wake_id)
        assert wake is not None
        return wake


# ------------------------------------------------- chat turns (source `chat`)


async def test_a_web_turn_is_its_owners(app_session: AppSessionFactory) -> None:
    agent = await _make_agent(app_session)
    anna = await member(app_session, agent.tenant_id, "anna")
    ctx = await _chat(app_session, agent, anna, originating_operator="anna")
    assert await _ask(app_session, await _run(app_session, agent, "chat", ctx)) == person(anna)


async def test_a_telegram_turn_is_its_owners(app_session: AppSessionFactory) -> None:
    agent = await _make_agent(app_session)
    anna = await member(app_session, agent.tenant_id, "anna")
    ctx = await _chat(app_session, agent, anna, for_person="anna")
    assert await _ask(app_session, await _run(app_session, agent, "chat", ctx)) == person(anna)


async def test_a_follow_up_in_a_chat_is_its_owners(app_session: AppSessionFactory) -> None:
    agent = await _make_agent(app_session)
    anna = await member(app_session, agent.tenant_id, "anna")
    ctx = await _chat(app_session, agent, anna, followup={"trigger_id": str(uuid.uuid4())})
    assert await _ask(app_session, await _run(app_session, agent, "chat", ctx)) == person(anna)
    named = {**ctx, "originating_operator": "anna"}
    assert await _ask(app_session, await _run(app_session, agent, "chat", named)) == person(anna)


@pytest.mark.parametrize(
    "words",
    [
        {"originating_operator": "boss"},
        {"originating_operator": "boss", "for_person": "anna"},
        {"for_person": SEVERAL_PEOPLE},
        # Anna asked for a new answer to words the boss had written.
        {"originating_operator": "anna", ACTING_PERSON_WITHHELD: SOMEONE_ELSES_WORDS},
    ],
)
async def test_an_oversight_reply_is_unidentified(
    app_session: AppSessionFactory, words: dict[str, Any]
) -> None:
    agent = await _make_agent(app_session)
    anna = await member(app_session, agent.tenant_id, "anna")
    await member(app_session, agent.tenant_id, "boss")
    run = await _run(app_session, agent, "chat", await _chat(app_session, agent, anna, **words))
    assert await _ask(app_session, run) == UNIDENTIFIED
    sub = await _delegate(app_session, run, await _colleague(app_session, agent))
    assert await _ask(app_session, sub) == UNIDENTIFIED
    assert await _ask(app_session, await _wake(app_session, sub)) == UNIDENTIFIED


@pytest.mark.parametrize("session_id", [str(uuid.uuid4()), "not-an-id"])
async def test_a_missing_chat_is_unidentified(
    app_session: AppSessionFactory, session_id: str
) -> None:
    agent = await _make_agent(app_session)
    await member(app_session, agent.tenant_id, "anna")
    ctx = {"chat_session_id": session_id, "originating_operator": "anna"}
    assert await _ask(app_session, await _run(app_session, agent, "chat", ctx)) == UNIDENTIFIED


async def test_a_removed_member_is_unidentified(app_session: AppSessionFactory) -> None:
    agent = await _make_agent(app_session)
    anna = await member(app_session, agent.tenant_id, "anna")
    chat = await _run(
        app_session,
        agent,
        "chat",
        await _chat(app_session, agent, anna, originating_operator="anna"),
    )
    manual = await _run(app_session, agent, "manual", {"originating_operator": "anna"})
    asked = await _run(app_session, agent, "manual", {"on_behalf_of": str(anna)})
    stamped = await _run(
        app_session, agent, "handoff", {"asker": {"kind": "person", "member_id": str(anna)}}
    )
    for run in (chat, manual, asked, stamped):
        assert await _ask(app_session, run) == person(anna)
    async with app_session(agent.tenant_id) as db:
        row = await db.get(m.OrgMember, anna)
        assert row is not None
        row.deleted_at = dt.datetime.now(dt.UTC)
    for run in (chat, manual, asked, stamped):
        assert await _ask(app_session, run) == UNIDENTIFIED


# ------------------------------------------------------------- delegation


async def test_a_delegation_from_a_chat_keeps_the_person(app_session: AppSessionFactory) -> None:
    agent = await _make_agent(app_session)
    anna = await member(app_session, agent.tenant_id, "anna")
    ctx = await _chat(app_session, agent, anna, originating_operator="anna")
    turn = await _run(app_session, agent, "chat", ctx)
    middle = await _colleague(app_session, agent)
    hop = await _delegate(app_session, turn, middle)
    second = await _delegate(app_session, hop, await _colleague(app_session, agent))
    assert await _ask(app_session, hop) == person(anna)
    assert await _ask(app_session, second) == person(anna)
    assert await _ask(app_session, await _wake(app_session, second)) == person(anna)


async def test_a_delegation_from_a_manual_run_keeps_the_person(
    app_session: AppSessionFactory,
) -> None:
    agent = await _make_agent(app_session)
    anna = await member(app_session, agent.tenant_id, "anna")
    run = await _run(app_session, agent, "manual", {"originating_operator": "anna"})
    sub = await _delegate(app_session, run, await _colleague(app_session, agent))
    assert sub.source == "delegation"
    assert await _ask(app_session, sub) == person(anna)
    assert await _ask(app_session, await _wake(app_session, sub)) == person(anna)


async def test_a_delegation_from_a_trigger_stays_automatic(app_session: AppSessionFactory) -> None:
    agent = await _make_agent(app_session)
    anna = await member(app_session, agent.tenant_id, "anna")
    trigger = await _trigger(app_session, agent, anna)
    run = await _run(app_session, agent, "cron", {"trigger_id": trigger})
    sub = await _delegate(app_session, run, await _colleague(app_session, agent))
    # The creator travels along; the run is still nobody's.
    assert sub.context["on_behalf_of"] == str(anna)
    assert await _ask(app_session, sub) == AUTOMATIC
    assert await _ask(app_session, await _wake(app_session, sub)) == AUTOMATIC


async def test_a_delegation_from_an_outside_conversation_is_unidentified(
    app_session: AppSessionFactory,
) -> None:
    """It carries the trigger but not the conversation's key: only the chain
    knows that a stranger asked."""
    agent = await _make_agent(app_session)
    anna = await member(app_session, agent.tenant_id, "anna")
    trigger = await _trigger(app_session, agent, anna, "event")
    run = await _run(
        app_session,
        agent,
        "event",
        {"trigger_id": trigger},
        coalesce_key=f"{CONVERSATION_COALESCE_PREFIX}{trigger}:login:+49",
    )
    sub = await _delegate(app_session, run, await _colleague(app_session, agent))
    assert sub.context["trigger_id"] == trigger
    assert await _ask(app_session, sub) == UNIDENTIFIED
    assert await _ask(app_session, await _wake(app_session, sub)) == UNIDENTIFIED


async def test_a_broken_chain_is_unidentified(app_session: AppSessionFactory) -> None:
    agent = await _make_agent(app_session)
    anna = await member(app_session, agent.tenant_id, "anna")
    other = await _make_agent(app_session)
    foreign = await _run(app_session, other, "cron", {"trigger_id": str(uuid.uuid4())})
    # What the run carries itself must not stand in for the root.
    carried = {"on_behalf_of": str(anna), "trigger_id": str(uuid.uuid4())}
    for link in (str(uuid.uuid4()), "not-an-id", str(foreign.id)):
        for key in ("parent_run_id", "wake_of_run_id"):
            run = await _run(app_session, agent, "delegation", {**carried, key: link})
            assert await _ask(app_session, run) == UNIDENTIFIED


async def test_a_copied_key_without_its_link_is_unidentified(
    app_session: AppSessionFactory,
) -> None:
    agent = await _make_agent(app_session)
    anna = await member(app_session, agent.tenant_id, "anna")
    for source in ("delegation", "decision", "handoff"):
        for carried in ({"on_behalf_of": str(anna)}, {"trigger_id": str(uuid.uuid4())}):
            run = await _run(app_session, agent, source, dict(carried))
            assert await _ask(app_session, run) == UNIDENTIFIED


async def test_a_loop_and_a_very_long_chain_are_unidentified(
    app_session: AppSessionFactory,
) -> None:
    agent = await _make_agent(app_session)
    root = await _run(app_session, agent, "cron", {"trigger_id": str(uuid.uuid4())})
    last, chain = root, []
    for _ in range(2 * MAX_DELEGATION_DEPTH + 3):
        last = await _run(app_session, agent, "delegation", {"parent_run_id": str(last.id)})
        chain.append(last)
    assert await _ask(app_session, chain[-2]) == AUTOMATIC
    assert await _ask(app_session, chain[-1]) == UNIDENTIFIED
    async with app_session(agent.tenant_id) as db:
        first = await db.get(m.AgentRun, chain[0].id)
        assert first is not None
        first.context = {"parent_run_id": str(chain[1].id), "trigger_id": str(uuid.uuid4())}
    assert await _ask(app_session, chain[1]) == UNIDENTIFIED


# ------------------------------------- triggers (`cron`, `event`, `webhook`)


@pytest.mark.parametrize("source", ["cron", "event", "webhook"])
async def test_a_triggered_run_is_automatic_even_with_a_creator(
    app_session: AppSessionFactory, source: str
) -> None:
    agent = await _make_agent(app_session)
    anna = await member(app_session, agent.tenant_id, "anna")
    ctx = {
        "trigger_id": await _trigger(app_session, agent, anna, source),
        "on_behalf_of": str(anna),
    }
    assert await _ask(app_session, await _run(app_session, agent, source, ctx)) == AUTOMATIC


async def test_an_outside_conversation_is_unidentified(app_session: AppSessionFactory) -> None:
    agent = await _make_agent(app_session)
    anna = await member(app_session, agent.tenant_id, "anna")
    ctx = {"trigger_id": str(uuid.uuid4()), "on_behalf_of": str(anna)}
    key = f"{CONVERSATION_COALESCE_PREFIX}{uuid.uuid4()}:login:+49"
    run = await _run(app_session, agent, "event", ctx, coalesce_key=key)
    assert await _ask(app_session, run) == UNIDENTIFIED


# ------------------------------------------------------------------ `manual`


async def test_a_manual_run_is_its_starters(app_session: AppSessionFactory) -> None:
    agent = await _make_agent(app_session)
    anna = await member(app_session, agent.tenant_id, "anna")
    ctx = {"originating_operator": "anna"}
    assert await _ask(app_session, await _run(app_session, agent, "manual", ctx)) == person(anna)
    ctx = {"originating_operator": "nobody", "on_behalf_of": str(anna)}
    assert await _ask(app_session, await _run(app_session, agent, "manual", ctx)) == UNIDENTIFIED


async def test_a_task_a_member_hands_in_is_theirs(app_session: AppSessionFactory) -> None:
    agent = await _make_agent(app_session, status="idle")
    tenant = agent.tenant_id
    anna = await member(app_session, tenant, "anna")
    async with app_session(tenant) as db:
        dept = await db.get(m.Department, agent.department_id)
        assert dept is not None
        dept.team_lead_agent_id = agent.id
        await db.flush()
        await create_task(
            db,
            actor=await _actor(db, tenant, "anna", role="org_admin"),
            tenant_id=tenant,
            department_id=dept.id,
            member_id=anna,
            instructions="please",
        )
    (run,) = await _runs(app_session, tenant, "manual")
    assert await _ask(app_session, run) == person(anna)


async def test_a_run_with_no_trace_is_unidentified(app_session: AppSessionFactory) -> None:
    agent = await _make_agent(app_session)
    await member(app_session, agent.tenant_id, "anna")
    for source in (
        "manual", "cron", "event", "webhook", "delegation", "decision",
        "handoff", "chat", "rehearsal", "batch", "flow",
    ):  # fmt: skip
        assert await _ask(app_session, await _run(app_session, agent, source)) == UNIDENTIFIED
    # `for_person` alone, outside a chat, says whose work a run continues --
    # never that they asked.
    run = await _run(app_session, agent, "manual", {"for_person": "anna"})
    assert await _ask(app_session, run) == UNIDENTIFIED


async def test_nobody_is_named_across_tenants(app_session: AppSessionFactory) -> None:
    agent = await _make_agent(app_session)
    other = await _make_agent(app_session)
    stranger = await member(app_session, other.tenant_id, "anna")
    contexts: list[dict[str, Any]] = [
        {"originating_operator": "anna"},
        {"on_behalf_of": str(stranger)},
        {"asker": {"kind": "person", "member_id": str(stranger)}},
        await _chat(app_session, other, stranger, originating_operator="anna"),
    ]
    for ctx in contexts:
        assert await _ask(app_session, await _run(app_session, agent, "manual", ctx)) == (
            UNIDENTIFIED
        )


# ---------------------------------------------------------------- `decision`


async def _decided(app_session: AppSessionFactory, asking: m.AgentRun, by: uuid.UUID) -> m.AgentRun:
    async with app_session(asking.tenant_id) as db:
        approval = m.ApprovalRequest(
            tenant_id=asking.tenant_id,
            agent_id=asking.agent_id,
            action_type="decision",
            title="refund?",
            status="approved",
            decided_by=by,
            payload={"run_id": str(asking.id)},
        )
        db.add(approval)
        await db.flush()
        run_id = await carry_out_decision(
            db, approval=approval, decision="approve", reason="do it my way", option=None
        )
    async with app_session(asking.tenant_id) as db:
        run = await db.get(m.AgentRun, run_id)
        assert run is not None and run.source == "decision"
        return run


async def test_a_decision_stays_with_the_run_that_asked(app_session: AppSessionFactory) -> None:
    agent = await _make_agent(app_session)
    anna = await member(app_session, agent.tenant_id, "anna")
    boss = await member(app_session, agent.tenant_id, "boss")
    trigger = await _trigger(app_session, agent, anna)
    # A follow-up in Anna's chat: its decision run carries that follow-up's
    # trigger, which must not make her run an automatic one.
    chat = await _chat(
        app_session,
        agent,
        anna,
        originating_operator="anna",
        followup={"trigger_id": trigger},
    )
    from_chat = await _decided(app_session, await _run(app_session, agent, "chat", chat), boss)
    assert from_chat.context["trigger_id"] == trigger
    assert await _ask(app_session, from_chat) == person(anna)

    cron = await _run(app_session, agent, "cron", {"trigger_id": trigger})
    from_cron = await _decided(app_session, cron, boss)
    assert await _ask(app_session, from_cron) == AUTOMATIC

    outside = await _run(
        app_session,
        agent,
        "event",
        {"trigger_id": trigger},
        coalesce_key=f"{CONVERSATION_COALESCE_PREFIX}{trigger}:login:+49",
    )
    assert await _ask(app_session, await _decided(app_session, outside, boss)) == UNIDENTIFIED


async def test_an_approved_call_resumes_as_the_person_who_asked(
    app_session: AppSessionFactory,
) -> None:
    agent = await _make_agent(app_session)
    anna = await member(app_session, agent.tenant_id, "anna")
    boss = await member(app_session, agent.tenant_id, "boss")
    run = await _run(app_session, agent, "manual", {"originating_operator": "anna"})
    async with app_session(agent.tenant_id) as db:
        row = await db.get(m.AgentRun, run.id)
        assert row is not None
        row.state = "waiting_for_approval"
        approval = m.ApprovalRequest(
            tenant_id=agent.tenant_id,
            agent_id=agent.id,
            action_type="tool_send",
            title="send?",
            status="approved",
            decided_by=boss,
            payload={"run_id": str(run.id), "tool": "x", "arguments": {}},
        )
        db.add(approval)
        await db.flush()
        await resolve_tool_approval(db, approval=approval, decision="approve")
    assert await _ask(app_session, run) == person(anna)


# ----------------------------------------------------------- `flow`, `handoff`


async def _start_flow(
    app_session: AppSessionFactory, *, triggered: bool
) -> tuple[m.Agent, uuid.UUID, m.AgentRun, m.AgentRun]:
    """A flow with an agent stage and a handoff to that agent's department:
    its stage run and the run the accepted handoff starts."""
    agent = await _make_agent(app_session, status="idle")
    tenant = agent.tenant_id
    async with app_session(tenant) as db:
        anna = await _starter(db, agent)
        dept = await db.get(m.Department, agent.department_id)
        assert dept is not None
        dept.team_lead_agent_id = agent.id
        db.add(m.HandoffType(tenant_id=tenant, name="won", payload_schema={"type": "object"}))
        spec = _spec(
            agent.department_id,
            _agent_stage("rate", agent.id),
            {"id": "kickoff", "handoff": {"type": "won", "to_department_id": str(dept.id)}},
        )
        flow = m.Flow(tenant_id=tenant, name="Deals")
        db.add(flow)
        await db.flush()
        version = m.FlowVersion(
            tenant_id=tenant,
            flow_id=flow.id,
            semver="1.0.0",
            spec=spec,
            artifact_hash=b"\x00" * 32,
        )
        trigger = uuid.uuid4()
        db.add(version)
        await db.flush()
        await start_flow_run(
            db,
            tenant_id=tenant,
            flow_version=version,
            spec=parse_flow_spec(spec),
            context={"customer": "ACME", **({TRIGGER_ID_KEY: str(trigger)} if triggered else {})},
            started_by=anna.id,
            started_by_trigger_id=trigger if triggered else None,
        )
    await flow_agent_stage.wait_idle()
    async with app_session(tenant) as db:
        handoff = (await db.execute(select(m.Handoff))).scalar_one()
        handoff.status = "accepted"
        await db.flush()
        await route_to_team_lead(db, handoff, tenant_id=tenant)
    (stage,) = await _runs(app_session, tenant, "flow")
    (handed,) = await _runs(app_session, tenant, "handoff")
    return agent, anna.id, stage, handed


async def test_a_scheduled_flow_and_its_handoffs_are_automatic(
    app_session: AppSessionFactory,
) -> None:
    agent, _anna, stage, handed = await _start_flow(app_session, triggered=True)
    worker = await _colleague(app_session, agent)
    for run in (stage, handed):
        assert await _ask(app_session, run) == AUTOMATIC
        assert await _ask(app_session, await _delegate(app_session, run, worker)) == AUTOMATIC


async def test_a_flow_a_person_started_is_theirs_at_every_stage(
    app_session: AppSessionFactory,
) -> None:
    agent, anna, stage, handed = await _start_flow(app_session, triggered=False)
    worker = await _colleague(app_session, agent)
    for run in (stage, handed):
        assert await _ask(app_session, run) == person(anna)
        assert await _ask(app_session, await _delegate(app_session, run, worker)) == person(anna)


async def _raised_handoff(
    app_session: AppSessionFactory, agent: m.Agent, created_by: uuid.UUID, *, paused: bool = False
) -> m.AgentRun:
    """The run of an accepted handoff `created_by` raised by hand; `paused`:
    the lead was paused when it arrived, and its resume started the run."""
    tenant = agent.tenant_id
    async with app_session(tenant) as db:
        dept = await db.get(m.Department, agent.department_id)
        lead = await db.get(m.Agent, agent.id)
        assert dept is not None and lead is not None
        dept.team_lead_agent_id = lead.id
        lead.pause_reason = "manual" if paused else None
        htype = m.HandoffType(tenant_id=tenant, name=uuid.uuid4().hex, payload_schema={})
        db.add(htype)
        await db.flush()
        handoff = m.Handoff(
            tenant_id=tenant,
            handoff_type_id=htype.id,
            source_department_id=dept.id,
            target_department_id=dept.id,
            # Whatever the payload claims, it names nobody.
            payload={"asker": {"kind": "automatic", "member_id": None}},
            status="accepted",
            created_by=created_by,
        )
        db.add(handoff)
        await db.flush()
        await route_to_team_lead(db, handoff, tenant_id=tenant)
    if paused:
        assert await _runs(app_session, tenant, "handoff") == []
        async with app_session(tenant) as db:
            lead = await db.get(m.Agent, agent.id)
            assert lead is not None
            lead.pause_reason = None
            await start_parked_handoffs(db, lead)
    return (await _runs(app_session, tenant, "handoff"))[-1]


@pytest.mark.parametrize("paused", [False, True])
async def test_a_handoff_a_person_raised_is_theirs(
    app_session: AppSessionFactory, paused: bool
) -> None:
    agent = await _make_agent(app_session, status="idle")
    anna = await member(app_session, agent.tenant_id, "anna")
    async with app_session(agent.tenant_id) as db:
        raised_by = await creator_id(
            db, Principal(subject="anna", tenant_id=agent.tenant_id, role="org_admin")
        )
    run = await _raised_handoff(app_session, agent, raised_by, paused=paused)
    assert await _ask(app_session, run) == person(anna)


async def test_a_handoff_nobody_known_raised_is_unidentified(
    app_session: AppSessionFactory,
) -> None:
    agent = await _make_agent(app_session, status="idle")
    anna = await member(app_session, agent.tenant_id, "anna")
    async with app_session(agent.tenant_id) as db:
        row = await db.get(m.OrgMember, anna)
        assert row is not None
        # A token that is no person's, though its subject reads like Anna's.
        ids = [
            await creator_id(
                db,
                Principal(subject=subject, tenant_id=agent.tenant_id, role="org_admin", kind=kind),
            )
            for subject, kind in (
                ("anna", "plugin"),
                (str(row.subject_uuid), "plugin"),
                ("anna", "agent"),
                (str(agent.id), "agent"),
            )
        ]
    assert ids[-1] == agent.id
    for raised_by in ids:
        run = await _raised_handoff(app_session, agent, raised_by)
        assert await _ask(app_session, run) == UNIDENTIFIED


# ------------------------------------------------------ `batch`, `rehearsal`


async def test_a_batch_belongs_to_the_person_who_started_it(
    app_session: AppSessionFactory,
) -> None:
    agent, anna, batch_id = await _batch_setup(app_session, 1)
    await _batch_start(app_session, agent, batch_id)
    (run,) = await _runs(app_session, agent.tenant_id)
    assert await _ask(app_session, run) == person(anna)


@pytest.mark.parametrize("own_case", [True, False])
async def test_a_rehearsal_is_its_starters_only_on_their_own_case(
    app_session: AppSessionFactory, own_case: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def _can_rehearse(*_a: Any, **_k: Any) -> bool:
        return True

    monkeypatch.setattr("oc8.runtime.executor.runtime_supports_rehearsal", _can_rehearse)
    agent = await _make_agent(app_session, status="idle")
    tenant = agent.tenant_id
    anna = await member(app_session, tenant, "anna")
    author = anna if own_case else await member(app_session, tenant, "bob")
    async with app_session(tenant) as db:
        db.add(
            m.AgentTestCase(
                tenant_id=tenant,
                agent_id=agent.id,
                title="case",
                input="q",
                expectation="a",
                input_by=author,
                expectation_by=author,
            )
        )
        await db.flush()
        row = await db.get(m.Agent, agent.id)
        assert row is not None
        await start_suite(db, agent=row, member_id=anna, trigger="manual")
    (run,) = await _runs(app_session, tenant, "rehearsal")
    async with app_session(tenant) as db:
        live, row = await db.get(m.AgentRun, run.id), await db.get(m.Agent, agent.id)
        assert live is not None and row is not None
        assert await _act_as_rehearsing_member(db, live, row) is None
    expected = person(anna) if own_case else UNIDENTIFIED
    assert await _ask(app_session, run) == expected


# ---------------------------------------------------------------- the stamp


@pytest.mark.parametrize(
    "stamp",
    [
        None,
        "automatic",
        {},
        {"kind": "admin"},
        {"kind": "person"},
        {"kind": "person", "member_id": "x"},
        {"kind": "unidentified", "member_id": None},
    ],
)
async def test_an_unreadable_stamp_is_unidentified(
    app_session: AppSessionFactory, stamp: Any
) -> None:
    agent = await _make_agent(app_session)
    anna = await member(app_session, agent.tenant_id, "anna")
    root = await _run(app_session, agent, "cron", {"trigger_id": str(uuid.uuid4())})
    # Neither the chain nor a carried person stands in for it.
    ctx = {"asker": stamp, "parent_run_id": str(root.id), "on_behalf_of": str(anna)}
    assert await _ask(app_session, await _run(app_session, agent, "handoff", ctx)) == UNIDENTIFIED


@pytest.mark.parametrize(
    "source",
    ["manual", "cron", "event", "webhook", "delegation", "chat", "rehearsal", "batch", "flow"],
)
async def test_the_intake_drops_a_stamp_no_site_may_set(
    app_session: AppSessionFactory, source: str
) -> None:
    agent = await _make_agent(app_session)
    async with app_session(agent.tenant_id) as db:
        run, _published = await enqueue_run(
            db,
            tenant_id=agent.tenant_id,
            agent_id=agent.id,
            context={"task": "t", "asker": {"kind": "automatic", "member_id": None}},
            source=source,
        )
    assert "asker" not in run.context
    assert await _ask(app_session, run) == UNIDENTIFIED

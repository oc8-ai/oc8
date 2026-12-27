"""Others read a note. So no run writes one that was told something out of a chat with
Oscar, with somebody's own agent or a temporary chat, however many steps lie between. That
goes with the marks of what a run read (`data_rights.touched`), so there is a test here for
each place they are handed on at."""

from __future__ import annotations

import uuid
from collections.abc import Awaitable, Callable
from typing import Any

import pytest
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m
from oc8.approvals.service import decide_approval
from oc8.authz.scope import AgentActor
from oc8.chat.context import registry
from oc8.chat.temporary import TEMPORARY_CHAT_KEY
from oc8.collab.flow_context import FLOW_ASKER_KEY, FLOW_ROOT_KEY, TRIGGER_ID_KEY
from oc8.connections.causal import DECISION_OF_KEY
from oc8.conversations.log import HISTORY_LIMIT, recent
from oc8.data_rights.asker import ASKER_KEY, AUTOMATIC, Asker, asker_stamp
from oc8.data_rights.private_work import _SET_UP, _TOLD, PRIVATE_WORDS_KEY, holds_private_words
from oc8.data_rights.results import content_audience, hidden_runs, readable_runs
from oc8.data_rights.touched import (
    AREAS_KEY,
    FLOW_AREAS_KEY,
    PRIVATE_WORDS,
    entries_of,
    flow_mark,
    hand_up,
    inherit_areas,
    inherit_from_files,
    runs_mark,
    take_over_private_words,
)
from oc8.db.session import tenant_session
from oc8.memory.router import retrieve_context, write_memory
from oc8.modelrouter import ToolCall
from oc8.world import read
from oc8.world.asking import ask_map
from oc8.world.tool_schemas import offered_of
from oc8.world.tools import execute_world_tool, world_tools_for
from tests.data_rights.rights import ALL_ODOO
from tests.data_rights.test_touched import _embedder
from tests.world.chart import Chart
from tests.world.test_notes import _stored
from tests.world.test_sight import _agent
from tests.world.test_tools import _in_process, _inside, _offers
from tests.world.test_tools import _run_of as _stored_run

__all__ = ["_embedder"]

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("redis_url", "_embedder")]

STAMP = asker_stamp(AUTOMATIC)

#: Starts a run of the agent from the run named, and returns it.
Step = Callable[[Chart, m.Agent, uuid.UUID], Awaitable[uuid.UUID]]


async def _run(chart: Chart, run_id: uuid.UUID) -> m.AgentRun:
    async with chart.acme.app_session(chart.acme.tenant) as db:
        return await db.get_one(m.AgentRun, run_id)


async def _starts(chart: Chart, run_id: uuid.UUID) -> uuid.UUID:
    """A leg of the run starts, as when it is made."""
    async with chart.acme.app_session(chart.acme.tenant) as db:
        await inherit_areas(db, await db.get_one(m.AgentRun, run_id))
    return run_id


async def _run_of(chart: Chart, agent: m.Agent, *who: Any, **fields: Any) -> uuid.UUID:
    return await _starts(chart, await _stored_run(chart, agent, *who, **fields))


async def _delegated(chart: Chart, agent: m.Agent, by: uuid.UUID) -> uuid.UUID:
    return await _run_of(
        chart, agent, source="delegation", context={**STAMP, "parent_run_id": str(by)}
    )


async def _woken(chart: Chart, agent: m.Agent, by: uuid.UUID) -> uuid.UUID:
    sub = await _delegated(chart, agent, by)
    return await _run_of(
        chart, agent, source="delegation", context={**STAMP, "wake_of_run_id": str(sub)}
    )


async def _decided(chart: Chart, agent: m.Agent, by: uuid.UUID) -> uuid.UUID:
    return await _run_of(
        chart, agent, source="decision", context={**STAMP, DECISION_OF_KEY: str(by)}
    )


async def _handed(
    chart: Chart, agent: m.Agent, by: uuid.UUID | None = None, **fields: Any
) -> uuid.UUID:
    """The run of a handoff the task of `by` led to, or what `fields` say."""
    run_id = await _stored_run(chart, agent, source="handoff", context=STAMP)
    work = (await _run(chart, run_id)).task_id
    behind = (await _run(chart, by)).task_id if by is not None else None
    async with chart.acme.app_session(chart.acme.tenant) as db:
        kind = m.HandoffType(
            tenant_id=chart.acme.tenant, name=uuid.uuid4().hex, payload_schema={"type": "object"}
        )
        db.add(kind)
        await db.flush()
        row = {
            "source_task_id": behind,
            "target_task_id": work,
            "created_by": agent.id,
            "source_department_id": agent.department_id,
            "target_department_id": agent.department_id,
        }
        db.add(
            m.Handoff(
                tenant_id=chart.acme.tenant,
                handoff_type_id=kind.id,
                payload={},
                status="accepted",
                **{**row, **fields},
            )
        )
    return await _starts(chart, run_id)


async def _flow(chart: Chart, **fields: Any) -> uuid.UUID:
    async with chart.acme.app_session(chart.acme.tenant) as db:
        flow = m.Flow(tenant_id=chart.acme.tenant, name=uuid.uuid4().hex)
        db.add(flow)
        await db.flush()
        version = m.FlowVersion(
            tenant_id=chart.acme.tenant,
            flow_id=flow.id,
            semver="1",
            spec={},
            artifact_hash=b"x",
        )
        db.add(version)
        await db.flush()
        run = m.FlowRun(
            tenant_id=chart.acme.tenant,
            flow_version_id=version.id,
            **{"status": "running", "context": {}, **fields},
        )
        db.add(run)
        await db.flush()
        return run.id


async def _stage(chart: Chart, agent: m.Agent, flow: uuid.UUID) -> uuid.UUID:
    return await _run_of(chart, agent, source="flow", context={**STAMP, FLOW_ROOT_KEY: str(flow)})


async def _flow_after(
    chart: Chart, *, run: uuid.UUID | None = None, flow: uuid.UUID | None = None
) -> uuid.UUID:
    """A flow that started because this had ended, as `collab.flow_triggers` stores it."""
    async with chart.acme.app_session(chart.acme.tenant) as db:
        if flow is None:
            mark = await runs_mark(db, [run])
        else:
            mark = await flow_mark(db, await db.get_one(m.FlowRun, flow))
    context = {TRIGGER_ID_KEY: str(uuid.uuid4()), FLOW_ASKER_KEY: STAMP[ASKER_KEY]}
    return await _flow(chart, context={**context, FLOW_AREAS_KEY: mark.stored()})


async def _set_off(chart: Chart, agent: m.Agent, by: uuid.UUID) -> uuid.UUID:
    return await _stage(chart, agent, await _flow_after(chart, run=by))


async def _set_off_by_a_flow(chart: Chart, agent: m.Agent, by: uuid.UUID) -> uuid.UUID:
    first = await _flow_after(chart, run=by)
    return await _stage(chart, agent, await _flow_after(chart, flow=first))


async def _handed_by_a_flow(chart: Chart, agent: m.Agent, by: uuid.UUID) -> uuid.UUID:
    flow = await _flow_after(chart, run=by)
    return await _handed(chart, agent, flow_run_id=flow)


async def _two_delegations(chart: Chart, agent: m.Agent, by: uuid.UUID) -> uuid.UUID:
    return await _delegated(chart, agent, await _delegated(chart, agent, by))


async def _by_every_way(chart: Chart, agent: m.Agent, by: uuid.UUID) -> uuid.UUID:
    for step in (_delegated, _decided, _set_off, _woken, _handed):
        by = await step(chart, agent, by)
    return by


STEPS = [
    _delegated,
    _woken,
    _decided,
    _handed,
    _set_off,
    _set_off_by_a_flow,
    _handed_by_a_flow,
    _two_delegations,
    _by_every_way,
]


async def _own_agent(chart: Chart, anna: uuid.UUID) -> m.Agent:
    own = await _agent(chart, *ALL_ODOO)
    await chart.acme.change(
        m.Department,
        own.department_id,
        kind="personal",
        owner_member_id=anna,
        frame={"closed": True},
    )
    return own


async def _begins(chart: Chart, where: str) -> uuid.UUID:
    """A turn of Anna's in such a chat, or else work of a department."""
    anna = await chart.person("anna", *ALL_ODOO)
    if where == "schedule":
        agent = await _agent(chart, *ALL_ODOO)
        return await _run_of(chart, agent, source="cron", context=STAMP)
    if where == "oscar":
        agent = await _agent(chart, *ALL_ODOO, is_tenant_assistant=True)
    elif where == "own":
        agent = await _own_agent(chart, anna)
    else:
        agent = await _agent(chart, *ALL_ODOO)
    run_id = await _run_of(chart, agent, anna)
    if where == "temporary":
        chat = uuid.UUID(str((await _run(chart, run_id)).context["chat_session_id"]))
        await chart.acme.change(m.ChatSession, chat, temporary=True)
    return await _starts(chart, run_id)


async def _may(chart: Chart, run_id: uuid.UUID, agent: m.Agent) -> bool:
    """Whether the run may note: offered and carried out are one."""
    firm = await chart.ref("Solar21")
    before = len(await _stored(chart))
    offered = await _offers(chart, run_id, agent)
    call = {"ref": str(firm), "text": "They pay late"}
    said = await _in_process(chart, run_id, agent, "world_note", call)
    seen = await _in_process(chart, run_id, agent, "world_look", {"ref": str(firm)})
    assert _inside(seen)["name"] == "Solar21"
    may = "world_note" in offered
    # The model hears of it in one sentence, before it promises a note and when it tries.
    [look] = [one for one in offered_of(offered) if one.name == "world_look"]
    assert ("No note can be written" in look.description) is not may
    assert said.startswith("Noted" if may else "ERROR: No note can be written"), said
    assert len(await _stored(chart)) == before + may
    return may


@pytest.mark.parametrize("where", ["oscar", "own", "temporary"])
@pytest.mark.parametrize("step", STEPS)
async def test_what_began_in_private_becomes_no_note(chart: Chart, where: str, step: Step) -> None:
    begun = await _begins(chart, where)
    agent = await _agent(chart, *ALL_ODOO)
    assert not await _may(chart, await step(chart, agent, begun), agent)


@pytest.mark.parametrize("where", ["schedule", "department"])
@pytest.mark.parametrize("step", STEPS)
async def test_the_work_of_a_department_is_noted(chart: Chart, where: str, step: Step) -> None:
    begun = await _begins(chart, where)
    agent = await _agent(chart, *ALL_ODOO)
    assert await _may(chart, await step(chart, agent, begun), agent)


@pytest.mark.parametrize("step", STEPS)
async def test_an_origin_nobody_can_tell_counts_as_private(chart: Chart, step: Step) -> None:
    """The run it came from is gone."""
    begun = await _begins(chart, "schedule")
    agent = await _agent(chart, *ALL_ODOO)
    # What `begun` itself came from: it is still there, and says so.
    of = {**STAMP, "parent_run_id": str(uuid.uuid4())}
    await chart.acme.change(m.AgentRun, begun, source="delegation", context=of)
    await _starts(chart, begun)
    assert not await _may(chart, await step(chart, agent, begun), agent)


@pytest.mark.parametrize("step", [_delegated, _decided, _handed])
async def test_a_run_that_is_gone_tells_no_origin(chart: Chart, step: Step) -> None:
    begun = await _begins(chart, "schedule")
    agent = await _agent(chart, *ALL_ODOO)
    run_id = await step(chart, agent, begun)
    async with chart.acme.app_session(chart.acme.tenant) as db:
        await db.execute(delete(m.AgentRun).where(m.AgentRun.id == begun))
    # What it was told is with it by now. Of a run that is made after that, or goes on.
    assert await _may(chart, run_id, agent)
    assert not await _may(chart, await _starts(chart, run_id), agent)


@pytest.mark.parametrize("source", ["delegation", "decision", "handoff", "chat"])
async def test_a_run_that_does_not_say_where_it_came_from(chart: Chart, source: str) -> None:
    agent = await _agent(chart, *ALL_ODOO)
    assert not await _may(chart, await _run_of(chart, agent, source=source, context=STAMP), agent)


async def test_a_delegation_in_a_flow_whose_run_is_gone(chart: Chart) -> None:
    """The flow is there, but what the agent was told came from that run."""
    agent = await _agent(chart, *ALL_ODOO)
    of = {**STAMP, FLOW_ROOT_KEY: str(await _flow(chart)), "parent_run_id": str(uuid.uuid4())}
    assert not await _may(
        chart, await _run_of(chart, agent, source="delegation", context=of), agent
    )


async def test_what_an_own_agent_does_without_a_chat_is_private_too(chart: Chart) -> None:
    own = await _own_agent(chart, await chart.person("anna", *ALL_ODOO))
    agent = await _agent(chart, *ALL_ODOO)
    begun = await _run_of(chart, own, source="cron", context=STAMP)
    assert not await _may(chart, await _delegated(chart, agent, begun), agent)


@pytest.mark.parametrize(("where", "private"), [("oscar", True), ("department", False)])
async def test_whose_chat_it_is_tells_it_without_a_chain(
    chart: Chart, where: str, private: bool
) -> None:
    turn = await _run(chart, await _begins(chart, where))
    of = {**STAMP, "chat_session_id": turn.context["chat_session_id"]}
    run_id = await _run_of(chart, await _agent(chart, *ALL_ODOO), context=of)
    async with chart.acme.app_session(chart.acme.tenant) as db:
        assert await holds_private_words(db, await db.get_one(m.AgentRun, run_id)) is private


async def test_a_flow_somebodys_own_agent_worked_in(chart: Chart) -> None:
    own = await _own_agent(chart, await chart.person("anna", *ALL_ODOO))
    agent = await _agent(chart, *ALL_ODOO)
    for asked, may in ((agent, True), (own, False)):
        look = await _run_of(chart, asked, source="cron", context=STAMP)
        flow = await _flow(chart, context={"stages": {"look": {"run_id": str(look)}}})
        assert await _may(chart, await _stage(chart, agent, flow), agent) is may


async def test_a_flow_that_is_gone(chart: Chart) -> None:
    agent = await _agent(chart, *ALL_ODOO)
    assert not await _may(chart, await _stage(chart, agent, uuid.uuid4()), agent)


async def test_a_handoff_of_a_flow_whose_run_is_gone(chart: Chart) -> None:
    agent = await _agent(chart, *ALL_ODOO)
    begun = await _run_of(chart, agent, source="cron", context=STAMP)
    flow = await _flow(chart)
    assert await _may(chart, await _handed(chart, agent, begun, flow_run_id=flow), agent)
    raised = await _handed(chart, agent, begun, flow_run_id=flow)
    async with chart.acme.app_session(chart.acme.tenant) as db:
        await db.execute(delete(m.AgentRun).where(m.AgentRun.id == begun))
    assert not await _may(chart, await _starts(chart, raised), agent)


async def test_a_handoff_somebody_raised_by_hand_is_no_secret(chart: Chart) -> None:
    anna = await chart.person("anna", *ALL_ODOO)
    async with chart.acme.app_session(chart.acme.tenant) as db:
        hers = (await db.get_one(m.OrgMember, anna)).subject_uuid
    agent = await _agent(chart, *ALL_ODOO)
    assert await _may(chart, await _handed(chart, agent, created_by=hers), agent)
    # By an agent, and nobody can tell in which run.
    assert not await _may(chart, await _handed(chart, agent), agent)
    # By her, out of a task whose run is gone: what it was about cannot be told.
    begun = await _run_of(chart, agent, source="cron", context=STAMP)
    raised = await _handed(chart, agent, begun, created_by=hers)
    assert await _may(chart, raised, agent)
    async with chart.acme.app_session(chart.acme.tenant) as db:
        await db.execute(delete(m.AgentRun).where(m.AgentRun.id == begun))
    assert not await _may(chart, await _starts(chart, raised), agent)


async def _old(chart: Chart, agent: m.Agent) -> uuid.UUID:
    run_id = await _run_of(chart, agent, source="cron", context=STAMP)
    await chart.acme.change(m.AgentRun, run_id, says_private_words=None)
    return run_id


async def test_a_run_from_before_runs_said_so_and_what_goes_on_from_it(chart: Chart) -> None:
    agent = await _agent(chart, *ALL_ODOO)
    old = await _old(chart, agent)
    assert not await _may(chart, old, agent)
    assert not await _may(chart, await _delegated(chart, agent, old), agent)


async def test_a_flow_from_before_flows_said_so(chart: Chart) -> None:
    agent = await _agent(chart, *ALL_ODOO)
    context = {TRIGGER_ID_KEY: str(uuid.uuid4()), FLOW_ASKER_KEY: STAMP[ASKER_KEY]}
    flow = await _flow(chart, context=context)
    assert not await _may(chart, await _stage(chart, agent, flow), agent)
    # One a person started by hand began with that.
    assert await _may(chart, await _stage(chart, agent, await _flow(chart)), agent)


async def test_it_hides_no_run_from_anybody(chart: Chart) -> None:
    """A run that only heard private words read nothing."""
    boss = await chart.person("boss")
    agent = await _agent(chart, *ALL_ODOO)
    run_id = await _delegated(chart, agent, await _begins(chart, "oscar"))
    async with chart.acme.app_session(chart.acme.tenant) as db:
        run = await db.get_one(m.AgentRun, run_id)
        assert entries_of(run.context) == {PRIVATE_WORDS}
        for who in (boss, None):
            assert not await hidden_runs(db, [run], member_id=who)
            seen = await readable_runs(db, m.AgentRun.id == run_id, member_id=who)
            assert await db.scalar(select(m.AgentRun.id).where(m.AgentRun.id == run_id, seen))
        assert await content_audience(db, run_id) is None
        assert not (await runs_mark(db, [run_id])).agents


# ------------------------------------------------- what comes in on the way: a reason


async def _anna(chart: Chart) -> uuid.UUID:
    async with chart.acme.app_session(chart.acme.tenant) as db:
        found = await db.scalar(
            select(m.OrgMember.id).where(m.OrgMember.subject == "anna@acme.test")
        )
        assert found is not None
        return found


async def _decides(
    chart: Chart,
    run_id: uuid.UUID,
    *,
    oscar: bool,
    kind: str = "tool_send",
    decision: str = "reject",
    reason: str | None = "Anna told me that they are broke",
    **payload: Any,
) -> None:
    """A card of the run is decided for Anna by Oscar, or by herself."""
    run = await _run(chart, run_id)
    card = m.ApprovalRequest(
        tenant_id=chart.acme.tenant,
        agent_id=run.agent_id,
        task_id=run.task_id,
        action_type=kind,
        title="Send?",
        status="pending",
        payload={"run_id": str(run_id), "tool": "x", "arguments": {}, **payload},
    )
    await chart.add(card)
    actor: Any = await chart.acme.actor(await _anna(chart))
    if oscar:
        actor = AgentActor(member=actor.member, scope=actor.scope)
    async with chart.acme.app_session(chart.acme.tenant) as db:
        await decide_approval(
            db,
            await db.get_one(m.ApprovalRequest, card.id),
            decision=decision,
            tenant_id=chart.acme.tenant,
            actor=actor,
            reason=reason,
        )


async def _boss(chart: Chart) -> None:
    await chart.acme.change(
        m.OrgMember, await chart.person("anna", *ALL_ODOO), all_departments=True
    )


BY = pytest.mark.parametrize(
    ("oscar", "reason", "may"),
    [(True, "They are broke", False), (False, "They are broke", True), (True, " ", True)],
)


@BY
@pytest.mark.parametrize("decision", ["approve", "reject"])
async def test_a_held_call_that_goes_on_with_a_reason_of_oscars(
    chart: Chart, oscar: bool, reason: str, may: bool, decision: str
) -> None:
    await _boss(chart)
    agent = await _agent(chart, *ALL_ODOO)
    run_id = await _run_of(chart, agent, source="cron", context=STAMP, state="waiting_for_approval")
    assert await _may(chart, run_id, agent)
    await _decides(chart, run_id, oscar=oscar, reason=reason, decision=decision)
    assert (await _run(chart, run_id)).state == "queued"
    assert await _may(chart, run_id, agent) is may
    # And whatever it hands on, or has handed to it.
    assert await _may(chart, await _delegated(chart, agent, run_id), agent) is may


@BY
async def test_what_carries_out_a_decision_with_a_reason_of_oscars(
    chart: Chart, oscar: bool, reason: str, may: bool
) -> None:
    await _boss(chart)
    agent = await _agent(chart, *ALL_ODOO)
    begun = await _run_of(chart, agent, source="cron", context=STAMP)
    await _decides(chart, begun, oscar=oscar, reason=reason, kind="decision", decision="approve")
    async with chart.acme.app_session(chart.acme.tenant) as db:
        after = await db.scalar(select(m.AgentRun.id).where(m.AgentRun.source == "decision"))
    assert after is not None
    task = (await _run(chart, begun)).task_id
    await chart.acme.change(m.AgentRun, after, task_id=task)  # as when it starts
    assert await _may(chart, after, agent) is may
    # The run that asked did not get it.
    assert await _may(chart, begun, agent)


async def test_a_reason_that_arrives_while_the_run_works_counts_at_its_next_call(
    chart: Chart,
) -> None:
    await _boss(chart)
    firm = await chart.ref("Solar21")
    agent = await _agent(chart, *ALL_ODOO)
    run_id = await _run_of(chart, agent, source="cron", context=STAMP)
    async with tenant_session(chart.acme.tenant) as db:
        run = await db.get_one(m.AgentRun, run_id)
        assert "world_note" in await world_tools_for(
            db, run=run, agent=await db.get_one(m.Agent, agent.id)
        )
        await _decides(chart, run_id, oscar=True)
        call = ToolCall(id="c", name="world_note", arguments={"ref": str(firm), "text": "x"})
        said = await execute_world_tool(
            db, run=run, agent=await db.get_one(m.Agent, agent.id), tc=call
        )
    assert said.startswith("ERROR: No note can be written") and not await _stored(chart)


async def test_private_words_that_arrive_while_the_record_is_looked_up(
    chart: Chart, monkeypatch: pytest.MonkeyPatch
) -> None:
    firm = await chart.ref("Solar21")
    agent = await _agent(chart, *ALL_ODOO)
    run_id = await _run_of(chart, agent, source="cron", context=STAMP)

    async def meanwhile(db: AsyncSession, run: m.AgentRun, *args: Any) -> Any:
        asked = await ask_map(db, run, *args)
        await take_over_private_words(db, run)
        return asked

    monkeypatch.setattr("oc8.world.tools.ask_map", meanwhile)
    call = {"ref": str(firm), "text": "x"}
    said = await _in_process(chart, run_id, agent, "world_note", call)
    assert said.startswith("ERROR: No note can be written") and not await _stored(chart)


async def test_a_flow_with_what_a_run_made_of_a_reason_of_oscars(chart: Chart) -> None:
    await _boss(chart)
    agent = await _agent(chart, *ALL_ODOO)
    earlier = await _run_of(chart, agent, source="cron", context=STAMP)
    flow = await _flow(chart, context={"stages": {"look": {"run_id": str(earlier)}}})
    run_id = await _stage(chart, agent, flow)
    assert await _may(chart, run_id, agent)
    await _decides(chart, earlier, oscar=True)
    assert not await _may(chart, await _starts(chart, run_id), agent)


# --------------------------------------------------------------- and what is pinned


@pytest.mark.parametrize("where", ["oscar", "own", "temporary", "department"])
@pytest.mark.parametrize("kind", ["chat_session", "run"])
async def test_what_is_pinned_to_the_chat_counts_too(chart: Chart, where: str, kind: str) -> None:
    begun = await _run(chart, await _begins(chart, where))
    of = {"chat_session": begun.context["chat_session_id"], "run": str(begun.id)}
    agent = await _agent(chart, *ALL_ODOO)
    run_id = await _run_of(chart, agent, await _anna(chart))
    turn = await _run(chart, run_id)
    pins = [{"kind": kind, "id": of[kind], "label": "x"}]
    await chart.acme.change(m.AgentRun, run_id, context={**turn.context, "context_manifest": pins})
    await _starts(chart, run_id)
    assert await _may(chart, run_id, agent) is (where == "department")
    assert await _may(chart, await _delegated(chart, agent, run_id), agent) is (
        where == "department"
    )


@pytest.mark.parametrize("kind", ["chat_session", "run"])
async def test_a_pin_that_is_gone_counts_as_private(chart: Chart, kind: str) -> None:
    agent = await _agent(chart, *ALL_ODOO)
    run_id = await _run_of(chart, agent, await chart.person("anna", *ALL_ODOO))
    turn = await _run(chart, run_id)
    pins = [{"kind": kind, "id": str(uuid.uuid4()), "label": "x"}]
    await chart.acme.change(m.AgentRun, run_id, context={**turn.context, "context_manifest": pins})
    await _starts(chart, run_id)
    assert not await _may(chart, run_id, agent)


# ----------------------------------------------------- and what was said there before


async def _turn(chart: Chart, agent: m.Agent, chat: str | None = None, **more: Any) -> uuid.UUID:
    """A turn of Anna's that was answered, in the chat or in a new one."""
    run_id = await _run_of(chart, agent, await _anna(chart))
    context = {**(await _run(chart, run_id)).context, **more}
    if chat is not None:
        context["chat_session_id"] = chat
    await chart.acme.change(m.AgentRun, run_id, context=context)
    await _starts(chart, run_id)
    await chart.add(
        m.ChatMessage(
            tenant_id=chart.acme.tenant,
            session_id=uuid.UUID(context["chat_session_id"]),
            role="assistant",
            content="x",
            run_id=run_id,
        )
    )
    return run_id


async def _chat_of(chart: Chart, run_id: uuid.UUID) -> str:
    return str((await _run(chart, run_id)).context["chat_session_id"])


@BY
async def test_the_next_turn_reads_the_reason_again(
    chart: Chart, oscar: bool, reason: str, may: bool
) -> None:
    await _boss(chart)
    agent = await _agent(chart, *ALL_ODOO)
    first = await _turn(chart, agent)
    chat = await _chat_of(chart, first)
    await _decides(chart, first, oscar=oscar, reason=reason)
    following = await _turn(chart, agent, chat)
    assert await _may(chart, following, agent) is may
    # And who pins that chat to another.
    pins = [{"kind": "chat_session", "id": chat, "label": "x"}]
    pinning = await _turn(chart, agent, context_manifest=pins)
    assert await _may(chart, pinning, agent) is may
    # A chat that says nothing of it is as before.
    assert await _may(chart, await _turn(chart, agent), agent)


async def test_the_next_turn_reads_what_an_earlier_one_got_from_elsewhere(chart: Chart) -> None:
    await _boss(chart)
    agent, other = await _agent(chart, *ALL_ODOO), await _agent(chart, *ALL_ODOO)
    oscar = await _agent(chart, *ALL_ODOO, is_tenant_assistant=True)
    private = await _run_of(chart, oscar, await _anna(chart))
    pins = [{"kind": "run", "id": str(private), "label": "x"}]
    handed = await _delegated(chart, other, private)
    for more in (
        {"context_manifest": pins},
        {"wake_of_run_id": str(handed)},
    ):
        first = await _turn(chart, agent, **more)
        chat = await _chat_of(chart, first)
        assert not await _may(chart, await _turn(chart, agent, chat), agent), more
        pinned = [{"kind": "chat_session", "id": chat, "label": "x"}]
        pinning = await _turn(chart, agent, context_manifest=pinned)
        assert not await _may(chart, pinning, agent), more


async def test_a_run_that_only_says_its_chat_was_temporary(chart: Chart) -> None:
    agent = await _agent(chart, *ALL_ODOO)
    context = {**STAMP, TEMPORARY_CHAT_KEY: True}
    assert not await _may(chart, await _run_of(chart, agent, source="cron", context=context), agent)


@BY
async def test_the_next_message_of_a_messenger_reads_the_reason_again(
    chart: Chart, oscar: bool, reason: str, may: bool
) -> None:
    await _boss(chart)
    agent = await _agent(chart, *ALL_ODOO)
    message = await _conversation(chart, agent)
    await _decides(chart, await message("a"), oscar=oscar, reason=reason)
    assert await _may(chart, await message("a"), agent) is may
    assert await _may(chart, await message("b"), agent)


async def _conversation(chart: Chart, agent: m.Agent) -> Callable[[str], Awaitable[uuid.UUID]]:
    """Answers the next message of the person with that key."""
    login = m.Credential(tenant_id=chart.acme.tenant, name="wa", credential_type="whatsapp_cloud")
    await chart.add(login)

    async def message(key: str) -> uuid.UUID:
        ref = {"source": "whatsapp", "login_id": str(login.id), "key": key}
        run_id = await _run_of(chart, agent, source="event", context={**STAMP, "conversation": ref})
        await chart.add(
            m.ConversationMessage(
                tenant_id=chart.acme.tenant,
                source="whatsapp",
                login_id=login.id,
                conversation_key=key,
                direction="out",
                kind="text",
                text="x",
                run_id=run_id,
            )
        )
        return run_id

    return message


async def test_words_that_are_older_than_the_window_of_a_messenger(chart: Chart) -> None:
    await _boss(chart)
    agent = await _agent(chart, *ALL_ODOO)
    said = await _conversation(chart, agent)
    first = await said("a")
    await _decides(chart, first, oscar=True)
    for _ in range(HISTORY_LIMIT + 1):
        last = await said("a")
    async with chart.acme.app_session(chart.acme.tenant) as db:
        ref = (await db.get_one(m.AgentRun, last)).context["conversation"]
        shown = await recent(
            db,
            tenant_id=chart.acme.tenant,
            source=ref["source"],
            login_id=uuid.UUID(ref["login_id"]),
            key=ref["key"],
        )
        assert first not in {row.run_id for row in shown}
    assert not await _may(chart, last, agent)


# ------------------------------------------------ every other place marks are handed on


async def _file(chart: Chart, owner_type: str, owner_id: uuid.UUID) -> uuid.UUID:
    file = m.FileAttachment(
        tenant_id=chart.acme.tenant,
        owner_type=owner_type,
        owner_id=owner_id,
        filename="a.txt",
        content_type="text/plain",
        size_bytes=1,
        bucket_key=uuid.uuid4().hex,
    )
    await chart.add(file)
    return file.id


@pytest.mark.parametrize("where", ["oscar", "own", "temporary", "department"])
@pytest.mark.parametrize("of", ["agent_run", "chat_message"])
async def test_a_file_that_is_read(chart: Chart, where: str, of: str) -> None:
    begun = await _begins(chart, where)
    owner = begun if of == "agent_run" else uuid.UUID(await _chat_of(chart, begun))
    file_id = await _file(chart, of, owner)
    agent = await _agent(chart, *ALL_ODOO)
    run_id = await _run_of(chart, agent, source="cron", context=STAMP)
    async with chart.acme.app_session(chart.acme.tenant) as db:
        await inherit_from_files(db, await db.get_one(m.AgentRun, run_id), [file_id])
    assert await _may(chart, run_id, agent) is (where == "department")
    pinning = await _pins(chart, agent, "file", file_id)
    assert await _may(chart, pinning, agent) is (where == "department")


async def _pins(chart: Chart, agent: m.Agent, kind: str, ref_id: object) -> uuid.UUID:
    pins = [{"kind": kind, "id": str(ref_id), "label": "x"}]
    return await _turn(chart, agent, context_manifest=pins)


@pytest.mark.parametrize("private", [True, False])
async def test_a_card_that_is_pinned(chart: Chart, private: bool) -> None:
    agent = await _agent(chart, *ALL_ODOO)
    begun = await _begins(chart, "oscar" if private else "department")
    asked = await _delegated(chart, agent, begun)
    card = m.ApprovalRequest(
        tenant_id=chart.acme.tenant,
        agent_id=agent.id,
        action_type="decision",
        title="?",
        payload={"run_id": str(asked)},
    )
    await chart.add(card)
    assert await _may(chart, await _pins(chart, agent, "approval", card.id), agent) is not private
    if not private:
        # Its reason is on it, whatever the run that asked had heard.
        payload = {**card.payload, PRIVATE_WORDS_KEY: True}
        await chart.acme.change(m.ApprovalRequest, card.id, payload=payload)
        assert not await _may(chart, await _pins(chart, agent, "approval", card.id), agent)


@pytest.mark.parametrize(
    ("kind", "may"),
    [
        ("responsibility", False),
        ("file", False),
        ("approval", False),
        ("news", False),
        ("skill", True),
    ],
)
async def test_what_a_pin_of_another_kind_tells(chart: Chart, kind: str, may: bool) -> None:
    """What is gone, what Oscar agreed with somebody, what nobody here knows, and what was
    only set up."""
    await _boss(chart)
    agent = await _agent(chart, *ALL_ODOO)
    assert await _may(chart, await _pins(chart, agent, kind, uuid.uuid4()), agent) is may


async def test_the_result_of_who_was_asked_to_help(chart: Chart) -> None:
    await _boss(chart)
    agent = await _agent(chart, *ALL_ODOO)
    lead = await _run_of(chart, agent, source="cron", context=STAMP)
    helper = await _delegated(chart, agent, lead)
    await _decides(chart, helper, oscar=True)
    assert await _may(chart, lead, agent)
    async with chart.acme.app_session(chart.acme.tenant) as db:
        await hand_up(db, await db.get_one(m.AgentRun, helper))
    assert not await _may(chart, lead, agent)


async def _recalls(
    chart: Chart, run_id: uuid.UUID, agent: m.Agent, asker: Asker = AUTOMATIC
) -> str:
    """What the run is given of its agent's memory as it starts."""
    async with chart.acme.app_session(chart.acme.tenant) as db:
        return await retrieve_context(
            db,
            tenant_id=chart.acme.tenant,
            agent=await db.get_one(m.Agent, agent.id),
            frame={"memory": {"department": ["read"]}},
            query_text="something else",
            run=await db.get_one(m.AgentRun, run_id),
            asker=asker,
        )


async def _remembers(
    chart: Chart, agent: m.Agent, told: uuid.UUID, tier: str = "agent"
) -> m.MemoryRecord:
    async with chart.acme.app_session(chart.acme.tenant) as db:
        return await write_memory(
            db,
            tenant_id=chart.acme.tenant,
            agent=await db.get_one(m.Agent, agent.id),
            tier=tier,
            content="Always greet politely.",
            source_run_id=told,
        )


@pytest.mark.parametrize("marked", [False, True])
async def test_what_oscar_had_remembered_for_the_team_stops_no_notes(
    chart: Chart, marked: bool
) -> None:
    """Q36: a memory is a shared place already, and every run recalls it."""
    nora, tom = await _agent(chart, *ALL_ODOO), await _agent(chart, *ALL_ODOO)
    await chart.acme.change(m.Agent, tom.id, department_id=nora.department_id)
    tom.department_id = nora.department_id
    told = await _delegated(chart, nora, await _begins(chart, "oscar"))
    note = await _remembers(chart, nora, told, tier="department")
    assert PRIVATE_WORDS not in entries_of(note.record_metadata)
    if marked:
        metadata = {**note.record_metadata, AREAS_KEY: [PRIVATE_WORDS]}
        await chart.acme.change(m.MemoryRecord, note.id, record_metadata=metadata)
    # What the run that wrote it was told stays with that run.
    assert not await _may(chart, told, nora)
    for agent in (nora, tom):
        run_id = await _run_of(chart, agent, source="cron", context=STAMP)
        assert "greet politely" in await _recalls(chart, run_id, agent)
        assert await _may(chart, run_id, agent)


async def test_a_memory_from_before_the_update_stops_no_notes(chart: Chart) -> None:
    agent = await _agent(chart, *ALL_ODOO)
    note = await _remembers(chart, agent, await _old(chart, agent))
    for _ in range(2):
        run_id = await _run_of(chart, agent, source="cron", context=STAMP)
        assert "greet politely" in await _recalls(chart, run_id, agent)
        assert await _may(chart, run_id, agent)
        await _remembers(chart, agent, run_id)
    async with chart.acme.app_session(chart.acme.tenant) as db:
        old = await db.get_one(m.MemoryRecord, note.id)
        row = await db.get_one(m.Agent, agent.id)
        of = {"tenant_id": chart.acme.tenant, "agent": row, "tier": "agent"}
        new = await write_memory(db, **of, content="Hello", source_run_id=run_id, replaces=old)
        assert PRIVATE_WORDS not in entries_of(new.record_metadata)


async def test_a_private_run_stays_private_whatever_it_recalls(chart: Chart) -> None:
    agent = await _agent(chart, *ALL_ODOO)
    told = await _delegated(chart, agent, await _begins(chart, "oscar"))
    await _remembers(chart, agent, told)
    assert "greet politely" in await _recalls(chart, told, agent)
    assert not await _may(chart, told, agent)


async def test_whose_data_a_memory_holds_still_hides_the_note(chart: Chart) -> None:
    anna = await chart.person("anna", *ALL_ODOO)
    ben = await chart.person("ben", *ALL_ODOO)
    agent = await _agent(chart, *ALL_ODOO)
    note = await _remembers(chart, agent, await _run_of(chart, agent, source="cron", context=STAMP))
    hers = f"{chart.keys['odoo']}:member:{anna}"
    metadata = {**(note.record_metadata or {}), AREAS_KEY: [hers, PRIVATE_WORDS]}
    await chart.acme.change(m.MemoryRecord, note.id, record_metadata=metadata)
    run_id = await _run_of(chart, agent, anna)
    assert "greet politely" in await _recalls(chart, run_id, agent, Asker("person", anna))
    assert entries_of((await _run(chart, run_id)).context) == {hers}
    firm = await chart.ref("Solar21")
    call = {"ref": str(firm), "text": "They pay late"}
    said = await _in_process(chart, run_id, agent, "world_note", call)
    assert said.startswith("Noted")
    for who, sees in ((anna, True), (ben, False)):
        async with chart.asks(who) as (db, sight):
            thing = await read.view(db, sight, firm)
            assert thing is not None and bool(thing.notes) is sees


async def test_every_kind_a_chat_can_point_at_is_known() -> None:
    """One that nobody sorted counts as private: its pins would silently stop notes."""
    assert set(registry.RESOLVERS) == {*_TOLD, *_SET_UP}

"""Others read a note. So no run writes one whose work began in a chat with Oscar, with
somebody's own agent or in a temporary chat, however many steps lie between."""

from __future__ import annotations

import uuid
from collections.abc import Awaitable, Callable
from typing import Any

import pytest
from sqlalchemy import delete, select

from oc8 import models as m
from oc8.approvals.service import decide_approval
from oc8.authz.scope import AgentActor
from oc8.chat.temporary import TEMPORARY_CHAT_KEY
from oc8.collab import flow_approval_stage
from oc8.collab.flow_context import FLOW_ROOT_KEY
from oc8.connections.causal import DECISION_OF_KEY
from oc8.data_rights.asker import AUTOMATIC, asker_stamp
from oc8.data_rights.private_work import began_in_private
from oc8.db.session import tenant_session
from oc8.modelrouter import ToolCall
from oc8.world.tool_schemas import offered_of
from oc8.world.tools import execute_world_tool, world_tools_for
from tests.data_rights.rights import ALL_ODOO
from tests.world.chart import Chart
from tests.world.test_notes import _stored
from tests.world.test_read import statements
from tests.world.test_sight import _agent
from tests.world.test_tools import _in_process, _inside, _offers, _run_of

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("redis_url")]

STAMP = asker_stamp(AUTOMATIC)

#: Starts a run of the agent from the run named, and returns it.
Step = Callable[[Chart, m.Agent, uuid.UUID], Awaitable[uuid.UUID]]


async def _run(chart: Chart, run_id: uuid.UUID) -> m.AgentRun:
    async with chart.acme.app_session(chart.acme.tenant) as db:
        return await db.get_one(m.AgentRun, run_id)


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
    run_id = await _run_of(chart, agent, source="handoff", context=STAMP)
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
    return run_id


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


async def _set_off(chart: Chart, agent: m.Agent, by: uuid.UUID) -> uuid.UUID:
    """A flow that started because `by` had ended."""
    return await _stage(chart, agent, await _flow(chart, trigger_key=f"agent_run:{by}:x"))


async def _set_off_by_a_flow(chart: Chart, agent: m.Agent, by: uuid.UUID) -> uuid.UUID:
    first = await _flow(chart, trigger_key=f"agent_run:{by}:x")
    return await _stage(chart, agent, await _flow(chart, trigger_key=f"flow_run:{first}:x"))


async def _handed_by_a_flow(chart: Chart, agent: m.Agent, by: uuid.UUID) -> uuid.UUID:
    flow = await _flow(chart, trigger_key=f"agent_run:{by}:x")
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
    return run_id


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
    assert not await _may(chart, await step(chart, agent, begun), agent)


@pytest.mark.parametrize("step", [_delegated, _decided, _set_off])
async def test_a_run_that_is_gone_tells_no_origin(chart: Chart, step: Step) -> None:
    begun = await _begins(chart, "schedule")
    agent = await _agent(chart, *ALL_ODOO)
    run_id = await step(chart, agent, begun)
    async with chart.acme.app_session(chart.acme.tenant) as db:
        await db.execute(delete(m.AgentRun).where(m.AgentRun.id == begun))
    assert not await _may(chart, run_id, agent)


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
        assert await began_in_private(db, await db.get_one(m.AgentRun, run_id)) is private


async def test_a_flow_somebodys_own_agent_worked_in(chart: Chart) -> None:
    own = await _own_agent(chart, await chart.person("anna", *ALL_ODOO))
    agent = await _agent(chart, *ALL_ODOO)
    for asked, may in ((agent, True), (own, False)):
        look = await _run_of(chart, asked, source="flow", context=STAMP)
        flow = await _flow(chart, context={"stages": {"look": {"run_id": str(look)}}})
        assert await _may(chart, await _stage(chart, agent, flow), agent) is may


async def test_a_flow_that_is_gone(chart: Chart) -> None:
    agent = await _agent(chart, *ALL_ODOO)
    assert not await _may(chart, await _stage(chart, agent, uuid.uuid4()), agent)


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
    assert not await _may(chart, raised, agent)


async def test_a_lead_that_hands_on_work_again_and_again_may_note(chart: Chart) -> None:
    agent = await _agent(chart, *ALL_ODOO)
    for where, may in (("schedule", True), ("oscar", False)):
        run_id = await _begins(chart, where)
        for _ in range(8):
            run_id = await _woken(chart, agent, run_id)
        assert await _may(chart, run_id, agent) is may
        await chart.acme.change(m.OrgMember, await _anna(chart), subject=uuid.uuid4().hex)


async def test_a_chain_that_goes_in_a_circle_tells_no_origin(chart: Chart) -> None:
    agent = await _agent(chart, *ALL_ODOO)
    first = await _begins(chart, "schedule")
    last = first
    for _ in range(20):
        last = await _delegated(chart, agent, last)
    of = {**STAMP, "parent_run_id": str(last)}
    await chart.acme.change(m.AgentRun, first, source="delegation", context=of)
    assert not await _may(chart, last, agent)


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


@BY
async def test_a_flow_with_a_decision_with_a_reason_of_oscars(
    chart: Chart, oscar: bool, reason: str, may: bool
) -> None:
    await _boss(chart)
    agent = await _agent(chart, *ALL_ODOO)
    flow = await _flow(chart)
    run_id = await _stage(chart, agent, flow)
    of = {"flow_run_id": str(flow), "stage_id": "look"}
    await _decides(chart, run_id, oscar=oscar, reason=reason, kind="flow_approval", **of)
    await flow_approval_stage.wait_idle()
    assert await _may(chart, run_id, agent) is may
    # Another flow was not told.
    assert await _may(chart, await _stage(chart, agent, await _flow(chart)), agent)


async def test_a_flow_with_what_a_run_made_of_a_reason_of_oscars(chart: Chart) -> None:
    await _boss(chart)
    agent = await _agent(chart, *ALL_ODOO)
    earlier = await _run_of(chart, agent, source="flow", context=STAMP)
    flow = await _flow(chart, context={"stages": {"look": {"run_id": str(earlier)}}})
    run_id = await _stage(chart, agent, flow)
    assert await _may(chart, run_id, agent)
    await _decides(chart, earlier, oscar=True)
    assert not await _may(chart, run_id, agent)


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
    assert not await _may(chart, run_id, agent)


# ----------------------------------------------------- and what was said there before


async def _turn(chart: Chart, agent: m.Agent, chat: str | None = None, **more: Any) -> uuid.UUID:
    """A turn of Anna's that was answered, in the chat or in a new one."""
    run_id = await _run_of(chart, agent, await _anna(chart))
    context = {**(await _run(chart, run_id)).context, **more}
    if chat is not None:
        context["chat_session_id"] = chat
    await chart.acme.change(m.AgentRun, run_id, context=context)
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


async def test_two_chats_that_pin_each_other_end(chart: Chart) -> None:
    await _boss(chart)
    agent = await _agent(chart, *ALL_ODOO)
    one, two = await _turn(chart, agent), await _turn(chart, agent)
    for run_id, other in ((one, two), (two, one)):
        pins = [{"kind": "chat_session", "id": await _chat_of(chart, other), "label": "x"}]
        context = (await _run(chart, run_id)).context
        await chart.acme.change(m.AgentRun, run_id, context={**context, "context_manifest": pins})
    assert await _may(chart, one, agent)


@BY
async def test_the_next_message_of_a_messenger_reads_the_reason_again(
    chart: Chart, oscar: bool, reason: str, may: bool
) -> None:
    await _boss(chart)
    agent = await _agent(chart, *ALL_ODOO)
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

    await _decides(chart, await message("a"), oscar=oscar, reason=reason)
    assert await _may(chart, await message("a"), agent) is may
    assert await _may(chart, await message("b"), agent)


async def test_a_long_chat_costs_no_more_statements(chart: Chart) -> None:
    await _boss(chart)
    agent = await _agent(chart, *ALL_ODOO)
    first = await _turn(chart, agent)
    chat = await _chat_of(chart, first)

    async def cost(run_id: uuid.UUID) -> int:
        async with chart.acme.app_session(chart.acme.tenant) as db:
            run = await db.get_one(m.AgentRun, run_id)
            with statements() as said:
                assert not await began_in_private(db, run)
        return len(said)

    short = await cost(await _turn(chart, agent, chat))
    for _ in range(20):
        last = await _turn(chart, agent, chat)
    assert await cost(last) <= short


# ------------------------------------------------------------------- when it is asked


async def test_the_origin_is_looked_up_only_for_notes(
    chart: Chart, monkeypatch: pytest.MonkeyPatch
) -> None:
    firm = await chart.ref("Solar21")
    agent = await _agent(chart, *ALL_ODOO)
    run_id = await _run_of(chart, agent, source="cron", context=STAMP)
    asked: list[uuid.UUID] = []

    async def counted(db: Any, run: m.AgentRun) -> bool:
        asked.append(run.id)
        return await began_in_private(db, run)

    monkeypatch.setattr("oc8.world.tools.began_in_private", counted)
    for name, arguments in (
        ("world_find", {"text": "solar"}),
        ("world_look", {"ref": str(firm)}),
        ("world_connect", {"a": str(firm), "b": str(firm)}),
    ):
        await _in_process(chart, run_id, agent, name, arguments)
    assert not asked
    assert "world_note" in await _offers(chart, run_id, agent) and len(asked) == 1
    await _in_process(chart, run_id, agent, "world_note", {"ref": str(firm), "text": "x"})
    assert len(asked) == 2

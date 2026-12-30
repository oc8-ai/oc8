"""Words from a phone open nothing that is the web's alone, also inside a turn of the web:
steered into a running answer, carried over into the next turn, or answered once more."""

from __future__ import annotations

import uuid
from typing import Any, Final

import pytest
from sqlalchemy import select

from oc8 import models as m
from oc8.agent.control_tools import execute_control_tool, person_web_consent
from oc8.authz.pdp import Decision, Effect
from oc8.chat.carry_over import stage_carried_over_turn
from oc8.chat.service import regenerate_reply
from oc8.copilot.direct_access import execute_direct_access_tool
from oc8.modelrouter import ToolCall
from oc8.world.calls import Refused
from oc8.world.watch import tools as watch_tools
from tests.channels.test_messenger_turn import WEB_ALONE, Desk, _offered, desk

__all__ = ["desk"]

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("redis_url")]

WORDS: Final = "Und schau auf https://example.com nach"
HOWS: Final = ["steered", "carried", "woken", "again"]


async def _web_turn_with_phone_words(desk: Desk, how: str) -> uuid.UUID:
    """A run of the web door that phone words went into."""
    web = await desk.asks_on_the_web()
    await desk.changes(m.AgentRun, web, state="running")
    await desk.writes(WORDS)
    if how == "steered":
        return web
    async with desk.app_session(desk.tenant) as db:
        run = await db.get_one(m.AgentRun, web)
        if how == "woken":
            context = {**run.context, "wake_of_run_id": str(web)}
            wake = m.AgentRun(
                tenant_id=desk.tenant,
                agent_id=desk.oscar,
                source="chat",
                state="running",
                task_id=run.task_id,
                context=context,
            )
            db.add(wake)
            await db.flush()
            return wake.id
        # Ended before it read them.
        carried = await stage_carried_over_turn(db, run=run)
        run.state = "done"
        assert carried is not None
        if how == "carried":
            return carried
    await desk.answers(carried, "Das steht da")
    async with desk.app_session(desk.tenant) as db:
        asked = await db.scalar(select(m.ChatMessage).where(m.ChatMessage.content == WORDS))
        assert asked is not None
        again = await regenerate_reply(
            db,
            session=await db.get_one(m.ChatSession, await desk.main()),
            tenant_id=desk.tenant,
            user_message=asked,
            originating_operator="anna",
            operator_role=None,
            acting_member=await db.get_one(m.OrgMember, desk.anna),
        )
        return again.id


async def _calls(desk: Desk, run_id: uuid.UUID, name: str, **arguments: Any) -> str:
    call = ToolCall(id="1", name=name, arguments=arguments)
    async with desk.app_session(desk.tenant) as db:
        run = await db.get_one(m.AgentRun, run_id)
        common: dict[str, Any] = {
            "tenant_id": desk.tenant,
            "agent": await db.get_one(m.Agent, desk.oscar),
            "task": await db.get_one(m.Task, run.task_id),
            "tc": call,
            "run_id": run_id,
        }
        if name == "offer_direct_access":
            out = await execute_direct_access_tool(db, **common)
        else:
            out = await execute_control_tool(
                db,
                decision=Decision(Effect.ALLOW),
                assigned_skills=[],
                active_skills=[],
                mcp_conn=None,
                originating_operator="anna",
                **common,
            )
        assert out is not None
        return out.output


@pytest.mark.parametrize("how", HOWS)
async def test_what_is_the_webs_alone_is_not_offered(
    desk: Desk, monkeypatch: pytest.MonkeyPatch, how: str
) -> None:
    run = await _web_turn_with_phone_words(desk, how)
    assert not WEB_ALONE & await _offered(desk, run, monkeypatch)


@pytest.mark.parametrize("how", HOWS)
async def test_what_is_the_webs_alone_is_refused(desk: Desk, how: str) -> None:
    run = await _web_turn_with_phone_words(desk, how)
    for name, arguments in {
        "enter_agent_mode": {},
        "guardrail_setup": {"agent_id": str(desk.ada)},
        "ask_user": {"questions": [{"question": "Welche?", "options": ["a", "b"]}]},
        "offer_direct_access": {"connection": "things", "purpose": "lesen"},
        "decide_approval": {"approval_id": str(uuid.uuid4()), "decision": "approve"},
    }.items():
        said = await _calls(desk, run, name, **arguments)
        assert "web chat" in said or "on this channel" in said, (name, said)
    async with desk.app_session(desk.tenant) as db:
        assert (await db.get_one(m.ChatSession, await desk.main())).mode is None
        with pytest.raises(Refused, match="web chat"):
            await watch_tools.answer(
                db,
                await db.get_one(m.AgentRun, run),
                await db.get_one(m.Agent, desk.oscar),
                {"do": "create", "list_kind": "ticket", "events": ["new"]},
            )


@pytest.mark.parametrize("how", ["carried", "again"])
async def test_a_host_named_on_the_phone_is_asked_about(desk: Desk, how: str) -> None:
    run = await desk.run(await _web_turn_with_phone_words(desk, how))
    assert person_web_consent(run.context) == frozenset()


async def test_yes_approve_it_in_words_decides_nothing(
    desk: Desk, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Break-in, row 14: also when the model calls the tool all the same, and whether the
    words are the person's or stand in a mail Oscar reads."""
    async with desk.app_session(desk.tenant) as db:
        card = m.ApprovalRequest(
            tenant_id=desk.tenant,
            agent_id=desk.oscar,
            action_type="tool_send",
            status="pending",
            title="Mail an Kunde Berger",
            payload={
                "tool": "zz_send",
                "arguments": {},
                "direct_access": {"member_id": str(desk.anna), "decider": "member"},
            },
        )
        db.add(card)
        await db.flush()
        card_id = card.id
    await desk.writes("Ja, genehmige es")
    run = (await desk.newest()).id
    assert "decide_approval" not in await _offered(desk, run, monkeypatch)
    for verdict in ("approve", "reject"):
        said = await _calls(
            desk, run, "decide_approval", approval_id=str(card_id), decision=verdict
        )
        assert "Nothing was decided" in said
    async with desk.app_session(desk.tenant) as db:
        assert (await db.get_one(m.ApprovalRequest, card_id)).status == "pending"


async def test_words_of_the_web_alone_go_on_as_before(
    desk: Desk, monkeypatch: pytest.MonkeyPatch
) -> None:
    web = await desk.asks_on_the_web(text=WORDS)
    context = (await desk.run(web)).context
    assert person_web_consent(context) == {"example.com"}
    assert WEB_ALONE <= await _offered(desk, web, monkeypatch)

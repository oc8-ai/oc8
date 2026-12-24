"""An agent a message from outside started may answer in that conversation and
read that message, without a release and at every gate. Nothing more."""

from __future__ import annotations

import uuid
from typing import Any

import pytest

from oc8 import models as m
from oc8.agent import mcp_pool
from oc8.conversations.log import ConversationRef
from oc8.data_rights.asker import record_text_author
from oc8.data_rights.conversation import ORIGIN_KEY
from oc8.data_rights.touched import OUTSIDE_WORDS, system_key
from oc8.modelrouter import ToolCall
from tests.conftest import AppSessionFactory
from tests.data_rights.gates import GATES, Gate
from tests.data_rights.messages import (
    BY_CAPA,
    MESSENGERS,
    Messenger,
    arrives,
    fires,
    new_login,
    open_office,
)
from tests.data_rights.rights import World

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("shipped_capas", "redis_url", "_queue")]

REFUSAL = "You don't have access to this."
DISCORD = BY_CAPA["discord"]
WHATSAPP = BY_CAPA["whatsapp"]
REPLY = DISCORD.replies[0]


@pytest.fixture
def _queue(monkeypatch: pytest.MonkeyPatch) -> None:
    class _Queue:
        async def enqueue(self, *, run_id: uuid.UUID, tenant_id: uuid.UUID) -> None:
            return None

    monkeypatch.setattr("oc8.runtime.intake.get_run_queue", _Queue)


@pytest.fixture(params=GATES)
async def gate(
    request: pytest.FixtureRequest,
    app_session: AppSessionFactory,
    monkeypatch: pytest.MonkeyPatch,
) -> Any:
    await mcp_pool.close_all()
    # The engine's look at an answer before it goes out asks the model, which
    # is a stand-in here; it is not what these tests are about.
    monkeypatch.setattr("oc8.agent.engine.apply_clarification", lambda tc, *_a, **_k: tc)
    yield Gate(request.param, World(app_session), monkeypatch)
    await mcp_pool.close_all()


each = pytest.mark.parametrize("messenger", MESSENGERS, ids=lambda one: one.capa)


@each
async def test_it_answers_and_reads_the_message_that_started_it(
    gate: Gate, messenger: Messenger
) -> None:
    login = await open_office(gate, messenger)
    # What the run holds from its start: somebody outside wrote it, in there.
    message = {OUTSIDE_WORDS, f"{system_key(gate.conn)}:all"}
    for call in messenger.replies:
        # Each in a run of its own: one run answers a customer once.
        gate.run_id = await arrives(gate, messenger, login)
        result = await gate.call(*call)
        assert gate.bridge.calls[-1:] == [call], result.text
        assert set(result.context["data_areas"]) == message  # and nothing of the answer
        async with gate.world.app_session(gate.world.tenant) as db:
            (await db.get_one(m.AgentRun, gate.run_id)).state = "done"
    gate.bridge.calls.clear()
    gate.run_id = await arrives(gate, messenger, login)
    read = await gate.calls(messenger.reads)
    assert gate.bridge.calls == messenger.reads, [r.text for r in read]
    assert set(read[-1].context["data_areas"]) == message


@pytest.mark.parametrize("name", ["email", "microsoft365", "google_workspace"])
async def test_a_mail_is_read_and_then_answered_as_the_capa_is_shipped(
    gate: Gate, name: str
) -> None:
    mail = BY_CAPA[name]
    login = await open_office(gate, mail, reads_first=True)
    assert gate.conn.config["read_before_write"] is True
    gate.run_id = await arrives(gate, mail, login)
    calls = [mail.reads[0], mail.replies[0]]
    if gate.kind == "engine":  # what was read is remembered within one pass
        turns = [[ToolCall(id=name, name=name, arguments=args)] for name, args in calls]
        texts, _status = await gate.run_engine(turns)
    else:
        texts = [(await gate.call(*call)).text for call in calls]
    assert gate.bridge.calls == calls, texts


async def test_a_mail_whose_answer_would_reach_others_is_only_read(gate: Gate) -> None:
    """Its writer named somebody else in From or Reply-To, and the bridge
    takes the recipients from there."""
    mail = BY_CAPA["email"]
    login = await open_office(gate, mail)
    gate.run_id = await arrives(gate, mail, login, {**mail.payload, "reply_id": ""})
    for to_answer in (
        mail.replies[0],
        ("mail_reply", {"id": "", "body": "Hi"}),
        ("mail_draft", {"reply_to": mail.payload["id"], "body": "Hi"}),
        ("mail_draft", {"reply_to": "", "body": "Hi"}),
    ):
        assert REFUSAL in (await gate.call(*to_answer)).text
        await gate.goes_on()
    await gate.call(*mail.reads[0])
    assert gate.bridge.calls == [mail.reads[0]]


@each
async def test_nothing_else_is_sent_or_read(gate: Gate, messenger: Messenger) -> None:
    login = await open_office(gate, messenger)
    gate.run_id = await arrives(gate, messenger, login)
    for call in messenger.others:
        result = await gate.call(*call)
        assert REFUSAL in result.text, call
        await gate.goes_on()
    assert gate.bridge.calls == []


@each
async def test_an_argument_nobody_declared_makes_it_an_ordinary_call(
    gate: Gate, messenger: Messenger
) -> None:
    login = await open_office(gate, messenger)
    gate.run_id = await arrives(gate, messenger, login)
    for tool, arguments in [*messenger.replies, *messenger.reads]:
        result = await gate.call(tool, {**arguments, "x_also": "eve"})
        assert REFUSAL in result.text, tool
        await gate.goes_on()
    assert gate.bridge.calls == []


async def test_a_message_of_another_shape_is_answered_too(gate: Gate) -> None:
    teams = BY_CAPA["teams"]
    [(payload, calls)] = teams.also
    login = await open_office(gate, teams)
    gate.run_id = await arrives(gate, teams, login, payload)
    results = await gate.calls(calls)
    assert gate.bridge.calls == calls, [r.text for r in results]


async def test_a_held_answer_goes_out_once_approved(gate: Gate) -> None:
    login = await open_office(gate, DISCORD, approval_actions=["modify"])
    gate.run_id = await arrives(gate, DISCORD, login)
    held = await gate.call(*REPLY)
    assert (held.approvals, gate.bridge.calls) == (1, []), held.text
    await gate.decided_by("boss@acme.test", "approve")
    result = await gate.call(*REPLY)
    assert gate.bridge.calls == [REPLY], result.text


async def test_a_mail_is_answered_once_its_owner_was_asked(gate: Gate) -> None:
    """A question to the owner (`ask_user`), answered in their own words."""
    login = await open_office(gate, DISCORD)
    gate.run_id = await arrives(gate, DISCORD, login)
    async with gate.world.app_session(gate.world.tenant) as db:
        run = await db.get_one(m.AgentRun, gate.run_id)
        await record_text_author(db, run, uuid.uuid4())
    result = await gate.call(*REPLY)
    assert gate.bridge.calls == [REPLY], result.text


async def test_an_approved_answer_that_names_another_recipient_does_not(gate: Gate) -> None:
    """However the changed call came by its approval."""
    login = await open_office(gate, DISCORD, approval_actions=["modify"])
    gate.run_id = await arrives(gate, DISCORD, login)
    elsewhere = {**REPLY[1], "channel_id": "99"}
    await gate.approve(REPLY[0], elsewhere)
    result = await gate.call(REPLY[0], elsewhere)
    assert REFUSAL in result.text
    assert gate.bridge.calls == []


async def test_an_answer_whose_words_the_approver_changed_goes_out(gate: Gate) -> None:
    login = await open_office(gate, DISCORD, approval_actions=["modify"])
    gate.run_id = await arrives(gate, DISCORD, login)
    changed = {**REPLY[1], "text": "Good morning"}
    await gate.approve(REPLY[0], changed)
    result = await gate.call(REPLY[0], changed)
    assert gate.bridge.calls == [(REPLY[0], changed)], result.text


@pytest.mark.parametrize("how", ["delegated", "flow", "decision", "wake", "cron", "webhook"])
async def test_only_the_run_the_message_started(gate: Gate, how: str) -> None:
    """Whatever it says of the message: another run answers nobody."""
    login = await open_office(gate, DISCORD)
    gate.run_id = first = await arrives(gate, DISCORD, login)
    if how == "delegated":
        gate.run_id = await gate.delegated(gate.agent)
    else:
        async with gate.world.app_session(gate.world.tenant) as db:
            context = dict((await db.get_one(m.AgentRun, first)).context)
        assert ORIGIN_KEY in context
        if how == "wake":
            context["wake_of_run_id"] = str(first)
        source = "event" if how == "wake" else how
        gate.run_id = await gate.new_run(source=source, context=context)
    result = await gate.call(*REPLY)
    assert REFUSAL in result.text
    assert gate.bridge.calls == []


async def test_a_run_that_answers_to_somebody_else_by_now(gate: Gate) -> None:
    login = await open_office(gate, DISCORD)
    gate.run_id = await arrives(gate, DISCORD, login)
    async with gate.world.app_session(gate.world.tenant) as db:
        run = await db.get_one(m.AgentRun, gate.run_id)
        run.context = {**run.context, "asker": {"kind": "unidentified", "outside": False}}
    assert REFUSAL in (await gate.call(*REPLY)).text
    assert gate.bridge.calls == []


async def test_not_through_another_login(gate: Gate) -> None:
    login = await open_office(gate, DISCORD)
    gate.run_id = await arrives(gate, DISCORD, login)
    await new_login(gate, DISCORD)
    assert REFUSAL in (await gate.call(*REPLY)).text
    assert gate.bridge.calls == []


async def test_not_through_another_system(gate: Gate) -> None:
    """A message of one messenger, and a tool of another with the same ids."""
    login = await open_office(gate, DISCORD)
    gate.run_id = await arrives(gate, DISCORD, login)
    async with gate.world.app_session(gate.world.tenant) as db:
        run = await db.get_one(m.AgentRun, gate.run_id)
        origin = {**run.context[ORIGIN_KEY], "source": "slack"}
        run.context = {**run.context, ORIGIN_KEY: origin}
    assert REFUSAL in (await gate.call(*REPLY)).text
    assert gate.bridge.calls == []


async def test_a_server_somebody_added_answers_nobody(gate: Gate) -> None:
    login = await open_office(gate, DISCORD)
    gate.run_id = await arrives(gate, DISCORD, login)
    async with gate.world.app_session(gate.world.tenant) as db:
        conn = await db.get_one(m.McpConnection, gate.conn.id)
        conn.config = {**conn.config, "_custom_capa": True}
    await gate.call(*REPLY)
    assert gate.bridge.calls == []


async def test_a_colleague_who_asks_in_a_chat_is_told_as_before(gate: Gate) -> None:
    await open_office(gate, DISCORD)
    assert REFUSAL in (await gate.call(*REPLY)).text
    assert gate.bridge.calls == []


async def test_a_run_from_before_the_upgrade(gate: Gate) -> None:
    login = await open_office(gate, DISCORD)
    gate.run_id = await arrives(gate, DISCORD, login)
    async with gate.world.app_session(gate.world.tenant) as db:
        run = await db.get_one(m.AgentRun, gate.run_id)
        run.context = {k: v for k, v in run.context.items() if k != ORIGIN_KEY}
    assert REFUSAL in (await gate.call(*REPLY)).text
    assert gate.bridge.calls == []


async def test_the_trigger_may_change_meanwhile(gate: Gate) -> None:
    """The login is the one the message came in on, not the one the trigger
    listens on now."""
    login = await open_office(gate, DISCORD)
    gate.run_id = await arrives(gate, DISCORD, login)
    async with gate.world.app_session(gate.world.tenant) as db:
        run = await db.get_one(m.AgentRun, gate.run_id)
        trigger = await db.get_one(m.Trigger, uuid.UUID(run.context["trigger_id"]))
        trigger.event_target_credential_id = None
        trigger.event_source = "slack"
    await gate.call(*REPLY)
    assert gate.bridge.calls == [REPLY]


async def test_every_message_folded_into_the_run_counts(gate: Gate) -> None:
    login = await open_office(gate, WHATSAPP)
    sender = str(WHATSAPP.payload["from"])

    def message(number: int) -> tuple[dict[str, Any], ConversationRef]:
        payload = {**WHATSAPP.payload, "message_id": f"wamid.{number}", "media_id": f"m{number}"}
        return payload, ConversationRef(sender, "Hello", "text", f"wamid.{number}")

    payload, ref = message(1)
    gate.run_id = await arrives(gate, WHATSAPP, login, payload, conversation=ref)
    async with gate.world.app_session(gate.world.tenant) as db:
        run = await db.get_one(m.AgentRun, gate.run_id)
        trigger_id = uuid.UUID(run.context["trigger_id"])
        run.state = "queued"
    payload, ref = message(2)
    await fires(gate, trigger_id, WHATSAPP, login, payload, conversation=ref)
    async with gate.world.app_session(gate.world.tenant) as db:
        run = await db.get_one(m.AgentRun, gate.run_id)
        assert run.coalesced_count == 1
        run.state = "running"
    media = [("whatsapp_get_media", {"media_id": f"m{n}"}) for n in (1, 2, 3)]
    for call in media:
        await gate.call(*call)
        await gate.goes_on()
    assert gate.bridge.calls == media[:2]


async def test_two_messages_are_not_mixed(gate: Gate) -> None:
    """Each value is of one message: the picture of one, asked for with the id
    of the other, is neither."""
    login = await open_office(gate, DISCORD)
    gate.run_id = await arrives(gate, DISCORD, login)
    async with gate.world.app_session(gate.world.tenant) as db:
        run = await db.get_one(m.AgentRun, gate.run_id)
        origin = dict(run.context[ORIGIN_KEY])
        other = {"channel_id": ["11"], "message_id": ["23"], "attachments.id": ["55"]}
        origin["messages"] = [*origin["messages"], other]
        run.context = {**run.context, ORIGIN_KEY: origin}
    tool, arguments = DISCORD.reads[1]
    await gate.call(tool, {**arguments, "attachment_id": "55"})
    assert gate.bridge.calls == []
    await gate.goes_on()
    right = {**arguments, "message_id": "23", "attachment_id": "55"}
    await gate.call(tool, right)
    assert gate.bridge.calls == [(tool, right)]

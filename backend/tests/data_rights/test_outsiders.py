"""What one person outside wrote never reaches another through what an agent
keeps from run to run: notes, lessons and files."""

from __future__ import annotations

import json
import uuid
from collections.abc import AsyncIterator, Sequence
from typing import Any, Literal

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m
from oc8.agent import mcp_pool
from oc8.agent.control_tools import READ_RUN_FILE, SEARCH_MEMORY
from oc8.agent.preamble import _conversation_history
from oc8.agent.run_files import RunFiles
from oc8.approvals.content import withheld_from
from oc8.collab.flow_context import FLOW_ASKER_KEY, FLOW_ROOT_KEY, TRIGGER_ID_KEY
from oc8.conversations.log import CONVERSATION_COALESCE_PREFIX, ConversationRef, record
from oc8.data_rights.asker import (
    AUTOMATIC,
    OUTSIDE,
    UNIDENTIFIED,
    Asker,
    asker_stamp,
    resolve_asker,
)
from oc8.data_rights.results import content_audience, hidden_among
from oc8.data_rights.touched import (
    PRIVATE_WORDS,
    UNASKED_KEY,
    Mark,
    entries_of,
    flow_mark,
    inherit_from_files,
    read_by,
    system_key,
)
from oc8.events.sources import PolledEvent
from oc8.learning.outcomes import write_signal
from oc8.learning.reflect import reflect_on_run
from oc8.memory.router import retrieve_context, write_memory
from oc8.runtime.intake import enqueue_run
from oc8.triggers.scheduler import fire_flow_trigger
from tests.conftest import AppSessionFactory
from tests.data_rights.messages import BY_CAPA, MESSENGERS, Messenger, arrives, fires, open_office
from tests.data_rights.rights import World, in_days
from tests.data_rights.test_conversation_gates import _queue
from tests.data_rights.test_touched import Office, _embedder, person
from tests.learning.helpers import FakeComplete, answer

__all__ = ["_embedder", "_queue"]

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("shipped_capas", "redis_url", "_queue")]

DISCORD = BY_CAPA["discord"]
WHATSAPP = BY_CAPA["whatsapp"]
#: `touched.OUTSIDE_WORDS`, spelled out: runs and notes keep it.
WORDS = "oc8/outside:words"
SECRET = "Customer Alice has the IBAN DE99"


async def _stored(_key: str) -> bytes:
    return SECRET.encode()


class Desk(Office):
    """Nora answers a messenger; people of the organisation ask her too."""

    login: uuid.UUID

    async def staffed(self, messenger: Messenger = DISCORD, **frame: Any) -> None:
        self.monkeypatch.setattr("oc8.storage.s3.get_object", _stored)
        self.login = await open_office(self, messenger, **frame)
        self.system = system_key(self.conn)

    async def customer(self, number: int = 1, messenger: Messenger = DISCORD) -> uuid.UUID:
        """Another customer's message with each number."""
        payload = {**messenger.payload, "channel_id": f"1{number}", "message_id": f"2{number}"}
        return await arrives(self, messenger, self.login, payload)

    async def called(self, asker: Asker = OUTSIDE, source: str = "webhook") -> uuid.UUID:
        """A run somebody's text started through no system: a webhook with the
        message switch, a comment on GitHub."""
        async with self.world.app_session(self.world.tenant) as db:
            run, _ = await enqueue_run(
                db,
                tenant_id=self.world.tenant,
                agent_id=self.agent.id,
                context={**self._bound(), **asker_stamp(asker)},
                source=source,
            )
        return await self.at_work(run.id)

    async def at_work(self, run_id: uuid.UUID) -> uuid.UUID:
        async with self.world.app_session(self.world.tenant) as db:
            run = await db.get_one(m.AgentRun, run_id)
            if run.task_id is None:
                task = m.Task(
                    tenant_id=self.world.tenant,
                    department_id=self.team,
                    assigned_agent_id=run.agent_id,
                    title="answer it",
                    state="in_progress",
                )
                db.add(task)
                await db.flush()
                run.task_id = task.id
            run.state = "running"
        return run_id

    async def mark_of(self, run_id: uuid.UUID) -> Mark:
        async with self.world.app_session(self.world.tenant) as db:
            run = await db.get_one(m.AgentRun, run_id)
            return Mark(entries_of(run.context), unasked=bool(run.context.get(UNASKED_KEY)))

    async def held_by(self, note_id: uuid.UUID) -> frozenset[str]:
        async with self.world.app_session(self.world.tenant) as db:
            return entries_of((await db.get_one(m.MemoryRecord, note_id)).record_metadata)


@pytest.fixture
async def desk(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[Desk]:
    await mcp_pool.close_all()
    yield Desk("gateway", World(app_session), monkeypatch)
    await mcp_pool.close_all()


# ------------------------------------------------------ the message is content


@pytest.mark.parametrize("messenger", MESSENGERS, ids=lambda one: one.capa)
async def test_a_run_a_message_started_holds_it_from_the_start(
    desk: Desk, messenger: Messenger
) -> None:
    await desk.staffed(messenger)
    run_id = await arrives(desk, messenger, desk.login)
    expected = Mark(frozenset({WORDS, f"{desk.system}:all"}), unasked=True)
    assert await desk.mark_of(run_id) == expected


async def test_a_message_on_a_members_own_login_is_theirs(desk: Desk) -> None:
    await desk.staffed()
    await desk.world.change(m.Credential, desk.login, owner_member_id=desk.anna)
    run_id = await desk.customer()
    assert (await desk.mark_of(run_id)).entries == {WORDS, f"{desk.system}:member:{desk.anna}"}


@pytest.mark.parametrize("source", ["webhook", "event"])
async def test_a_message_through_no_system_is_marked_as_one(desk: Desk, source: str) -> None:
    await desk.staffed()
    for asker in (OUTSIDE, UNIDENTIFIED):
        assert (await desk.mark_of(await desk.called(asker, source))).entries == {WORDS}
    assert (await desk.mark_of(await desk.called(AUTOMATIC, source))).entries == set()


async def test_a_message_folded_into_a_run_is_marked_too(desk: Desk) -> None:
    """Also into one that was queued before runs were marked."""
    await desk.staffed(WHATSAPP)
    sender = str(WHATSAPP.payload["from"])
    ref = ConversationRef(sender, "Hello", "text", "wamid.1")
    first = await arrives(desk, WHATSAPP, desk.login, conversation=ref)
    async with desk.world.app_session(desk.world.tenant) as db:
        run = await db.get_one(m.AgentRun, first)
        assert run.coalesce_key and run.coalesce_key.startswith(CONVERSATION_COALESCE_PREFIX)
        old = {k: v for k, v in run.context.items() if k not in ("data_areas", UNASKED_KEY)}
        key, run.state = run.coalesce_key, "done"
    queued = await desk.new_run(source="event", context=old, coalesce_key=key)
    await desk.world.change(m.AgentRun, queued, state="queued")
    assert (await desk.mark_of(queued)).entries == set()
    await fires(desk, uuid.UUID(old["trigger_id"]), WHATSAPP, desk.login, conversation=ref)
    async with desk.world.app_session(desk.world.tenant) as db:
        assert (await db.get_one(m.AgentRun, queued)).coalesced_count == 1
    expected = Mark(frozenset({WORDS, f"{desk.system}:all"}), unasked=True)
    assert await desk.mark_of(queued) == expected


async def test_a_flow_a_message_started_holds_it(desk: Desk) -> None:
    await desk.staffed()
    started: dict[str, Any] = {}

    async def start(*_a: Any, **kw: Any) -> None:
        started.update(kw)

    desk.monkeypatch.setattr("oc8.collab.flow_triggers.start_flow_from_trigger", start)
    trigger = m.Trigger(
        id=uuid.uuid4(),
        tenant_id=desk.world.tenant,
        agent_id=desk.agent.id,
        kind="event",
        event_source=DISCORD.capa,
        event_type=DISCORD.event,
    )
    event = PolledEvent(delivery_id="d", payload=DISCORD.payload, summary="Hello")
    async with desk.world.app_session(desk.world.tenant) as db:
        await fire_flow_trigger(db, trigger, event=event, login_id=desk.login)
    assert started["asker"] == OUTSIDE
    # That it holds an outsider's words, `start_flow_from_trigger` adds itself.
    entries = frozenset({f"{desk.system}:all"})
    assert started["mark"] == Mark(
        entries,
        unasked=True,
        agents=frozenset({desk.agent.id}),
        readers=read_by(desk.agent.id, entries),
    )


async def test_a_delegated_run_inherits_the_message(desk: Desk) -> None:
    await desk.staffed()
    desk.run_id = await desk.customer()
    tom = await desk.new_agent(desk.team)
    assert (await desk.mark_of(await desk.delegated(tom))).entries == {
        WORDS,
        f"{desk.system}:all",
    }


# ------------------------------------------------------------------------ notes


async def _asks_her_memory(desk: Desk, run_id: uuid.UUID) -> str:
    return await desk.tool(run_id, SEARCH_MEMORY.name, query=SECRET)


async def test_what_a_customer_wrote_is_never_recalled_for_another(desk: Desk) -> None:
    await desk.staffed()
    note = await desk.note(await desk.customer(1), SECRET)
    assert await desk.held_by(note) == {WORDS, f"{desk.system}:all"}
    assert SECRET not in await desk.recalled(OUTSIDE, SECRET)
    assert SECRET not in await _asks_her_memory(desk, await desk.customer(2))
    # Nor for a colleague without access to the messenger; the clock works on.
    assert SECRET not in await desk.recalled(person(desk.anna), SECRET)
    assert SECRET in await desk.recalled(AUTOMATIC, SECRET)
    await desk.world.release(desk.team, desk.conn.name, {"all"})
    assert SECRET in await desk.recalled(person(desk.anna), SECRET)


async def test_no_release_to_customers_hands_one_the_words_of_another(desk: Desk) -> None:
    """What an agent may tell customers of a system is not what they wrote."""
    await desk.staffed()
    await desk.world.release_agent(desk.agent, desk.conn.name, {"all"}, None)
    await desk.note(await desk.customer(1), SECRET)
    assert SECRET not in await desk.recalled(OUTSIDE, SECRET)


@pytest.mark.parametrize("source", ["webhook", "event"])
async def test_nor_what_came_through_no_system(desk: Desk, source: str) -> None:
    """Nobody inside is limited by it: there is no system to release."""
    await desk.staffed()
    run_id = await desk.called(source=source)
    await desk.note(run_id, SECRET)
    assert SECRET not in await desk.recalled(OUTSIDE, SECRET)
    assert SECRET not in await _asks_her_memory(desk, await desk.called(source=source))
    asking = await desk.asked_by(desk.anna)
    assert SECRET in await _asks_her_memory(desk, asking)
    async with desk.world.app_session(desk.world.tenant) as db:
        for reader in (desk.anna, None):
            assert not await hidden_among(db, [run_id, asking], member_id=reader)
        assert await content_audience(db, run_id) is None


async def test_what_is_made_of_such_a_note_is_no_customers_either(desk: Desk) -> None:
    await desk.staffed()
    await desk.note(await desk.called(), SECRET)
    for reading in (await desk.scheduled(), await desk.asked_by(desk.anna)):
        assert SECRET in await _asks_her_memory(desk, reading)
        assert _from_outside(await desk.mark_of(reading)) == {WORDS}
        note = await desk.note(reading, f"{SECRET}, she said")
        assert await desk.held_by(note) == {WORDS}
    assert SECRET not in await desk.recalled(OUTSIDE, SECRET)


async def _before_the_upgrade(desk: Desk, run_id: uuid.UUID | None, **fields: Any) -> uuid.UUID:
    """A note no run's mark says anything of."""
    async with desk.world.app_session(desk.world.tenant) as db:
        agent = await db.get_one(m.Agent, desk.agent.id)
        args = {"tenant_id": desk.world.tenant, "agent": agent, "tier": "agent", "content": SECRET}
        note = await write_memory(db, **args, **fields)
        note.source_run_id = run_id
        return note.id


def _from_outside(mark: Mark) -> frozenset[str]:
    """What is gone or older may have heard something private as well."""
    return mark.entries - {PRIVATE_WORDS}


async def test_a_note_from_before_goes_by_the_run_it_came_from(desk: Desk) -> None:
    """One whose run is gone, or does not show who started it, is withheld from
    people outside. What a colleague wrote or taught her stays usable."""
    await desk.staffed()
    stamp = asker_stamp(OUTSIDE)
    told = {"trigger_id": str(uuid.uuid4())}
    webhook = await desk.new_run(source="webhook", context=stamp)
    comment = await desk.new_run(source="event", context=stamp)
    unknown = await desk.new_run(source="event", context=told)
    for run_id in (webhook, comment, unknown, uuid.uuid4()):
        note = await _before_the_upgrade(desk, run_id)
        assert await desk.held_by(note) == set()
        assert SECRET not in await desk.recalled(OUTSIDE, SECRET)
        assert SECRET in await desk.recalled(person(desk.anna), SECRET)
        # Whoever reads it now hands that on.
        reading = await desk.scheduled()
        assert SECRET in await _asks_her_memory(desk, reading)
        assert _from_outside(await desk.mark_of(reading)) == {WORDS}
        await _forget(desk, note)
    poll = await desk.new_run(source="event", context=asker_stamp(AUTOMATIC))
    for run_id in (await desk.asked_by(desk.anna), await desk.scheduled(), poll):
        note = await _before_the_upgrade(desk, run_id)
        assert SECRET in await desk.recalled(OUTSIDE, SECRET)
        await _forget(desk, note)
    # A colleague who only corrected such a note did not write it.
    note = await _before_the_upgrade(desk, webhook, origin="manual")
    assert SECRET not in await desk.recalled(OUTSIDE, SECRET)
    await _forget(desk, note)
    await _before_the_upgrade(desk, None, origin="manual")
    assert SECRET in await desk.recalled(OUTSIDE, SECRET)


async def _forget(desk: Desk, note_id: uuid.UUID) -> None:
    async with desk.world.app_session(desk.world.tenant) as db:
        await db.delete(await db.get_one(m.MemoryRecord, note_id))


async def test_an_agent_in_review_recalls_as_before(desk: Desk) -> None:
    await desk.staffed()
    await desk.note(await desk.customer(1), SECRET)
    await desk.note(await desk.called(), f"{SECRET} too")
    await _before_the_upgrade(desk, uuid.uuid4())
    for days, usable in ((7, True), (-1, False)):
        await desk.world.change(m.Agent, desk.agent.id, data_rights_review_until=in_days(days))
        recalled = await desk.recalled(OUTSIDE, SECRET)
        # The one that says whose words it holds, and the one from before.
        assert (f"{SECRET} too" in recalled) is usable
        assert (SECRET in recalled.replace(f"{SECRET} too", "")) is usable


# ---------------------------------------------------------------------- lessons


async def _reflects(
    desk: Desk, run_id: uuid.UUID, lesson: str, *, reason: str | None = "No"
) -> tuple[list[str], m.MemoryRecord]:
    """What each learning call of a run gone wrong was sent, and its lesson."""
    model = FakeComplete(
        answer(json.dumps({"lesson": lesson, "reason": "It came late."})),
        answer('{"decision": "add", "note": null}'),
    )
    desk.monkeypatch.setattr("oc8.learning.calls.complete_with_fallback", model)
    async with desk.world.app_session(desk.world.tenant) as db:
        run = await db.get_one(m.AgentRun, run_id)
        run.state = "done"
        run.context = {**run.context, "task": "Customer Alice asks for her IBAN", "output": "Done"}
        await write_signal(
            db, run, kind="approval_rejected", verdict="bad", detail=reason, actor_member_id=None
        )
    async with desk.world.app_session(desk.world.tenant) as db:
        assert await reflect_on_run(db, run_id=run_id) is not None
    async with desk.world.app_session(desk.world.tenant) as db:
        of_run = m.MemoryRecord.source_run_id == run_id
        [learned] = await db.scalars(select(m.MemoryRecord).where(of_run))
    return [str([msg.content for msg in call["messages"]]) for call in model.calls], learned


@pytest.mark.parametrize("started", ["customer", "called"])
async def test_a_lesson_from_one_customer_is_not_applied_to_another(
    desk: Desk, started: str
) -> None:
    await desk.staffed()
    lesson = "When customer Alice asks for the IBAN, name the order number too."
    _, learned = await _reflects(desk, await getattr(desk, started)(), lesson)
    assert WORDS in entries_of(learned.record_metadata)
    assert lesson not in await desk.recalled(OUTSIDE, lesson)
    assert lesson in await desk.recalled(AUTOMATIC, lesson)


async def test_learning_from_one_customer_shows_no_model_what_another_wrote(desk: Desk) -> None:
    await desk.staffed()
    await desk.note(await desk.called(), SECRET)
    await _before_the_upgrade(desk, uuid.uuid4())
    lesson = "When customer Alice asks for the IBAN, name the order number too."
    sent, _ = await _reflects(desk, await desk.called(), lesson)
    assert "DE99" not in str(sent)


async def test_a_lesson_of_ones_own_does_not_repeat_a_customers_words(desk: Desk) -> None:
    """The lesson of a colleague's run goes to customers: no customer's note is
    shown to the model that words it."""
    await desk.staffed()
    await desk.note(await desk.called(), SECRET)
    await _before_the_upgrade(desk, uuid.uuid4())
    lesson = "When customer Alice asks for the IBAN, name the order number too."
    sent, learned = await _reflects(desk, await desk.asked_by(desk.anna), lesson, reason=None)
    assert "DE99" not in sent[0]
    assert entries_of(learned.record_metadata) == set()
    assert lesson in await desk.recalled(OUTSIDE, lesson)


async def test_a_lesson_of_a_colleagues_reason_is_not_applied_to_a_customer(desk: Desk) -> None:
    await desk.staffed()
    lesson = "When customer Alice asks for the IBAN, name the order number too."
    await _reflects(desk, await desk.asked_by(desk.anna), lesson)
    assert lesson not in await desk.recalled(OUTSIDE, lesson)
    assert lesson in await desk.recalled(AUTOMATIC, lesson)


# ------------------------------------------------------------------------ files


async def _reads(desk: Desk, by: uuid.UUID, runs: Sequence[uuid.UUID]) -> set[uuid.UUID]:
    """Those of `runs` whose file (named after its run) `by` gets, asked for by
    name, by the run's id too, and as the argument of a call."""
    found = set()
    async with desk.world.app_session(desk.world.tenant) as db:
        reader = RunFiles.of(await db.get_one(m.AgentRun, by))
    for run_id in runs:
        name = f"{run_id}.txt"
        by_name = await desk.tool(by, READ_RUN_FILE.name, filename=name)
        by_id = await desk.tool(by, READ_RUN_FILE.name, filename=name, run_id=str(run_id))
        assert ("no such file" in by_name) == ("no such file" in by_id)
        async with desk.world.app_session(desk.world.tenant) as db:
            file = m.FileAttachment.filename == name
            file_id = await db.scalar(select(m.FileAttachment.id).where(file))
            as_argument = await reader.find_by_id(db, f"file:{file_id}")
        if "no such file" not in by_name:
            found.add(run_id)
        else:
            assert as_argument is None
    return found


async def test_somebody_outside_gets_only_the_files_of_their_own_request(desk: Desk) -> None:
    await desk.staffed()
    mine = desk.run_id = await desk.called()
    tom = await desk.new_agent(desk.team)
    handed_on = await desk.at_work(await desk.delegated(tom))
    others = [
        await desk.called(),
        await desk.scheduled(),
        await desk.asked_by(desk.anna),
        await desk.customer(),
    ]
    runs = [mine, handed_on, *others]
    for run_id in runs:
        await desk.file(run_id, f"{run_id}.txt")
    assert await _reads(desk, mine, runs) == {mine, handed_on}
    # Whoever she has help her works for the same person outside.
    assert await _reads(desk, handed_on, runs) == {mine, handed_on}
    # Somebody inside, and the clock, as before.
    [stranger, nightly, chat, customer] = others
    usable = {mine, handed_on, stranger, nightly, chat}
    assert await _reads(desk, await desk.asked_by(desk.anna), runs) == usable
    assert await _reads(desk, await desk.scheduled(), runs) == {*usable, customer}


async def test_a_file_of_the_same_request_that_holds_more_is_withheld(desk: Desk) -> None:
    await desk.staffed()
    mine = desk.run_id = await desk.called()
    handed_on = await desk.delegated(await desk.new_agent(desk.team))
    await desk.file(handed_on, f"{handed_on}.txt")
    async with desk.world.app_session(desk.world.tenant) as db:
        run = await db.get_one(m.AgentRun, handed_on)
        run.context = {**run.context, "data_areas": [WORDS, "odoo_mcp/odoo:accounting"]}
    assert await _reads(desk, mine, [handed_on]) == set()


async def test_a_conversation_gets_the_files_of_its_own_runs(desk: Desk) -> None:
    await desk.staffed(WHATSAPP)
    runs = []
    for number, sender in enumerate(("4915111111", "4915111111", "4915222222")):
        payload = {**WHATSAPP.payload, "from": sender, "message_id": f"wamid.{number}"}
        ref = ConversationRef(sender, "Hello", "text", f"wamid.{number}")
        if number != 1:
            run_id = await arrives(desk, WHATSAPP, desk.login, payload, conversation=ref)
        else:  # the second message of the first customer, on the same trigger
            run_id = await _writes_again(desk, runs[0], payload, ref)
        await desk.file(run_id, f"{run_id}.txt")
        await desk.world.change(m.AgentRun, run_id, state="done")
        runs.append(run_id)
    first, second, other = runs
    assert await _reads(desk, second, runs) == {first, second}
    assert await _reads(desk, other, runs) == {other}


async def _writes_again(
    desk: Desk, first: uuid.UUID, payload: dict[str, Any], ref: ConversationRef
) -> uuid.UUID:
    async with desk.world.app_session(desk.world.tenant) as db:
        earlier = await db.get_one(m.AgentRun, first)
        trigger_id, key = uuid.UUID(earlier.context["trigger_id"]), earlier.coalesce_key
    await fires(desk, trigger_id, WHATSAPP, desk.login, payload, conversation=ref)
    async with desk.world.app_session(desk.world.tenant) as db:
        same = m.AgentRun.coalesce_key == key, m.AgentRun.id != first
        run_id = await db.scalar(select(m.AgentRun.id).where(*same))
    assert run_id is not None
    return await desk.at_work(run_id)


# -------------------------------------------------------------- what still works


SAID: tuple[tuple[Literal["in", "out"], str], ...] = (
    ("in", "My IBAN is DE99"),
    ("out", "Thank you"),
)


async def test_a_customers_second_message_brings_their_own_conversation(desk: Desk) -> None:
    await desk.staffed(WHATSAPP)
    sender = str(WHATSAPP.payload["from"])
    ref = ConversationRef(sender, "My IBAN is DE99", "text", "wamid.1")
    first = await arrives(desk, WHATSAPP, desk.login, conversation=ref)
    async with desk.world.app_session(desk.world.tenant) as db:
        for direction, words in SAID:
            await record(
                db,
                tenant_id=desk.world.tenant,
                source="whatsapp",
                login_id=desk.login,
                ref=ConversationRef(sender, words, "text", f"{direction}.1"),
                direction=direction,
                run_id=first,
            )
    await desk.world.change(m.AgentRun, first, state="done")
    again = {**WHATSAPP.payload, "message_id": "wamid.2"}
    second = await _writes_again(desk, first, again, ConversationRef(sender, "And?", "text", "2"))
    async with desk.world.app_session(desk.world.tenant) as db:
        run = await db.get_one(m.AgentRun, second)
        shown = await _conversation_history(db, tenant_id=desk.world.tenant, run=run)
    assert "My IBAN is DE99" in shown and "Thank you" in shown
    desk.run_id = second
    call = ("whatsapp_send_message", {"to": sender, "text": "Here you are."})
    await desk.call(*call)
    assert desk.bridge.calls == [call]


async def test_whoever_may_decide_a_held_reply_sees_it(desk: Desk) -> None:
    """The words of the customer are not theirs to see otherwise."""
    await desk.staffed(approval_actions=["modify"])
    desk.run_id = await desk.customer()
    reply = {"channel_id": "11", "message_id": "21", "text": "Hi Alice"}
    held = await desk.call("discord_reply", reply)
    assert held.approvals == 1, held.text
    [card] = await desk.cards()
    boss = await desk.world.person("boss@acme.test")
    async with desk.world.app_session(desk.world.tenant) as db:
        cards = [await db.get_one(m.ApprovalRequest, card.id)]
        assert await withheld_from(db, cards, member_id=boss) == {card.id}
    shown = await desk.get("/approvals", "boss@acme.test")
    assert shown.status_code == 200 and "Hi Alice" in shown.text, shown.text
    await desk.decided_by("boss@acme.test", "approve")
    await desk.call("discord_reply", reply)
    assert desk.bridge.calls == [("discord_reply", reply)]


# ----------------------------------------------------- nobody can tell who asked


async def _mystery(desk: Desk) -> uuid.UUID:
    """A run of an event nobody can tell the cause of."""
    return await desk.called(UNIDENTIFIED, "event")


async def _handed_on(desk: Desk) -> uuid.UUID:
    """What such a run hands to a colleague, who does not say why either."""
    desk.run_id = await _mystery(desk)
    return await desk.at_work(await desk.delegated(await desk.new_agent(desk.team)))


@pytest.mark.parametrize("started", [_mystery, _handed_on])
async def test_whoever_may_be_outside_reads_like_somebody_outside(desk: Desk, started: Any) -> None:
    await desk.staffed()
    others = [await desk.scheduled(), await desk.new_run(source="event", context={})]
    note = await _before_the_upgrade(desk, others[1])
    for run_id in others:
        await desk.file(run_id, f"{run_id}.txt")
    reading = await started(desk)
    assert SECRET not in await _own_memory(desk, reading)
    assert await _reads(desk, reading, others) == set()
    lesson = "When customer Alice asks for the IBAN, name the order number too."
    if started is _mystery:
        sent, _ = await _reflects(desk, reading, lesson)
        assert "DE99" not in str(sent)
    await _forget(desk, note)
    await _before_the_upgrade(desk, await desk.asked_by(desk.anna))
    assert SECRET in await _own_memory(desk, await started(desk))


async def _own_memory(desk: Desk, run_id: uuid.UUID) -> str:
    """What the agent of the run is reminded of before it starts, of Nora's."""
    async with desk.world.app_session(desk.world.tenant) as db:
        run = await db.get_one(m.AgentRun, run_id)
        return await retrieve_context(
            db,
            tenant_id=desk.world.tenant,
            agent=await db.get_one(m.Agent, desk.agent.id),
            frame={},
            query_text=SECRET,
            model_locality="local",
            asker=await resolve_asker(db, run),
            run=run,
        )


async def test_without_a_run_nobody_known_counts_as_outside(desk: Desk) -> None:
    await desk.staffed()
    await _before_the_upgrade(desk, uuid.uuid4())
    assert SECRET not in await desk.recalled(UNIDENTIFIED, SECRET)


async def test_a_colleagues_turn_somebody_else_wrote_into_reads_as_before(desk: Desk) -> None:
    """It answers to nobody, and still is no outsider's."""
    await desk.staffed()
    nightly = await desk.scheduled()
    await desk.file(nightly, f"{nightly}.txt")
    await _before_the_upgrade(desk, uuid.uuid4())
    turn = await desk.asked_by(desk.anna)
    async with desk.world.app_session(desk.world.tenant) as db:
        run = await db.get_one(m.AgentRun, turn)
        run.context = {**run.context, "for_member": str(uuid.uuid4())}
        assert await resolve_asker(db, run) == UNIDENTIFIED
    assert SECRET in await _own_memory(desk, turn)
    assert await _reads(desk, await desk.asked_by(desk.anna), [nightly]) == {nightly}


class Flowing:
    """A flow run a customer's message started, and what works for it."""

    def __init__(self, desk: Desk, asker: Asker = OUTSIDE, version: uuid.UUID | None = None):
        self.desk, self.asker = desk, asker
        self.id, self.version = uuid.uuid4(), version or uuid.uuid4()
        self.stages: dict[str, Any] = {}

    async def begun(self, **start: Any) -> Flowing:
        by = {TRIGGER_ID_KEY: str(uuid.uuid4()), FLOW_ASKER_KEY: asker_stamp(self.asker)["asker"]}
        async with self.desk.world.app_session(self.desk.world.tenant) as db:
            db.add(
                m.FlowRun(
                    id=self.id,
                    tenant_id=self.desk.world.tenant,
                    flow_version_id=self.version,
                    context={**start, **by},
                )
            )
        return self

    async def runs(self, source: str = "flow", *, asker: Asker | None = None) -> uuid.UUID:
        """A run for a stage or an item, with a file named after it."""
        async with self.desk.world.app_session(self.desk.world.tenant) as db:
            run, _ = await enqueue_run(
                db,
                tenant_id=self.desk.world.tenant,
                agent_id=self.desk.agent.id,
                context={
                    **self.desk._bound(),
                    **asker_stamp(asker or self.asker),
                    FLOW_ROOT_KEY: str(self.id),
                },
                source=source,
            )
        await self.desk.file(run.id, f"{run.id}.txt")
        return await self.desk.at_work(run.id)

    async def stage(self, *, done: bool = True, asker: Asker | None = None) -> uuid.UUID:
        run_id = await self.runs(asker=asker)
        self.stages[f"s{len(self.stages)}"] = {"run_id": str(run_id)}
        async with self.desk.world.app_session(self.desk.world.tenant) as db:
            flow_run = await db.get_one(m.FlowRun, self.id)
            flow_run.context = {**flow_run.context, "stages": dict(self.stages)}
            if done:
                (await db.get_one(m.AgentRun, run_id)).state = "done"
        return run_id

    async def rows(self, count: int) -> list[uuid.UUID]:
        """The items of a for-each stage, done but for the last."""
        items = [await self.runs("batch") for _ in range(count)]
        async with self.desk.world.app_session(self.desk.world.tenant) as db:
            batch = await _batch(db, self.desk, self.id)
            for index, run_id in enumerate(items):
                db.add(
                    m.AgentBatchRow(
                        tenant_id=self.desk.world.tenant,
                        batch_id=batch.id,
                        row_index=index,
                        input={},
                        agent_run_id=run_id,
                    )
                )
                if run_id != items[-1]:
                    (await db.get_one(m.AgentRun, run_id)).state = "done"
        return items


async def _batch(db: AsyncSession, desk: Desk, flow_run_id: uuid.UUID) -> m.AgentBatch:
    batch = m.AgentBatch(
        tenant_id=desk.world.tenant,
        agent_id=desk.agent.id,
        flow_run_id=flow_run_id,
        created_by=desk.anna,
        name="items",
        columns=[],
        token_cap=1000,
        status="running",
        instruction="Do it",
    )
    db.add(batch)
    await db.flush()
    return batch


async def test_a_flow_two_colleagues_wrote_into_keeps_its_own_files(desk: Desk) -> None:
    """It answers to nobody. Nobody gets the files of a run the start data only
    names."""
    await desk.staffed()
    nightly = await desk.scheduled()
    await desk.file(nightly, f"{nightly}.txt")
    flow = await Flowing(desk, UNIDENTIFIED).begun(event={"run_id": str(nightly)})
    earlier, now = await flow.stage(), await flow.stage(done=False)
    assert await _reads(desk, now, [earlier, nightly]) == {earlier}


async def test_an_outsiders_flow_reads_what_its_earlier_stages_made(desk: Desk) -> None:
    """And what those had a colleague make (R134). Not a stage still at work,
    nor a run his message only names."""
    await desk.staffed()
    nightly = await desk.scheduled()
    await desk.file(nightly, f"{nightly}.txt")
    flow = await Flowing(desk).begun(event={"run_id": str(nightly)})
    earlier = desk.run_id = await flow.stage()
    helped = await desk.delegated(await desk.new_agent(desk.team))
    await desk.file(helped, f"{helped}.txt")
    beside, now = await flow.stage(done=False), await flow.stage(done=False)
    assert await _reads(desk, now, [earlier, helped, beside, nightly]) == {earlier, helped}
    # Whoever the stage has help it works for the same person outside.
    desk.run_id = now
    helper = await desk.at_work(await desk.delegated(await desk.new_agent(desk.team)))
    assert await _reads(desk, helper, [earlier, helped, beside]) == {earlier, helped}


async def test_an_outsiders_flow_reads_nothing_of_another_flow_run(desk: Desk) -> None:
    await desk.staffed()
    mine = await Flowing(desk).begun()
    others = [Flowing(desk, version=mine.version), Flowing(desk)]
    theirs = [await (await other.begun()).stage() for other in others]
    # His own message names the other one, as a run and as a flow run.
    named = {"run_id": str(theirs[0]), FLOW_ROOT_KEY: str(others[0].id)}
    naming = await Flowing(desk, version=mine.version).begun(event=named)
    for flow in (mine, naming):
        assert await _reads(desk, await flow.stage(done=False), theirs) == set()


@pytest.mark.parametrize("behind", [AUTOMATIC, UNIDENTIFIED])
async def test_a_flow_somebody_else_is_behind_stays_closed(desk: Desk, behind: Asker) -> None:
    """Though a run of it answers to somebody outside."""
    await desk.staffed()
    flow = await Flowing(desk, behind).begun()
    earlier, now = await flow.stage(), await flow.stage(done=False, asker=OUTSIDE)
    assert await _reads(desk, now, [earlier]) == set()


async def test_an_item_reads_the_earlier_stages_and_no_other_item(desk: Desk) -> None:
    await desk.staffed()
    flow = await Flowing(desk).begun()
    earlier = await flow.stage()
    first, second = await flow.rows(2)
    assert await _reads(desk, second, [earlier, first, second]) == {earlier, second}
    # A stage works with what every item has made so far.
    after = await flow.stage(done=False)
    assert await _reads(desk, after, [earlier, first, second]) == {earlier, first}


async def test_a_stage_that_holds_more_than_the_next_stays_closed(desk: Desk) -> None:
    await desk.staffed()
    flow = await Flowing(desk).begun()
    earlier, now = await flow.stage(), await flow.stage(done=False)
    async with desk.world.app_session(desk.world.tenant) as db:
        run = await db.get_one(m.AgentRun, earlier)
        run.context = {**run.context, "data_areas": [WORDS, "odoo_mcp/odoo:accounting"]}
    assert await _reads(desk, now, [earlier]) == set()


# --------------------------------------------------- what older work handed on


async def _old(desk: Desk, kind: str) -> uuid.UUID:
    """A run from before runs were marked, or the id of one that is gone."""
    if kind == "gone":
        return uuid.uuid4()
    stamp = asker_stamp(OUTSIDE) if kind == "stamped" else {}
    return await desk.new_run(source="webhook", context=stamp)


OLD = pytest.mark.parametrize("kind", ["stamped", "unstamped", "gone"])


@OLD
async def test_a_file_of_older_work_hands_its_words_on(desk: Desk, kind: str) -> None:
    await desk.staffed()
    old = await _old(desk, kind)
    file_id = await desk.file(old, f"{old}.txt")
    by_tool, by_argument = await desk.scheduled(), await desk.scheduled()
    if kind != "gone":  # the tool finds no file whose run is gone
        await desk.tool(by_tool, READ_RUN_FILE.name, filename=f"{old}.txt")
        assert _from_outside(await desk.mark_of(by_tool)) == {WORDS}
    async with desk.world.app_session(desk.world.tenant) as db:
        await inherit_from_files(db, await db.get_one(m.AgentRun, by_argument), [file_id])
    assert _from_outside(await desk.mark_of(by_argument)) == {WORDS}
    await desk.note(by_argument, SECRET)
    assert SECRET not in await desk.recalled(OUTSIDE, SECRET)


async def test_a_file_of_work_started_inside_hands_on_nothing(desk: Desk) -> None:
    await desk.staffed()
    desk.run_id = await desk.asked_by(desk.anna)
    handed_on = await desk.delegated(await desk.new_agent(desk.team))
    for source in (await desk.scheduled(), desk.run_id, handed_on):
        file_id = await desk.file(source)
        reading = await desk.scheduled()
        async with desk.world.app_session(desk.world.tenant) as db:
            await inherit_from_files(db, await db.get_one(m.AgentRun, reading), [file_id])
        assert (await desk.mark_of(reading)).entries == set()


async def _made(desk: Desk, source: str, context: dict[str, Any]) -> frozenset[str]:
    async with desk.world.app_session(desk.world.tenant) as db:
        run, _ = await enqueue_run(
            db,
            tenant_id=desk.world.tenant,
            agent_id=desk.agent.id,
            context={**desk._bound(), **context},
            source=source,
        )
    return _from_outside(await desk.mark_of(run.id))


@OLD
async def test_a_delegated_or_woken_run_holds_what_older_work_was_told(
    desk: Desk, kind: str
) -> None:
    await desk.staffed()
    old = str(await _old(desk, kind))
    for link in ("parent_run_id", "wake_of_run_id"):
        assert await _made(desk, "delegation", {link: old}) == {WORDS}
    decided = {"decision_of_run_id": old, **asker_stamp(person(desk.anna))}
    assert await _made(desk, "decision", decided) == {WORDS}


@OLD
async def test_what_a_turn_quotes_of_older_work_goes_with_it(desk: Desk, kind: str) -> None:
    """A run pinned to a chat, and a file of one."""
    await desk.staffed()
    old = await _old(desk, kind)
    file_id = await desk.file(old)
    async with desk.world.app_session(desk.world.tenant) as db:
        turn = await db.get_one(m.AgentRun, await desk.asked_by(desk.anna))
        chat = {k: v for k, v in turn.context.items() if k not in desk._bound()}
    for quoted in ({"kind": "run", "id": str(old)}, {"kind": "file", "id": str(file_id)}):
        assert await _made(desk, "chat", {**chat, "context_manifest": [quoted]}) == {WORDS}
    assert await _made(desk, "chat", chat) == set()


@OLD
async def test_a_chat_that_was_told_of_older_work_holds_it(desk: Desk, kind: str) -> None:
    await desk.staffed()
    async with desk.world.app_session(desk.world.tenant) as db:
        turn = await db.get_one(m.AgentRun, await desk.asked_by(desk.anna))
        chat = {k: v for k, v in turn.context.items() if k not in desk._bound()}
        db.add(
            m.ChatMessage(
                tenant_id=desk.world.tenant,
                session_id=uuid.UUID(chat["chat_session_id"]),
                role="user",
                content="What did it say?",
                context_refs=[{"kind": "run", "id": str(await _old(desk, kind))}],
            )
        )
    assert await _made(desk, "chat", chat) == {WORDS}


async def test_a_flow_from_before_holds_what_started_it(desk: Desk) -> None:
    """Its event may have been a message, and nothing on it says so."""
    old = m.FlowRun(tenant_id=desk.world.tenant, context={TRIGGER_ID_KEY: str(uuid.uuid4())})
    by_hand = m.FlowRun(tenant_id=desk.world.tenant, context={})
    outside = {TRIGGER_ID_KEY: str(uuid.uuid4()), FLOW_ASKER_KEY: asker_stamp(OUTSIDE)["asker"]}
    nightly = {**outside, FLOW_ASKER_KEY: asker_stamp(AUTOMATIC)["asker"]}
    async with desk.world.app_session(desk.world.tenant) as db:
        assert _from_outside(await flow_mark(db, old)) == {WORDS}
        assert _from_outside(await flow_mark(db, by_hand)) == set()
        started = m.FlowRun(tenant_id=desk.world.tenant, context=outside)
        assert _from_outside(await flow_mark(db, started)) == {WORDS}
        started = m.FlowRun(tenant_id=desk.world.tenant, context=nightly)
        assert _from_outside(await flow_mark(db, started)) == set()


async def test_a_flow_that_is_gone_may_have_been_a_messages(desk: Desk) -> None:
    """For its own run, and for a turn a card of it is pinned to."""
    await desk.staffed()
    gone = str(uuid.uuid4())
    stage = {FLOW_ROOT_KEY: gone, **asker_stamp(AUTOMATIC)}
    assert await _made(desk, "flow", stage) == {WORDS}
    async with desk.world.app_session(desk.world.tenant) as db:
        turn = await db.get_one(m.AgentRun, await desk.asked_by(desk.anna))
        chat = {k: v for k, v in turn.context.items() if k not in desk._bound()}
        card = m.ApprovalRequest(
            tenant_id=desk.world.tenant,
            agent_id=desk.agent.id,
            action_type="flow_stage",
            payload={"flow_run_id": gone},
        )
        db.add(card)
        await db.flush()
        pinned = [{"kind": "approval", "id": str(card.id)}]
    assert await _made(desk, "chat", {**chat, "context_manifest": pinned}) == {WORDS}

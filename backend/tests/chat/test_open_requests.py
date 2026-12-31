"""A message written while an earlier one is still open: the new turn is told what became
of the earlier one, and never reads both as one thing to do."""

from __future__ import annotations

import uuid
from typing import Any

import pytest
from sqlalchemy import event
from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m
from oc8.chat import checkpoint
from oc8.chat.replay import (
    RESTRICTED_ANSWER_PLACEHOLDER,
    ChatReplay,
    chat_replay_of,
    replay_messages,
)
from oc8.chat.requests import request_notes
from oc8.chat.service import record_answer_turn, regenerate_reply
from oc8.chat.told import HIDDEN_PLACEHOLDER, Told
from oc8.modelrouter import NeutralMessage
from tests.chat.test_checkpoint import _checkpoint_row, _FakeComplete
from tests.chat.test_message_tree import _flattened, _reply, _send, _session
from tests.conftest import AppSessionFactory

pytestmark = pytest.mark.asyncio

HEADER = "[State of this request]"
ORDER = "Write into the notes of Berger: delivery on Monday"


async def _told(
    db: AsyncSession, run: m.AgentRun, *, locality: str = "cloud", **kw: Any
) -> list[NeutralMessage]:
    replay = chat_replay_of(run.context)
    assert replay is not None
    return await replay_messages(db, replay=replay, model_locality=locality, **kw)


async def _set(db: AsyncSession, run: m.AgentRun, state: str) -> None:
    run.state = state
    await db.flush()


@pytest.mark.parametrize(
    ("state", "said"),
    [
        ("queued", "which will answer it"),
        ("running", "which will answer it"),
        ("waiting_for_approval", "What the card asks for has not been carried out"),
        ("waiting_for_input", "waits for the answer to a question"),
        ("done", "the answer is not shown here"),
        ("failed", "ended without finishing it (failed)"),
        ("interrupted", "ended without finishing it (interrupted)"),
    ],
)
async def test_an_open_request_is_followed_by_its_state(
    app_session: AppSessionFactory, redis_url: str, state: str, said: str
) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        session = await _session(db, tenant)
        _u, first = await _send(db, session, ORDER)
        await _set(db, first, state)
        _u, second = await _send(db, session, "What time is it?")
        _u, third = await _send(db, session, "And the date?")
        turns = await _told(db, second)
        later = await _told(db, third)
        flat = await _flattened(db, second)
    assert [t.role for t in turns] == ["user", "assistant"]
    assert turns[0].content == ORDER
    assert str(turns[1].content).startswith(HEADER) and said in str(turns[1].content)
    assert "o not do it again" in str(turns[1].content)
    # What has ended may be wanted anew; what is still at work is not to be made twice.
    ended = state in ("done", "failed", "interrupted")
    assert ("unless the person asks for it anew" in str(turns[1].content)) is ended
    assert "Monday" not in str(turns[1].content)
    # Never as one turn with what came after, further on in the conversation either.
    assert [t.role for t in later] == ["user", "assistant", "user", "assistant"]
    assert later[2].content == "What time is it?"
    # The same for a runtime that gets the conversation as one text.
    assert flat.index(ORDER) < flat.index(HEADER) < flat.index("What time is it?")


async def test_an_answer_that_came_later_is_no_open_request(
    app_session: AppSessionFactory, redis_url: str
) -> None:
    """The card is approved and its run answers, after the turn that came between."""
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        session = await _session(db, tenant)
        _u, first = await _send(db, session, ORDER)
        await _set(db, first, "waiting_for_approval")
        _u, between = await _send(db, session, "What time is it?")
        await _reply(db, between, "Nine.")
        await _set(db, first, "done")
        await _reply(db, first, "Noted.")
        _u, after = await _send(db, session, "Thanks")
        # The turn between, should it go on now, and the one after.
        resumed = await _told(db, between)
        turns = await _told(db, after)
    assert "Not answered yet" not in str(resumed[-1].content)
    assert "has finished meanwhile" in str(resumed[-1].content)
    assert [t.role for t in turns] == ["user", "assistant", "user", "assistant"]
    assert "the answer stands further on" in str(turns[1].content)
    assert "unless the person asks for it anew" in str(turns[1].content)
    assert turns[3].content == "Nine.\n\nNoted."


async def test_an_answered_conversation_reads_no_runs(
    app_session: AppSessionFactory, redis_url: str
) -> None:
    """And many open ones are read at once, not one by one."""
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        session = await _session(db, tenant)
        _u, run = await _send(db, session, "q")
        await _reply(db, run, "a")
        _u, run = await _send(db, session, "next")
        seen: list[str] = []
        engine = (await db.connection()).sync_connection.engine  # type: ignore[union-attr]

        def _note(_c: Any, _cur: Any, statement: str, *_a: Any) -> None:
            if "reply_to_message_id" in str(_a) and "agent_run.state" in statement:
                seen.append(statement)

        event.listen(engine, "before_cursor_execute", _note)
        try:
            assert HEADER not in str(await _told(db, run))
            assert seen == []
            for n in range(4):
                _u, run = await _send(db, session, f"open {n}")
            seen.clear()
            turns = await _told(db, run)
        finally:
            event.remove(engine, "before_cursor_execute", _note)
    assert sum(HEADER in str(t.content) for t in turns) == 4
    assert len(seen) == 1


async def test_a_message_the_turn_may_not_see_keeps_its_placeholder(
    app_session: AppSessionFactory, redis_url: str
) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        session = await _session(db, tenant)
        secret, first = await _send(db, session, "Anna earns 5000, write it down")
        await _set(db, first, "waiting_for_approval")
        _u, second = await _send(db, session, "What time is it?")
        hidden = await _told(db, second, told=Told(hidden=frozenset({secret.id})))
        withheld = await _told(db, second, told=Told(restricted=frozenset({secret.id})))
    assert hidden[0].content == HIDDEN_PLACEHOLDER
    # Not that a card is open either.
    assert "card" not in str(hidden[1].content)
    assert withheld[0].content == RESTRICTED_ANSWER_PLACEHOLDER
    assert "approval card" in str(withheld[1].content)
    assert "5000" not in str([*hidden, *withheld])


async def test_the_answer_to_a_question_goes_on_with_the_same_request(
    app_session: AppSessionFactory, redis_url: str
) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        session = await _session(db, tenant)
        asked, first = await _send(db, session, ORDER)
        await record_answer_turn(
            db,
            run=first,
            question="Which Berger?",
            pending=None,
            structured=None,
            text="The one in Kassel",
            author_member_id=session.member_id,
        )
        await _set(db, first, "running")
        _u, second = await _send(db, session, "What time is it?")
        while_open = await _told(db, second)
        await _set(db, first, "done")
        # Answered in the middle of it all: a second answer to it is no open request.
        await _reply(db, first, "Noted.")
        again = await regenerate_reply(
            db,
            session=session,
            tenant_id=tenant,
            user_message=asked,
            originating_operator="op",
            operator_role=None,
        )
        regenerated = await _told(db, again)
    assert [t.role for t in while_open] == ["user", "assistant"]
    assert "Kassel" in str(while_open[0].content)
    assert "which will answer it" not in str(regenerated)


async def test_a_summary_keeps_no_state_and_the_replay_says_it_anew(
    app_session: AppSessionFactory, redis_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    complete = _FakeComplete()
    monkeypatch.setattr("oc8.chat.checkpoint.complete_with_fallback", complete)
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        session = await _session(db, tenant)
        order, first = await _send(db, session, ORDER)
        await _set(db, first, "waiting_for_approval")
        messages = [order]
        for n in range(4):
            u, run = await _send(db, session, f"q{n} " + "x" * 200)
            await _set(db, run, "done")
            messages += [u, await _reply(db, run, f"a{n} " + "x" * 200)]
        made = await checkpoint.make_checkpoint(
            db, session=session, path=messages, window=1000, model_locality="cloud"
        )
        assert made is not None
        summarised = "\n".join(str(msg.content) for msg in complete.calls[0])
        replay = ChatReplay(session.id, messages[-1].id)
        waits = await replay_messages(db, replay=replay, model_locality="cloud")
        withheld = await replay_messages(
            db,
            replay=replay,
            model_locality="cloud",
            told=Told(restricted=frozenset({order.id})),
        )
        await _set(db, first, "interrupted")
        ended = await replay_messages(db, replay=replay, model_locality="cloud")
    assert ORDER in summarised
    assert "Do not write down that it is open" in summarised
    assert "approval card" not in summarised
    assert str(waits[0].content).startswith("[Conversation so far]\nSUMMARY")
    assert f"“{ORDER}”" in str(waits[0].content) and "approval card" in str(waits[0].content)
    assert "approval card" not in str(ended)
    assert "(interrupted)" in str(ended[0].content)
    # The summary holds words this model may not have: it starts from none, and names none.
    assert "Monday" not in str(withheld)


async def test_the_message_the_turn_answers_is_no_open_request(
    app_session: AppSessionFactory, redis_url: str
) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        session = await _session(db, tenant)
        before, _run = await _send(db, session, ORDER)
        own, _run = await _send(db, session, "What time is it?")
        assert set(await request_notes(db, [before, own], own_id=own.id)) == {before.id}
        assert set(await request_notes(db, [before, own])) == {before.id, own.id}


@pytest.mark.parametrize("why", ["by_another", "restricted"])
async def test_a_covered_message_is_named_without_words_it_may_not_have(
    app_session: AppSessionFactory, redis_url: str, why: str
) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        session = await _session(db, tenant)
        order, first = await _send(db, session, ORDER)
        await _set(db, first, "waiting_for_approval")
        last, _run = await _send(db, session, "What time is it?")
        db.add(_checkpoint_row(session, order, "SUMMARY"))
        order.restricted = why == "restricted"
        await db.flush()
        turns = await replay_messages(
            db,
            replay=ChatReplay(session.id, last.id),
            model_locality="cloud",
            told=Told(by_others={order.id: "Ben"} if why == "by_another" else {}),
        )
    assert "- An earlier message: Not answered yet" in str(turns[0].content)
    assert "Monday" not in str(turns)

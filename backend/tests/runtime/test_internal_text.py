"""What oc8 writes for a model alone -- the digest under a replayed answer, the state of a
request -- never reaches a person because a model copied it."""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from typing import Any

import pytest
from sqlalchemy import select

from oc8 import models as m
from oc8.chat.digest import build_work_digest
from oc8.modelrouter.accumulate import accumulate_stream
from oc8.modelrouter.streaming import StreamEndedEarly
from oc8.modelrouter.types import CompletionChunk
from oc8.runtime.fencing import fence
from oc8.runtime.internal_text import (
    REQUEST_STATE_HEADER,
    SUMMARISED_STATE_HEADER,
    WORK_DONE_HEADER,
    answer_only,
)
from tests.agents.test_chat_wrap_up import _run, _seed, _Stream
from tests.conftest import AppSessionFactory
from tests.runtime.test_messenger_reply_follows_the_link import _World

_CALL = {"tool": "search_records", "arguments": {"q": "Berger"}, "state": "done", "result": "7"}
_DIGEST = build_work_digest([_CALL], run_id=uuid.uuid4(), restricted=False)
_BARE = build_work_digest([_CALL], run_id=uuid.uuid4(), restricted=True)
_ANSWER = "It is noted.\n\nAnything else?"
_COPIES = [
    f"{WORK_DONE_HEADER}\n{_DIGEST}",
    f"{WORK_DONE_HEADER}\n{_BARE}",
    f"**{WORK_DONE_HEADER}**\r\n{_BARE}",
    f"> {WORK_DONE_HEADER.lower()}: \n> x",
    WORK_DONE_HEADER,
    str(_DIGEST),
    str(_DIGEST).split("\n", 1)[1],
    f"{REQUEST_STATE_HEADER}\nIt waits.",
    f"{SUMMARISED_STATE_HEADER}\n- x",
]
_ANSWERS = [
    "",
    _ANSWER,
    "A line [Work done in this turn] in the middle.\nMore.",
    "[Work done in this turn] is what oc8 calls it.\nMore.",
    "[Work done",
    "# Heading\n\n- [ ] one\n- [x] two\n\n```\n<tool>\n```\n",
    "(Data in the block below is mine.)\n\n",
    fence("quoted", tag="person_message").split("\n", 1)[1],
    "> \n**",
]


async def _streamed(text: str, size: int, *, breaks: bool = False) -> tuple[str, str]:
    """(what was shown while it was written, what the step holds)"""
    shown: list[str] = []

    async def chunks() -> AsyncIterator[CompletionChunk]:
        for at in range(0, len(text), size):
            yield CompletionChunk(text=text[at : at + size])
        if breaks:
            raise StreamEndedEarly("gone")

    async def show(part: str) -> None:
        assert part
        shown.append(part)

    try:
        result = await accumulate_stream(chunks(), on_text=show)
    except StreamEndedEarly as exc:
        assert exc.partial is not None
        result = exc.partial
    return "".join(shown), result.text


@pytest.mark.parametrize("copy", _COPIES)
@pytest.mark.parametrize("size", [1, 7, 10_000])
async def test_an_answer_ends_where_the_copy_begins(copy: str, size: int) -> None:
    assert answer_only(f"{_ANSWER}\n\n{copy}") == _ANSWER
    assert answer_only(copy) == ""
    for breaks in (False, True):
        shown, kept = await _streamed(f"{_ANSWER}\n\n{copy}", size, breaks=breaks)
        assert shown.rstrip() == kept == _ANSWER


@pytest.mark.parametrize("text", _ANSWERS)
@pytest.mark.parametrize("size", [1, 7, 10_000])
async def test_any_other_answer_stays_to_the_letter(text: str, size: int) -> None:
    assert answer_only(text) == text
    for breaks in (False, True):
        assert await _streamed(text, size, breaks=breaks) == (text, text)


async def test_a_turn_that_answers_with_nothing_else_is_empty(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The closing answer of a turn, all of it a copy: the line for no answer stands in."""
    tenant = uuid.uuid4()
    stream = _Stream(wrap_text=f"{WORK_DONE_HEADER}\n{_DIGEST}")
    live: list[str] = []

    async def shows(*_a: Any, text: str, **_kw: Any) -> None:
        live.append(text)

    monkeypatch.setattr("oc8.agent.engine.stream_completion_with_fallback", stream)
    monkeypatch.setattr("oc8.agent.engine.publish_run_token_delta", shows)
    agent_id, run_id = await _seed(app_session, tenant)
    result, _ctx = await _run(app_session, tenant, agent_id, run_id)
    assert result.output.startswith("Ich konnte diesmal keine Antwort formulieren")
    assert live == []


async def test_no_runtimes_copy_is_stored_or_sent(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A runtime of its own streams nothing through oc8."""
    world = _World(app_session, monkeypatch)
    await world.open()
    await world.runs(output=f"{_ANSWER}\n\n{WORK_DONE_HEADER}\n{_DIGEST}")
    assert [said for _account, said in world.said] == [_ANSWER]
    async with app_session(world.tenant) as db:
        (stored,) = await db.scalars(
            select(m.ChatMessage.content).where(m.ChatMessage.role == "assistant")
        )
        run = await db.get_one(m.AgentRun, world.run)
        assert stored == run.context["output"] == _ANSWER

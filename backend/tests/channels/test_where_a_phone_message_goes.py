"""Where a message from a phone goes while other work of its person is not finished: into the
answer that is being written, never into a follow-up or into what waits for an approval."""

from __future__ import annotations

import uuid
from typing import Any, Final

import pytest
from sqlalchemy import select

from oc8 import models as m
from oc8.authz.permissions import ORG_ADMIN
from tests.channels.test_messenger_turn import Desk, _signs_in_as_admin_only, desk

__all__ = ["desk"]

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("redis_url")]


async def _in_main(desk: Desk, state: str, **context: Any) -> uuid.UUID:
    """A run of the main conversation in `state`."""
    run = await desk.asks_on_the_web()
    old = (await desk.run(run)).context
    await desk.changes(m.AgentRun, run, state=state, context=old | context)
    return run


async def _inputs(desk: Desk) -> list[uuid.UUID]:
    async with desk.app_session(desk.tenant) as db:
        return list(await db.scalars(select(m.RunInput.run_id)))


async def _stopped(desk: Desk) -> list[uuid.UUID]:
    async with desk.app_session(desk.tenant) as db:
        return list(await db.scalars(select(m.RunCancellation.run_id)))


FOLLOW_UP: Final = {"door": "followup", "followup": {"responsibility_id": None}}


async def test_a_follow_up_in_the_main_conversation_takes_the_stop_word_alone(desk: Desk) -> None:
    """What went into it was never answered: a check that found nothing says nothing."""
    follow_up = await _in_main(desk, "running", **FOLLOW_UP)
    [said] = await desk.writes("Wie wird das Wetter?")
    assert "dran" in said
    new = await desk.newest()
    assert new.id != follow_up and new.context["turn_message"] == "Wie wird das Wetter?"
    assert await _inputs(desk) == []
    # The next words go to that answer, not to the follow-up.
    await desk.writes("In Berlin")
    assert await _inputs(desk) == [new.id]
    await desk.answers(new.id, "Gut")
    [said] = await desk.writes("stop")
    assert said.startswith("Stopped") and "follow-up" in said
    assert await _stopped(desk) == [follow_up]


@pytest.mark.parametrize("door", ["web", "messenger"])
async def test_a_run_that_waits_for_an_approval_takes_no_words(desk: Desk, door: str) -> None:
    if door == "web":
        waits = await _in_main(desk, "waiting_for_approval")
    else:
        await desk.writes("Schick die Rechnung")
        waits = (await desk.newest()).id
        await desk.changes(m.AgentRun, waits, state="waiting_for_approval")
    [said] = await desk.writes("Was anderes")
    assert "dran" in said
    new = await desk.newest()
    assert new.id != waits and await _inputs(desk) == []
    assert (await desk.run(waits)).state == "waiting_for_approval"
    await desk.writes("Und noch was")
    assert await _inputs(desk) == [new.id]


async def test_stop_says_what_it_stops(desk: Desk) -> None:
    """What is being answered first, then what waits."""
    await desk.writes("Schick die Rechnung")
    waits = (await desk.newest()).id
    await desk.changes(m.AgentRun, waits, state="waiting_for_approval")
    await desk.writes("Was anderes")
    new = (await desk.newest()).id
    [said] = await desk.writes("stop")
    assert await _stopped(desk) == [new]
    assert "Was anderes" in said and "approval" not in said
    await desk.changes(m.AgentRun, new, state="interrupted")
    [said] = await desk.writes("stop")
    assert set(await _stopped(desk)) == {new, waits}
    assert "Schick die Rechnung" in said and "approval" in said


async def test_stop_names_no_words_that_were_written_in_oc8(desk: Desk) -> None:
    await _in_main(desk, "waiting_for_approval")
    [said] = await desk.writes("stop")
    assert "Was ist offen?" not in said and "approval" in said


async def test_the_answer_of_what_waited_lands_after_the_newer_turns(desk: Desk) -> None:
    """At the end, where the person looks, and marked with the words it answers."""
    await desk.writes("Schick die Rechnung")
    waits = (await desk.newest()).id
    await desk.changes(m.AgentRun, waits, state="waiting_for_approval")
    await desk.writes("Was anderes")
    await desk.answers((await desk.newest()).id, "Gern")
    await desk.changes(m.AgentRun, waits, state="running")
    await desk.answers(waits, "Ist raus")
    async with desk.app_session(desk.tenant) as db:
        rows = {row.content: row for row in await db.scalars(select(m.ChatMessage))}
        session = await db.get_one(m.ChatSession, await desk.main())
        assert rows["Ist raus"].parent_id == rows["Gern"].id
        assert rows["Ist raus"].reply_to_id == rows["Schick die Rechnung"].id
        assert session.current_leaf_id == rows["Ist raus"].id


async def test_a_message_that_is_not_kept_is_said_so(desk: Desk) -> None:
    await _signs_in_as_admin_only(desk)
    web = await desk.asks_on_the_web(role=ORG_ADMIN)
    await desk.changes(m.AgentRun, web, state="running")
    [said] = await desk.writes("Und für Berlin?")
    assert "not kept" in said and "send it again" in said
    assert await _inputs(desk) == [] and len(await desk.runs()) == 1

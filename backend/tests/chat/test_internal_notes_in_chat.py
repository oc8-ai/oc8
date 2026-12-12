"""The harness's note on how a run ended stays on the run, never in the chat
answer a person reads (agent-control spec §6)."""

from __future__ import annotations

import uuid

import pytest
from sqlalchemy import select

from oc8 import models as m
from oc8.agent.harness.internal_notes import strip_internal_notes
from oc8.agent.harness.procedures import procedure_exhausted_note
from oc8.agent.harness.stages.d_todo import todo_continuation_exhausted_note
from oc8.chat.service import record_assistant_reply
from tests.conftest import AppSessionFactory

TODO_NOTE = todo_continuation_exhausted_note(
    [{"content": "BLOCKIERT: Auswertung des Dry-Run-Berichts", "status": "pending"}]
)


def test_strips_each_kind_of_note_and_everything_after_it() -> None:
    proc = procedure_exhausted_note([("Onboarding", "s1", "Check the contract")])
    verify = "[Note: 2 change(s) were not re-verified: crm.lead 7, crm.lead 8]"
    answer = "**Done.** The report is saved.\n\n| a | b |\n|---|---|\n| 1 | 2 |"
    assert strip_internal_notes(f"{answer}\n\n{TODO_NOTE}") == answer
    assert strip_internal_notes(f"{answer}\n\n{TODO_NOTE}\n\n{proc}\n\n{verify}") == answer
    assert strip_internal_notes(f"{answer}\n\n{verify}") == answer
    assert strip_internal_notes(TODO_NOTE) == ""


def test_keeps_a_note_quoted_in_the_middle_of_an_answer() -> None:
    """Only the notes at the very end are the harness's: an answer that quotes
    one, or the start of one, and goes on is never cut there."""
    quoted = (
        'Im Lauf stand "[Note: this run ended with 2 todo item(s) still open" -- '
        "das heißt, zwei Punkte waren offen.\n\nDanach habe ich beide erledigt."
    )
    assert strip_internal_notes(quoted) == quoted
    whole = f"Vorher:\n\n{TODO_NOTE}\n\nUnd jetzt ist alles erledigt."
    assert strip_internal_notes(whole) == whole
    # A quote mid-answer survives while the real trailing note still goes.
    assert strip_internal_notes(f"{quoted}\n\n{TODO_NOTE}") == quoted
    assert strip_internal_notes(f"{whole}\n\n{TODO_NOTE}") == whole


def test_leaves_an_answer_without_a_note_alone() -> None:
    for text in ("", "Plain answer.", "[Note: remember the meeting] is fine to say"):
        assert strip_internal_notes(text) == text


@pytest.mark.asyncio
async def test_the_saved_answer_drops_the_note(
    app_session: AppSessionFactory,
) -> None:
    tenant = uuid.uuid4()
    output = f"Evaluierung abgeschlossen.\n\n{TODO_NOTE}"
    async with app_session(tenant) as db:
        dept = m.Department(tenant_id=tenant, name="Ops", frame={})
        db.add(dept)
        await db.flush()
        agent = m.Agent(tenant_id=tenant, department_id=dept.id, name="A")
        db.add(agent)
        await db.flush()
        session = m.ChatSession(tenant_id=tenant, agent_id=agent.id, member_id=uuid.uuid4())
        db.add(session)
        await db.flush()
        run = m.AgentRun(
            tenant_id=tenant,
            agent_id=agent.id,
            source="chat",
            state="done",
            context={"chat_session_id": str(session.id)},
        )
        db.add(run)
        await db.flush()
        await record_assistant_reply(db, run=run, output=output)
        reply = (
            await db.execute(
                select(m.ChatMessage).where(
                    m.ChatMessage.session_id == session.id, m.ChatMessage.role == "assistant"
                )
            )
        ).scalar_one()
        assert reply.content == "Evaluierung abgeschlossen."

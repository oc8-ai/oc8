"""What the learning models are shown of an agent's notes."""

from __future__ import annotations

import json
import uuid
from typing import Any

import pytest
from sqlalchemy import select

from oc8 import models as m
from oc8.data_rights.touched import COLLEAGUES, entries_of, read_by
from oc8.learning.outcomes import write_signal
from oc8.learning.reconcile import RECONCILE_LIMIT
from oc8.learning.reflect import reflect_on_run
from tests.data_rights.test_touched import Office, _embedder, office
from tests.learning.helpers import FakeComplete, answer

__all__ = ["_embedder", "office"]

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("shipped_capas", "redis_url")]

LESSON = "When an invoice is overdue, list the net sums first."


async def _reflects(office: Office, run_id: uuid.UUID, monkeypatch: pytest.MonkeyPatch) -> Any:
    """What the two learning calls of a run gone wrong are sent: the
    reflection, then the comparison with the notes there are."""
    model = FakeComplete(
        answer(json.dumps({"lesson": LESSON, "reason": "Sums came late."})),
        answer('{"decision": "add", "note": null}'),
    )
    monkeypatch.setattr("oc8.learning.calls.complete_with_fallback", model)
    async with office.world.app_session(office.world.tenant) as db:
        run = await db.get_one(m.AgentRun, run_id)
        run.state = "done"
        run.context = {**run.context, "task": "Acme invoice overdue", "output": "All fine"}
        await write_signal(
            db, run, kind="approval_rejected", verdict="bad", detail="No", actor_member_id=None
        )
    async with office.world.app_session(office.world.tenant) as db:
        assert await reflect_on_run(db, run_id=run_id) is not None
    return [str([message.content for message in call["messages"]]) for call in model.calls]


async def test_hidden_notes_leave_the_reflection_the_usable_ones(
    office: Office, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = await office.left(office.accounting)
    for i in range(8):
        await office.note(source, f"Acme invoice overdue {i}")
    await office.note(await office.left(), "Acme invoice overdue means ring the front desk")
    reflection, _ = await _reflects(office, await office.asked_by(office.ben), monkeypatch)
    assert "ring the front desk" in reflection
    assert "overdue 1" not in reflection


@pytest.mark.parametrize("read", ["herself", "by another", "by both", "by nobody knows whom"])
async def test_a_lesson_is_not_drawn_from_what_another_agent_read(
    office: Office, monkeypatch: pytest.MonkeyPatch, read: str
) -> None:
    """It says who read what its run holds, not what the notes shown with it
    hold: a release of the one would open what the other read (R135)."""
    entry, bob = office.accounting, await office.new_agent(office.team)
    hers = read_by(office.agent.id, [entry])
    readers = {
        "herself": hers,
        "by another": read_by(bob.id, [entry]),
        "by both": hers | read_by(bob.id, [entry]),
        "by nobody knows whom": frozenset(),
    }[read]
    source = await office.left(entry, data_areas_read_by=sorted(readers))
    await office.note(source, "Acme invoice overdue means ring the front desk")
    run_id = await office.asked_by(office.anna)
    async with office.world.app_session(office.world.tenant) as db:
        run = await db.get_one(m.AgentRun, run_id)
        run.context = {**run.context, "data_areas": [entry], "data_areas_read_by": sorted(hers)}
    reflection = (await _reflects(office, run_id, monkeypatch))[0]
    assert ("ring the front desk" in reflection) is (read == "herself")


async def test_a_note_from_a_personal_login_reaches_only_that_members_learning(
    office: Office, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = await office.left(office.own(office.anna))
    await office.note(source, "When an invoice is overdue, list the discount first")
    for who, shown in ((office.ben, False), (office.cleo, False), (office.anna, True)):
        calls = await _reflects(office, await office.asked_by(who), monkeypatch)
        assert ("discount" in "".join(calls[1:])) is shown
    calls = await _reflects(office, await office.scheduled(), monkeypatch)
    assert "discount" not in "".join(calls)


async def test_a_lesson_is_compared_with_what_its_asker_could_recall(
    office: Office, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = await office.left(office.accounting)
    for i in range(6):
        await office.note(source, f"When an Acme invoice is overdue, list net sums {i}")
    await office.note(await office.left(), "An Acme invoice overdue means ring the front desk")
    _, compared = await _reflects(office, await office.asked_by(office.ben), monkeypatch)
    assert "ring the front desk" in compared and "list net sums" not in compared
    calls = await _reflects(office, await office.asked_by(office.anna), monkeypatch)
    # The new lesson, and the same one as the note that Ben's run left, which comes first. The
    # six are equally close to it: which of them get the places left is open.
    assert calls[1].count(LESSON) == 2
    assert calls[1].count("list net sums") == RECONCILE_LIMIT - 1


@pytest.mark.parametrize(
    ("kind", "detail", "by", "marked"),
    [
        ("feedback_down", "The sums first, please", "ben", True),
        ("approval_rejected", "The sums first, please", "ben", True),
        ("feedback_down", None, "ben", False),
        # The words of whoever asked, which the run has of them, and of somebody else who
        # may write into the chat.
        ("chat_correction", "The sums first, please", "anna", False),
        ("chat_correction", "The sums first, please", "ben", True),
        ("run_failed", "McpToolError('No')", None, False),
    ],
)
async def test_a_lesson_of_a_colleagues_words_says_so(
    office: Office,
    monkeypatch: pytest.MonkeyPatch,
    kind: Any,
    detail: str | None,
    by: str | None,
    marked: bool,
) -> None:
    run_id, w = await office.asked_by(office.anna), office.world
    model = FakeComplete(answer(json.dumps({"lesson": LESSON, "reason": "Sums came late."})))
    monkeypatch.setattr("oc8.learning.calls.complete_with_fallback", model)
    async with w.app_session(w.tenant) as db:
        run = await db.get_one(m.AgentRun, run_id)
        run.state = "done"
        actor = getattr(office, by) if by else None
        await write_signal(db, run, kind=kind, verdict="bad", detail=detail, actor_member_id=actor)
    async with w.app_session(w.tenant) as db:
        written = await reflect_on_run(db, run_id=run_id)
        assert written is not None
        record = await db.get_one(m.MemoryRecord, written)
        assert (COLLEAGUES in entries_of(record.record_metadata)) is marked


async def test_a_lesson_put_in_other_words_still_says_so(
    office: Office, monkeypatch: pytest.MonkeyPatch
) -> None:
    """And one that a colleague's words replace says so from then on."""
    source = await office.left()
    note = await office.note(source, "List net sums on overdue invoices.")
    w = office.world
    await w.change(m.MemoryRecord, note, origin="learned")
    run_id = await office.asked_by(office.anna)
    model = FakeComplete(
        answer(json.dumps({"lesson": LESSON, "reason": "Sums came late."})),
        answer('{"decision": "update", "note": 1}'),
    )
    monkeypatch.setattr("oc8.learning.calls.complete_with_fallback", model)
    async with w.app_session(w.tenant) as db:
        run = await db.get_one(m.AgentRun, run_id)
        run.state = "done"
        await write_signal(
            db, run, kind="feedback_down", verdict="bad", detail="No", actor_member_id=office.ben
        )
    async with w.app_session(w.tenant) as db:
        written = await reflect_on_run(db, run_id=run_id)
        assert written is not None
        record = await db.get_one(m.MemoryRecord, written)
        assert (record.record_metadata or {}).get("previous_record_id") == str(note)
        assert COLLEAGUES in entries_of(record.record_metadata)


HIDDEN = [
    pytest.param("ben", "accounting", id="a-reader-without-the-area"),
    pytest.param("anna", "of cleo", id="a-personal-login"),
    pytest.param(None, "of cleo", id="an-automatic-run"),
]


async def _hidden_note(office: Office, holds: str, text: str, **fields: Any) -> None:
    entry = office.accounting if holds == "accounting" else office.own(office.cleo)
    note_id = await office.note(await office.left(entry), text)
    await office.world.change(m.MemoryRecord, note_id, **fields)


async def _drawn(
    office: Office, who: str | None, lesson: str, monkeypatch: pytest.MonkeyPatch
) -> tuple[list[m.MemoryRecord], str]:
    """The lessons a run gone wrong leaves, and all its models were sent."""
    run_id = await (office.scheduled() if who is None else office.asked_by(getattr(office, who)))
    model = FakeComplete(
        answer(json.dumps({"lesson": lesson, "reason": "Sums came late."})),
        answer('{"decision": "add", "note": null}'),
    )
    monkeypatch.setattr("oc8.learning.calls.complete_with_fallback", model)
    w = office.world
    async with w.app_session(w.tenant) as db:
        run = await db.get_one(m.AgentRun, run_id)
        run.state = "done"
        run.context = {**run.context, "task": "Acme invoice overdue", "output": "All fine"}
        await write_signal(
            db, run, kind="approval_rejected", verdict="bad", detail="No", actor_member_id=None
        )
    async with w.app_session(w.tenant) as db:
        await reflect_on_run(db, run_id=run_id)
    async with w.app_session(w.tenant) as db:
        left = select(m.MemoryRecord).where(m.MemoryRecord.source_run_id == run_id)
        records = list(await db.scalars(left))
    return records, str([msg.content for call in model.calls for msg in call["messages"]])


@pytest.mark.parametrize(("who", "holds"), HIDDEN)
async def test_a_lesson_a_hidden_note_already_holds_is_not_added_again(
    office: Office, monkeypatch: pytest.MonkeyPatch, who: str | None, holds: str
) -> None:
    await _hidden_note(office, holds, f"  {LESSON.upper()} ")
    records, sent = await _drawn(office, who, LESSON, monkeypatch)
    assert records == []
    assert LESSON.upper() not in sent


@pytest.mark.parametrize("status", ["rejected", "pending"])
async def test_a_hidden_proposal_is_not_made_again(
    office: Office, monkeypatch: pytest.MonkeyPatch, status: str
) -> None:
    lesson = "Get approval before you send a first reminder."
    await _hidden_note(office, "accounting", lesson, status=status, origin="learned")
    records, sent = await _drawn(office, "ben", lesson, monkeypatch)
    assert records == []
    # A different one is, as if there were nothing.
    other = "Get approval before you send a second reminder."
    [record], sent = await _drawn(office, "ben", other, monkeypatch)
    assert (record.status, record.content) == ("pending", other)
    assert lesson not in sent


async def test_an_exact_duplicate_among_many_hidden_notes_is_found(
    office: Office, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _hidden_note(office, "accounting", LESSON)
    for i in range(8):
        await _hidden_note(office, "accounting", f"{LESSON} {i}")
    records, _ = await _drawn(office, "ben", LESSON, monkeypatch)
    assert records == []

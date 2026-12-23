"""What the learning models are shown of an agent's notes."""

from __future__ import annotations

import json
import uuid
from typing import Any

import pytest

from oc8 import models as m
from oc8.learning.outcomes import write_signal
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
    assert "ring the front desk" in compared and "net sums 1" not in compared
    calls = await _reflects(office, await office.asked_by(office.anna), monkeypatch)
    assert "net sums 1" in calls[1]

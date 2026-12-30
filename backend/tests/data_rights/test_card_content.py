"""Whose words an approval card's are (R97): of whoever may read the work that
raised it, and of whoever may decide it while it waits."""

from __future__ import annotations

import uuid
from typing import Any

import pytest
from sqlalchemy import event

from oc8 import models as m
from oc8.api.v1._serializers import approval_to_dto, resolve_approval_names
from oc8.approvals.content import (
    hidden_cards,
    in_part_for_one_alone,
    mark_behind,
    read_data,
    withheld_from,
)
from oc8.world.own import OWN_MARK
from tests.data_rights.test_touched import SECRET, Office, office

__all__ = ["office"]

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("shipped_capas", "redis_url")]


async def _card(o: Office, **fields: Any) -> uuid.UUID:
    async with o.world.app_session(o.world.tenant) as db:
        card = m.ApprovalRequest(
            tenant_id=o.world.tenant,
            agent_id=o.agent.id,
            **{
                "department_id": o.team,
                "title": SECRET,
                "action_type": "decision",
                "status": "pending",
                **fields,
            },
        )
        db.add(card)
        await db.flush()
        return card.id


async def _of(o: Office, run_id: uuid.UUID, **fields: Any) -> uuid.UUID:
    return await _card(o, payload={"run_id": str(run_id)}, **fields)


async def _hidden(o: Office, who: uuid.UUID, *cards: uuid.UUID) -> set[uuid.UUID]:
    reader = await o.world.actor(who)
    async with o.world.app_session(o.world.tenant) as db:
        rows = [await db.get_one(m.ApprovalRequest, card) for card in cards]
        return set(await hidden_cards(db, rows, reader=reader))


async def _decides(o: Office, who: uuid.UUID) -> uuid.UUID:
    """A team whose cards `who` decides, with no release of its own."""
    team = await o.world.team("Support")
    async with o.world.app_session(o.world.tenant) as db:
        db.add(
            m.OrgMemberDepartment(
                tenant_id=o.world.tenant,
                member_id=who,
                department_id=team,
                seat_role="dept_approver",
            )
        )
    return team


async def test_a_card_is_read_like_the_run_that_raised_it(office: Office) -> None:
    card = await _of(office, await office.left(office.accounting))
    assert await _hidden(office, office.ben, card) == {card}
    assert await _hidden(office, office.anna, card) == set()
    async with office.world.app_session(office.world.tenant) as db:
        # Somebody who is no member of the organisation.
        row = await db.get_one(m.ApprovalRequest, card)
        assert await hidden_cards(db, [row], reader=None) == {card}


async def test_whoever_decides_a_card_reads_it_while_it_waits(office: Office) -> None:
    team = await _decides(office, office.ben)
    run = await office.left(office.accounting)
    fields = {"department_id": team}
    waits = await _of(office, run, **fields)
    done = [await _of(office, run, status=s, **fields) for s in ("approved", "rejected", "expired")]
    assert await _hidden(office, office.ben, waits, *done) == set(done)
    # For a model it was never his, waiting or not (R98).
    async with office.world.app_session(office.world.tenant) as db:
        row = await db.get_one(m.ApprovalRequest, waits)
        assert await withheld_from(db, [row], member_id=office.ben) == {waits}


async def test_a_card_nothing_was_read_for_stays_as_it_was(office: Office) -> None:
    """A budget's, one of a run that read nothing, and one that names no run."""
    cards = [
        await _card(office, action_type="budget_incident", status="approved"),
        await _of(office, await office.left()),
        await _card(office, payload={"run_id": "not an id"}),
    ]
    assert await _hidden(office, office.ben, *cards) == set()


async def test_a_card_that_names_no_run_is_one_of_its_task(office: Office) -> None:
    run_id = await office.left(office.accounting)
    async with office.world.app_session(office.world.tenant) as db:
        task_id = (await db.get_one(m.AgentRun, run_id)).task_id
        if task_id is None:
            task = m.Task(
                tenant_id=office.world.tenant, title="t", assigned_agent_id=office.agent.id
            )
            db.add(task)
            await db.flush()
            task_id = (await db.get_one(m.AgentRun, run_id)).task_id = task.id
    card = await _card(office, task_id=task_id, payload={})
    assert await _hidden(office, office.ben, card) == {card}
    async with office.world.app_session(office.world.tenant) as db:
        row = await db.get_one(m.ApprovalRequest, card)
        assert (await mark_behind(db, [row])).entries == {office.accounting}


async def test_the_card_of_a_flow_that_is_gone_is_for_nobody(office: Office) -> None:
    """Nobody can tell any more what its stages read."""
    gone = await _card(
        office, action_type="flow_approval", payload={"flow_run_id": str(uuid.uuid4())}
    )
    assert await _hidden(office, office.anna, gone) == {gone}


async def test_the_card_of_a_run_that_is_gone_is_for_whoever_decides_it(office: Office) -> None:
    """R100. One that never named a run, or no such thing as a run, stays."""
    gone = await _of(office, uuid.uuid4())
    never = await _card(office, payload={"run_id": "import"})
    assert await _hidden(office, office.anna, gone, never) == {gone}
    team = await _decides(office, office.ben)
    waits = await _of(office, uuid.uuid4(), department_id=team)
    done = await _of(office, uuid.uuid4(), department_id=team, status="approved")
    assert await _hidden(office, office.ben, waits, done) == {done}
    async with office.world.app_session(office.world.tenant) as db:
        assert await read_data(db, await db.get_one(m.ApprovalRequest, gone))
        assert not await read_data(db, await db.get_one(m.ApprovalRequest, never))


async def _says(o: Office, run_id: uuid.UUID, **fields: Any) -> uuid.UUID:
    """A card that says a run's words and names none for a decision to go on with."""
    kind = {"action_type": "memory_write", "payload": {"said_by_run": str(run_id)}}
    return await _card(o, **{**kind, **fields})


async def test_a_note_is_read_like_the_run_whose_words_it_says(office: Office) -> None:
    """By a colleague who decides it but may not read what the run read."""
    team = await _decides(office, office.ben)
    run = await office.left(office.accounting)
    waits = await _says(office, run, department_id=team)
    done = await _says(office, run, department_id=team, status="approved")
    assert await _hidden(office, office.ben, waits, done) == {done}
    assert await _hidden(office, office.anna, done) == set()
    reader = await office.world.actor(office.ben)
    async with office.world.app_session(office.world.tenant) as db:
        rows = [await db.get_one(m.ApprovalRequest, card) for card in (waits, done)]
        assert await withheld_from(db, rows, member_id=office.ben) == {waits, done}
        assert await read_data(db, rows[0])
        assert (await mark_behind(db, rows)).entries == {office.accounting}
        told = approval_to_dto(rows[1], await resolve_approval_names(db, rows, reader=reader))
    assert told.content_hidden and SECRET not in told.model_dump_json()


async def test_a_note_with_somebodys_own_is_for_nobody_else_to_decide(office: Office) -> None:
    team = await _decides(office, office.ben)
    run = await office.left(OWN_MARK(office.anna))
    waits = await _says(office, run, department_id=team)
    assert await _hidden(office, office.ben, waits) == {waits}
    async with office.world.app_session(office.world.tenant) as db:
        row = await db.get_one(m.ApprovalRequest, waits)
        assert await in_part_for_one_alone(db, [row]) == {waits}


async def test_a_note_of_a_run_that_is_gone_is_closed_and_not_its_tasks(office: Office) -> None:
    run_id = await office.left()
    async with office.world.app_session(office.world.tenant) as db:
        task_id = (await db.get_one(m.AgentRun, run_id)).task_id
    gone = await _says(office, uuid.uuid4(), task_id=task_id)
    assert await _hidden(office, office.anna, gone) == {gone}
    async with office.world.app_session(office.world.tenant) as db:
        assert await read_data(db, await db.get_one(m.ApprovalRequest, gone))


async def test_a_withheld_card_says_only_that_it_is_there(office: Office) -> None:
    run = await office.left(office.accounting)
    payload = {
        "run_id": str(run),
        "time": "now",
        "options": [{"key": "a", "label": SECRET}],
        "recommendation": SECRET,
        "tool": SECRET,
        "arguments": {"x": SECRET},
        "edited_arguments": {"x": SECRET},
        "i18n": {"de": {"title": SECRET, "detail": SECRET}},
        "scope": SECRET,
        "file_target": SECRET,
        "files": [{"resolved": True, "file_id": str(uuid.uuid4()), "name": SECRET}],
        "direct_access": {"decider": "department", "request": SECRET, "label": SECRET},
    }
    card = await _card(
        office,
        payload=payload,
        status="approved",
        detail=SECRET,
        amount_text=SECRET,
        reason=SECRET,
        reason_context={"field": SECRET},
        decision_option=SECRET,
        record_url=f"https://x.example/{SECRET}",
        result_url=f"https://x.example/{SECRET}",
        related_links=[{"label": SECRET, "url": "https://x.example"}],
        decided_by=office.anna,
    )
    reader = await office.world.actor(office.ben)
    async with office.world.app_session(office.world.tenant) as db:
        row = await db.get_one(m.ApprovalRequest, card)
        dto = approval_to_dto(row, await resolve_approval_names(db, [row], reader=reader))
    assert SECRET not in dto.model_dump_json()
    assert dto.content_hidden and dto.status == "approved" and dto.action_type == "decision"
    assert dto.agent_name == "Nora" and dto.department_name and dto.decided_by_name
    assert dto.created_at and dto.run_id == str(run)
    assert not dto.always_allow_offered


async def test_a_long_page_asks_no_more_than_a_short_one(office: Office) -> None:
    decided = await _decides(office, office.ben)
    cards = [
        await _of(office, await office.left(office.accounting), department_id=team)
        for _ in range(4)
        for team in (office.team, decided)
    ]
    reader = await office.world.actor(office.ben)

    async def asked(ids: list[uuid.UUID]) -> int:
        statements: list[str] = []
        async with office.world.app_session(office.world.tenant) as db:
            rows = [await db.get_one(m.ApprovalRequest, card) for card in ids]
            connection = (await db.connection()).sync_connection
            assert connection is not None
            event.listen(
                connection, "before_cursor_execute", lambda *a: statements.append(str(a[2]))
            )
            assert len(await hidden_cards(db, rows, reader=reader)) == len(ids) / 2
        return len(statements)

    assert await asked(cards) == await asked(cards[:2])

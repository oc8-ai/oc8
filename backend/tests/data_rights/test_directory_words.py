"""What the directory told a run may be used by any work of the organisation, and never by
work for somebody outside, whichever way it is kept. Inside it hides nothing."""

from __future__ import annotations

import uuid
from typing import Any, Final

import pytest
from alembic.operations import Operations
from alembic.runtime.migration import MigrationContext
from sqlalchemy import create_engine, select

from oc8 import models as m
from oc8.agent.control_tools import SEARCH_MEMORY
from oc8.approvals.content import read_data
from oc8.backup.oscar import not_oscars
from oc8.data_rights.asker import AUTOMATIC, OUTSIDE, UNIDENTIFIED
from oc8.data_rights.results import content_audience, flow_hidden, hidden_among
from oc8.data_rights.touched import (
    FLOW_AREAS_KEY,
    PRIVATE_WORDS,
    hand_up,
    inherit_from_files,
    runs_mark,
)
from oc8.db.lists import one_of
from oc8.directory.read import DIRECTORY_SETTING
from oc8.world.own import OWN_MARK
from oc8.world.sight import world_sight
from tests.data_rights.rights import in_days
from tests.data_rights.test_outsiders import Desk, _queue, _reads, _reflects, desk
from tests.data_rights.test_touched import _embedder, person
from tests.directory.rows import Firm
from tests.migrations.test_migration_0201_told_by_the_map import _module

__all__ = ["_embedder", "_queue", "desk"]

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("shipped_capas", "redis_url", "_queue")]

#: `touched.COLLEAGUES`, spelled out: runs and notes keep it.
MARK: Final = "oc8/directory:people"
TOLD: Final = "Eva Klein is head of buying"


@pytest.fixture
async def looked_up(desk: Desk) -> uuid.UUID:
    """A run of Nora's in a chat of Anna's, who was told of Eva."""
    await desk.staffed()
    tenant = desk.world.tenant
    desk.ben = await desk.world.person("ben@acme.test", desk.team)
    async with desk.world.app_session(tenant) as db:
        org = await db.get(m.Organization, tenant)
        if org is None:
            org = m.Organization(id=tenant, slug=tenant.hex, name="Acme", settings={})
            db.add(org)
        org.settings = {**org.settings, DIRECTORY_SETTING: True}
    firm = Firm(desk.world.app_session, tenant)
    await firm.entry("Eva Klein", department="Buying", job_title="Head of buying")
    run_id = await desk.asked_by(desk.anna)
    assert "Eva Klein" in await desk.tool(run_id, "colleague_find", text="eva")
    return run_id


async def _held(desk: Desk, run_id: uuid.UUID) -> frozenset[str]:
    return (await desk.mark_of(run_id)).entries - {PRIVATE_WORDS}


async def _remembers(desk: Desk, run_id: uuid.UUID) -> bool:
    return TOLD in await desk.tool(run_id, SEARCH_MEMORY.name, query=TOLD)


async def _outside(desk: Desk) -> list[uuid.UUID]:
    """A customer on a messenger, somebody on a public chat of a webhook, and an event
    nobody can tell the cause of."""
    return [
        await desk.customer(),
        await desk.called(),
        await desk.called(UNIDENTIFIED, "event"),
    ]


# ------------------------------------------------------------------------- not outside


async def test_a_note_of_it_is_recalled_for_nobody_outside(
    desk: Desk,
    looked_up: uuid.UUID,
) -> None:
    note = await desk.note(looked_up, TOLD)
    for run_id in await _outside(desk):
        assert not await _remembers(desk, run_id)
    assert TOLD not in await desk.recalled(OUTSIDE, TOLD)
    assert await desk.held_by(note) == {MARK}
    # Another member, and work of the organisation nobody asked for.
    for run_id in (await desk.asked_by(desk.ben), await desk.scheduled()):
        assert await _remembers(desk, run_id)
        assert await _held(desk, run_id) == {MARK}
        # What such a run makes of it is no different.
        assert await desk.held_by(await desk.note(run_id, f"{TOLD}, he said")) == {MARK}
    assert TOLD in await desk.recalled(AUTOMATIC, TOLD)
    assert TOLD not in await desk.recalled(OUTSIDE, TOLD)


async def test_nor_by_an_agent_in_review(
    desk: Desk,
    looked_up: uuid.UUID,
) -> None:
    """It works as before its data was released, and there was no directory then."""
    await desk.note(looked_up, TOLD)
    await desk.file(looked_up, f"{looked_up}.txt")
    await desk.world.change(m.Agent, desk.agent.id, data_rights_review_until=in_days(7))
    for run_id in await _outside(desk):
        assert not await _remembers(desk, run_id)
        assert await _reads(desk, run_id, [looked_up]) == set()
    assert await _remembers(desk, await desk.asked_by(desk.ben))


@pytest.mark.parametrize("in_review", [False, True])
async def test_nor_is_a_file_of_the_same_request(
    desk: Desk, looked_up: uuid.UUID, in_review: bool
) -> None:
    """Somebody helped with it who knew more, for whatever reason."""
    if in_review:
        await desk.world.change(m.Agent, desk.agent.id, data_rights_review_until=in_days(7))
    mine = desk.run_id = await desk.called()
    helped = [await desk.delegated(await desk.new_agent(desk.team)) for _ in range(2)]
    for run_id in helped:
        await desk.file(run_id, f"{run_id}.txt")
    async with desk.world.app_session(desk.world.tenant) as db:
        run = await db.get_one(m.AgentRun, helped[0])
        run.context = {**run.context, "data_areas": sorted({*run.context["data_areas"], MARK})}
    assert await _reads(desk, mine, helped) == {helped[1]}


async def test_nor_is_a_file_or_a_lesson_of_such_a_run(
    desk: Desk,
    looked_up: uuid.UUID,
) -> None:
    await desk.file(looked_up, f"{looked_up}.txt")
    [customer, stranger, _] = await _outside(desk)
    assert await _reads(desk, stranger, [looked_up]) == set()
    reader = await desk.asked_by(desk.ben)
    async with desk.world.app_session(desk.world.tenant) as db:
        file = await db.scalar(select(m.FileAttachment.id))
        await inherit_from_files(db, await db.get_one(m.AgentRun, reader), [file])
    assert await _held(desk, reader) == {MARK}
    _, lesson = await _reflects(desk, looked_up, TOLD, reason=None)
    assert await desk.held_by(lesson.id) == {MARK}
    assert not await _remembers(desk, customer)


async def test_it_goes_with_the_work_that_is_handed_on(
    desk: Desk,
    looked_up: uuid.UUID,
) -> None:
    desk.run_id = looked_up
    tom = await desk.new_agent(desk.team)
    handed_on = await desk.delegated(tom)
    assert await _held(desk, handed_on) == {MARK}
    # And back with the answer, where it was the other agent that looked.
    desk.run_id = lead = await desk.asked_by(desk.anna)
    sub = await desk.delegated(tom)
    async with desk.world.app_session(desk.world.tenant) as db:
        run = await db.get_one(m.AgentRun, sub)
        run.context = {**run.context, "data_areas": [MARK]}
        await hand_up(db, run)
    assert await _held(desk, lead) == {MARK}


async def test_a_later_turn_of_the_chat_holds_it(
    desk: Desk,
    looked_up: uuid.UUID,
) -> None:
    """It is told the earlier answers, or a summary of them."""
    from oc8.runtime.intake import enqueue_run

    tenant = desk.world.tenant
    async with desk.world.app_session(tenant) as db:
        context = dict((await db.get_one(m.AgentRun, looked_up)).context)
        chat = uuid.UUID(context["chat_session_id"])
        db.add(
            m.ChatMessage(
                tenant_id=tenant, session_id=chat, role="assistant", content=TOLD, run_id=looked_up
            )
        )
        await db.flush()
        turn, _ = await enqueue_run(
            db, tenant_id=tenant, agent_id=desk.agent.id, context=context, source="chat"
        )
    assert await _held(desk, turn.id) == {MARK}


# ------------------------------------------------------------------- hides nothing inside


async def test_inside_everybody_sees_what_they_saw(
    desk: Desk,
    looked_up: uuid.UUID,
) -> None:
    assert await _held(desk, looked_up) == {MARK}
    async with desk.world.app_session(desk.world.tenant) as db:
        for reader in (desk.anna, desk.ben, None):
            assert not await hidden_among(db, [looked_up], member_id=reader)
        assert await content_audience(db, looked_up) is None
        card = m.ApprovalRequest(
            tenant_id=desk.world.tenant,
            agent_id=desk.agent.id,
            action_type="decision",
            title=TOLD,
            status="pending",
            payload={"run_id": str(looked_up)},
        )
        db.add(card)
        await db.flush()
        assert not await read_data(db, card)
        # The map shows its events and notes to who may see all that their run held.
        for asker in (person(desk.ben), AUTOMATIC, OUTSIDE):
            sight = await world_sight(db, asker=asker, agent=desk.agent, own_login=False)
            assert (MARK in sight.marks) is (asker is not OUTSIDE)


async def test_nor_does_it_hide_what_an_agent_in_review_read(
    desk: Desk,
    looked_up: uuid.UUID,
) -> None:
    """Of a flow both had a part in: the agent that only looked somebody up is no reader."""
    tom = await desk.new_agent(desk.team)
    await desk.world.change(m.Agent, tom.id, data_rights_review_until=in_days(7))
    read = await desk.new_run(
        source="cron", context={"data_areas": [f"{desk.system}:all"]}, agent=tom
    )
    async with desk.world.app_session(desk.world.tenant) as db:
        mark = await runs_mark(db, [read, looked_up])
        assert mark.agents == {tom.id} and MARK in mark.entries
        flow = m.FlowRun(
            tenant_id=desk.world.tenant,
            flow_version_id=uuid.uuid4(),
            status="running",
            context={FLOW_AREAS_KEY: mark.stored()},
        )
        db.add(flow)
        await db.flush()
        assert not await flow_hidden(db, flow, member_id=desk.ben)


async def test_the_backup_keeps_such_work(
    desk: Desk,
    looked_up: uuid.UUID,
) -> None:
    """Unlike what is a member's own (`backup.oscar`)."""
    tenant = desk.world.tenant
    own = await desk.left(MARK, OWN_MARK(desk.anna), by=desk.anna)
    async with desk.world.app_session(tenant) as db:
        runs = select(m.AgentRun.id).where(one_of(m.AgentRun.id, [looked_up, own]))
        kept = await db.scalars(runs.where(*not_oscars("agent_run", tenant)))
        assert set(kept) == {looked_up}


async def test_that_nobody_was_found_marks_nothing(
    desk: Desk,
    looked_up: uuid.UUID,
) -> None:
    run_id = await desk.asked_by(desk.anna)
    answer = await desk.tool(run_id, "colleague_find", text="nobody of that name")
    assert "Eva" not in answer and await _held(desk, run_id) == frozenset()
    await desk.note(run_id, "Lunch is at noon")
    assert "Lunch" in await desk.recalled(OUTSIDE, "Lunch is at noon")


# ------------------------------------------------------------------ nobody is its reader


async def _told(desk: Desk, pg_url: str, how: str, named: bool) -> uuid.UUID:
    """A run of Nora's that says it was told of colleagues, `named`: and that she read it."""
    if how == "backfilled":
        run_id = await desk.left()
        engine = create_engine(pg_url, isolation_level="AUTOCOMMIT")
        with engine.connect() as conn, Operations.context(MigrationContext.configure(conn)):
            seen = "coalesce(data_mark, context)"
            assert _module()._add_entry("agent_run", "context", [run_id], seen=seen) == []
        engine.dispose()
    else:
        run_id = await desk.left(MARK)
    async with desk.world.app_session(desk.world.tenant) as db:
        run = await db.get_one(m.AgentRun, run_id)
        assert run.context["data_areas"] == [MARK] and "data_areas_read_by" not in run.context
        if named:
            run.context = {**run.context, "data_areas_read_by": [f"{run.agent_id} {MARK}"]}
    return run_id


@pytest.mark.parametrize("named", [False, True])
@pytest.mark.parametrize("how", ["a note", "a lesson", "delegated", "a file", "backfilled"])
async def test_without_a_reader_it_is_told_to_no_more_people(
    desk: Desk, looked_up: uuid.UUID, pg_url: str, how: str, named: bool
) -> None:
    """The same with one (`touched.READ_BY_KEY`), whom the code never names."""
    run_id = await _told(desk, pg_url, how, named)
    if how == "delegated":
        desk.run_id = run_id
        run_id = await desk.delegated(await desk.new_agent(desk.team))
    elif how == "a file":
        await desk.file(run_id, f"{run_id}.txt")
        for by in await _outside(desk):
            assert await _reads(desk, by, [run_id]) == set()
        reader = await desk.asked_by(desk.ben)
        assert await _reads(desk, reader, [run_id]) == {run_id}
        run_id = reader
    assert await _held(desk, run_id) == {MARK}
    if how == "a lesson":
        kept = (await _reflects(desk, run_id, TOLD, reason=None))[1].id
    else:
        kept = await desk.note(run_id, TOLD)
    assert await desk.held_by(kept) == {MARK}
    askers: dict[str, Any] = {
        "outside": OUTSIDE,
        "nobody can tell": UNIDENTIFIED,
        "Ben": person(desk.ben),
        "the clock": AUTOMATIC,
    }
    told = {who for who, asker in askers.items() if TOLD in await desk.recalled(asker, TOLD)}
    assert told == {"Ben", "the clock"}
    async with desk.world.app_session(desk.world.tenant) as db:
        assert not await hidden_among(db, [run_id], member_id=desk.ben)

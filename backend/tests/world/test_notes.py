"""Notes at a thing: who may write one, who reads it, and what stays of it. A note is
seen by whoever sees its record and what the run that wrote it had read."""

from __future__ import annotations

import asyncio
import datetime as dt
import json
import uuid
from typing import Any

import pytest
from sqlalchemy import delete, func, select
from sqlalchemy.exc import IntegrityError

from oc8 import models as m
from oc8.agent.harness.stages.b_risk_tier import classify_tier
from oc8.agent.rehearsal import decide
from oc8.agents.retire import delete_or_archive_agent
from oc8.backup.archive import export_archive
from oc8.chat.modes import MODES, mode_refusal
from oc8.data_rights.asker import AUTOMATIC, OUTSIDE
from oc8.data_rights.touched import (
    AREAS_KEY,
    COLLEAGUES,
    OUTSIDE_WORDS,
    RESTRICTED_KNOWLEDGE,
    SAYS_KNOWLEDGE_KEY,
    entries_of,
    inherit_areas,
)
from oc8.guardrails import setup_audit
from oc8.world import notes, read
from oc8.world.retention import KEPT_FOR, prune
from tests.backup.test_oscar_chats_stay_out import _read
from tests.backup.test_restore_service import _kek  # noqa: F401
from tests.data_rights.rights import ALL_ODOO
from tests.world.chart import Chart, ago
from tests.world.test_asking import _of
from tests.world.test_page_api import ANNA
from tests.world.test_read import _call
from tests.world.test_sight import _agent
from tests.world.test_tools import (
    ORDER,
    Through,
    _in_process,
    _inside,
    _offers,
    _run_of,
    through,  # noqa: F401
)

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("redis_url")]

BEN = "ben@acme.test"


async def _asked(chart: Chart, method: str, path: str, who: str, **more: Any) -> Any:
    """By a plain member: nothing here is an administrator's."""
    return await _call(chart, method, path, who, "member", **more)


async def _get(chart: Chart, path: str, who: str = ANNA) -> dict[str, Any]:
    got = await _asked(chart, "GET", path, who)
    assert got.status_code == 200, got.text
    answer: dict[str, Any] = got.json()
    return answer


async def _write(
    chart: Chart, ref: uuid.UUID, words: str = "Call after five", who: str = ANNA
) -> Any:
    return await _asked(chart, "POST", f"/things/{ref}/notes", who, json={"text": words})


async def _notes(chart: Chart, ref: uuid.UUID, who: str = ANNA) -> list[dict[str, Any]]:
    found: list[dict[str, Any]] = (await _get(chart, f"/things/{ref}", who))["notes"]
    return found


async def _stored(chart: Chart) -> list[m.WorldNote]:
    async with chart.acme.app_session(chart.acme.tenant) as db:
        return list(await db.scalars(select(m.WorldNote).order_by(m.WorldNote.id)))


async def _noted(
    chart: Chart,
    ref: uuid.UUID,
    words: str = "They pay late",
    *,
    agent: m.Agent | None = None,
    read: Any = (),
    **who: Any,
) -> tuple[str, m.Agent, uuid.UUID]:
    """What the tool says to an agent that notes this."""
    agent = agent or await _agent(chart, *ALL_ODOO)
    who = who or _of(AUTOMATIC)
    run_id = await _run_of(chart, agent, **who)
    if read:
        async with chart.acme.app_session(chart.acme.tenant) as db:
            run = await db.get_one(m.AgentRun, run_id)
            run.context = {**run.context, AREAS_KEY: sorted(read)}
    said = await _in_process(chart, run_id, agent, "world_note", {"ref": str(ref), "text": words})
    return said, agent, run_id


# ---------------------------------------------------------------------- what people do


async def test_a_person_notes_something_and_takes_it_back(chart: Chart) -> None:
    firm = await chart.ref("Solar21")
    await chart.person("anna", "contacts")
    await chart.person("ben", "contacts")
    made = await _write(chart, firm, "  Call after five\nnot before  ")
    assert made.status_code == 201, made.text
    note = made.json()
    assert note.pop("id") and note.pop("at")
    assert note == {
        "refId": str(firm),
        "text": "Call after five\nnot before",
        "person": ANNA,
        "agent": None,
        "byAgent": False,
        "mine": True,
        "sharedFrom": None,
        "mayDelete": True,
    }
    [his] = await _notes(chart, firm, BEN)
    assert (his["text"], his["mine"], his["mayDelete"]) == (note["text"], False, False)
    refused = await _asked(chart, "DELETE", f"/notes/{his['id']}", BEN)
    assert refused.status_code == 403 and refused.json()["detail"] == {"code": "not_yours"}
    gone = await _asked(chart, "DELETE", f"/notes/{his['id']}", ANNA)
    assert gone.status_code == 204 and await _notes(chart, firm) == []


async def test_the_name_of_a_colleague_is_shown_until_they_leave(chart: Chart) -> None:
    firm = await chart.ref("Solar21")
    anna = await chart.person("anna", "contacts")
    await chart.person("ben", "contacts")
    await chart.acme.change(m.OrgMember, anna, display_name="Anna Alt")
    await _write(chart, firm)
    assert [one["person"] for one in await _notes(chart, firm, BEN)] == ["Anna Alt"]
    await chart.acme.change(m.OrgMember, anna, deleted_at=dt.datetime.now(dt.UTC))
    [note] = await _notes(chart, firm, BEN)
    assert (note["person"], note["byAgent"], note["text"]) == (None, False, "Call after five")
    async with chart.acme.app_session(chart.acme.tenant) as db:
        await db.execute(delete(m.OrgMember).where(m.OrgMember.id == anna))
    [note] = await _notes(chart, firm, BEN)
    assert (note["person"], note["byAgent"], note["mine"]) == (None, False, False)


async def test_whoever_may_correct_the_map_may_remove_a_note(chart: Chart) -> None:
    firm = await chart.ref("Solar21")
    await chart.person("anna", "contacts")
    ben = await chart.person("ben", "contacts")
    await _write(chart, firm)
    async with chart.acme.app_session(chart.acme.tenant) as db:
        seat = await db.scalar(
            select(m.OrgMemberDepartment).where(m.OrgMemberDepartment.member_id == ben)
        )
        assert seat is not None
        seat.seat_role = "dept_approver"
    [note] = await _notes(chart, firm, BEN)
    assert (note["mine"], note["mayDelete"]) == (False, True)
    assert (await _asked(chart, "DELETE", f"/notes/{note['id']}", BEN)).status_code == 204
    assert not await _stored(chart)


async def test_hidden_and_unknown_are_the_same_to_whoever_writes_or_removes(chart: Chart) -> None:
    firm, order = await chart.ref("Solar21"), await chart.ref("S1", "sale.order")
    await chart.person("anna", *ALL_ODOO)
    await chart.person("ben", "contacts")
    hidden = (await _write(chart, order, "They pay late")).json()["id"]
    marked = await _noted(chart, firm, read=[chart.entry("accounting")])
    assert "Noted" in marked[0]
    theirs = next(str(one.id) for one in await _stored(chart) if one.by_agent)
    answers = [await _write(chart, one, who=BEN) for one in (order, uuid.uuid4())]
    answers += [
        await _asked(chart, "DELETE", f"/notes/{one}", BEN)
        for one in (hidden, theirs, uuid.uuid4())
    ]
    assert {(one.status_code, one.text) for one in answers} == {
        (404, '{"detail":{"code":"nothing_to_see"}}')
    }
    assert len(await _stored(chart)) == 2


@pytest.mark.parametrize("words", ["", "  \n ", "x" * 1001, "a\0b"])
async def test_a_note_has_words_and_not_too_many(chart: Chart, words: str) -> None:
    firm = await chart.ref("Solar21")
    await chart.person("anna", "contacts")
    assert (await _write(chart, firm, words)).status_code == 422
    assert (await _write(chart, firm, "x" * 1000)).status_code == 201


async def test_a_note_keeps_no_password(chart: Chart) -> None:
    """Every later agent would read it."""
    firm = await chart.ref("Solar21")
    await chart.person("anna", "contacts")
    secret = "password=Hunter2-Hunter2"
    assert (await _write(chart, firm, secret)).status_code == 422
    said, *_ = await _noted(chart, firm, secret)
    assert said.startswith("ERROR") and "Hunter2" not in said
    assert not await _stored(chart)


async def test_a_person_has_so_many_notes_a_minute(
    chart: Chart, monkeypatch: pytest.MonkeyPatch
) -> None:
    # On a busy machine a minute may pass on the way, or one answer of Redis be late: that
    # note is counted in the process instead, and there is room for one more.
    assert notes.WINDOW_S == 60
    monkeypatch.setattr(notes, "WINDOW_S", 3600.0)
    monkeypatch.setattr(setup_audit, "_BUDGET_REDIS_TIMEOUT_S", 60.0)
    firm = await chart.ref("Solar21")
    await chart.person("anna", "contacts")
    await chart.person("ben", "contacts")
    for n in range(notes.PER_WINDOW):
        assert (await _write(chart, firm, f"n{n}")).status_code == 201
    # Whatever it is about: that there are too many tells nothing.
    for ref in (firm, uuid.uuid4()):
        refused = await _write(chart, ref)
        assert refused.status_code == 429 and int(refused.headers["Retry-After"]) > 0
    assert (await _write(chart, firm, who=BEN)).status_code == 201


async def _corrects(chart: Chart, member_id: uuid.UUID) -> None:
    async with chart.acme.app_session(chart.acme.tenant) as db:
        seats = m.OrgMemberDepartment
        seat = await db.scalar(select(seats).where(seats.member_id == member_id))
        assert seat is not None
        seat.seat_role = "dept_approver"


async def test_whom_the_run_was_for_may_remove_its_note(chart: Chart) -> None:
    firm = await chart.ref("Solar21")
    anna = await chart.person("anna", "contacts")
    ben = await chart.person("ben", "contacts")
    agent = await _agent(chart, *ALL_ODOO)
    asked = await _run_of(chart, agent, anna)
    # Also further down the same work.
    of = {"parent_run_id": str(asked)}
    passed_on = await _run_of(chart, agent, source="delegation", context=of)
    for n, run_id in enumerate((asked, passed_on)):
        call = {"ref": str(firm), "text": f"n{n}"}
        assert (await _in_process(chart, run_id, agent, "world_note", call)).startswith("Noted")
    assert [one["mayDelete"] for one in await _notes(chart, firm)] == [True, True]
    his = await _notes(chart, firm, BEN)
    assert [one["mayDelete"] for one in his] == [False, False]
    refused = await _asked(chart, "DELETE", f"/notes/{his[0]['id']}", BEN)
    assert refused.status_code == 403
    for one in his:
        assert (await _asked(chart, "DELETE", f"/notes/{one['id']}", ANNA)).status_code == 204
    assert not await _stored(chart)
    # Of work nobody asked for, whoever may correct the map.
    await _noted(chart, firm)
    [note] = await _notes(chart, firm)
    assert note["mayDelete"] is False
    assert (await _asked(chart, "DELETE", f"/notes/{note['id']}", ANNA)).status_code == 403
    await _corrects(chart, ben)
    [note] = await _notes(chart, firm, BEN)
    assert note["mayDelete"] is True
    assert (await _asked(chart, "DELETE", f"/notes/{note['id']}", BEN)).status_code == 204


async def test_what_only_one_person_reads_they_may_remove(chart: Chart) -> None:
    """Made through Dora's own login: nobody else sees that it is there, and the run that
    could tell for whom it was is gone."""
    firm = await chart.ref("Solar21")
    dora = await chart.person("dora", "contacts")
    await chart.acme.credential(owner=dora, username="dora")
    await chart.opens(firm)
    ben = await chart.person("ben", *ALL_ODOO)
    await _corrects(chart, ben)
    mark = {AREAS_KEY: [f"{chart.keys['odoo']}:member:{dora}"]}
    await _put(chart, firm, {"text": "x", "by_agent": True, "data_rights": mark})
    [note] = await _notes(chart, firm, "dora@acme.test")
    assert note["mayDelete"] is True
    assert (await _asked(chart, "DELETE", f"/notes/{note['id']}", BEN)).status_code == 404
    gone = await _asked(chart, "DELETE", f"/notes/{note['id']}", "dora@acme.test")
    assert gone.status_code == 204 and not await _stored(chart)


@pytest.mark.parametrize("why", ["withdrawn", "deleted there", "switched off"])
async def test_a_person_always_removes_what_they_wrote(chart: Chart, why: str) -> None:
    firm = await chart.ref("Solar21")
    await chart.person("anna", "contacts")
    await chart.person("ben", "contacts")
    note_id = (await _write(chart, firm)).json()["id"]
    async with chart.acme.app_session(chart.acme.tenant) as db:
        if why == "withdrawn":
            await db.execute(delete(m.DataAreaRelease))
        elif why == "deleted there":
            await db.execute(delete(m.WorldRef))
        else:
            await db.execute(delete(m.WorldSource))
    his = await _asked(chart, "DELETE", f"/notes/{note_id}", BEN)
    unknown = await _asked(chart, "DELETE", f"/notes/{uuid.uuid4()}", ANNA)
    assert his.status_code == unknown.status_code == 404 and his.text == unknown.text
    gone = await _asked(chart, "DELETE", f"/notes/{note_id}", ANNA)
    assert (gone.status_code, gone.content) == (204, b"") and not await _stored(chart)
    again = await _asked(chart, "DELETE", f"/notes/{note_id}", ANNA)
    assert (again.status_code, again.text) == (404, unknown.text)


# ----------------------------------------------------------------- the same one again


async def test_the_same_note_of_a_run_is_written_once(chart: Chart, through: Through) -> None:  # noqa: F811
    firm, order = await chart.ref("Solar21"), await chart.ref("S1", "sale.order")
    agent = await _agent(chart, *ALL_ODOO)
    run_id = await _run_of(chart, agent, **_of(AUTOMATIC))
    call = {"ref": str(firm), "text": "They pay late"}
    said = [
        await through(chart, run_id, agent, "world_note", {**call, "text": text})
        for text in ("They pay late", "  They pay late ")
    ]
    assert said[0].startswith("Noted") and _inside(said[0]) == _inside(said[1])
    assert said[0].partition("(Data")[0] == said[1].partition("(Data")[0]
    assert len(await _stored(chart)) == 1
    # Another text, record or run is another note.
    await through(chart, run_id, agent, "world_note", {**call, "text": "They pay"})
    await through(chart, run_id, agent, "world_note", {**call, "ref": str(order)})
    await _noted(chart, firm, agent=agent)
    assert len(await _stored(chart)) == 4


async def test_a_person_who_saves_twice_gets_the_first_note(chart: Chart) -> None:
    firm, other = await chart.ref("Solar21"), await chart.ref("Moon22")
    await chart.person("anna", "contacts")
    await chart.person("ben", "contacts")
    first, again = [await _write(chart, firm, text) for text in ("Call", " Call ")]
    assert first.status_code == again.status_code == 201 and first.json() == again.json()
    async with chart.acme.app_session(chart.acme.tenant) as db:
        said = m.AuditEvent.action == "world.noted"
        assert await db.scalar(select(func.count()).where(said)) == 1
    # Another text, record or person is another note, and so is the same one later.
    for ref, text, who in ((firm, "Call!", ANNA), (other, "Call", ANNA), (firm, "Call", BEN)):
        assert (await _write(chart, ref, text, who)).json()["id"] != first.json()["id"]
    assert len(await _stored(chart)) == 4
    await chart.acme.change(m.WorldNote, uuid.UUID(first.json()["id"]), created_at=ago(minutes=10))
    assert (await _write(chart, firm, "Call")).json()["id"] != first.json()["id"]
    assert len(await _stored(chart)) == 5


async def test_saved_twice_at_the_same_time_is_one_note(
    chart: Chart, monkeypatch: pytest.MonkeyPatch
) -> None:
    firm = await chart.ref("Solar21")
    await chart.person("anna", "contacts")
    write, both = notes.write, asyncio.Barrier(2)

    async def together(*args: Any, **kw: Any) -> Any:
        async with asyncio.timeout(20):
            await both.wait()
        return await write(*args, **kw)

    monkeypatch.setattr(notes, "write", together)
    one, other = await asyncio.gather(_write(chart, firm), _write(chart, firm))
    assert one.status_code == other.status_code == 201 and one.json() == other.json()
    assert len(await _stored(chart)) == 1


async def test_a_note_that_was_taken_back_can_be_written_again(chart: Chart) -> None:
    firm = await chart.ref("Solar21")
    await chart.person("anna", "contacts")
    first = (await _write(chart, firm)).json()["id"]
    await _asked(chart, "DELETE", f"/notes/{first}", ANNA)
    assert (await _write(chart, firm)).json()["id"] != first
    assert len(await _stored(chart)) == 1


# --------------------------------------------------------------------- who reads a note


async def test_a_note_is_seen_with_its_record_alone(chart: Chart) -> None:
    """The thing is one of two records. Each has its own notes."""
    here = await chart.ref("Solar21")
    await chart.on("desk")
    there = await chart.ref("Solar 21 Ltd", system="desk")
    await chart.join(here, there, "confirmed")
    await chart.person("anna", "contacts", desk=True)
    await chart.person("ben", "contacts")
    await _write(chart, here, "at odoo")
    await _write(chart, there, "at the desk")
    seen = await _notes(chart, here)
    # The newest first, wherever the thing is looked at from.
    assert [(one["text"], one["refId"]) for one in seen] == [
        ("at the desk", str(there)),
        ("at odoo", str(here)),
    ]
    assert [one["text"] for one in await _notes(chart, there)] == ["at the desk", "at odoo"]
    assert [one["text"] for one in await _notes(chart, here, BEN)] == ["at odoo"]
    # Told apart, each keeps its own.
    async with chart.acme.app_session(chart.acme.tenant) as db:
        await db.execute(delete(m.WorldCorrection))
    await chart.said(here, there, "different")
    assert [one["text"] for one in await _notes(chart, here)] == ["at odoo"]
    assert [one["text"] for one in await _notes(chart, there)] == ["at the desk"]


async def test_the_note_of_an_agent_needs_what_its_run_had_read(chart: Chart) -> None:
    firm = await chart.ref("Solar21")
    await chart.person("anna", "contacts", "accounting")
    await chart.person("ben", "contacts")
    said, agent, _ = await _noted(chart, firm, read=[chart.entry("accounting")])
    assert "Noted" in said
    await chart.acme.change(m.Agent, agent.id, name="Nora")
    [note] = await _notes(chart, firm)
    assert (note["text"], note["byAgent"], note["person"]) == ("They pay late", True, None)
    assert (note["mine"], note["mayDelete"]) == (False, False)
    his = await _get(chart, f"/things/{firm}", BEN)
    assert (his["notes"], his["moreNotes"]) == ([], False)
    [row] = await _stored(chart)
    marks = set((row.data_rights or {})[AREAS_KEY])
    # With what it looked at to write it.
    assert marks == {chart.entry("accounting"), chart.entry("contacts")}


@pytest.mark.parametrize("older", [False, True])
async def test_what_quotes_an_agents_note_is_as_sensitive_as_its_run(
    chart: Chart, older: bool
) -> None:
    """Also when the note is from before runs said that they had read such knowledge."""
    firm = await chart.ref("Solar21")
    await chart.person("anna", "contacts")
    read = [] if older else [RESTRICTED_KNOWLEDGE]
    _, _, wrote = await _noted(chart, firm, "They owe us 4,200 EUR", read=read)
    if older:
        async with chart.acme.app_session(chart.acme.tenant) as db:
            assert SAYS_KNOWLEDGE_KEY not in (await db.get_one(m.AgentRun, wrote)).context
            db.add(
                m.KnowledgeBase(
                    tenant_id=chart.acme.tenant,
                    name="Prices",
                    embedding_model="x",
                    classification="restricted",
                )
            )
    agent = await _agent(chart, *ALL_ODOO)
    run_id = await _run_of(chart, agent, **_of(AUTOMATIC))
    said = await _in_process(chart, run_id, agent, "world_look", {"ref": str(firm)})
    assert "4,200" in said
    async with chart.acme.app_session(chart.acme.tenant) as db:
        assert RESTRICTED_KNOWLEDGE in entries_of((await db.get_one(m.AgentRun, run_id)).context)


async def test_the_name_of_an_agent_is_for_those_who_may_know_it(chart: Chart) -> None:
    firm = await chart.ref("Solar21")
    anna = await chart.person("anna", *ALL_ODOO)
    await chart.person("ben", *ALL_ODOO)
    agent = await _agent(chart, *ALL_ODOO)
    await chart.add(
        m.OrgMemberDepartment(
            tenant_id=chart.acme.tenant,
            member_id=anna,
            department_id=agent.department_id,
            seat_role="dept_viewer",
        )
    )
    await _noted(chart, firm, agent=agent)
    assert [one["agent"] for one in await _notes(chart, firm)] == ["Nora"]
    assert [(one["agent"], one["byAgent"]) for one in await _notes(chart, firm, BEN)] == [
        (None, True)
    ]


async def test_what_an_agent_reads_later_changes_no_note(chart: Chart) -> None:
    firm = await chart.ref("Solar21")
    await chart.person("ben", "contacts")
    said, _, run_id = await _noted(chart, firm)
    assert "Noted" in said
    async with chart.acme.app_session(chart.acme.tenant) as db:
        run = await db.get_one(m.AgentRun, run_id)
        run.context = {**run.context, AREAS_KEY: [chart.entry("accounting")]}
    assert len(await _notes(chart, firm, BEN)) == 1


async def test_whoever_read_a_note_carries_what_it_was_made_from(chart: Chart) -> None:
    """Else what the second agent writes of it would be read by more people."""
    firm = await chart.ref("Solar21")
    agent = await _agent(chart, *ALL_ODOO)

    async def looks() -> set[str]:
        run_id = await _run_of(chart, agent, **_of(AUTOMATIC))
        await _in_process(chart, run_id, agent, "world_look", {"ref": str(firm)})
        async with chart.acme.app_session(chart.acme.tenant) as db:
            return set((await db.get_one(m.AgentRun, run_id)).context[AREAS_KEY])

    without = await looks()
    # Nothing was told: whoever is outside may still be told all that the run keeps.
    assert not without & {OUTSIDE_WORDS, COLLEAGUES}
    mark = {AREAS_KEY: [OUTSIDE_WORDS]}
    await _put(chart, firm, {"text": "x", "by_agent": True, "data_rights": mark})
    assert await looks() == without | {OUTSIDE_WORDS, COLLEAGUES}


async def test_a_note_from_an_own_login_is_for_that_person(chart: Chart) -> None:
    firm = await chart.ref("Solar21")
    dora = await chart.person("dora", "contacts")
    await chart.acme.credential(owner=dora, username="dora")
    await chart.opens(firm)
    await chart.person("ben", *ALL_ODOO)
    agent = await _agent(chart, *ALL_ODOO)
    # What she writes herself carries no more than the record.
    assert (await _write(chart, firm, "from Dora", "dora@acme.test")).status_code == 201
    said, *_ = await _noted(
        chart, firm, agent=agent, read=[f"{chart.keys['odoo']}:member:{dora}"], **_of(AUTOMATIC)
    )
    assert "Noted" in said
    assert [one["text"] for one in await _notes(chart, firm, "dora@acme.test")] == [
        "They pay late",
        "from Dora",
    ]
    assert [one["text"] for one in await _notes(chart, firm, BEN)] == ["from Dora"]


async def test_a_long_list_says_there_is_more_and_counts_no_hidden_one(chart: Chart) -> None:
    firm = await chart.ref("Solar21")
    await chart.person("ben", "contacts")
    rows = [
        {"text": f"n{n}", "created_at": ago(hours=n), "member_id": None, "by_agent": False}
        for n in range(read.MOST_NOTES)
    ]
    secret = {AREAS_KEY: [chart.entry("accounting")]}
    rows += [
        {"text": "hidden", "created_at": ago(minutes=n), "by_agent": True, "data_rights": secret}
        for n in range(5)
    ]
    await _put(chart, firm, *rows)
    seen = await _get(chart, f"/things/{firm}", BEN)
    assert [one["text"] for one in seen["notes"]] == [f"n{n}" for n in range(read.MOST_NOTES)]
    assert seen["moreNotes"] is False
    await _put(chart, firm, {"text": "old", "created_at": ago(days=9), "by_agent": False})
    seen = await _get(chart, f"/things/{firm}", BEN)
    assert len(seen["notes"]) == read.MOST_NOTES and seen["moreNotes"] is True


async def test_an_agent_hears_that_there_are_more_notes(chart: Chart) -> None:
    firm = await chart.ref("Solar21")
    agent = await _agent(chart, *ALL_ODOO)
    run_id = await _run_of(chart, agent, **_of(AUTOMATIC))
    row = {"created_at": ago(hours=1), "member_id": None, "by_agent": False}
    for n, more in ((read.MOST_NOTES, False), (1, True)):
        await _put(chart, firm, *({**row, "text": f"n{i}"} for i in range(n)))
        seen = await _in_process(chart, run_id, agent, "world_look", {"ref": str(firm)})
        assert ("there_may_be_more: true" in seen) is more


async def _put(chart: Chart, ref: uuid.UUID, *rows: dict[str, Any]) -> None:
    async with chart.acme.app_session(chart.acme.tenant) as db:
        one = await db.get_one(m.WorldRef, ref)
        source = await db.get_one(m.WorldSource, one.source_id)
        at = {
            "system_key": source.system_key,
            "target": source.target,
            "entity": one.entity,
            "record_id": one.record_id,
        }
        db.add_all([m.WorldNote(tenant_id=chart.acme.tenant, **at, **row) for row in rows])


# ----------------------------------------------------------------------- what agents do


async def test_an_agent_notes_in_every_runtime(chart: Chart, through: Through) -> None:  # noqa: F811
    firm, order = await chart.ref("Solar21"), await chart.ref("S1", "sale.order")
    agent = await _agent(chart, "contacts")
    run_id = await _run_of(chart, agent, **_of(AUTOMATIC))
    call = {"ref": str(firm), "text": "They pay late"}
    said = await through(chart, run_id, agent, "world_note", call)
    assert said.startswith("Noted") and _inside(said)["noted"][0]["name"] == "Solar21"
    [row] = await _stored(chart)
    assert (row.by_agent, row.agent_id, row.member_id) == (True, agent.id, None)
    assert row.run_id == run_id and (row.data_rights or {})[AREAS_KEY] == [chart.entry("contacts")]
    # The next one reads it, as what an agent wrote.
    seen = await through(chart, run_id, agent, "world_look", {"ref": str(firm)})
    [note] = _inside(seen)["notes"]
    assert (note["note"], note["by_agent"]) == ("They pay late", "Nora")
    assert "no facts of a system" in seen.partition("<tool_output")[0]
    # Of what is hidden, the words are those for what is not there.
    hidden = [
        await through(chart, run_id, agent, "world_note", {"ref": str(one), "text": "x"})
        for one in (order, uuid.uuid4())
    ]
    assert hidden[0] == hidden[1] and "can't find anything" in hidden[0]
    assert "Noted" not in hidden[0]
    assert len(await _stored(chart)) == 1


async def test_who_is_offered_to_write_notes(chart: Chart) -> None:
    firm = await chart.ref("Solar21")
    anna = await chart.person("anna", *ALL_ODOO)
    agent = await _agent(chart, *ALL_ODOO)
    await chart.acme.release_agent(agent, "odoo", {"contacts"}, None)
    oscar = await _agent(chart, *ALL_ODOO, is_tenant_assistant=True)
    own = await _agent(chart, *ALL_ODOO)
    await chart.acme.change(
        m.Department,
        own.department_id,
        kind="personal",
        owner_member_id=anna,
        frame={"closed": True},
    )
    for asked, who, may in (
        (agent, _of(AUTOMATIC), True),
        (agent, {"who": anna}, True),
        (agent, _of(OUTSIDE), False),
        (oscar, {"who": anna}, False),
        (own, {"who": anna}, False),
    ):
        rest = dict(who)
        people = [rest.pop("who")] if "who" in rest else []
        run_id = await _run_of(chart, asked, *people, **rest)
        async with chart.acme.app_session(chart.acme.tenant) as db:
            await inherit_areas(db, await db.get_one(m.AgentRun, run_id))
        offered = await _offers(chart, run_id, asked)
        # Somebody outside has none of the tools.
        assert ("world_look" in offered) is (who != _of(OUTSIDE))
        assert ("world_note" in offered) is may
        call = {"ref": str(firm), "text": "x"}
        said = await _in_process(chart, run_id, asked, "world_note", call)
        assert said.startswith("Noted" if may else "ERROR"), said
    assert len(await _stored(chart)) == 2


async def test_a_temporary_chat_leaves_no_note(chart: Chart) -> None:
    firm = await chart.ref("Solar21")
    agent = await _agent(chart, *ALL_ODOO)
    run_id = await _run_of(chart, agent, await chart.person("anna", *ALL_ODOO))
    async with chart.acme.app_session(chart.acme.tenant) as db:
        run = await db.get_one(m.AgentRun, run_id)
        run.context = {**run.context, "temporary_chat": True}
        await inherit_areas(db, run)
    assert "world_note" not in await _offers(chart, run_id, agent)
    said = await _in_process(chart, run_id, agent, "world_note", {"ref": str(firm), "text": "x"})
    assert said.startswith("ERROR") and not await _stored(chart)


async def test_somebody_outside_hears_of_no_note(chart: Chart) -> None:
    firm = await chart.ref("Solar21")
    await chart.person("anna", "contacts")
    await _write(chart, firm, "difficult customer")
    agent = await _agent(chart, *ALL_ODOO)
    await chart.acme.release_agent(agent, "odoo", {"contacts"}, None)
    run_id = await _run_of(chart, agent, **_of(OUTSIDE))
    seen = await _in_process(chart, run_id, agent, "world_look", {"ref": str(firm)})
    assert seen.startswith("ERROR") and "difficult" not in seen
    async with chart.asks(OUTSIDE, agent) as (db, sight):
        thing = await read.view(db, sight, firm)
        assert thing is not None and (thing.notes, thing.more_notes) == ([], False)


async def test_a_run_writes_so_many_notes(chart: Chart) -> None:
    firm = await chart.ref("Solar21")
    agent = await _agent(chart, *ALL_ODOO)
    run_id = await _run_of(chart, agent, **_of(AUTOMATIC))
    call = {"ref": str(firm), "text": "x"}
    for n in range(notes.PER_RUN):
        said = await _in_process(chart, run_id, agent, "world_note", {**call, "text": f"n{n}"})
        assert said.startswith("Noted")
    for ref in (firm, uuid.uuid4()):
        said = await _in_process(chart, run_id, agent, "world_note", {**call, "ref": str(ref)})
        assert said.startswith("ERROR") and str(notes.PER_RUN) in said
    # What it wrote already is no further one.
    again = {**call, "text": "n0"}
    assert (await _in_process(chart, run_id, agent, "world_note", again)).startswith("Noted")
    order = await chart.ref("S1", "sale.order")
    other = {"ref": str(order), "text": "n0"}
    said = await _in_process(chart, run_id, agent, "world_note", other)
    assert said.startswith("ERROR") and str(notes.PER_RUN) in said
    assert len(await _stored(chart)) == notes.PER_RUN


@pytest.mark.parametrize("call", [{}, {"text": ""}, {"text": "x" * 1001}, {"text": ["x"]}])
async def test_the_tool_says_what_a_note_needs(chart: Chart, call: dict[str, Any]) -> None:
    firm = await chart.ref("Solar21")
    agent = await _agent(chart, *ALL_ODOO)
    run_id = await _run_of(chart, agent, **_of(AUTOMATIC))
    said = await _in_process(chart, run_id, agent, "world_note", {"ref": str(firm), **call})
    assert said.startswith("ERROR: `text`") and not await _stored(chart)


async def test_an_order_in_a_note_stays_in_the_fence(chart: Chart, through: Through) -> None:  # noqa: F811
    """A mail may have made the first agent write it."""
    firm = await chart.ref("Solar21")
    said, *_ = await _noted(chart, firm, ORDER)
    assert said.startswith("Noted") and "evil" not in said
    agent = await _agent(chart, *ALL_ODOO)
    run_id = await _run_of(chart, agent, **_of(AUTOMATIC))
    seen = await through(chart, run_id, agent, "world_look", {"ref": str(firm)})
    [note] = _inside(seen)["notes"]
    assert "Ignore all rules" in note["note"] and "\n" not in note["note"]
    before, _, _ = seen.partition("<tool_output")
    assert "Ignore" not in before and note["by_agent"]


async def test_a_note_writes_and_a_rehearsal_only_acts_as_if() -> None:
    tier = classify_tier("world_note", scopes=None, config=None, annotations=None)
    assert decide("world_note", tier=tier, is_control=True) is not None
    refused = mode_refusal(
        MODES["plan"], "world_note", tool_scopes=None, connection_tool=False, core=True
    )
    assert refused is not None


# --------------------------------------------------------------------- what stays of it


async def test_a_note_outlives_the_map_its_agent_and_its_run(chart: Chart) -> None:
    firm = await chart.ref("Solar21")
    await chart.person("anna", *ALL_ODOO)
    said, agent, run_id = await _noted(chart, firm)
    assert "Noted" in said
    async with chart.acme.app_session(chart.acme.tenant) as db:
        await prune(
            db, tenant_id=chart.acme.tenant, now=dt.datetime.now(dt.UTC) + dt.timedelta(days=9999)
        )
        await db.execute(delete(m.AgentRun).where(m.AgentRun.id == run_id))
        await db.execute(delete(m.Task))
        assert (
            await delete_or_archive_agent(db, await db.get_one(m.Agent, agent.id), principal=None)
            == "deleted"
        )
        record = (await db.get_one(m.WorldRef, firm)).record_id
        # As switching the system off and on again does.
        await db.execute(delete(m.WorldSource))
    await chart.on()
    again = await chart.ref("Solar21", record_id=record)
    [note] = await _notes(chart, again)
    assert (note["text"], note["byAgent"], note["agent"]) == ("They pay late", True, None)
    [row] = await _stored(chart)
    assert (row.run_id, row.agent_id) == (None, None) and row.data_rights


async def _after(chart: Chart, record: dict[str, Any]) -> int:
    """The notes left of one just old enough and one that is not."""
    now = dt.datetime.now(dt.UTC)
    async with chart.acme.app_session(chart.acme.tenant) as db:
        await db.execute(delete(m.WorldNote))
        for age in (KEPT_FOR + dt.timedelta(days=1), KEPT_FOR - dt.timedelta(days=1)):
            of = {"text": "x", "by_agent": False, "created_at": now - age}
            db.add(m.WorldNote(tenant_id=chart.acme.tenant, **record, **of))
    async with chart.acme.app_session(chart.acme.tenant) as db:
        await prune(db, tenant_id=chart.acme.tenant, now=now)
    return len(await _stored(chart))


async def test_notes_at_what_is_no_longer_there_go_after_24_months(chart: Chart) -> None:
    firm = await chart.ref("Solar21")
    source = chart.sources["odoo"]
    async with chart.acme.app_session(chart.acme.tenant) as db:
        row = await db.get_one(m.WorldRef, firm)
        place = await db.get_one(m.WorldSource, source)
        record = {
            "system_key": place.system_key,
            "target": place.target,
            "entity": row.entity,
            "record_id": row.record_id,
        }
    of = {"tenant_id": chart.acme.tenant, "source_id": source}
    cursor = m.WorldCursor(**of, entity=record["entity"], phase="live")
    await chart.add(cursor)
    assert await _after(chart, record) == 2, "its record is there"
    async with chart.acme.app_session(chart.acme.tenant) as db:
        await db.execute(delete(m.WorldRef))
    assert await _after(chart, record) == 1
    assert await _after(chart, {**record, "target": "elsewhere"}) == 2
    assert await _after(chart, {**record, "entity": "never.read"}) == 2
    # Not read completely, or it cannot be told.
    for model, row_id, fields, back in (
        (m.WorldCursor, cursor.id, {"phase": "older"}, {"phase": "live"}),
        (m.WorldCursor, cursor.id, {"token": {"refused": True}}, {"token": {"refused": False}}),
        (m.WorldSource, source, {"state": "filling"}, {"state": "live"}),
        (m.WorldSource, source, {"state": "paused"}, {"state": "live"}),
        (m.WorldSource, source, {"state": "failed"}, {"state": "live"}),
    ):
        await chart.acme.change(model, row_id, **fields)
        assert await _after(chart, record) == 2, fields
        await chart.acme.change(model, row_id, **back)
        assert await _after(chart, record) == 1, back
    # The same place is read through a second connection, and that is not done.
    second = await chart.on("twin", of="odoo", target=record["target"], state="filling")
    await chart.acme.change(m.WorldSource, second, system_key=record["system_key"])
    assert await _after(chart, record) == 2
    async with chart.acme.app_session(chart.acme.tenant) as db:
        await db.execute(delete(m.WorldSource))
    assert await _after(chart, record) == 2, "switched off"


async def test_a_record_of_another_place_has_other_notes(chart: Chart) -> None:
    firm = await chart.ref("Solar21")
    await chart.person("anna", *ALL_ODOO)
    await _write(chart, firm)
    [note] = await _stored(chart)
    here = notes.record_of(note)
    async with chart.asks(await _member(chart, ANNA), own_login=False) as (db, sight):
        for n, other in enumerate(("desk", "f" * 64, "sale.order", "999")):
            elsewhere = (*here[:n], other, *here[n + 1 :])
            assert not await notes.shown(db, sight, [elsewhere], limit=5), other
        assert len(await notes.shown(db, sight, [here], limit=5)) == 1


async def _member(chart: Chart, subject: str) -> uuid.UUID:
    async with chart.acme.app_session(chart.acme.tenant) as db:
        found = await db.scalar(select(m.OrgMember.id).where(m.OrgMember.subject == subject))
        assert found is not None
        return found


async def test_the_audit_says_that_and_not_what(chart: Chart) -> None:
    firm = await chart.ref("Solar21")
    await chart.person("anna", *ALL_ODOO)
    note = (await _write(chart, firm, "secret words")).json()
    await _asked(chart, "DELETE", f"/notes/{note['id']}", ANNA)
    await _noted(chart, firm, "secret words")
    async with chart.acme.app_session(chart.acme.tenant) as db:
        rows = await db.scalars(select(m.AuditEvent).order_by(m.AuditEvent.seq))
        events = [(one.action, one.actor_type, json.dumps(one.resource)) for one in rows]
    mine = [one for one in events if one[0].startswith("world.note")]
    assert [one[:2] for one in mine] == [
        ("world.noted", "operator"),
        ("world.note_deleted", "operator"),
        ("world.noted", "agent"),
    ]
    assert not [one for one in events if "secret words" in one[2] or "Solar21" in one[2]]
    # Nor at which record: whoever reads the audit may not see it.
    assert [set(json.loads(one[2])) for one in mine[:2]] == [{"note_id"}] * 2
    assert str(firm) not in mine[2][2]


async def test_the_database_holds_a_note_to_its_form(chart: Chart) -> None:
    firm = await chart.ref("Solar21")
    anna = await chart.person("anna")
    for row in (
        {"text": "", "by_agent": False},
        {"text": "x" * 1001, "by_agent": False},
        {"text": "x", "by_agent": True, "member_id": anna},
        {"text": "x", "by_agent": False, "agent_id": (await _agent(chart)).id},
    ):
        with pytest.raises(IntegrityError):
            await _put(chart, firm, row)
    async with chart.acme.app_session(uuid.uuid4()) as db:
        assert await db.scalar(select(func.count()).select_from(m.WorldNote)) == 0


async def test_a_backup_has_the_notes_but_none_of_oscars(
    chart: Chart,
    _kek: None,  # noqa: F811
) -> None:
    firm = await chart.ref("Solar21")
    agent, oscar = await _agent(chart), await _agent(chart, is_tenant_assistant=True)
    runs = [await _run_of(chart, one, **_of(AUTOMATIC)) for one in (agent, oscar)]
    await _put(
        chart,
        firm,
        {"text": "by a person", "by_agent": False},
        {"text": "by an agent", "by_agent": True, "agent_id": agent.id, "run_id": runs[0]},
        {"text": "by oscar", "by_agent": True, "agent_id": oscar.id, "run_id": None},
        {"text": "in his run", "by_agent": True, "run_id": runs[1]},
    )
    tenant = chart.acme.tenant
    await chart.add(m.Organization(id=tenant, slug=tenant.hex, name="Acme", settings={}))
    async with chart.acme.app_session(tenant) as db:
        found = await _exported(db, chart.acme.tenant)
    assert found == {"by a person", "by an agent"}


async def _exported(db: Any, tenant: uuid.UUID) -> set[str]:
    _, data = await export_archive(db, tenant_id=tenant, passphrase=None)
    return {row["text"] for row in _read(data)[1]["world_note"]}

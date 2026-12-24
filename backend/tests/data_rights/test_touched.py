"""What a run read decides who sees what it left behind: its page, its files,
its notes and lessons, and what they reach in turn."""

from __future__ import annotations

import asyncio
import json
import uuid
from collections.abc import AsyncIterator
from typing import Any

import pytest
from sqlalchemy import select, text

from oc8 import models as m
from oc8.agent import mcp_pool
from oc8.agent.control_tools import READ_RUN_FILE, SEARCH_MEMORY, execute_control_tool
from oc8.authz.pdp import Decision, Effect
from oc8.conversations.log import ConversationRef, record
from oc8.data_rights import touched
from oc8.data_rights.asker import AUTOMATIC, UNIDENTIFIED, Asker
from oc8.data_rights.releases import system_of
from oc8.data_rights.touched import OUTSIDE_WORDS
from oc8.learning.reconcile import Lesson, supersede_lesson
from oc8.memory.router import learned_lessons_for, retrieve_context, write_memory
from oc8.modelrouter import CompletionResult, ToolCall, Usage
from oc8.runtime.executor import _maybe_wake_parent
from oc8.runtime.intake import enqueue_run
from oc8.runtime.repository import RunRepository
from tests.api.test_internal_agent import _as_stream
from tests.conftest import AppSessionFactory
from tests.connections.helpers import api, credential_row, headers
from tests.data_rights.gates import GATES, READ_CONTACTS, READ_INVOICES, Gate
from tests.data_rights.rights import World, custom, in_days, odoo
from tests.memory.test_learned_recall import _WordEmbedRouter

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("shipped_capas", "redis_url")]

SECRET = "Invoice INV-7 of Acme is 9000 overdue"
CONTENT = {
    "output": SECRET,
    "steps": 2,
    "toolCalls": [{"tool": "search_records", "arguments": {"q": SECRET}, "result": SECRET}],
    "stepTimings": [{"step": 1, "step_wall_ms": 12, "tokens_in": 5, "reasoning": SECRET}],
    "rendered_components": [{"componentKey": "table", "props": {"rows": [SECRET]}}],
    "todos": [{"content": SECRET, "status": "open"}],
    "pending_question": SECRET,
}


class Office(Gate):
    """Anna (Sales and Finance) may see accounting, Ben (Sales) may not. Nora,
    of Sales, works for both."""

    async def open(self, **fields: Any) -> None:
        await self.office(**fields)
        w = self.world
        self.finance = await w.team("Finance")
        await w.release(self.finance, "odoo", {"accounting"})
        async with w.app_session(w.tenant) as db:
            db.add(
                m.OrgMemberDepartment(
                    tenant_id=w.tenant,
                    member_id=self.anna,
                    department_id=self.finance,
                    seat_role="dept_viewer",
                )
            )
        self.ben = await w.person("ben@acme.test", self.team)
        self.cleo = await w.person("cleo@acme.test", self.team, self.finance)
        self.system = "/".join(system_of(odoo(w.tenant)))
        self.accounting = f"{self.system}:accounting"

    def own(self, member_id: uuid.UUID) -> str:
        return f"{self.system}:member:{member_id}"

    async def left(self, *entries: str, by: uuid.UUID | None = None, **context: Any) -> uuid.UUID:
        """A finished run that read `entries`, asked for by `by` or a schedule."""
        run_id = await (self.scheduled() if by is None else self.asked_by(by))
        async with self.world.app_session(self.world.tenant) as db:
            run = await db.get_one(m.AgentRun, run_id)
            marks = {"data_areas": sorted(entries)} if entries else {}
            run.context = {**run.context, **CONTENT, **marks, **context}
            run.state = "done"
        return run_id

    async def areas(self, run_id: uuid.UUID) -> list[str]:
        async with self.world.app_session(self.world.tenant) as db:
            run = await db.get_one(m.AgentRun, run_id)
            return list(run.context.get("data_areas", []))

    async def file(self, run_id: uuid.UUID, name: str = "report.txt") -> uuid.UUID:
        async with self.world.app_session(self.world.tenant) as db:
            row = m.FileAttachment(
                tenant_id=self.world.tenant,
                owner_type="agent_run",
                owner_id=run_id,
                bucket_key=f"k-{uuid.uuid4()}",
                filename=name,
                content_type="text/plain",
                size_bytes=4,
                extracted_text=SECRET,
                is_image=False,
            )
            db.add(row)
            await db.flush()
            return row.id

    async def get(self, path: str, who: str) -> Any:
        async with api() as c:
            r = await c.get(f"/api/v1{path}", headers=headers(self.world.tenant, who, "org_admin"))
        return r

    async def tool(self, by: uuid.UUID, name: str, **arguments: Any) -> str:
        async with self.world.app_session(self.world.tenant) as db:
            run = await db.get_one(m.AgentRun, by)
            agent = await db.get_one(m.Agent, run.agent_id)
            task = await db.get_one(m.Task, run.task_id)
            outcome = await execute_control_tool(
                db,
                tenant_id=self.world.tenant,
                agent=agent,
                task=task,
                tc=ToolCall(id="c", name=name, arguments=arguments),
                decision=Decision(Effect.ALLOW),
                assigned_skills=[],
                active_skills=[],
                mcp_conn=None,
                originating_operator=None,
                run_id=by,
            )
            assert outcome is not None
            return outcome.output

    async def note(self, run_id: uuid.UUID, content: str = SECRET, **fields: Any) -> uuid.UUID:
        async with self.world.app_session(self.world.tenant) as db:
            agent = await db.get_one(m.Agent, self.agent.id)
            record = await write_memory(
                db,
                tenant_id=self.world.tenant,
                agent=agent,
                tier="agent",
                content=content,
                source_run_id=run_id,
                **fields,
            )
            return record.id

    async def recalled(self, asker: Asker, query: str = SECRET) -> str:
        async with self.world.app_session(self.world.tenant) as db:
            agent = await db.get_one(m.Agent, self.agent.id)
            lessons = await learned_lessons_for(
                db,
                agent=agent,
                task_text=query,
                member_id=None,
                model_locality="local",
                asker=asker,
            )
            notes = await retrieve_context(
                db,
                tenant_id=self.world.tenant,
                agent=agent,
                frame={},
                query_text=query,
                model_locality="local",
                asker=asker,
                exclude_ids=[lesson.id for lesson in lessons],
            )
            return "\n".join([notes, *(lesson.content for lesson in lessons)])


def person(member_id: uuid.UUID) -> Asker:
    return Asker("person", member_id)


@pytest.fixture(autouse=True)
def _embedder(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("oc8.memory.router.get_model_router", lambda: _WordEmbedRouter())


@pytest.fixture
async def office(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[Office]:
    await mcp_pool.close_all()
    made = Office("gateway", World(app_session), monkeypatch)
    await made.open()
    yield made
    await mcp_pool.close_all()


# ---------------------------------------------------------------- what is noted


@pytest.mark.parametrize("kind", GATES)
async def test_every_gate_notes_what_the_run_read(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    await mcp_pool.close_all()
    office = Office(kind, World(app_session), monkeypatch)
    await office.open()
    await office.call("search_records", READ_INVOICES)
    assert office.bridge.calls
    assert await office.areas(office.run_id) == [office.accounting]
    await mcp_pool.close_all()


@pytest.mark.parametrize("kind", ["gateway", "internal_agent"])
async def test_the_run_is_free_while_the_tool_works(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    """Whoever stops the run or answers it does not wait for a foreign system."""
    await mcp_pool.close_all()
    office = Office(kind, World(app_session), monkeypatch)
    await office.open()
    call = office.bridge.call
    during: list[list[str]] = []

    async def somebody_writes(name: str, arguments: dict[str, Any]) -> str:
        async with app_session(office.world.tenant) as db:
            await db.execute(text("SET LOCAL lock_timeout = '2s'"))
            run = await db.get_one(m.AgentRun, office.run_id, with_for_update=True)
            during.append(run.context.get("data_areas", []))
        return await call(name, arguments)

    office.bridge.call = somebody_writes  # type: ignore[method-assign]
    await office.call("search_records", READ_INVOICES)
    assert during == [[office.accounting]]
    await mcp_pool.close_all()


async def test_a_blocked_read_notes_nothing(office: Office) -> None:
    office.run_id = await office.asked_by(office.ben)
    await office.call("search_records", READ_INVOICES)
    assert office.bridge.calls == []
    assert await office.areas(office.run_id) == []


async def test_a_read_on_a_personal_login_is_noted_as_that_members(office: Office) -> None:
    await credential_row(
        office.world.app_session, office.world.tenant, owner=office.ben, name="Mine"
    )
    office.run_id = await office.asked_by(office.ben)
    await office.call("search_records", READ_INVOICES)
    assert await office.areas(office.run_id) == [office.own(office.ben)]


async def test_parallel_reads_keep_each_others_entries(office: Office) -> None:
    async def read(area: str) -> None:
        async with office.world.app_session(office.world.tenant) as db:
            run = await db.get_one(m.AgentRun, office.run_id)
            await touched.note_areas(
                db, run, tool_key=office.system, areas=frozenset({area}), own_account=False
            )

    await asyncio.gather(*(read(area) for area in ("sales", "accounting", "contacts")))
    assert await office.areas(office.run_id) == [
        f"{office.system}:{area}" for area in ("accounting", "contacts", "sales")
    ]


async def test_a_leg_that_writes_its_old_context_back_loses_nothing(office: Office) -> None:
    async with office.world.app_session(office.world.tenant) as db:
        old = dict((await db.get_one(m.AgentRun, office.run_id)).context)
    await office.call("search_records", READ_INVOICES)
    async with office.world.app_session(office.world.tenant) as db:
        run = await db.get_one(m.AgentRun, office.run_id)
        run.context = {**old, "transcript": [], "data_areas": [f"{office.system}:sales"]}
    assert await office.areas(office.run_id) == [office.accounting, f"{office.system}:sales"]


async def test_no_caller_brings_a_run_its_areas(office: Office) -> None:
    async with office.world.app_session(office.world.tenant) as db:
        run, _ = await enqueue_run(
            db,
            tenant_id=office.world.tenant,
            agent_id=office.agent.id,
            context={"task": "x", "data_areas": ["forged:x"], "data_areas_unasked": True},
            source="manual",
        )
        assert not {"data_areas", "data_areas_unasked"} & set(run.context)


async def test_who_may_see_an_entry(office: Office) -> None:
    w = office.world
    accounting, own = office.accounting, office.own(office.anna)
    async with w.app_session(w.tenant) as db:

        async def sees(member: uuid.UUID | None, *areas: str) -> bool:
            return await touched.may_see_areas(db, member_id=member, areas=areas)

        assert await sees(office.anna, accounting, own)
        assert not await sees(office.anna, accounting, f"{office.system}:sales")
        assert not await sees(office.ben, accounting)
        assert not await sees(office.cleo, own)
        assert not await sees(None, accounting)
        assert not await sees(office.anna, f"{office.system}:?")
        assert await sees(office.ben)


async def test_a_system_made_again_under_the_name_opens_nothing_old(office: Office) -> None:
    """D2: an entry is of the system, never of its name."""
    w = office.world
    first = await w.system(custom(w.tenant))
    await w.release(office.team, "billing", {"all"})
    entry = f"{touched.system_key(first)}:all"
    async with w.app_session(w.tenant) as db:
        assert await touched.may_see_areas(db, member_id=office.ben, areas=[entry])
        await db.delete(await db.get_one(m.McpConnection, first.id))
    again = custom(w.tenant)
    again.server_url = "https://other.example"
    again = await w.system(again)
    async with w.app_session(w.tenant) as db:
        now = f"{touched.system_key(again)}:all"
        assert await touched.may_see_areas(db, member_id=office.ben, areas=[now])
        assert not await touched.may_see_areas(db, member_id=office.ben, areas=[entry])


# ------------------------------------------------------------------ the run page


async def test_a_run_page_hides_what_the_reader_may_not_see(office: Office) -> None:
    """D4: Ben is an administrator."""
    run_id = await office.left(office.accounting)
    r = await office.get(f"/runs/{run_id}", "ben@acme.test")
    assert r.status_code == 200, r.text
    body = r.json()
    assert SECRET not in r.text
    assert body["contentHidden"] is True
    assert (body["state"], body["steps"], body["toolCalls"]) == ("done", 2, [])
    assert body["stepTimings"][0]["stepWallMs"] == 12
    assert body["stepTimings"][0]["tokensIn"] == 5
    assert body["updatedAt"]
    seen = (await office.get(f"/runs/{run_id}", "anna@acme.test")).json()
    assert (seen["contentHidden"], seen["output"]) == (False, SECRET)


async def test_a_run_without_entries_shows_as_before(office: Office) -> None:
    run_id = await office.left()
    body = (await office.get(f"/runs/{run_id}", "ben@acme.test")).json()
    assert (body["contentHidden"], body["output"]) == (False, SECRET)


async def test_the_member_who_asked_sees_their_own_run(office: Office) -> None:
    """D3: they were given the answer already, whatever became of the release."""
    run_id = await office.left(office.accounting, by=office.anna)
    await office.withdraw()
    body = (await office.get(f"/runs/{run_id}", "anna@acme.test")).json()
    assert (body["contentHidden"], body["output"]) == (False, SECRET)


async def test_somebody_elses_words_do_not_hide_her_run_from_her(office: Office) -> None:
    run_id = await office.left(
        office.accounting, by=office.anna, acting_person_withheld="someone_elses_words"
    )
    await office.withdraw()
    body = (await office.get(f"/runs/{run_id}", "anna@acme.test")).json()
    assert body["contentHidden"] is False


async def test_a_release_opens_nobody_elses_run(office: Office) -> None:
    """D3: the areas only ever take away. Cleo may see accounting, but a
    colleague's conversation with the agent stays as visible as it was."""
    before = await office.left(by=office.anna)
    after = await office.left(office.accounting, by=office.anna)
    plain, marked = [
        await office.get(f"/runs/{run_id}", "cleo@acme.test") for run_id in (before, after)
    ]
    assert plain.status_code == marked.status_code
    async with office.world.app_session(office.world.tenant) as db:
        session = (await db.get_one(m.AgentRun, after)).context["chat_session_id"]
    r = await office.get(f"/chat/sessions/{session}/runs/{after}", "cleo@acme.test")
    assert r.status_code == 404


@pytest.mark.parametrize("days", [3, -1], ids=["in-review", "over"])
async def test_in_review_only_a_personal_login_hides(office: Office, days: int) -> None:
    """D6, D5."""
    await office.world.change(m.Agent, office.agent.id, data_rights_review_until=in_days(days))
    shared = await office.left(office.accounting)
    own = await office.left(office.own(office.anna))
    hidden = [
        (await office.get(f"/runs/{run_id}", "ben@acme.test")).json()["contentHidden"]
        for run_id in (shared, own)
    ]
    assert hidden == [days < 0, True]


async def test_no_release_opens_a_personal_login(office: Office) -> None:
    run_id = await office.left(office.own(office.anna))
    await office.world.release_agent(office.agent, "odoo", {"accounting"}, office.team)
    for who in ("ben@acme.test", "cleo@acme.test"):
        assert (await office.get(f"/runs/{run_id}", who)).json()["contentHidden"] is True
    assert (await office.get(f"/runs/{run_id}", "anna@acme.test")).json()["output"] == SECRET


async def test_no_list_of_runs_shows_hidden_content(office: Office) -> None:
    run_id = await office.left(office.accounting, task=SECRET)
    await office.file(run_id, "acme-overdue.txt")
    agent = office.agent.id
    for path in (
        "/runs",
        f"/agents/{agent}/runs",
        f"/agents/{agent}/live?allRuns=true",
        f"/agents/{agent}/workspace/files",
        "/reports",
    ):
        hidden = await office.get(path, "ben@acme.test")
        assert hidden.status_code == 200, (path, hidden.text)
        assert SECRET not in hidden.text, path
        assert "acme-overdue" not in hidden.text, path
        shown = await office.get(path, "anna@acme.test")
        assert SECRET in shown.text or "acme-overdue" in shown.text, path


async def test_a_limit_is_filled_with_visible_reports(office: Office) -> None:
    visible = await office.left()
    for _ in range(3):
        await office.left(office.accounting)
    rows = (await office.get("/reports?limit=1", "ben@acme.test")).json()
    assert [row["runId"] for row in rows] == [str(visible)]


async def test_the_activity_feed_follows_the_run(office: Office) -> None:
    """A line of a run may name what it worked on."""
    office.kind = "internal_agent"
    await office.call("search_records", READ_INVOICES)
    await office.goes_on()
    await office.file(office.run_id, "acme-overdue.txt")
    read = await office.call(READ_RUN_FILE.name, {"filename": "acme-overdue.txt"})
    assert SECRET in read.text
    async with office.world.app_session(office.world.tenant) as db:
        lines = list(await db.scalars(select(m.ActivityEvent)))
        assert lines and {line.run_id for line in lines} == {office.run_id}
    assert (await office.get("/activity", "ben@acme.test")).json() == []
    assert len((await office.get("/activity", "anna@acme.test")).json()) == len(lines)


async def test_the_memory_page_follows_the_run(office: Office) -> None:
    await office.note(await office.left(office.accounting))
    plain = await office.note(await office.left(), "Greet politely")
    path = f"/agents/{office.agent.id}/memory"
    rows = (await office.get(path, "ben@acme.test")).json()["records"]
    assert [row["id"] for row in rows] == [str(plain)]
    assert len((await office.get(path, "anna@acme.test")).json()["records"]) == 2


# ------------------------------------------------------------------------- files


async def test_read_run_file_refuses_a_file_from_a_blocked_area(office: Office) -> None:
    file_run = await office.left(office.accounting)
    await office.file(file_run)
    reading = await office.asked_by(office.ben)
    for name in ("report.txt", "nothing.txt"):
        refused = await office.tool(reading, READ_RUN_FILE.name, filename=name)
        assert refused == f"ERROR: no such file: {name}"
    named = await office.tool(
        reading, READ_RUN_FILE.name, filename="report.txt", run_id=str(file_run)
    )
    assert named == "ERROR: no such file: report.txt"
    allowed = await office.asked_by(office.anna)
    assert SECRET in await office.tool(allowed, READ_RUN_FILE.name, filename="report.txt")
    assert await office.areas(allowed) == [office.accounting]


async def test_a_hidden_file_does_not_shadow_a_readable_one(office: Office) -> None:
    readable = await office.left()
    await office.file(readable)
    await office.file(await office.left(office.accounting))
    reading = await office.asked_by(office.ben)
    assert SECRET in await office.tool(reading, READ_RUN_FILE.name, filename="report.txt")
    assert await office.areas(reading) == []


async def test_a_file_download_follows_the_run(
    office: Office, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def stored(_key: str) -> bytes:
        return SECRET.encode()

    monkeypatch.setattr("oc8.storage.s3.get_object", stored)
    file_id = await office.file(await office.left(office.accounting))
    missing = await office.get(f"/files/{uuid.uuid4()}", "ben@acme.test")
    refused = await office.get(f"/files/{file_id}", "ben@acme.test")
    assert (refused.status_code, refused.json()) == (404, missing.json())
    allowed = await office.get(f"/files/{file_id}", "anna@acme.test")
    assert (allowed.status_code, allowed.text) == (200, SECRET)


# ------------------------------------------------------------- notes and lessons


async def test_a_note_from_accounting_is_not_recalled_for_someone_without_it(
    office: Office,
) -> None:
    await office.note(await office.left(office.accounting))
    assert SECRET not in await office.recalled(person(office.ben))
    assert SECRET in await office.recalled(person(office.anna))
    searching = await office.asked_by(office.ben)
    assert SECRET not in await office.tool(searching, SEARCH_MEMORY.name, query=SECRET)
    searching = await office.asked_by(office.anna)
    assert SECRET in await office.tool(searching, SEARCH_MEMORY.name, query=SECRET)
    # What it makes of the note holds what the note holds.
    assert await office.areas(searching) == [office.accounting]


async def test_a_note_is_recalled_for_whom_the_agent_was_released_to(office: Office) -> None:
    await office.note(await office.left(office.accounting))
    await office.world.release_agent(office.agent, "odoo", {"accounting"}, office.team)
    assert SECRET in await office.recalled(person(office.ben))


async def test_a_note_read_with_a_personal_login_is_recalled_for_that_member_only(
    office: Office,
) -> None:
    await office.note(await office.left(office.own(office.anna)))
    await office.world.release_agent(office.agent, "odoo", {"accounting"}, office.team)
    assert SECRET in await office.recalled(person(office.anna))
    for asker in (person(office.ben), person(office.cleo), AUTOMATIC, UNIDENTIFIED):
        assert SECRET not in await office.recalled(asker)


async def test_who_gets_a_shared_note_when_nobody_or_a_stranger_asks(office: Office) -> None:
    await office.note(await office.left(office.accounting))
    await office.note(await office.left(), "Greet Acme politely")
    everything = await office.recalled(AUTOMATIC, "Acme")
    assert SECRET in everything and "politely" in everything
    stranger = await office.recalled(UNIDENTIFIED, "Acme")
    assert SECRET not in stranger and "politely" in stranger


async def test_in_review_a_shared_note_is_recalled_and_a_personal_one_is_not(
    office: Office,
) -> None:
    await office.world.change(m.Agent, office.agent.id, data_rights_review_until=in_days(3))
    await office.note(await office.left(office.accounting))
    await office.note(await office.left(office.own(office.anna)), "Anna's Acme discount")
    found = await office.recalled(person(office.ben), "Acme")
    assert SECRET in found and "discount" not in found


async def test_hidden_notes_do_not_use_up_the_limit(office: Office) -> None:
    await office.note(await office.left(), "Acme pays late")
    source = await office.left(office.accounting)
    for i in range(25):
        await office.note(source, f"Acme {i}")
    assert "pays late" in await office.recalled(person(office.ben), "Acme")


async def test_a_learned_lesson_inherits_the_areas_of_its_run(office: Office) -> None:
    source = await office.left(office.accounting)
    record_id = await office.note(source, origin="learned", reason="x")
    async with office.world.app_session(office.world.tenant) as db:
        record = await db.get_one(m.MemoryRecord, record_id)
        assert record.record_metadata["data_areas"] == [office.accounting]
    assert SECRET not in await office.recalled(person(office.ben))
    assert SECRET in await office.recalled(person(office.anna))


async def test_a_reworded_lesson_keeps_the_areas_of_all_its_sources(office: Office) -> None:
    old_id = await office.note(await office.left(office.accounting), origin="learned", reason="x")
    sales = f"{office.system}:sales"
    later, third = await office.left(sales), await office.left(office.own(office.anna))
    async with office.world.app_session(office.world.tenant) as db:
        new = await supersede_lesson(
            db,
            agent=await db.get_one(m.Agent, office.agent.id),
            old=await db.get_one(m.MemoryRecord, old_id),
            lesson=Lesson(text="Check Acme first", reason="y"),
            source_run_id=later,
            member_id=None,
            local_only=False,
            also_from=[third],
        )
        assert new.record_metadata["data_areas"] == sorted(
            [office.accounting, sales, office.own(office.anna)]
        )


async def test_only_the_router_says_whose_data_a_note_holds(office: Office) -> None:
    forged = {"data_areas": ["forged:x"]}
    marked = await office.note(await office.left(office.accounting), metadata=dict(forged))
    plain = await office.note(await office.left(), metadata=dict(forged))
    async with office.world.app_session(office.world.tenant) as db:
        held = [
            (await db.get_one(m.MemoryRecord, i)).record_metadata.get("data_areas")
            for i in (marked, plain)
        ]
    assert held == [[office.accounting], None]


async def test_the_memory_tool_notes_its_run(office: Office) -> None:
    writing = await office.left(office.accounting, by=office.anna)
    await office.tool(writing, "memory_write", content=SECRET, tier="agent")
    async with office.world.app_session(office.world.tenant) as db:
        [record] = list(await db.scalars(select(m.MemoryRecord)))
        assert record.source_run_id == writing
        assert record.record_metadata["data_areas"] == [office.accounting]


# -------------------------------------------------------------------- delegation


@pytest.mark.parametrize("succeeded", [True, False])
async def test_a_sub_runs_areas_reach_the_run_that_delegated(
    office: Office, succeeded: bool
) -> None:
    """Also when it failed: the woken run reads its last words, too."""
    w = office.world
    bob = await office.new_agent(office.team)
    sub_id = await office.delegated(bob)
    parent = office.run_id
    office.run_id = sub_id
    await office.call("search_records", READ_INVOICES)
    async with w.app_session(w.tenant) as db:
        sub = await db.get_one(m.AgentRun, sub_id)
        delegating = await db.get_one(m.AgentRun, parent)
        sub.state = "done" if succeeded else "failed"
        wake_id = await _maybe_wake_parent(
            db,
            repo=RunRepository(db),
            tenant_id=w.tenant,
            parent_task_id=delegating.task_id,
            delegation_depth=1,
            finished_agent_id=bob.id,
            sub_task_label="x",
            output=SECRET,
            succeeded=succeeded,
            mcp_conn=None,
            finished_run_id=sub_id,
        )
        assert wake_id is not None
    assert await office.areas(parent) == [office.accounting]
    assert await office.areas(wake_id) == [office.accounting]


async def test_a_conversations_next_run_holds_what_it_was_told(office: Office) -> None:
    """It starts with what earlier runs wrote to the same customer."""
    w = office.world
    first = await office.left(office.accounting)
    ref = {"source": "whatsapp.message", "login_id": str(office.org_login), "key": "49123"}
    async with w.app_session(w.tenant) as db:
        for key, run_id in (("49123", first), ("49999", await office.left("s:other"))):
            await record(
                db,
                tenant_id=w.tenant,
                source=ref["source"],
                login_id=office.org_login,
                ref=ConversationRef(key, SECRET),
                direction="out",
                run_id=run_id,
            )
    async with w.app_session(w.tenant) as db:
        run = await RunRepository(db).create(
            tenant_id=w.tenant,
            agent_id=office.agent.id,
            context={"task": "and now?", "conversation": ref},
            source="webhook",
        )
        next_id = run.id
    # And that somebody outside wrote it.
    assert set(await office.areas(next_id)) == {office.accounting, OUTSIDE_WORDS}


async def test_the_run_is_free_while_the_model_thinks(
    office: Office, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The first step recalls notes, and with them what they hold."""
    await office.note(await office.left(office.accounting))
    async with office.world.app_session(office.world.tenant) as db:
        run = await db.get_one(m.AgentRun, office.run_id)
        run.context = {**run.context, "task": SECRET}
    during: list[list[str]] = []

    async def complete(*_a: Any, **_kw: Any) -> CompletionResult:
        async with office.world.app_session(office.world.tenant) as db:
            await db.execute(text("SET LOCAL lock_timeout = '2s'"))
            run = await db.get_one(m.AgentRun, office.run_id, with_for_update=True)
            during.append(run.context.get("data_areas", []))
        return CompletionResult(
            text="Done.",
            tool_calls=[],
            usage=Usage(tokens_in=1, tokens_out=1),
            stop_reason="stop",
            provider="fake",
            model="fake",
        )

    monkeypatch.setattr(
        "oc8.api.v1.internal_agent.stream_completion_with_fallback", _as_stream(complete)
    )
    [step] = await office._post(f"/api/v1/internal/agent/{office.run_id}/step", [{}])
    assert step["done"] is True
    assert during == [[office.accounting]]
    assert await office.areas(office.run_id) == [office.accounting]


async def test_a_schedules_creator_is_a_reader_like_any_other(office: Office) -> None:
    """What a schedule read was read for nobody's rights, so the run being
    somebody's opens nothing to them."""
    office.run_id = await office.scheduled()
    await office.call("search_records", READ_INVOICES)
    async with office.world.app_session(office.world.tenant) as db:
        run = await db.get_one(m.AgentRun, office.run_id)
        assert run.context["data_areas"] == [office.accounting]
        assert run.context["data_areas_unasked"] is True
        run.context = {**run.context, **CONTENT, "on_behalf_of": str(office.ben)}
    body = (await office.get(f"/runs/{office.run_id}", "ben@acme.test")).json()
    assert body["contentHidden"] is True


async def test_the_next_turn_of_a_chat_holds_what_the_chat_was_told(office: Office) -> None:
    first = await office.left(office.accounting, by=office.anna)
    async with office.world.app_session(office.world.tenant) as db:
        session = (await db.get_one(m.AgentRun, first)).context["chat_session_id"]
        db.add(
            m.ChatMessage(
                tenant_id=office.world.tenant,
                session_id=uuid.UUID(session),
                role="assistant",
                content=SECRET,
                run_id=first,
            )
        )
        await db.flush()
        run = await RunRepository(db).create(
            tenant_id=office.world.tenant,
            agent_id=office.agent.id,
            context={"task": "and now?", "chat_session_id": session},
            source="chat",
        )
        next_id = run.id
    assert await office.areas(next_id) == [office.accounting]


async def test_reading_contacts_too_needs_both_rights(office: Office) -> None:
    await office.world.release(office.finance, "odoo", {"contacts"})
    await office.call("search_records", READ_INVOICES)
    await office.goes_on()
    await office.call("search_records", READ_CONTACTS)
    areas = await office.areas(office.run_id)
    assert areas == [office.accounting, f"{office.system}:contacts"]
    assert json.dumps(areas)  # plain strings, as stored

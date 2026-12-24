"""An agent released to a department for a whole system opens to it what that
agent read there by itself, on the pages of its runs, also what no area lists
(R135). Nothing else: no other agent's read, no member's own login, and no
release for some areas or for people from outside does it."""

from __future__ import annotations

import uuid
from typing import Any

import pytest
from sqlalchemy import event, select

from oc8 import models as m
from oc8.connections.confirmation import stamp_binding
from oc8.connections.login import _released_to
from oc8.data_rights import touched
from oc8.data_rights.asker import AUTOMATIC
from oc8.data_rights.results import (
    board_rows_seen_by,
    content_audience,
    flow_start_hidden,
    hidden_runs,
    readable_runs,
    tasks_hidden,
)
from oc8.memory.router import retrieve_context, write_memory
from oc8.runtime.executor import _maybe_wake_parent
from oc8.runtime.repository import RunRepository
from tests.connections.helpers import credential_row
from tests.data_rights.gates import READ_INVOICES
from tests.data_rights.rights import ALL_ODOO, custom, in_days, odoo
from tests.data_rights.test_touched import CONTENT, SECRET, Office, office

__all__ = ["office"]

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("shipped_capas", "redis_url")]

#: A model the shipped mapping lists in no area.
UNPLACED = {"model": "x_studio.thing", "fields": ["name"]}
BEN, ANNA = "ben@acme.test", "anna@acme.test"


async def _finished(o: Office, run_id: uuid.UUID) -> uuid.UUID:
    async with o.world.app_session(o.world.tenant) as db:
        run = await db.get_one(m.AgentRun, run_id)
        run.context = {**run.context, **CONTENT}
        run.state = "done"
    return run_id


async def _schedule_read(o: Office, arguments: dict[str, Any] = UNPLACED) -> uuid.UUID:
    """A schedule's run of Nora's that read through the real gate."""
    o.run_id = await o.scheduled()
    calls = len(o.bridge.calls)
    await o.call("search_records", arguments)
    assert len(o.bridge.calls) == calls + 1
    return await _finished(o, o.run_id)


async def _hidden(o: Office, run_id: uuid.UUID, who: str = BEN) -> bool:
    r = await o.get(f"/runs/{run_id}", who)
    assert r.status_code == 200, r.text
    assert (SECRET in r.text) is not r.json()["contentHidden"]
    # The same rule as a query, and for the live page.
    async with o.world.app_session(o.world.tenant) as db:
        member = await db.scalar(select(m.OrgMember.id).where(m.OrgMember.subject == who))
        this = m.AgentRun.id == run_id
        readable = await readable_runs(db, this, member_id=member)
        found = await db.scalar(select(m.AgentRun.id).where(this, readable))
        audience = await content_audience(db, run_id)
    assert (found is None) is r.json()["contentHidden"]
    assert (audience is not None and member not in audience) is r.json()["contentHidden"]
    return bool(r.json()["contentHidden"])


async def _whole(o: Office, agent: m.Agent | None = None, team: uuid.UUID | None = None) -> None:
    await o.world.release_agent(agent or o.agent, "odoo", {"all"}, team or o.team)


async def test_a_schedule_that_read_what_no_area_lists_is_visible_again(office: Office) -> None:
    await office.world.release(office.team, "odoo", ALL_ODOO)
    run_id = await _schedule_read(office)
    assert await office.areas(run_id) == [f"{office.system}:?"]
    assert await _hidden(office, run_id)
    await _whole(office)
    assert not await _hidden(office, run_id)


async def test_what_an_area_lists_too(office: Office) -> None:
    run_id = await _schedule_read(office, READ_INVOICES)
    assert await _hidden(office, run_id)
    await _whole(office)
    assert not await _hidden(office, run_id)


@pytest.mark.parametrize(
    "case", ["some_areas", "outside_only", "other_team", "other_agent", "agent_gone", "shared_name"]
)
async def test_nothing_less_opens_a_page(office: Office, case: str) -> None:
    w = office.world
    run_id = await _schedule_read(office)
    if case == "some_areas":
        await w.release_agent(office.agent, "odoo", ALL_ODOO, office.team)
    elif case == "outside_only":
        await w.release_agent(office.agent, "odoo", {"all"}, None)
    elif case == "other_team":
        await _whole(office, team=office.finance)
    elif case == "other_agent":
        await _whole(office, await office.new_agent(office.team))
    else:
        await _whole(office)
        assert not await _hidden(office, run_id)
        if case == "agent_gone":
            await w.change(m.Agent, office.agent.id, deleted_at=in_days(0))
            async with w.app_session(w.tenant) as db:
                run = await db.get_one(m.AgentRun, run_id)
                assert await hidden_runs(db, [run], member_id=office.ben) == {run_id}
            return
        await w.system(custom(w.tenant, "odoo"))
    assert await _hidden(office, run_id)


async def test_never_what_a_members_own_login_read(office: Office) -> None:
    await _whole(office)
    run_id = await _schedule_read(office)
    async with office.world.app_session(office.world.tenant) as db:
        run = await db.get_one(m.AgentRun, run_id)
        await touched.note_areas(
            db,
            run,
            tool_key=office.system,
            areas=frozenset(),
            own_account=True,
            owner=office.anna,
        )
    assert await _hidden(office, run_id)


async def test_nor_when_it_was_noted_by_its_area(office: Office) -> None:
    """The agent works on Anna's own login and may tell people from outside
    everything there: such a read is noted by its area, and the page still
    stays closed."""
    w = office.world
    hers = await credential_row(w.app_session, w.tenant, owner=office.anna, name="Hers")
    await office.fixed_login(office.agent, hers)
    async with w.app_session(w.tenant) as db:
        [row] = await db.scalars(select(m.AgentToolAccess))
        agent = await db.get_one(m.Agent, office.agent.id)
        await stamp_binding(db, row, agent, confirmed_by=office.anna)
    await w.release_agent(office.agent, "odoo", {"all"}, None)
    await _whole(office)
    office.run_id = await office.outsider()
    await office.call("search_records", READ_INVOICES)
    assert office.bridge.logins == [hers]
    assert office.accounting in await office.areas(office.run_id)
    await _finished(office, office.run_id)
    assert await _hidden(office, office.run_id)


async def _delegated(o: Office, *, bob_reads: bool) -> tuple[m.Agent, uuid.UUID, uuid.UUID]:
    """Nora's schedule read, then Bob worked for her. Her run and his."""
    w = o.world
    bob = await o.new_agent(o.team)
    o.run_id = parent = await o.scheduled()
    await o.call("search_records", READ_INVOICES)
    o.run_id = sub = await o.delegated(bob)
    if bob_reads:
        await o.call("search_records", UNPLACED)
    async with w.app_session(w.tenant) as db:
        delegating = await db.get_one(m.AgentRun, parent)
        (await db.get_one(m.AgentRun, sub)).state = "done"
        await _maybe_wake_parent(
            db,
            repo=RunRepository(db),
            tenant_id=w.tenant,
            parent_task_id=delegating.task_id,
            delegation_depth=1,
            finished_agent_id=bob.id,
            sub_task_label="x",
            output=SECRET,
            succeeded=True,
            mcp_conn=None,
            finished_run_id=sub,
        )
    return bob, await _finished(o, parent), await _finished(o, sub)


async def test_never_what_another_agent_read_for_it(office: Office) -> None:
    bob, hers, his = await _delegated(office, bob_reads=True)
    await _whole(office)
    assert await _hidden(office, hers) and await _hidden(office, his)
    # Each page is of one agent: the other's release adds nothing to it.
    await _whole(office, bob)
    assert await _hidden(office, hers) and await _hidden(office, his)


async def test_her_own_read_stays_hers_after_somebody_worked_for_her(office: Office) -> None:
    _, hers, his = await _delegated(office, bob_reads=False)
    await _whole(office)
    assert not await _hidden(office, hers)
    # Bob was told what Nora read; he is not released.
    assert await _hidden(office, his)


@pytest.mark.parametrize("by_bob", [False, True], ids=["hers", "bobs"])
async def test_a_note_says_who_read_it(office: Office, by_bob: bool) -> None:
    """A schedule recalls its notes on every run."""
    w = office.world
    nora = office.agent
    if by_bob:
        office.agent = await office.new_agent(office.team)
    source = await _schedule_read(office)
    async with w.app_session(w.tenant) as db:
        await write_memory(
            db,
            tenant_id=w.tenant,
            agent=await db.get_one(m.Agent, office.agent.id),
            tier="department",
            content=SECRET,
            source_run_id=source,
        )
    office.agent = nora
    now = await office.scheduled()
    async with w.app_session(w.tenant) as db:
        found = await retrieve_context(
            db,
            tenant_id=w.tenant,
            agent=await db.get_one(m.Agent, nora.id),
            frame={"memory": {"department": ["read"]}},
            query_text=SECRET,
            model_locality="local",
            asker=AUTOMATIC,
            run=await db.get_one(m.AgentRun, now),
        )
        assert SECRET in found
    await _finished(office, now)
    await _whole(office)
    assert await _hidden(office, now) is by_bob


async def test_an_entry_without_a_reader_is_nobodys(office: Office) -> None:
    await _whole(office)
    assert await _hidden(office, await office.left(f"{office.system}:?"))


async def test_a_caller_names_no_reader(office: Office) -> None:
    async with office.world.app_session(office.world.tenant) as db:
        run = await RunRepository(db).create(
            tenant_id=office.world.tenant,
            agent_id=office.agent.id,
            context={"task": "x", "data_areas_read_by": [f"{office.agent.id} {office.system}:?"]},
            source="cron",
        )
        assert "data_areas_read_by" not in run.context


async def test_every_reader_of_runs_follows(
    office: Office, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def stored(_key: str) -> bytes:
        return SECRET.encode()

    monkeypatch.setattr("oc8.storage.s3.get_object", stored)
    w = office.world
    run_id = await _schedule_read(office)
    async with w.app_session(w.tenant) as db:
        run = await db.get_one(m.AgentRun, run_id)
        mark = touched.stored_mark(run.context)
        task_id = run.task_id
        board = m.DataBoard(
            tenant_id=w.tenant,
            department_id=office.team,
            title="b",
            spec={},
        )
        db.add(board)
        await db.flush()
        batch = m.DataBoardBatch(
            tenant_id=w.tenant,
            board_id=board.id,
            dataset="d",
            as_of=in_days(0),
            row_count=1,
            run_id=run_id,
            data_rights=mark,
        )
        db.add(batch)
    file_id = await office.file(run_id, "acme-overdue.txt")
    async with w.app_session(w.tenant) as db:
        (await db.get_one(m.FileAttachment, file_id)).data_rights = mark

    async def shown() -> dict[str, bool]:
        agent = office.agent.id
        found: dict[str, bool] = {}
        for path in (
            f"/agents/{agent}/runs",
            f"/agents/{agent}/live?allRuns=true",
            f"/agents/{agent}/workspace/files",
            "/reports",
            f"/files/{file_id}",
        ):
            text = (await office.get(path, BEN)).text
            found[path] = SECRET in text or "acme-overdue" in text
        found["activity"] = (await office.get("/activity", BEN)).json() != []
        async with w.app_session(w.tenant) as db:
            mine = m.DataBoardBatch.id == batch.id
            seen = await board_rows_seen_by(db, mine, member_id=office.ben)
            rows = select(m.DataBoardBatch.id).where(mine, seen)
            found["board"] = await db.scalar(rows) is not None
            found["task"] = not await tasks_hidden(db, m.Task.id == task_id, member_id=office.ben)
        return found

    before = await shown()
    assert not any(before.values()), before
    await _whole(office)
    after = await shown()
    if not after["activity"]:  # a schedule's gateway call writes no line
        after.pop("activity")
    assert all(after.values()), after


async def test_the_event_a_flow_started_with_follows_whom_it_is_for(office: Office) -> None:
    w = office.world
    bob = await office.new_agent(office.team)
    entry = f"{office.system}:?"

    async def hidden(*agents: m.Agent | None) -> bool:
        readers = frozenset[str]().union(
            *(touched.read_by(a.id if a else None, [entry]) for a in agents)
        )
        mark = touched.Mark(
            frozenset({entry}), agents=frozenset(a.id for a in agents if a), readers=readers
        )
        flow_run = m.FlowRun(
            id=uuid.uuid4(), tenant_id=w.tenant, context={"__data_areas": mark.stored()}
        )
        async with w.app_session(w.tenant) as db:
            return await flow_start_hidden(db, flow_run, member_id=office.ben)

    assert await hidden(office.agent)
    await _whole(office)
    assert not await hidden(office.agent)
    for agents in ((bob,), (office.agent, bob), (office.agent, None), ()):
        assert await hidden(*agents)


async def test_a_long_list_asks_no_more_than_a_short_one(office: Office) -> None:
    w = office.world
    await _whole(office)
    ids = [await _schedule_read(office) for _ in range(5)]
    asked: list[int] = []
    for some in (ids[:1], ids):
        async with w.app_session(w.tenant) as db:
            runs = [await db.get_one(m.AgentRun, one) for one in some]
            statements: list[str] = []
            connection = (await db.connection()).sync_connection
            assert connection is not None
            event.listen(
                connection,
                "before_cursor_execute",
                lambda *a, said=statements: said.append(str(a[2])),
            )
            assert await hidden_runs(db, runs, member_id=office.ben) == frozenset()
            asked.append(len(statements))
    assert asked[0] == asked[1]


async def test_the_system_it_was_made_for_only(office: Office) -> None:
    """Released for everything of another system."""
    await office.world.system(custom(office.world.tenant))
    await office.world.release_agent(office.agent, "billing", {"all"}, office.team)
    assert await _hidden(office, await _schedule_read(office))
    assert odoo(office.world.tenant).name == "odoo"


async def test_all_departments_opens_no_page(office: Office) -> None:
    """R138: neither what is released to a department nor through an agent,
    also for the live page and the login an agent uses for them."""
    w = office.world
    boss = await w.person("boss@acme.test", all_departments=True)
    await w.release(office.team, "odoo", {"accounting"})
    await _whole(office)
    for arguments in (READ_INVOICES, UNPLACED):
        assert await _hidden(office, await _schedule_read(office, arguments), "boss@acme.test")
    async with w.app_session(w.tenant) as db:
        agent = await db.get_one(m.Agent, office.agent.id)
        conn = await db.get_one(m.McpConnection, office.conn.id)
        assert not await _released_to(db, agent, conn, boss)
        assert await _released_to(db, agent, conn, office.ben)

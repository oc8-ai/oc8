"""Work told of a member's own appointments or mails is not part of the company
backup, whoever did it: what Oscar read is theirs alone, also once he handed it on
(`oc8.backup.oscar`)."""

from __future__ import annotations

import asyncio
import gzip
import re
import sys
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from typing import Any

import pytest
from sqlalchemy import cast, select, text, update
from sqlalchemy.dialects import postgresql
from sqlalchemy.dialects.postgresql import JSONB

from oc8 import models as m
from oc8.agent.assistant import get_or_create_assistant
from oc8.backup import oscar
from oc8.backup.service import restore_from_archive
from oc8.backup.tables import table_by_name
from oc8.collab.flow_context import FLOW_ROOT_KEY
from oc8.data_rights.touched import AREAS_KEY, FLOW_AREAS_KEY
from oc8.world.own import OWN_MARK
from tests.backup.test_oscar_chats_stay_out import (
    _NOW,
    _ONLY_OSCAR,
    _add,
    _conversation,
    _export,
    _read,
)
from tests.conftest import AppSessionFactory

pytestmark = pytest.mark.asyncio

OWN = "OWNMARK5d21"
PLAIN = "PLAINMARK91bc"


@dataclass
class World:
    tenant: uuid.UUID
    #: Every row seeded, by table: of the work that was told of them, and of other work.
    own: dict[str, list[uuid.UUID]]
    plain: dict[str, list[uuid.UUID]]


async def _work(
    db: Any, seeded: dict[str, list[uuid.UUID]], mark: str, areas: list[str], **who: Any
) -> None:
    """All that a chat with an ordinary agent leaves behind, and what goes on from its run:
    a flow, a handoff nobody has begun on yet, and a second agent's work."""
    tenant, agent, department = who["tenant"], who["agent"], who["department"]
    chat = await _conversation(db, seeded, mark=mark, **who)
    for table in _ONLY_OSCAR:
        for row_id in seeded.pop(table):
            t = table_by_name(table)
            await db.execute(t.delete().where(t.c.id == row_id))
    flow = uuid.uuid4()
    marked = {AREAS_KEY: areas}

    async def add(table: str, **given: Any) -> uuid.UUID:
        return await _add(db, seeded, table, mark, tenant_id=tenant, **given)

    async def run(**given: Any) -> uuid.UUID:
        return await add("agent_run", agent_id=agent, **given)

    async def task(**given: Any) -> uuid.UUID:
        given = {"state": "done", "delegation_depth": 0, **given}
        return await add("task", department_id=department, assigned_agent_id=agent, **given)

    async def card(**given: Any) -> None:
        more = {"action_type": "tool_send", "status": "pending", "related_links": []}
        await add("approval_request", department_id=department, **{**more, **given})

    async def handed(**given: Any) -> uuid.UUID:
        to = await task()
        # Its work has not begun: nothing says yet what it was told.
        await run(task_id=to, state="queued", source="handoff", context={"task": mark})
        return await add(
            "handoff",
            handoff_type_id=uuid.uuid4(),
            source_department_id=department,
            target_department_id=department,
            target_task_id=to,
            status="accepted",
            gate="auto",
            attachments=[],
            **{"created_by": uuid.uuid4(), **given},
        )

    await db.execute(
        update(m.AgentRun)
        .where(m.AgentRun.id == chat["run"])
        .values(context=m.AgentRun.context.op("||")(cast(marked, JSONB)))
    )
    await db.execute(
        update(m.ActivityEvent)
        .where(m.ActivityEvent.id == seeded["activity_event"][-1])
        .values(run_id=chat["run"])
    )
    # What names its task alone, and what a second agent made of it.
    await card(agent_id=agent, task_id=chat["task"], payload={})
    second = await task(parent_task_id=chat["task"])
    context = {"task": mark, "parent_run_id": str(chat["run"]), **marked}
    await run(task_id=second, state="done", source="delegation", context=context)
    # One whose run is gone.
    if mark == OWN:
        await task(parent_task_id=second)
    await handed(source_task_id=chat["task"])
    # One made through the API, where the agent need not say in which work.
    await handed(created_by=agent)

    # A stage of a flow was told of it, and so was the flow by what started it.
    stage = {"stages": {"a": {"run_id": str(chat["run"]), "output": mark}}}
    await add("flow_run", id=flow, flow_version_id=uuid.uuid4(), status="running", context=stage)
    context = {"task": mark, FLOW_ROOT_KEY: str(flow), **marked}
    await run(task_id=await task(), state="done", source="flow", context=context)
    begun = {"event": {"summary": mark}, FLOW_AREAS_KEY: marked}
    begun_id = await add("flow_run", flow_version_id=uuid.uuid4(), status="running", context=begun)
    for flow_run in (flow, begun_id):
        await card(
            agent_id=None,
            action_type="flow_approval",
            payload={"flow_run_id": str(flow_run), "stage_id": "b"},
        )
        await handed(flow_run_id=flow_run)
    await db.execute(
        update(m.AgentBatch)
        .where(m.AgentBatch.id == seeded["agent_batch"][-1])
        .values(flow_run_id=flow)
    )
    # Rows that say it themselves, by a run that does not.
    silent = await run(state="done", source="cron", context={"task": PLAIN})
    if mark == OWN:
        seeded["agent_run"].pop()
        await db.execute(
            update(m.AgentRun).where(m.AgentRun.id == silent).values(messages=[], cursor=None)
        )
    await add(
        "file_attachment",
        owner_type="agent_run",
        owner_id=silent,
        content_type="text/plain",
        size_bytes=3,
        is_image=False,
        data_rights=marked,
    )
    await add(
        "world_note",
        system_key="odoo",
        target="t",
        entity="res.partner",
        record_id="8",
        by_agent=True,
        agent_id=agent,
        run_id=silent,
        data_rights=marked,
    )
    boards = select(m.DataBoard.id).where(m.DataBoard.tenant_id == tenant).limit(1)
    rows = {"board_id": await db.scalar(boards), "dataset": "d", "as_of": _NOW, "run_id": silent}
    batch = await add("data_board_batch", row_count=1, data_rights=marked, **rows)
    await add("data_board_record", batch_id=batch, recorded_at=_NOW, **rows)


@pytest.fixture
async def world(app_session: AppSessionFactory) -> World:
    return await _organisation(app_session)


async def _organisation(app_session: AppSessionFactory) -> World:
    tenant = uuid.uuid4()
    own: dict[str, list[uuid.UUID]] = {}
    plain: dict[str, list[uuid.UUID]] = {}
    async with app_session(tenant) as db:
        db.add(
            m.Organization(id=tenant, slug=f"acme-{tenant.hex[:8]}", name="Acme GmbH", region="eu")
        )
        await db.flush()
        await get_or_create_assistant(db, tenant_id=tenant)
        dept = m.Department(tenant_id=tenant, name="Sales", frame={})
        db.add(dept)
        await db.flush()
        nora = m.Agent(tenant_id=tenant, department_id=dept.id, name="Nora")
        tom = m.Agent(tenant_id=tenant, department_id=dept.id, name="Tom")
        mona = m.OrgMember(tenant_id=tenant, subject="mona", subject_uuid=uuid.uuid4())
        db.add_all([nora, tom, mona])
        await db.flush()
        who = {"tenant": tenant, "department": dept.id, "member": mona.id}
        await _work(db, own, OWN, ["odoo/contacts", OWN_MARK(mona.id)], agent=nora.id, **who)
        await _work(db, plain, PLAIN, ["odoo/contacts"], agent=tom.id, **who)
        await _add(
            db,
            own,
            "memory_record",
            OWN,
            tenant_id=tenant,
            store_id=await db.scalar(
                select(m.MemoryStore.id).where(m.MemoryStore.owner_id == nora.id)
            ),
            written_by=nora.id,
            metadata={AREAS_KEY: [OWN_MARK(mona.id)]},
            origin="learned",
            status="approved",
        )
    # That the agent was tested: its settings and a verdict's count, no word of a chat.
    del own["agent_test_suite_run"]
    return World(tenant, own, plain)


async def test_no_row_of_it_is_in_the_archive(app_session: AppSessionFactory, world: World) -> None:
    data = await _export(app_session, world.tenant)
    _, tables = _read(data)
    there = {name: {uuid.UUID(row["id"]) for row in rows} for name, rows in tables.items()}
    left = {name: len(there[name] & {*ids}) for name, ids in world.own.items()}
    assert {name: n for name, n in left.items() if n} == {}
    raw = gzip.decompress(data).decode("utf-8", "replace")
    assert OWN not in raw
    # Nor is one of them named by what stays.
    ids = {str(i) for of_table in world.own.values() for i in of_table}
    assert ids.isdisjoint(re.findall(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", raw))


async def test_other_work_stays_in_whole(app_session: AppSessionFactory, world: World) -> None:
    _, tables = _read(await _export(app_session, world.tenant))
    for name, ids in world.plain.items():
        assert {str(i) for i in ids} <= {row["id"] for row in tables[name]}, name
    assert set(world.plain) >= {"agent_run", "task", "flow_run", "handoff", "clarification"}


async def test_it_can_be_restored(app_session: AppSessionFactory, world: World) -> None:
    data = await _export(app_session, world.tenant)
    async with app_session(world.tenant) as db:
        await restore_from_archive(
            db,
            tenant_id=world.tenant,
            archive_bytes=data,
            passphrase=None,
            actor_type="operator",
            actor_id=None,
        )
    async with app_session(world.tenant) as db:
        await db.execute(text("SET CONSTRAINTS ALL IMMEDIATE"))
        for name, ids in world.plain.items():
            t = table_by_name(name)
            found = set(await db.scalars(select(t.c.id).where(t.c.tenant_id == world.tenant)))
            assert {*ids} <= found, name
            assert found.isdisjoint(world.own.get(name, ())), name
        known = {
            name: set(await db.scalars(select(table_by_name(name).c.id)))
            for name in ("task", "agent_run", "flow_run", "chat_session")
        }
        for table, column, target in (
            ("agent_run", "task_id", "task"),
            ("chat_session", "task_id", "task"),
            ("task", "parent_task_id", "task"),
            ("tool_invocation", "task_id", "task"),
            ("approval_request", "task_id", "task"),
            ("handoff", "source_task_id", "task"),
            ("handoff", "target_task_id", "task"),
            ("handoff", "flow_run_id", "flow_run"),
            ("agent_batch", "flow_run_id", "flow_run"),
            ("chat_message", "run_id", "agent_run"),
            ("activity_event", "run_id", "agent_run"),
            ("chat_message", "session_id", "chat_session"),
        ):
            refs = set(await db.scalars(select(table_by_name(table).c[column]))) - {None}
            assert refs <= known[target], (table, column)


async def test_a_task_oscar_handed_on_whose_run_is_gone_stays_out(
    app_session: AppSessionFactory, world: World
) -> None:
    """Its parent stays out, and without that nothing says any more that nobody may read
    its title (`results.tasks_hidden`). One that still has its run, or its parent, stays."""
    async with app_session(world.tenant) as db:
        oscar = await get_or_create_assistant(db, tenant_id=world.tenant)
        nora = await db.scalar(select(m.Agent).where(m.Agent.name == "Nora"))
        assert nora is not None

        def task(title: str, agent: m.Agent, parent: uuid.UUID | None = None) -> m.Task:
            return m.Task(
                id=uuid.uuid4(),
                tenant_id=world.tenant,
                department_id=agent.department_id,
                assigned_agent_id=agent.id,
                title=title,
                state="failed",
                parent_task_id=parent,
            )

        his, plain = task("his", oscar), task("plain", nora)
        lost, worked = task("LOST-1", nora, his.id), task("worked", nora, his.id)
        below, beside = task("LOST-2", nora, lost.id), task("beside", nora, plain.id)
        db.add_all([his, plain, lost, worked, below, beside])
        db.add(
            m.AgentRun(
                tenant_id=world.tenant,
                agent_id=nora.id,
                state="done",
                context={},
                task_id=worked.id,
            )
        )
    data = await _export(app_session, world.tenant)
    assert "LOST-" not in gzip.decompress(data).decode()
    titles = {row["title"] for row in _read(data)[1]["task"]}
    assert {"plain", "worked", "beside"} <= titles and "his" not in titles


async def test_two_organisations_export_at_the_same_time(app_session: AppSessionFactory) -> None:
    both = [await _organisation(app_session) for _ in range(2)]
    for _ in range(3):
        archives = await asyncio.gather(*(_export(app_session, one.tenant) for one in both))
        for one, other, data in zip(both, reversed(both), archives, strict=True):
            raw = gzip.decompress(data).decode("utf-8", "replace")
            assert OWN not in raw and str(other.tenant) not in raw
            there = {row["id"] for rows in _read(data)[1].values() for row in rows}
            assert {str(i) for ids in one.plain.values() for i in ids} <= there
            for ids in (*other.plain.values(), *other.own.values(), *one.own.values()):
                assert there.isdisjoint(map(str, ids))


def _asks_all(tenant: uuid.UUID) -> None:
    for name in oscar.RULES:
        said = select(table_by_name(name).c.id).where(*oscar.not_oscars(name, tenant))
        compiled = said.compile(dialect=postgresql.dialect())
        assert {v for v in compiled.params.values() if isinstance(v, uuid.UUID)} <= {tenant}


async def test_an_export_that_stopped_halfway_does_not_spoil_the_next() -> None:
    one, other = uuid.uuid4(), uuid.uuid4()
    for first, then in (("chat_session", "flow_run"), ("task", "agent_run")):
        oscar.not_oscars(first, one)
        oscar.not_oscars(then, other)
        _asks_all(one)


async def test_exports_in_two_threads_do_not_mix() -> None:
    before = sys.getswitchinterval()
    sys.setswitchinterval(1e-6)
    try:
        with ThreadPoolExecutor(2) as threads:
            list(threads.map(_asks_all, [uuid.uuid4() for _ in range(8)]))
    finally:
        sys.setswitchinterval(before)

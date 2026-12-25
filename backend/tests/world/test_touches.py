"""What agents changed and people decided, on the map, through each real gate."""

from __future__ import annotations

import asyncio
import datetime as dt
import json
import time
import uuid
from collections.abc import AsyncIterator
from typing import Any

import pytest
from sqlalchemy import delete, select, text

from oc8 import models as m
from oc8.agent import mcp_pool
from oc8.agent.mcp_client import McpToolError
from oc8.agent.tool_idempotency import record_invocation
from oc8.agent.tool_semantics import record_ids
from oc8.collab.handoff import create_handoff, create_handoff_type
from oc8.data_rights.touched import AREAS_KEY, READ_BY_KEY, system_key
from oc8.runtime.repository import RunRepository
from oc8.runtime.states import RunState
from oc8.world import touches
from oc8.world.sources import place_of
from tests.conftest import AppSessionFactory
from tests.data_rights.gates import GATES, READ_CONTACTS, TOOLS, Gate
from tests.data_rights.rights import ALL_ODOO, World, odoo
from tests.data_rights.test_gates import _answer_held, _engine_finishes_held, _finish_held

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("shipped_capas", "redis_url")]

BEN = "ben@acme.test"
INVOICE = "account.move"
UPDATE = {"model": INVOICE, "record_id": 7, "values": {"ref": "SECRET-1"}}
READ = {"model": INVOICE, "record_id": 7, "fields": ["name"]}
CREATE = {"model": INVOICE, "values": {"ref": "SECRET-1"}}
BULK = {
    "model": INVOICE,
    "updates": [{"id": 7, "values": {"ref": "A"}}, {"id": 8, "values": {"ref": "B"}}],
}
CREATED = json.dumps({"success": True, "record": {"id": 91, "name": "INV-91"}, "url": "x"})
HALF_WAY = json.dumps(
    {
        "message": "Only 1 of 2 account.move records were updated.",
        "success": False,
        "updated_count": 1,
        "records": [{"id": 7}],
        "failed": {"id": 8, "outcome": "not_changed", "reason": "locked"},
        "not_tried": [],
    }
)


class Office(Gate):
    """Nora works for Anna on a system whose invoices 7 and 8 are on the map."""

    source: uuid.UUID

    async def open(self, **fields: Any) -> None:
        self.tools = [*TOOLS, "update_records", "create_records"]
        await self.office(**fields)
        await self.writes_unread()
        await self.world.release(self.team, "odoo", ALL_ODOO)
        self.ben = await self.world.person(BEN, self.team)
        self.source = await self.on_the_map(self.conn, self.org_login, "7", "8")

    async def organisation(self) -> None:
        async with self.world.app_session(self.world.tenant) as db:
            tenant = self.world.tenant
            db.add(m.Organization(id=tenant, slug=tenant.hex, name="Acme", settings={"kept": 1}))

    async def on_the_map(
        self, conn: m.McpConnection, login: uuid.UUID, *records: str, **fields: Any
    ) -> uuid.UUID:
        async with self.world.app_session(self.world.tenant) as db:
            row = await db.get_one(m.McpConnection, conn.id)
            place = place_of(row, await db.get_one(m.Credential, login))
            source = m.WorldSource(
                tenant_id=self.world.tenant,
                connection_id=conn.id,
                **{"system_key": system_key(row), "target": place, "state": "live", **fields},
            )
            db.add(source)
            await db.flush()
            source_id = source.id
        for record in records:
            await self.delivered(source_id, record)
        return source_id

    async def delivered(self, source: uuid.UUID, record: str) -> uuid.UUID:
        """The sync brings a record in, and its history with it."""
        async with self.world.app_session(self.world.tenant) as db:
            ref = m.WorldRef(
                tenant_id=self.world.tenant,
                source_id=source,
                entity=INVOICE,
                record_id=record,
                kind="invoice",
                entry="odoo_mcp/default:accounting",
                name=f"INV-{record}",
                changed_there=dt.datetime.now(dt.UTC),
            )
            db.add(ref)
            await db.flush()
            await touches.attach_history(db, [ref])
            return ref.id

    async def again(self) -> None:
        """The history of everything on the map, once more."""
        async with self.world.app_session(self.world.tenant) as db:
            await touches.attach_history(db, list(await db.scalars(select(m.WorldRef))))

    async def emptied(self) -> None:
        async with self.world.app_session(self.world.tenant) as db:
            await db.execute(delete(m.WorldRef))

    async def ends(self, how: RunState = RunState.DONE) -> None:
        async with self.world.app_session(self.world.tenant) as db:
            run = await db.get_one(m.AgentRun, self.run_id)
            await RunRepository(db).transition(run, how)

    async def rows[T](self, model: type[T]) -> list[T]:
        async with self.world.app_session(self.world.tenant) as db:
            return list(await db.scalars(select(model)))

    async def touched(self) -> set[tuple[str, str, str]]:
        found = [(t.entity, t.record_id, t.action) for t in await self.rows(m.WorldTouch)]
        assert len(found) == len(set(found))
        return set(found)

    async def told(self) -> list[tuple[str, str]]:
        """What the map says happened, and to which record."""
        records = {ref.id: ref.record_id for ref in await self.rows(m.WorldRef)}
        return sorted((e.what, records[e.ref_id]) for e in await self.rows(m.WorldEvent))

    async def event(self, what: str) -> m.WorldEvent:
        [found] = [e for e in await self.rows(m.WorldEvent) if e.what == what]
        return found

    def fails(self, error: str) -> None:
        async def call(name: str, arguments: dict[str, Any]) -> str:
            self.bridge.calls.append((name, dict(arguments)))
            raise McpToolError(error)

        self.bridge.call = call  # type: ignore[method-assign]


async def _office(kind: str, app: AppSessionFactory, patch: pytest.MonkeyPatch) -> Office:
    return Office(kind, World(app), patch)


@pytest.fixture(params=GATES)
async def nora(
    request: pytest.FixtureRequest, app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[Office]:
    await mcp_pool.close_all()
    yield await _office(request.param, app_session, monkeypatch)
    await mcp_pool.close_all()


@pytest.fixture
async def one(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[Office]:
    """Through one gate: what does not depend on which."""
    await mcp_pool.close_all()
    yield await _office("internal_agent", app_session, monkeypatch)
    await mcp_pool.close_all()


# ---------------------------------------------------------------- at the gates


async def test_a_change_is_told_with_what_its_run_had_read(nora: Office) -> None:
    await nora.open()
    await nora.calls([("search_records", READ_CONTACTS), ("update_record", UPDATE)])
    assert await nora.touched() == {(INVOICE, "7", "changed")}
    assert await nora.told() == [("agent_changed", "7")]
    event = await nora.event("agent_changed")
    assert (event.run_id, event.params) == (nora.run_id, {"agent_id": str(nora.agent.id)})
    assert event.data_rights is not None
    assert {entry.rpartition(":")[2] for entry in event.data_rights[AREAS_KEY]} >= {"contacts"}
    assert all(str(nora.agent.id) in reader for reader in event.data_rights[READ_BY_KEY])
    [touch] = await nora.rows(m.WorldTouch)
    [source] = await nora.rows(m.WorldSource)
    assert (touch.login_key, touch.target) == (nora.org_login, source.target)
    assert str(source.id) in event.origin
    # Nothing of what the call or its answer said is kept.
    assert "SECRET" not in repr([vars(event), vars(touch)])


async def test_a_created_record_is_known_by_the_id_in_the_answer(nora: Office) -> None:
    await nora.open()
    nora.bridge.answer = CREATED
    await nora.call("create_record", CREATE)
    assert await nora.touched() == {(INVOICE, "91", "created")}
    assert await nora.told() == []  # The map does not know it yet.
    await nora.delivered(nora.source, "91")
    assert await nora.told() == [("agent_created", "91")]


async def test_a_bulk_change_that_stopped_tells_only_what_was_done(nora: Office) -> None:
    await nora.open()
    nora.fails(HALF_WAY)
    await nora.call("update_records", BULK)
    assert len(nora.bridge.calls) == 1
    assert await nora.touched() == {(INVOICE, "7", "changed")}
    assert await nora.told() == [("agent_changed", "7")]


async def test_reading_is_noted_and_told_nobody(nora: Office) -> None:
    await nora.open()
    await nora.calls([("get_record", READ), ("get_record", {**READ, "record_id": 8})])
    assert len(nora.bridge.calls) == 2
    assert await nora.touched() == {(INVOICE, "7", "read"), (INVOICE, "8", "read")}
    await nora.again()
    assert await nora.told() == []


async def test_a_call_finished_after_a_question_is_told_too(nora: Office) -> None:
    if nora.kind == "gateway":
        pytest.skip("the gateway repeats the call itself")
    await nora.open()
    await _answer_held(nora, tool="update_record", arguments=UPDATE)
    await (_engine_finishes_held(nora) if nora.kind == "engine" else _finish_held(nora))
    assert len(nora.bridge.calls) == 1
    assert await nora.told() == [("agent_changed", "7")]


async def test_a_failed_call_leaves_nothing(nora: Office) -> None:
    await nora.open()
    nora.fails(json.dumps({"success": False, "record": {"id": 7}, "records": [{"id": 7}]}))
    await nora.call("update_record", UPDATE)
    assert len(nora.bridge.calls) == 1
    assert (await nora.touched(), await nora.told()) == (set(), [])


async def test_a_refusal_is_told_with_who_and_why(nora: Office) -> None:
    await nora.open(frame={"approval_actions": ["modify"]})
    assert (await nora.call("update_record", UPDATE)).approvals == 1
    assert await nora.told() == []
    await nora.decided_by(BEN, "reject", "too dear")
    assert (await nora.touched(), await nora.told()) == (set(), [("rejected", "7")])
    event = await nora.event("rejected")
    [card] = await nora.cards()
    assert (event.member_id, event.approval_id, event.run_id) == (nora.ben, card.id, nora.run_id)
    assert event.happened_at == card.decided_at
    assert event.params == {"agent_id": str(nora.agent.id), "reason": "too dear"}
    assert event.data_rights is not None
    # Nor when the map was filled again, though no call says where it was.
    await nora.emptied()
    await nora.delivered(nora.source, "7")
    assert await nora.told() == [("rejected", "7")]


async def test_a_yes_is_told_and_later_what_came_of_it(nora: Office) -> None:
    await nora.open(frame={"approval_actions": ["modify"]})
    await nora.call("update_record", UPDATE)
    await nora.decided_by(BEN, "approve")
    assert (await nora.event("approved")).params == {"agent_id": str(nora.agent.id)}
    await nora.call("update_record", UPDATE)
    assert len(nora.bridge.calls) == 1
    assert await nora.told() == [("agent_changed", "7"), ("approved", "7")]
    assert (await nora.event("approved")).params["outcome"] == "done"


async def test_a_yes_whose_call_failed_says_so_once_the_run_is_over(nora: Office) -> None:
    await nora.open(frame={"approval_actions": ["modify"]})
    await nora.call("update_record", UPDATE)
    await nora.decided_by(BEN, "approve")
    nora.fails("no")
    await nora.call("update_record", UPDATE)
    assert "outcome" not in (await nora.event("approved")).params
    await nora.goes_on()
    await nora.ends(RunState.FAILED)
    assert (await nora.event("approved")).params["outcome"] == "not_done"


async def test_a_yes_to_a_new_record_is_told_of_that_record(nora: Office) -> None:
    await nora.open(frame={"approval_actions": ["modify"]})
    await nora.call("create_record", CREATE)
    await nora.decided_by(BEN, "approve", "go")
    assert await nora.told() == []
    nora.bridge.answer = CREATED
    await nora.call("create_record", CREATE)
    await nora.delivered(nora.source, "91")
    assert await nora.told() == [("agent_created", "91"), ("approved", "91")]
    assert (await nora.event("approved")).params["outcome"] == "done"


@pytest.mark.parametrize("whose", ["oscar", "personal", "temporary"])
async def test_nothing_private_is_noted(nora: Office, whose: str) -> None:
    """It becomes private while the call is out: such an agent would not get this
    login. The counterpart is every other test here."""
    await nora.open()
    answers = nora.bridge.call

    async def call(name: str, arguments: dict[str, Any]) -> str:
        if whose == "oscar":
            await nora.world.change(m.Agent, nora.agent.id, is_tenant_assistant=True)
        elif whose == "personal":
            frame = {"tools": {}, "closed": True}
            await nora.world.change(
                m.Department, nora.team, kind="personal", owner_member_id=nora.anna, frame=frame
            )
        else:
            [chat] = await nora.rows(m.ChatSession)
            await nora.world.change(m.ChatSession, chat.id, temporary=True)
        return await answers(name, arguments)

    nora.bridge.call = call  # type: ignore[method-assign]
    await nora.call("update_record", UPDATE)
    assert len(nora.bridge.calls) == 1
    assert (await nora.touched(), await nora.told()) == (set(), [])


@pytest.mark.parametrize("private", [True, False])
@pytest.mark.parametrize("by", ["run", "chat"])
async def test_nor_is_what_private_work_hands_on(one: Office, by: str, private: bool) -> None:
    """The assistant hands Anna's request on to Nora, who is everybody's."""
    await one.open()
    who = await one.new_agent(one.team, is_tenant_assistant=private)
    nora, one.agent = one.agent, who
    asked = await one.asked_by(one.anna)
    async with one.world.app_session(one.world.tenant) as db:
        chat = (await db.get_one(m.AgentRun, asked)).context["chat_session_id"]
    link = {"parent_run_id": str(asked)} if by == "run" else {"chat_session_id": chat}
    one.agent = nora
    one.run_id = await one.new_run(source="delegation", context=link)
    async with one.world.app_session(one.world.tenant) as db:
        await touches.note_touch(
            db,
            run=await db.get_one(m.AgentRun, one.run_id),
            conn=await db.get_one(m.McpConnection, one.conn.id),
            login=one.org_login,
            tool="update_record",
            arguments=UPDATE,
            result="{}",
        )
    assert await one.told() == ([] if private else [("agent_changed", "7")])


async def test_a_test_run_is_not_noted(nora: Office) -> None:
    await nora.open()
    [run] = await nora.rows(m.AgentRun)
    context = {**run.context, "rehearsal": {"suite_run_id": str(uuid.uuid4())}}
    await nora.world.change(m.AgentRun, run.id, source="rehearsal", context=context)
    result = await nora.call("get_record", READ)
    assert len(nora.bridge.calls) == 1, result.text
    assert await nora.touched() == set()


async def test_a_change_is_told_of_the_system_it_was_made_in(nora: Office) -> None:
    """Two companies' systems offer the same tool and have a record 7 each."""
    await nora.open()
    second = odoo(nora.world.tenant)
    second.name = "odoo_b"
    await nora.world.release(nora.team, "odoo_b", ALL_ODOO)
    second.credential_id = nora.org_login
    await nora.attach(second)
    other = await nora.on_the_map(second, nora.org_login, "7")
    await nora.call(nora.named(second, "update_record"), UPDATE)
    assert nora.bridge.systems == ["odoo_b"]
    [touch] = await nora.rows(m.WorldTouch)
    assert touch.connection_id == second.id
    event = await nora.event("agent_changed")
    refs = {ref.id: ref.source_id for ref in await nora.rows(m.WorldRef)}
    assert refs[event.ref_id] == other


async def test_a_call_delivered_twice_is_told_once(nora: Office) -> None:
    await nora.open()
    for _ in range(2):
        await nora.call("update_record", UPDATE)
        await nora.goes_on()
    assert len(nora.bridge.calls) == 1
    assert await nora.touched() == {(INVOICE, "7", "changed")}
    await nora.again()
    assert await nora.told() == [("agent_changed", "7")]


@pytest.mark.parametrize("breaks", ["statement", "code"])
async def test_a_fault_costs_the_agent_nothing(
    nora: Office, breaks: str, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    await nora.open()
    reached = []

    async def broken(db: Any, *_: Any, **__: Any) -> Any:
        reached.append(breaks)
        if breaks == "statement":
            await db.execute(text("SELECT 1/0"))
        raise RuntimeError("SECRET-1")

    monkeypatch.setattr("oc8.world.touches._shared", broken)
    nora.bridge.answer = '{"record": {"id": 7, "name": "INV-7"}}'
    result = await nora.call("update_record", UPDATE)
    assert reached == [breaks]
    assert "INV-7" in result.text
    assert len(await nora.rows(m.ToolInvocation)) == 1  # What the call wrote stays.
    assert await nora.touched() == set()
    assert "SECRET-1" not in caplog.text


async def test_a_map_in_use_does_not_hold_the_agent_up(nora: Office) -> None:
    """Somebody empties the source: its rows are locked until they are through."""
    await nora.open()
    async with nora.world.app_session(nora.world.tenant) as db:
        await db.execute(select(m.WorldRef.id).with_for_update())
        started = time.monotonic()
        async with asyncio.timeout(60):
            await nora.call("update_record", UPDATE)
        assert time.monotonic() - started < 30
    # The touch is kept, so the event comes with the next delivery.
    assert (await nora.touched(), await nora.told()) == ({(INVOICE, "7", "changed")}, [])
    await nora.again()
    assert await nora.told() == [("agent_changed", "7")]


# ---------------------------------------------------------- whose record it was


async def test_the_history_comes_back_when_the_map_is_filled_again(one: Office) -> None:
    await one.open(frame={"approval_actions": ["modify"]})
    await one.call("update_record", UPDATE)
    await one.decided_by(BEN, "approve", "go")
    await one.call("update_record", UPDATE)
    before = {(e.what, e.happened_at, str(e.params)) for e in await one.rows(m.WorldEvent)}
    assert len(before) == 2
    await one.emptied()
    assert await one.told() == []
    await one.delivered(one.source, "7")
    after = await one.rows(m.WorldEvent)
    assert {(e.what, e.happened_at, str(e.params)) for e in after} == before
    await one.again()
    assert len(await one.rows(m.WorldEvent)) == 2


async def test_a_touch_of_another_place_is_not_of_this_record(one: Office) -> None:
    await one.open()
    await one.world.change(m.WorldSource, one.source, target="another database")
    await one.call("update_record", UPDATE)
    await one.again()
    assert (await one.touched(), await one.told()) == ({(INVOICE, "7", "changed")}, [])


async def test_a_decision_about_another_place_is_not_of_this_record(one: Office) -> None:
    await one.open(frame={"approval_actions": ["modify"]})
    await one.world.change(m.WorldSource, one.source, target="another database")
    await one.call("update_record", UPDATE)
    await one.decided_by(BEN, "reject", "no")
    await one.again()
    assert await one.told() == []


async def test_a_login_changed_since_the_work_began_has_no_known_place(one: Office) -> None:
    await one.open()
    async with one.world.app_session(one.world.tenant) as db:
        await db.execute(select(m.AgentRun.id))  # The work begins.
        await asyncio.sleep(0.05)
        values = {"url": "https://odoo.acme.test", "database": "other"}
        await one.world.change(m.Credential, one.org_login, field_values=values)
        await touches.note_touch(
            db,
            run=await db.get_one(m.AgentRun, one.run_id),
            conn=await db.get_one(m.McpConnection, one.conn.id),
            login=one.org_login,
            tool="update_record",
            arguments=UPDATE,
            result="{}",
        )
    assert await one.touched() == set()


async def test_a_touch_whose_run_is_gone_is_no_event(one: Office) -> None:
    """Nobody can say any more what that run had read."""
    await one.open()
    await one.call("update_record", UPDATE)
    await one.emptied()
    await one.world.change(m.WorldTouch, (await one.rows(m.WorldTouch))[0].id, run_id=None)
    await one.delivered(one.source, "7")
    assert await one.told() == []


async def test_what_is_too_old_does_not_come_back(one: Office) -> None:
    await one.open()
    await one.call("update_record", UPDATE)
    await one.emptied()
    [touch] = await one.rows(m.WorldTouch)
    long_ago = dt.datetime.now(dt.UTC) - dt.timedelta(days=800)
    await one.world.change(m.WorldTouch, touch.id, at=long_ago)
    await one.delivered(one.source, "7")
    assert await one.told() == []


# ------------------------------------------------------------ tasks, handoffs


@pytest.mark.parametrize(
    ("ended", "what"), [(RunState.DONE, "task_done"), (RunState.FAILED, "task_failed")]
)
async def test_a_task_is_told_of_the_records_it_changed(
    one: Office, ended: RunState, what: str
) -> None:
    await one.open()
    await one.calls([("update_record", UPDATE), ("get_record", {**READ, "record_id": 8})])
    await one.goes_on()
    await one.ends(ended)
    assert await one.told() == [("agent_changed", "7"), (what, "7")]
    await one.emptied()
    await one.delivered(one.source, "7")
    assert await one.told() == [("agent_changed", "7"), (what, "7")]


async def test_a_task_that_touched_nothing_is_not_told(one: Office) -> None:
    await one.open()
    await one.call("list_models", {})
    await one.goes_on()
    await one.ends()
    assert await one.told() == []


@pytest.mark.parametrize("touched", [True, False])
async def test_a_handoff_is_told_of_the_records_its_run_touched(one: Office, touched: bool) -> None:
    await one.open()
    if touched:
        await one.call("get_record", READ)
    finance = await one.world.team("Finance")
    await asyncio.sleep(0.05)
    async with one.world.app_session(one.world.tenant) as db:
        run = await db.get_one(m.AgentRun, one.run_id)
        kind = await create_handoff_type(
            db, tenant_id=one.world.tenant, name="check", payload_schema={"type": "object"}
        )
        await create_handoff(
            db,
            tenant_id=one.world.tenant,
            handoff_type=kind,
            source_department_id=one.team,
            target_department_id=finance,
            payload={"note": "SECRET-1"},
            created_by=one.agent.id,
            source_task_id=run.task_id,
        )
    assert await one.told() == ([("handed_over", "7")] if touched else [])
    if touched:
        event = await one.event("handed_over")
        assert "SECRET" not in repr(vars(event)) and event.data_rights is not None


# -------------------------------------------------------- what was done before


async def _did_before(one: Office, *, login: uuid.UUID | None = None, **fields: Any) -> None:
    """The run changed invoice 7 before touches were kept, and ended."""
    async with one.world.app_session(one.world.tenant) as db:
        run = await db.get_one(m.AgentRun, one.run_id)
        assert run.task_id is not None
        await record_invocation(
            db,
            tenant_id=one.world.tenant,
            task_id=run.task_id,
            tool="update_record",
            arguments=UPDATE,
            result='{"record": {"id": 7}}',
            account=login or one.org_login,
            connection_id=one.conn.id,
        )
        call = {"tool": "update_record", "arguments": UPDATE, "state": "done"}
        run.context = {**run.context, "toolCalls": [call, call]}
        run.state = "done"
        for name, value in fields.items():
            setattr(run, name, value)


async def test_the_work_of_the_last_months_is_added_once(one: Office) -> None:
    await one.open()
    await one.organisation()
    await _did_before(one)
    await touches.backfill_touches()
    assert await one.touched() == {(INVOICE, "7", "changed")}
    assert await one.told() == [("agent_changed", "7")]
    async with one.world.app_session(one.world.tenant) as db:
        await db.execute(delete(m.WorldTouch))
    await touches.backfill_touches()
    assert await one.touched() == set()
    [organisation] = await one.rows(m.Organization)
    assert organisation.settings["kept"] == 1


@pytest.mark.parametrize(
    "why", ["running", "old", "login_changed", "login_gone", "login_unknown", "noted", "private"]
)
async def test_what_is_not_certain_is_not_added(one: Office, why: str) -> None:
    await one.open()
    await one.organisation()
    if why == "noted":
        await one.call("update_record", UPDATE)
        await one.goes_on()
        await one.ends()
    elif why == "login_unknown":
        await _did_before(one, login=uuid.uuid4())
    elif why == "old":
        await _did_before(one, created_at=dt.datetime.now(dt.UTC) - dt.timedelta(days=91))
    else:
        await _did_before(one, **({"state": "running"} if why == "running" else {}))
    if why == "login_changed":
        await asyncio.sleep(0.05)
        await one.world.change(m.Credential, one.org_login, field_values={"database": "other"})
    elif why == "login_gone":
        async with one.world.app_session(one.world.tenant) as db:
            await db.delete(await db.get_one(m.Credential, one.org_login))
    elif why == "private":
        await one.world.change(m.Agent, one.agent.id, is_tenant_assistant=True)
    before = len(await one.rows(m.WorldTouch))
    assert before == (1 if why == "noted" else 0)
    await touches.backfill_touches()
    assert len(await one.rows(m.WorldTouch)) == before


# ------------------------------------------------------------ ids in an answer


@pytest.mark.parametrize(
    ("answer", "ids"),
    [
        (CREATED, ("91",)),
        ('{"records": [{"id": 1}, {"id": "b"}]}', ("1", "b")),
        ('{"id": 5}', ("5",)),
        ('{"record": {"name": "x"}}', ()),
        ('{"message_id": 5}', ()),
        ('{"id": true}', ()),
        ("created 5", ()),
        ("[", ()),
    ],
)
async def test_the_ids_an_answer_names(answer: str, ids: tuple[str, ...]) -> None:
    assert record_ids(answer, {"id_field": "id", "id_fields": ["record_id"]}) == ids
    assert record_ids(answer, {}) == ()

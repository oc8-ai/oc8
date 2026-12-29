"""What agents changed and people decided, on the map, through each real gate."""

from __future__ import annotations

import asyncio
import datetime as dt
import json
import time
import uuid
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from typing import Any

import pytest
from sqlalchemy import delete, event, select, text, true, update
from sqlalchemy.engine import Engine

from oc8 import models as m
from oc8.agent import mcp_pool
from oc8.agent.mcp_client import McpToolError
from oc8.agent.tool_idempotency import record_invocation
from oc8.agent.tool_semantics import record_ids
from oc8.approvals.service import decide_approval
from oc8.authz.scope import AgentActor
from oc8.backup.archive import export_archive
from oc8.backup.service import restore_from_archive
from oc8.collab.flow_agent_stage import check_start_reach
from oc8.collab.flow_context import FLOW_ROOT_KEY
from oc8.collab.handoff import create_handoff, create_handoff_type
from oc8.data_rights.touched import AREAS_KEY, COLLEAGUES, READ_BY_KEY, entries_of, system_key
from oc8.db.session import tenant_session
from oc8.modelrouter import CompletionResult, ToolCall, Usage, chunk_from_result
from oc8.runtime.adapter import Oc8AgentRuntime
from oc8.runtime.executor import execute_run
from oc8.runtime.queue import RunMessage
from oc8.runtime.repository import RunRepository
from oc8.runtime.states import RunState
from oc8.world import touches
from oc8.world.sources import place_of
from tests.conftest import AppSessionFactory
from tests.data_rights.gates import GATES, READ_CONTACTS, TOOLS, Gate
from tests.data_rights.rights import ALL_ODOO, World, odoo
from tests.data_rights.test_gates import _answer_held, _engine_finishes_held, _finish_held

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("shipped_capas", "redis_url")]

#: Who asked (`Gate.office`).
ANNA = "anna@acme.test"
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
MADE = {"model": INVOICE, "records": [{"ref": "A"}, {"ref": "B"}]}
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
    #: What the model writes once it makes no more calls.
    says: str = "done"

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

    async def delivered(self, source: uuid.UUID, record: str, page: Any = None) -> uuid.UUID:
        """The sync brings a record in, and its history with it: in the open
        transaction `page`, or in one of its own."""
        if page is None:
            async with self.world.app_session(self.world.tenant) as page:
                return await self.delivered(source, record, page)
        ref = _reference(self, source, record)
        page.add(ref)
        await page.flush()
        await touches.attach_history(page, [ref])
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

    async def outcome(self) -> str | None:
        said: str | None = (await self.event("approved")).params.get("outcome")
        return said

    async def nobody_waits(self) -> None:
        """Somebody edits the connection and empties the source, right now."""
        async with self.world.app_session(self.world.tenant) as db:
            await db.execute(text("SET LOCAL lock_timeout = '500ms'"))
            for row in (m.McpConnection, m.WorldSource, m.WorldRef):
                assert (await db.scalars(select(row.id).with_for_update())).all()

    async def noted(self, db: Any, **call: Any) -> None:
        """The run changed invoice 7, unless `call` says otherwise."""
        await touches.note_touch(
            db,
            run=await db.get_one(m.AgentRun, self.run_id),
            conn=await db.get_one(m.McpConnection, self.conn.id),
            login=self.org_login,
            **{"tool": "update_record", "arguments": UPDATE, "result": "{}", **call},
        )

    async def executed(self, *turns: Sequence[ToolCall] | Exception | asyncio.Event) -> str:
        """A whole leg by the executor. An error is the model's; at an event it
        is set and the model never answers."""
        script = list(turns)

        def stream(*_a: Any, **_kw: Any) -> Any:
            async def _gen() -> Any:
                turn = script.pop(0) if script else []
                if isinstance(turn, Exception):
                    raise turn
                if isinstance(turn, asyncio.Event):
                    turn.set()
                    await asyncio.sleep(600)
                yield chunk_from_result(
                    CompletionResult(
                        text="" if turn else self.says,
                        tool_calls=list(turn),  # type: ignore[arg-type]
                        usage=Usage(tokens_in=1, tokens_out=1),
                        stop_reason="tool_use" if turn else "stop",
                        provider="fake",
                        model="fake",
                    )
                )

            return _gen()

        self.monkeypatch.setattr("oc8.agent.engine.stream_completion_with_fallback", stream)
        await self.world.change(m.AgentRun, self.run_id, state="queued")
        await execute_run(
            RunMessage(
                run_id=str(self.run_id),
                tenant_id=str(self.world.tenant),
                entry_id="0-0",
                redelivered=False,
            ),
            runtime=Oc8AgentRuntime(),
        )
        [run] = [r for r in await self.rows(m.AgentRun) if r.id == self.run_id]
        return run.state

    def fails(self, error: str | Exception) -> None:
        async def call(name: str, arguments: dict[str, Any]) -> str:
            self.bridge.calls.append((name, dict(arguments)))
            raise McpToolError(error) if isinstance(error, str) else error

        self.bridge.call = call  # type: ignore[method-assign]


def _reference(one: Office, source: uuid.UUID, record: str) -> m.WorldRef:
    return m.WorldRef(
        tenant_id=one.world.tenant,
        source_id=source,
        entity=INVOICE,
        record_id=record,
        kind="invoice",
        entry="odoo_mcp/default:accounting",
        name=f"INV-{record}",
        changed_there=dt.datetime.now(dt.UTC),
    )


async def _office(kind: str, app: AppSessionFactory, patch: pytest.MonkeyPatch) -> Office:
    return Office(kind, World(app), patch)


@pytest.fixture(params=GATES)
async def nora(
    request: pytest.FixtureRequest, app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[Office]:
    await mcp_pool.close_all()
    yield await _office(request.param, app_session, monkeypatch)
    await mcp_pool.close_all()


async def _alone(one: Office, monkeypatch: pytest.MonkeyPatch) -> None:
    """A tick has some seconds for all organisations, begins with any of them and goes on
    with the next one another time: those that other tests left would use it up."""
    async with tenant_session(None) as db:
        others = set(await db.scalars(select(m.Organization.id))) - {one.world.tenant}
    now = time.monotonic()
    monkeypatch.setattr(touches, "_no_system", dict.fromkeys(others, now))


@pytest.fixture
async def one(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[Office]:
    """Through one gate: what does not depend on which."""
    await mcp_pool.close_all()
    office = await _office("internal_agent", app_session, monkeypatch)
    await _alone(office, monkeypatch)
    yield office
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


@pytest.mark.parametrize("sure", [True, False])
async def test_the_record_says_when_such_a_call_changed_nothing(nora: Office, sure: bool) -> None:
    if nora.kind == "gateway":
        pytest.skip("the gateway repeats the call itself")
    await nora.open()
    await _answer_held(nora, tool="update_record", arguments=UPDATE)
    nora.fails(McpToolError("no", nothing_changed=sure))
    await (nora.executed() if nora.kind == "engine" else _finish_held(nora))
    [run] = await nora.rows(m.AgentRun)
    [call] = run.context["toolCalls"]
    assert (call["state"], call.get("changedNothing", False)) == ("failed", sure)


async def test_a_bulk_creation_that_stopped_tells_what_was_made(nora: Office) -> None:
    await nora.open()
    nora.fails(json.dumps({"success": False, "records": [{"id": 91}], "not_tried": [1]}))
    await nora.call("create_records", MADE)
    assert len(nora.bridge.calls) == 1
    assert await nora.touched() == {(INVOICE, "91", "created")}


async def test_an_id_too_long_to_be_one_is_not_kept(one: Office) -> None:
    await one.open()
    for length in (200, 201):
        one.bridge.answer = json.dumps({"record": {"id": "x" * length}})
        await one.call("create_record", {**CREATE, "values": {"ref": str(length)}})
        await one.goes_on()
    assert len(one.bridge.calls) == 2
    assert await one.touched() == {(INVOICE, "x" * 200, "created")}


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


async def test_a_reason_an_agent_wrote_is_not_told_at_the_record(nora: Office) -> None:
    """It comes out of a conversation of the person it decided for, and more people see the
    record than the card."""
    await nora.open(frame={"approval_actions": ["modify"]})
    assert (await nora.call("update_record", UPDATE)).approvals == 1
    [card] = await nora.cards()
    await nora.world.change(m.OrgMember, nora.ben, all_departments=True)
    ben = await nora.world.actor(nora.ben)
    async with nora.world.app_session(nora.world.tenant) as db:
        await decide_approval(
            db,
            await db.get_one(m.ApprovalRequest, card.id),
            decision="reject",
            tenant_id=nora.world.tenant,
            actor=AgentActor(member=ben.member, scope=ben.scope),
            reason="Ben told me that they are broke",
        )
    for _ in range(2):
        assert await nora.told() == [("rejected", "7")]
        event = await nora.event("rejected")
        assert (event.member_id, event.approval_id) == (nora.ben, card.id)
        assert event.params == {"agent_id": str(nora.agent.id)}
        # Nor when it is told again from the card.
        await nora.emptied()
        await nora.delivered(nora.source, "7")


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
    nora.fails(McpToolError("no", nothing_changed=True))
    await nora.call("update_record", UPDATE)
    assert "outcome" not in (await nora.event("approved")).params
    await nora.goes_on()
    await nora.ends(RunState.FAILED)
    # The gateway puts no call on the run's record: then nobody knows.
    assert await nora.outcome() == (None if nora.kind == "gateway" else "not_done")


@pytest.mark.parametrize("lost", ["too_late", "behind_the_bridge"])
async def test_a_yes_whose_call_got_no_answer_says_nothing_of_it(nora: Office, lost: str) -> None:
    """The system may have made the change all the same."""
    await nora.open(frame={"approval_actions": ["modify"]})
    await nora.call("update_record", UPDATE)
    await nora.decided_by(BEN, "approve")
    nora.fails(TimeoutError() if lost == "too_late" else "It is not known whether it was made.")
    await nora.call("update_record", UPDATE)
    assert len(nora.bridge.calls) == 1
    await nora.goes_on()
    await nora.ends(RunState.FAILED)
    assert await nora.outcome() is None


async def test_a_yes_whose_call_nobody_noted_says_nothing_of_it(nora: Office) -> None:
    """The change was made; only its note was lost."""
    await nora.open(frame={"approval_actions": ["modify"]})
    await nora.call("update_record", UPDATE)
    await nora.decided_by(BEN, "approve")
    async with nora.world.app_session(nora.world.tenant) as db:
        await db.execute(select(m.McpConnection.id).with_for_update())
        await nora.call("update_record", UPDATE)
    assert len(nora.bridge.calls) == 1
    assert await nora.touched() == set()
    await nora.goes_on()
    await nora.ends()
    assert await nora.outcome() is None


async def test_a_call_that_failed_before_the_yes_says_nothing_of_the_one_after(
    one: Office,
) -> None:
    await one.open(frame={"approval_actions": ["modify"]})
    await one.call("update_record", UPDATE)
    await one.decided_by(BEN, "approve")
    long_ago = (dt.datetime.now(dt.UTC) - dt.timedelta(hours=1)).isoformat()
    async with one.world.app_session(one.world.tenant) as db:
        run = await db.get_one(m.AgentRun, one.run_id)
        call = {"tool": "update_record", "arguments": UPDATE, "startedAt": long_ago}
        run.context = {**run.context, "toolCalls": [{**call, "state": "denied"}]}
    await one.ends()
    assert await one.outcome() is None


@pytest.mark.parametrize(
    ("calls", "outcome"),
    [
        (["failed", "denied"], None),
        (["done", "denied"], None),
        (["denied"], "not_done"),
        (["awaiting_approval", "changed_nothing", "denied"], "not_done"),
    ],
)
async def test_only_a_record_without_doubt_says_it_was_not_done(
    one: Office, calls: list[str], outcome: str | None
) -> None:
    """A call that timed out is often tried again, and that may be refused."""
    await one.open(frame={"approval_actions": ["modify"]})
    await one.call("update_record", UPDATE)
    await one.decided_by(BEN, "approve")
    async with one.world.app_session(one.world.tenant) as db:
        run = await db.get_one(m.AgentRun, one.run_id)
        listed: list[dict[str, Any]] = []
        for state in calls:
            call: dict[str, Any] = {"tool": "update_record", "arguments": UPDATE, "state": state}
            if state == "changed_nothing":
                call |= {"state": "failed", "changedNothing": True}
            if state in ("failed", "done"):
                call["startedAt"] = dt.datetime.now(dt.UTC).isoformat()
            listed.append(call)
        run.context = {**run.context, "toolCalls": listed}
    await one.ends()
    assert await one.outcome() == outcome


async def test_a_bulk_yes_that_failed_unnoted_says_nothing(one: Office) -> None:
    """It may have changed some of them first, and only the note is missing."""
    await one.open(frame={"approval_actions": ["modify"]})
    await one.call("update_records", BULK)
    await one.decided_by(BEN, "approve")
    one.fails(HALF_WAY)
    async with one.world.app_session(one.world.tenant) as db:
        await db.execute(select(m.McpConnection.id).with_for_update())
        await one.call("update_records", BULK)
    await one.goes_on()
    await one.ends()
    told = [e for e in await one.rows(m.WorldEvent) if e.what == "approved"]
    assert len(told) == 2 and all("outcome" not in e.params for e in told)


async def test_what_came_of_a_yes_is_not_taken_from_another_place(one: Office) -> None:
    await one.open(frame={"approval_actions": ["modify"]})
    await one.call("update_record", UPDATE)
    await one.decided_by(BEN, "approve")
    [login] = await one.rows(m.Credential)
    values = {**(login.field_values or {}), "database": "other"}
    await one.world.change(m.Credential, one.org_login, field_values=values)
    await one.call("update_record", UPDATE)
    assert len(one.bridge.calls) == 1
    [touch] = await one.rows(m.WorldTouch)
    [source] = await one.rows(m.WorldSource)
    assert touch.target != source.target
    await one.goes_on()
    await one.ends()
    assert await one.told() == [("approved", "7")]
    assert await one.outcome() is None


async def test_a_refusal_the_map_had_no_time_for_is_told_later(one: Office) -> None:
    await one.open(frame={"approval_actions": ["modify"]})
    await one.call("update_record", UPDATE)
    async with one.world.app_session(one.world.tenant) as db:
        await db.execute(select(m.WorldRef.id).with_for_update())
        await one.decided_by(BEN, "reject", "too dear")
    [card] = await one.cards()
    assert (touches.PLACE_KEY in card.payload, await one.told()) == (True, [])
    await one.again()
    assert await one.told() == [("rejected", "7")]


async def test_an_outcome_is_not_told_to_who_may_not_see_what_led_to_it(nora: Office) -> None:
    await nora.open(frame={"approval_actions": ["modify"]})
    await nora.call("update_record", UPDATE)
    await nora.decided_by(BEN, "approve")
    before = await nora.event("approved")
    await nora.calls([("search_records", READ_CONTACTS), ("update_record", UPDATE)])
    assert len(nora.bridge.calls) == 2
    changed = await nora.event("agent_changed")
    assert "contacts" in str(changed.data_rights)
    await nora.goes_on()
    await nora.ends()
    after = await nora.event("approved")
    # Nor does anything say that it is missing.
    assert (after.params, after.data_rights) == (before.params, before.data_rights)
    assert "contacts" not in str(after.data_rights) and "outcome" not in after.params
    # Once the map is filled again it comes with all the run had read.
    await nora.emptied()
    await nora.delivered(nora.source, "7")
    again = await nora.event("approved")
    assert again.params["outcome"] == "done" and "contacts" in str(again.data_rights)


async def _reads_of_ben(nora: Office, *, noted: bool = True) -> None:
    """What Ben noted at the invoice, by the tool of the map, or else that it was he who
    said yes."""
    [ref] = [one for one in await nora.rows(m.WorldRef) if one.record_id == "7"]
    async with nora.world.app_session(nora.world.tenant) as db:
        source = await db.get_one(m.WorldSource, nora.source)
        place = {"system_key": source.system_key, "target": source.target}
        of = {"tenant_id": nora.world.tenant, "entity": INVOICE, "record_id": "7", **place}
        if noted:
            db.add(m.WorldNote(text="They pay late", by_agent=False, member_id=nora.ben, **of))
        area = f"{source.system_key}:accounting"
        await db.execute(update(m.WorldRef).values(entry=area))
    answer = (await nora.call("world_look", {"ref": str(ref.id)})).text
    assert BEN in answer and ("They pay late" in answer) is noted, answer
    await nora.goes_on()
    async with nora.world.app_session(nora.world.tenant) as db:
        run = await db.get_one(m.AgentRun, nora.run_id)
        assert COLLEAGUES in entries_of(run.context)


@pytest.mark.parametrize("noted", [True, False])
@pytest.mark.parametrize("came", ["done", "not_done"])
async def test_a_yes_says_what_came_of_it_after_a_colleagues_words(
    nora: Office, came: str, noted: bool
) -> None:
    """They hide nothing inside. And they do not come along: who sees the event, sees the
    code and nothing else, and it is seen by nobody else than before."""
    await nora.open(frame={"approval_actions": ["modify"]})
    await nora.call("update_record", UPDATE)
    await nora.decided_by(BEN, "approve")
    before = await nora.event("approved")
    # Of more areas, the look would read more than the event says: what they could find there.
    async with nora.world.app_session(nora.world.tenant) as db:
        await db.execute(delete(m.DataAreaRelease))
    await nora.world.release(nora.team, "odoo", {"accounting"})
    await _reads_of_ben(nora, noted=noted)
    if came == "not_done":
        nora.fails(McpToolError("no", nothing_changed=True))
    await nora.call("update_record", UPDATE)
    await nora.goes_on()
    await nora.ends(RunState.DONE if came == "done" else RunState.FAILED)
    assert len(nora.bridge.calls) == 1
    after = await nora.event("approved")
    # The gateway puts no call on the run's record: then nobody knows of one that failed.
    known = came == "done" or nora.kind != "gateway"
    assert after.params == {**before.params, **({"outcome": came} if known else {})}
    assert after.data_rights == before.data_rights


async def _held_by_the_run(nora: Office) -> frozenset[str]:
    async with nora.world.app_session(nora.world.tenant) as db:
        return entries_of((await db.get_one(m.AgentRun, nora.run_id)).context)


async def test_why_somebody_said_no_is_a_colleagues_word_to_the_run(nora: Office) -> None:
    """The run is told it itself, not by the map. A yes after it still says what came of it:
    it is Anna's, who asked, as after another one's words the run may do no more."""
    await nora.open(frame={"approval_actions": ["modify"]})
    other = {**UPDATE, "record_id": 8}
    await nora.call("update_record", other)
    assert COLLEAGUES not in await _held_by_the_run(nora)
    await nora.decided_by(ANNA, "reject", "too dear")
    assert COLLEAGUES in await _held_by_the_run(nora)
    assert "too dear" in (await nora.call("update_record", other)).text
    await nora.call("update_record", UPDATE)
    await nora.decided_by(ANNA, "approve")
    await nora.call("update_record", UPDATE)
    assert len(nora.bridge.calls) == 1
    assert await nora.outcome() == "done"


@pytest.mark.parametrize(("said", "why"), [("reject", ""), ("approve", "as agreed")])
async def test_a_decision_the_run_hears_no_words_of_is_none(
    nora: Office, said: str, why: str
) -> None:
    await nora.open(frame={"approval_actions": ["modify"]})
    await nora.call("update_record", UPDATE)
    await nora.decided_by(BEN, said, why)
    assert COLLEAGUES not in await _held_by_the_run(nora)


async def test_beside_a_colleagues_words_what_else_was_read_still_counts(nora: Office) -> None:
    await nora.open(frame={"approval_actions": ["modify"]})
    await nora.call("update_record", UPDATE)
    await nora.decided_by(BEN, "approve")
    before = await nora.event("approved")
    await _reads_of_ben(nora)
    await nora.calls([("search_records", READ_CONTACTS), ("update_record", UPDATE)])
    assert len(nora.bridge.calls) == 2
    after = await nora.event("approved")
    assert (after.params, after.data_rights) == (before.params, before.data_rights)


async def test_what_is_read_after_the_call_does_not_count_against_it(nora: Office) -> None:
    await nora.open(frame={"approval_actions": ["modify"]})
    await nora.call("update_record", UPDATE)
    await nora.decided_by(BEN, "approve")
    await nora.calls([("update_record", UPDATE), ("search_records", READ_CONTACTS)])
    assert len(nora.bridge.calls) == 2
    assert await nora.outcome() == "done"
    for what in ("approved", "agent_changed"):
        assert "contacts" not in str((await nora.event(what)).data_rights)


async def test_what_a_run_noted_holds_nobody_up_while_it_goes_on(nora: Office) -> None:
    await nora.open()
    answers = nora.bridge.call
    free = []

    async def call(name: str, arguments: dict[str, Any]) -> str:
        if name == "search_records":
            await nora.nobody_waits()
            free.append(name)
        return await answers(name, arguments)

    nora.bridge.call = call  # type: ignore[method-assign]
    read = {**READ, "record_id": 8}
    await nora.calls(
        [("get_record", read), ("update_record", UPDATE), ("search_records", READ_CONTACTS)]
    )
    assert free == ["search_records"]
    assert await nora.touched() == {(INVOICE, "8", "read"), (INVOICE, "7", "changed")}
    assert await nora.told() == [("agent_changed", "7")]


async def test_nothing_noted_is_locked_before_the_commit(one: Office) -> None:
    """After a finished question the model is asked, and an agent that decides a
    card goes on, both in the same transaction."""
    await one.open(frame={"approval_actions": ["modify"]})
    await one.call("update_record", UPDATE)
    [card] = await one.cards()
    async with one.world.app_session(one.world.tenant) as db:
        held = await db.get_one(m.ApprovalRequest, card.id)
        held.status, held.decided_by, held.decided_at = "approved", one.ben, dt.datetime.now(dt.UTC)
        await touches.note_decision(db, held)
        await one.noted(db)
        await one.nobody_waits()
    assert await one.told() == [("agent_changed", "7"), ("approved", "7")]
    assert await one.outcome() == "done"


async def test_what_was_rolled_back_is_not_noted(one: Office) -> None:
    await one.open()
    async with one.world.app_session(one.world.tenant) as db:
        await one.noted(db)
        with pytest.raises(ZeroDivisionError):
            async with db.begin_nested():
                await one.noted(db, arguments={**UPDATE, "record_id": 8})
                raise ZeroDivisionError
    assert await one.touched() == {(INVOICE, "7", "changed")}


@pytest.mark.parametrize("how", ["done", "pauses", "fails", "stopped"])
async def test_a_leg_leaves_its_notes_however_it_ends(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch, how: str
) -> None:
    await mcp_pool.close_all()
    nora = await _office("engine", app_session, monkeypatch)
    await nora.open(**({"frame": {"approval_actions": ["modify"]}} if how == "pauses" else {}))
    first = [ToolCall(id="a", name="update_record", arguments=UPDATE)]
    if how == "pauses":
        read = [ToolCall(id="b", name="get_record", arguments=READ)]
        state = await nora.executed(read, first)
    elif how == "fails":
        state = await nora.executed(first, RuntimeError("model gone"))
    elif how == "stopped":
        asked = asyncio.Event()
        leg = asyncio.create_task(nora.executed(first, asked))
        async with asyncio.timeout(60):
            await asked.wait()
            async with app_session(nora.world.tenant) as db:
                db.add(
                    m.RunCancellation(
                        tenant_id=nora.world.tenant,
                        run_id=nora.run_id,
                        requested_at=dt.datetime.now(dt.UTC),
                        force=True,
                    )
                )
            state = await leg
    else:
        state = await nora.executed(first)
    ended = {"pauses": "waiting_for_approval", "fails": "failed", "stopped": "interrupted"}
    [run] = await nora.rows(m.AgentRun)
    assert state == ended.get(how, "done"), run.context.get("error")
    done = "read" if how == "pauses" else "changed"
    assert await nora.touched() == {(INVOICE, "7", done)}
    assert (("agent_changed", "7") in await nora.told()) == (how != "pauses")
    await mcp_pool.close_all()


async def test_a_note_costs_the_same_however_many_cards_were_decided(one: Office) -> None:
    await one.open(frame={"approval_actions": ["modify"]})
    await one.call("update_record", UPDATE)
    await one.decided_by(BEN, "approve")
    [card] = await one.cards()
    asked: list[str] = []

    def count(*said: Any) -> None:
        asked.append(said[2])

    async def cost() -> int:
        asked.clear()
        event.listen(Engine, "before_cursor_execute", count)
        try:
            async with one.world.app_session(one.world.tenant) as db:
                await one.noted(db)
        finally:
            event.remove(Engine, "before_cursor_execute", count)
        return len(asked)

    await cost()
    few = await cost()
    async with one.world.app_session(one.world.tenant) as db:
        same = {
            c.key: getattr(card, c.key)
            for c in m.ApprovalRequest.__table__.columns
            if c.key not in ("id", "created_at", "updated_at")
        }
        for _ in range(30):
            db.add(m.ApprovalRequest(**same))
    await cost()  # The new cards' events are made.
    assert await cost() <= few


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


@pytest.mark.parametrize("decision", ["approve", "reject"])
async def test_a_decision_on_private_work_leaves_no_trace(one: Office, decision: str) -> None:
    await one.open(frame={"approval_actions": ["modify"]})
    await one.call("update_record", UPDATE)
    await one.world.change(m.Agent, one.agent.id, is_tenant_assistant=True)
    await one.decided_by(BEN, decision, "SECRET-1")
    await one.again()
    [card] = await one.cards()
    assert card.status != "pending" and touches.PLACE_KEY not in card.payload
    assert (await one.touched(), await one.told()) == (set(), [])


async def _hand_over(
    db: Any, one: Office, by: uuid.UUID, task: uuid.UUID | None = None
) -> uuid.UUID:
    source = await db.get_one(m.AgentRun, by)
    kind = await create_handoff_type(
        db, tenant_id=one.world.tenant, name="check", payload_schema={"type": "object"}
    )
    handoff = await create_handoff(
        db,
        tenant_id=one.world.tenant,
        handoff_type=kind,
        source_department_id=one.team,
        target_department_id=one.team,
        payload={"note": "SECRET-1"},
        created_by=source.agent_id,
        source_task_id=task or source.task_id,
    )
    return handoff.id


async def _handed_over(one: Office, by: uuid.UUID, task: uuid.UUID | None = None) -> m.AgentRun:
    """The task of the run `by`, or `task`, is handed on to Nora."""
    async with one.world.app_session(one.world.tenant) as db:
        handoff_id = await _hand_over(db, one, by, task)
    one.run_id = await one.new_run(source="handoff", context={})
    async with one.world.app_session(one.world.tenant) as db:
        run = await db.get_one(m.AgentRun, one.run_id)
        (await db.get_one(m.Handoff, handoff_id)).target_task_id = run.task_id
        return run


async def _flow_started_by(one: Office, key: str | None) -> uuid.UUID:
    async with one.world.app_session(one.world.tenant) as db:
        flow = m.FlowRun(
            tenant_id=one.world.tenant,
            flow_version_id=uuid.uuid4(),
            status="running",
            trigger_key=key,
        )
        db.add(flow)
        await db.flush()
        return flow.id


@pytest.mark.parametrize("private", [True, False])
@pytest.mark.parametrize("by", ["handoff", "flow", "flow_of_flow", "delegate_of_handoff"])
async def test_nor_what_it_hands_on_by_a_handoff_or_a_flow(
    one: Office, by: str, private: bool
) -> None:
    await one.open()
    nora, one.agent = one.agent, await one.new_agent(one.team, is_tenant_assistant=private)
    asked = one.run_id = await one.scheduled()
    one.agent = nora
    if by in ("handoff", "delegate_of_handoff"):
        handed = await _handed_over(one, asked)
        if by == "delegate_of_handoff":
            link = {"parent_run_id": str(handed.id)}
            one.run_id = await one.new_run(source="delegation", context=link)
    else:
        flow = await _flow_started_by(one, f"agent_run:{asked}:{uuid.uuid4()}")
        if by == "flow_of_flow":
            flow = await _flow_started_by(one, f"flow_run:{flow}:{uuid.uuid4()}")
        one.run_id = await one.new_run(source="flow", context={FLOW_ROOT_KEY: str(flow)})
    async with one.world.app_session(one.world.tenant) as db:
        await one.noted(db)
    assert await one.told() == ([] if private else [("agent_changed", "7")])


async def _batch_item(db: Any, one: Office, flow: uuid.UUID, run_id: uuid.UUID) -> None:
    batch = m.AgentBatch(
        tenant_id=one.world.tenant,
        agent_id=one.agent.id,
        flow_run_id=flow,
        flow_stage_id="items",
        created_by=one.anna,
        name="b",
        columns=[],
        token_cap=0,
    )
    db.add(batch)
    await db.flush()
    item = {"batch_id": batch.id, "row_index": 0, "input": {}, "agent_run_id": run_id}
    db.add(m.AgentBatchRow(tenant_id=one.world.tenant, **item))


async def _flow_with(one: Office, *stages: uuid.UUID, key: str | None = None) -> uuid.UUID:
    """A flow run whose stored stages name these runs."""
    flow = await _flow_started_by(one, key)
    named = {f"s{at}": {"run_id": str(run_id)} for at, run_id in enumerate(stages)}
    await one.world.change(m.FlowRun, flow, context={"stages": named})
    return flow


@pytest.mark.parametrize("private", [True, False])
@pytest.mark.parametrize("before", ["stage", "item", "stage_of_flow_before"])
async def test_nor_what_an_earlier_stage_of_the_flow_hands_on(
    one: Office, before: str, private: bool
) -> None:
    """Anna may make her own agent a stage of a flow, before one that is
    everybody's."""
    await one.open()
    nora, theirs = one.agent, one.team
    if private:
        async with one.world.app_session(one.world.tenant) as db:
            own = m.Department(
                tenant_id=one.world.tenant,
                name="Anna",
                kind="personal",
                owner_member_id=one.anna,
                frame={"tools": {}, "closed": True},
            )
            db.add(own)
            await db.flush()
            theirs = own.id
    one.agent = await one.new_agent(theirs)
    earlier = await one.scheduled()
    one.agent = nora
    if before == "item":
        flow = await _flow_with(one)
        async with one.world.app_session(one.world.tenant) as db:
            await _batch_item(db, one, flow, earlier)
    else:
        flow = await _flow_with(one, earlier)
        if before == "stage_of_flow_before":
            flow = await _flow_with(one, key=f"flow_run:{flow}:{uuid.uuid4()}")
    one.run_id = await one.new_run(source="flow", context={FLOW_ROOT_KEY: str(flow)})
    async with one.world.app_session(one.world.tenant) as db:
        await one.noted(db)
    assert await one.told() == ([] if private else [("agent_changed", "7")])


async def test_two_flows_that_started_each_other_are_followed_once(one: Office) -> None:
    await one.open()
    first = await _flow_with(one, one.run_id)
    second = await _flow_with(one, one.run_id, key=f"flow_run:{first}:{uuid.uuid4()}")
    await one.world.change(m.FlowRun, first, trigger_key=f"flow_run:{second}:{uuid.uuid4()}")
    one.run_id = await one.new_run(source="flow", context={FLOW_ROOT_KEY: str(first)})
    async with one.world.app_session(one.world.tenant) as db:
        await one.noted(db)
    assert await one.told() == [("agent_changed", "7")]


async def test_a_member_may_make_their_own_agent_a_stage(one: Office) -> None:
    """Why the stages before are looked at."""
    await one.open()
    frame = {"tools": {}, "closed": True}
    await one.world.change(
        m.Department, one.team, kind="personal", owner_member_id=one.anna, frame=frame
    )
    await one.world.change(m.Agent, one.agent.id, current_version_id=uuid.uuid4())
    async with one.world.app_session(one.world.tenant) as db:
        asked = {"agent_ids": [one.agent.id], "token_role": "org_admin"}
        assert await check_start_reach(db, member_id=one.anna, **asked) == []
        assert await check_start_reach(db, member_id=one.ben, **asked) != []


@pytest.mark.parametrize(
    "why",
    [
        "stage_gone",
        "run_gone",
        "no_id",
        "too_long",
        "flow_gone",
        "flows_run_gone",
        "handoffs_run_gone",
    ],
)
async def test_work_nobody_can_trace_counts_as_private(one: Office, why: str) -> None:
    await one.open()
    if why in ("run_gone", "no_id"):
        link = str(uuid.uuid4()) if why == "run_gone" else "?"
        one.run_id = await one.new_run(source="delegation", context={"parent_run_id": link})
    elif why == "too_long":
        for _ in range(13):
            link = str(one.run_id)
            one.run_id = await one.new_run(source="delegation", context={"parent_run_id": link})
    elif why == "handoffs_run_gone":
        async with one.world.app_session(one.world.tenant) as db:
            task = m.Task(
                tenant_id=one.world.tenant, department_id=one.team, title="gone", state="done"
            )
            db.add(task)
            await db.flush()
            task_id = task.id
        await _handed_over(one, one.run_id, task_id)
    elif why == "stage_gone":
        flow = await _flow_with(one, one.run_id, uuid.uuid4())
        one.run_id = await one.new_run(source="flow", context={FLOW_ROOT_KEY: str(flow)})
    else:
        key = f"agent_run:{uuid.uuid4()}:{uuid.uuid4()}"
        flow = uuid.uuid4() if why == "flow_gone" else await _flow_started_by(one, key)
        one.run_id = await one.new_run(source="flow", context={FLOW_ROOT_KEY: str(flow)})
    async with one.world.app_session(one.world.tenant) as db:
        await one.noted(db)
    assert await one.touched() == set()


async def test_a_flow_nobodys_run_started_is_everybodys(one: Office) -> None:
    await one.open()
    flow = await _flow_started_by(one, None)
    one.run_id = await one.new_run(source="flow", context={FLOW_ROOT_KEY: str(flow)})
    async with one.world.app_session(one.world.tenant) as db:
        await one.noted(db)
    assert await one.told() == [("agent_changed", "7")]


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


# ------------------------------------------------ a run at work, a record comes


@asynccontextmanager
async def _delivered_during_a_leg(one: Office) -> AsyncIterator[Any]:
    """An earlier leg changed invoice 7. The map hears of it while the next leg
    holds the run."""
    await one.open()
    await one.organisation()
    await one.emptied()
    await one.call("update_record", UPDATE)
    async with one.world.app_session(one.world.tenant) as leg:
        await leg.execute(
            select(m.AgentRun.id).where(m.AgentRun.id == one.run_id).with_for_update()
        )
        async with asyncio.timeout(5):
            await one.delivered(one.source, "7")
        assert await one.told() == []
        yield leg


async def test_the_next_leg_makes_up_for_a_record_that_came_meanwhile(one: Office) -> None:
    async with _delivered_during_a_leg(one) as leg:
        await one.noted(leg, tool="get_record", arguments={**READ, "record_id": 8})
    assert await one.told() == [("agent_changed", "7")]
    await one.again()
    await touches.make_up_events()
    assert await one.told() == [("agent_changed", "7")]


async def test_so_does_the_end_of_the_run(one: Office) -> None:
    async with _delivered_during_a_leg(one) as leg:
        await RunRepository(leg).transition(
            await leg.get_one(m.AgentRun, one.run_id), RunState.DONE
        )
    assert await one.told() == [("agent_changed", "7"), ("task_done", "7")]
    await one.again()
    await touches.make_up_events()
    assert await one.told() == [("agent_changed", "7"), ("task_done", "7")]


async def test_the_end_of_the_run_tells_its_handoffs_too(one: Office) -> None:
    await one.open()
    await one.emptied()
    await one.call("update_record", UPDATE)
    worked = one.run_id
    await _handed_over(one, worked)
    one.run_id = worked
    async with one.world.app_session(one.world.tenant) as leg:
        run = await leg.get_one(m.AgentRun, worked, with_for_update=True)
        async with asyncio.timeout(5):
            await one.delivered(one.source, "7")
        assert await one.told() == []
        await RunRepository(leg).transition(run, RunState.DONE)
    assert await one.told() == [("agent_changed", "7"), ("handed_over", "7"), ("task_done", "7")]


async def test_what_nobody_holds_is_told_all_the_same(one: Office) -> None:
    await one.open()
    await one.emptied()
    await one.call("update_record", UPDATE)
    at_work, one.run_id = one.run_id, await one.scheduled()
    async with one.world.app_session(one.world.tenant) as db:
        await one.noted(db)
    async with one.world.app_session(one.world.tenant) as leg:
        await leg.get_one(m.AgentRun, at_work, with_for_update=True)
        await one.delivered(one.source, "7")
        assert await one.told() == [("agent_changed", "7")]


async def test_a_card_in_use_is_not_waited_for(one: Office) -> None:
    await one.open(frame={"approval_actions": ["modify"]})
    await one.organisation()
    await one.call("update_record", UPDATE)
    await one.decided_by(BEN, "reject")
    await one.emptied()
    async with one.world.app_session(one.world.tenant) as db:
        await db.execute(select(m.ApprovalRequest.id).with_for_update())
        async with asyncio.timeout(5):
            await one.delivered(one.source, "7")
    assert await one.told() == []
    await touches.make_up_events()
    assert await one.told() == [("rejected", "7")]


async def _missed(one: Office) -> None:
    """A run changes invoice 7 and ends while somebody holds the record."""
    async with one.world.app_session(one.world.tenant) as db:
        await db.execute(select(m.WorldRef.id).with_for_update())
        await one.call("update_record", UPDATE)
        await one.ends()
    assert await one.told() == []


async def _ended_ago(one: Office, hours: float) -> None:
    async with one.world.app_session(one.world.tenant) as db:
        at = dt.datetime.now(dt.UTC) - dt.timedelta(hours=hours)
        of_run = m.RunStateTransition.run_id == one.run_id
        await db.execute(update(m.RunStateTransition).where(of_run).values(at=at))


BOTH = [("agent_changed", "7"), ("task_done", "7")]


async def test_a_run_that_ends_before_the_page_commits_is_made_up_for(one: Office) -> None:
    """The page does not see the run's touch, nor the run the page's record."""
    await one.open()
    await one.organisation()
    await one.emptied()
    async with one.world.app_session(one.world.tenant) as page:
        await one.delivered(one.source, "7", page)
        await one.call("update_record", UPDATE)
        await one.ends()
    assert await one.told() == []
    await touches.make_up_events()
    assert await one.told() == BOTH
    await touches.make_up_events()
    assert await one.told() == BOTH


async def test_so_is_one_that_ended_while_the_record_was_held(one: Office) -> None:
    await one.open()
    await one.organisation()
    await _missed(one)
    await touches.make_up_events()
    assert await one.told() == BOTH


async def test_after_a_restart_a_tick_looks_back_a_day(
    one: Office, monkeypatch: pytest.MonkeyPatch
) -> None:
    await one.open()
    await one.organisation()
    await touches.make_up_events()
    await _missed(one)
    await _ended_ago(one, 3)
    await touches.make_up_events()
    assert await one.told() == []
    monkeypatch.setattr(touches, "_swept", {})
    await _ended_ago(one, 25)
    await touches.make_up_events()
    assert await one.told() == []
    monkeypatch.setattr(touches, "_swept", {})
    await _ended_ago(one, 23)
    await touches.make_up_events()
    assert await one.told() == BOTH


async def test_a_tick_looks_back_to_the_last_full_one(
    one: Office, monkeypatch: pytest.MonkeyPatch
) -> None:
    await one.open()
    await one.organisation()
    long_ago = dt.datetime.now(dt.UTC) - dt.timedelta(hours=5)
    monkeypatch.setattr(touches, "_swept", {one.world.tenant: long_ago})
    await _missed(one)
    await _ended_ago(one, 5.1)
    await touches.make_up_events()
    assert await one.told() == BOTH


async def _missed_runs(one: Office, *hours_ago: float) -> list[uuid.UUID]:
    """Each changed invoice 7 before the page with it was committed."""
    await one.open()
    await one.organisation()
    await one.emptied()
    ended: list[uuid.UUID] = []
    async with one.world.app_session(one.world.tenant) as page:
        await one.delivered(one.source, "7", page)
        for hours in hours_ago:
            one.run_id = await one.scheduled()
            async with one.world.app_session(one.world.tenant) as db:
                await one.noted(db)
            await one.ends()
            await _ended_ago(one, hours)
            ended.append(one.run_id)
    return ended


async def _changes_told(one: Office) -> set[uuid.UUID | None]:
    return {e.run_id for e in await one.rows(m.WorldEvent) if e.what == "agent_changed"}


async def test_a_tick_makes_up_for_only_so_much_and_the_next_goes_on(
    one: Office, monkeypatch: pytest.MonkeyPatch
) -> None:
    runs = await _missed_runs(one, 0.3, 0.2, 0.1)
    monkeypatch.setattr(touches, "_RUNS_A_TICK", 1)
    for told in (1, 2, 3):
        await touches.make_up_events()
        assert await _changes_told(one) == set(runs[:told])


async def test_what_was_not_committed_is_looked_at_again(
    one: Office, monkeypatch: pytest.MonkeyPatch
) -> None:
    runs = await _missed_runs(one, 20, 19, 18)
    monkeypatch.setattr(touches, "_RUNS_A_TICK", 1)
    await touches.make_up_events()

    @asynccontextmanager
    async def fails(tenant_id: uuid.UUID | None) -> AsyncIterator[Any]:
        async with tenant_session(tenant_id) as db:
            yield db
            if tenant_id == one.world.tenant:
                raise ConnectionError

    with monkeypatch.context() as patch:
        patch.setattr("oc8.db.session.tenant_session", fails)
        await touches.make_up_events()
    assert await _changes_told(one) == set(runs[:1])
    for _ in range(3):
        await touches.make_up_events()
    assert await _changes_told(one) == set(runs)


async def test_a_run_whose_events_fail_does_not_stop_the_others(
    one: Office, monkeypatch: pytest.MonkeyPatch
) -> None:
    first, bad, last = await _missed_runs(one, 0.3, 0.2, 0.1)
    tells = touches._events_of_ended

    async def fails(db: Any, notes: Any) -> Any:
        if bad in {note.run_id for note in notes}:
            await db.execute(text("SELECT 'SECRET-1' || chr(0)"))
        return await tells(db, notes)

    monkeypatch.setattr(touches, "_events_of_ended", fails)
    await touches.make_up_events()
    assert await _changes_told(one) == {first, last}


async def test_the_next_tick_begins_after_the_organisation_the_last_stopped_at(
    monkeypatch: pytest.MonkeyPatch, one: Office
) -> None:
    """A large one fills every tick; the small ones get their turn all the same."""
    await one.organisation()
    small = uuid.uuid4()
    async with one.world.app_session(small) as db:
        db.add(m.Organization(id=small, slug=small.hex, name="Small", settings={}))
    async with tenant_session(None) as db:
        everyone = sorted(await db.scalars(select(m.Organization.id)))
    large, seen = everyone[0], list[uuid.UUID]()

    async def step(tenant_id: uuid.UUID, left: int, _until: float) -> int:
        seen.append(tenant_id)
        return 0 if tenant_id == large else left

    monkeypatch.setattr(touches, "_no_system", {})
    monkeypatch.setattr(touches, "_stopped_at", {})
    for _ in range(3):
        await touches._for_tenants("a test", true(), step, 1)
    assert seen == [large, *everyone[1:], large, *everyone[1:], large]


async def test_a_look_costs_the_same_however_many_runs_ended(one: Office) -> None:
    await _missed_runs(one, *[0.1] * 3)
    asked: list[str] = []

    def count(*said: Any) -> None:
        asked.append(said[2])

    async def cost() -> int:
        await touches.make_up_events()
        async with tenant_session(one.world.tenant) as db:
            work = await touches._ended_or_decided(db, one.world.tenant, _a_day_ago(), 200)
            asked.clear()
            event.listen(Engine, "before_cursor_execute", count)
            try:
                await touches._tell_all(db, [note for *_, note in work])
            finally:
                event.remove(Engine, "before_cursor_execute", count)
        return len(asked)

    few = await cost()
    for _ in range(5):
        one.run_id = await one.scheduled()
        async with one.world.app_session(one.world.tenant) as db:
            await one.noted(db)
        await one.ends()
    assert len(await _changes_told(one)) == 8 and await cost() == few


def _a_day_ago() -> touches._Sweep:
    now = dt.datetime.now(dt.UTC)
    return touches._Sweep(now, now - dt.timedelta(days=1), uuid.UUID(int=0))


async def test_a_delivery_waits_for_nobody_and_never_fails(
    one: Office, monkeypatch: pytest.MonkeyPatch
) -> None:
    await one.open()
    await one.call("update_record", UPDATE)
    async with one.world.app_session(one.world.tenant) as db:
        await db.execute(delete(m.WorldEvent))
    async with one.world.app_session(one.world.tenant) as other:
        # The same event, not committed yet.
        await touches.attach_history(other, list(await other.scalars(select(m.WorldRef))))
        async with asyncio.timeout(5), one.world.app_session(one.world.tenant) as page:
            refs = list(await page.scalars(select(m.WorldRef).order_by(m.WorldRef.record_id)))
            page.add(_reference(one, one.source, "9"))
            await touches.attach_history(page, refs)

    async def broken(db: Any, *_where: Any) -> Any:
        return await db.execute(text("SELECT 'SECRET-1' || chr(0)"))

    monkeypatch.setattr(touches, "_tasks", broken)
    await one.delivered(one.source, "10")
    assert {ref.record_id for ref in await one.rows(m.WorldRef)} == {"7", "8", "9", "10"}


async def test_an_organisation_without_a_system_costs_no_transaction(
    one: Office, monkeypatch: pytest.MonkeyPatch
) -> None:
    await one.open()
    await one.organisation()
    opened: list[uuid.UUID | None] = []

    def counted(tenant_id: uuid.UUID | None) -> Any:
        opened.append(tenant_id)
        return tenant_session(tenant_id)

    monkeypatch.setattr("oc8.db.session.tenant_session", counted)
    monkeypatch.setattr(touches, "mapped", lambda _conn: None)
    await touches.backfill_touches()
    assert opened.count(one.world.tenant) == 1
    await touches.backfill_touches()
    await touches.make_up_events()
    assert opened.count(one.world.tenant) == 1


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


async def test_a_run_not_over_yet_has_no_end_to_tell(one: Office) -> None:
    """Another run of its task is, and the task with it."""
    await one.open()
    await one.emptied()
    await one.call("update_record", UPDATE)
    await one.next_run(None)
    await one.ends()
    await one.delivered(one.source, "7")
    assert await one.told() == [("agent_changed", "7")]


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


@pytest.mark.parametrize("changed_first", [True, False])
async def test_a_handoff_in_the_same_leg_is_told_if_it_came_after(
    one: Office, changed_first: bool
) -> None:
    """A leg is one transaction, and the database's time stands still in it."""
    await one.open()
    async with one.world.app_session(one.world.tenant) as leg:
        if not changed_first:
            await _hand_over(leg, one, one.run_id)
        await one.noted(leg)
        if changed_first:
            await _hand_over(leg, one, one.run_id)
    handed_over = [("handed_over", "7")] if changed_first else []
    assert await one.told() == [("agent_changed", "7"), *handed_over]


async def test_a_handoff_is_told_with_what_the_one_who_handed_over_had_read(one: Office) -> None:
    await one.open()
    await one.call("get_record", READ)
    first = one.run_id
    await one.next_run(None)
    await one.call("search_records", READ_CONTACTS)
    second = one.run_id
    await _handed_over(one, second)
    event = await one.event("handed_over")
    assert (first != second, event.run_id) == (True, second)
    assert event.data_rights is not None
    read = {entry.rpartition(":")[2] for entry in event.data_rights[AREAS_KEY]}
    assert read >= {"accounting", "contacts"}


async def test_a_handoff_out_of_private_work_is_not_told(one: Office) -> None:
    """Its task was everybody's before the assistant took it up."""
    await one.open()
    await one.call("get_record", READ)
    await one.next_run(None)
    who = await one.new_agent(one.team, is_tenant_assistant=True)
    await one.world.change(m.AgentRun, one.run_id, agent_id=who.id)
    await _handed_over(one, one.run_id)
    await one.again()
    assert await one.told() == []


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


async def _another(one: Office, *, record: Any = 7) -> uuid.UUID:
    """One more run that changed a record before touches were kept."""
    one.run_id = await one.scheduled()
    arguments = {**UPDATE, "record_id": record}
    async with one.world.app_session(one.world.tenant) as db:
        run = await db.get_one(m.AgentRun, one.run_id)
        assert run.task_id is not None
        await record_invocation(
            db,
            tenant_id=one.world.tenant,
            task_id=run.task_id,
            tool="update_record",
            arguments=arguments,
            result=json.dumps({"record": {"id": record}}),
            account=one.org_login,
            connection_id=one.conn.id,
        )
        call = {"tool": "update_record", "arguments": arguments, "state": "done"}
        run.context = {**run.context, "toolCalls": [call]}
        run.state = "done"
    return one.run_id


async def _backfilled(one: Office) -> bool:
    [organisation] = await one.rows(m.Organization)
    return touches.BACKFILLED_KEY in organisation.settings


async def test_a_run_that_cannot_be_kept_does_not_stop_the_rest(
    one: Office, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    await one.open()
    await one.organisation()
    good = [await _another(one, record=7), await _another(one, record=8)]
    bad = await _another(one, record=9)
    keeps = touches._add_earlier

    async def fails(db: Any, run: m.AgentRun, conns: Any) -> None:
        await keeps(db, run, conns)
        if run.id == bad:
            await db.execute(text("SELECT 'SECRET-1' || chr(0)"))

    monkeypatch.setattr(touches, "_add_earlier", fails)
    await touches.backfill_touches()
    assert {t.run_id for t in await one.rows(m.WorldTouch)} == set(good)
    assert await _backfilled(one)
    assert str(bad) in caplog.text and "SECRET" not in caplog.text


@pytest.mark.parametrize("limit", ["runs", "time"])
async def test_a_tick_adds_only_so_much_and_the_next_goes_on(
    one: Office, limit: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    await one.open()
    await one.organisation()
    ids = [await _another(one, record=record) for record in (7, 8, 9)]
    if limit == "runs":
        monkeypatch.setattr(touches, "_RUNS_A_TICK", 2)
    else:
        monkeypatch.setattr(touches, "_SECONDS_A_TICK", 0.0)
    before = 0
    for _ in range(len(ids) + 1):
        done = await _backfilled(one)
        await touches.backfill_touches()
        now = len(await one.rows(m.WorldTouch))
        assert now - before <= (2 if limit == "runs" else 1) and (now > before or before == 3)
        assert not done or before == 3
        before = now
    assert before == 3 and await _backfilled(one)
    [organisation] = await one.rows(m.Organization)
    assert organisation.settings.keys() == {"kept", touches.BACKFILLED_KEY}


async def test_an_organisation_waits_for_its_first_mapped_system(
    one: Office, monkeypatch: pytest.MonkeyPatch
) -> None:
    await one.open()
    await one.organisation()
    await _another(one)
    with monkeypatch.context() as patch:
        patch.setattr(touches, "mapped", lambda _conn: None)
        await touches.backfill_touches()
    assert (await _backfilled(one), await one.touched()) == (False, set())
    monkeypatch.setattr(touches, "_LOOK_AGAIN", 0.0)
    await touches.backfill_touches()
    assert (await _backfilled(one), await one.touched()) == (True, {(INVOICE, "7", "changed")})


async def test_after_a_restore_the_work_is_added_again(one: Office) -> None:
    """The restore takes the connections and with them all touches."""
    await one.open()
    await one.organisation()
    await _did_before(one)
    await touches.backfill_touches()
    tenant = one.world.tenant
    async with one.world.app_session(tenant) as db:
        _, archive = await export_archive(db, tenant_id=tenant, passphrase=None)
    async with one.world.app_session(tenant) as db:
        await restore_from_archive(
            db,
            tenant_id=tenant,
            archive_bytes=archive,
            passphrase=None,
            actor_type="human",
            actor_id=uuid.uuid4(),
        )
    assert (await _backfilled(one), await one.touched()) == (False, set())
    [organisation] = await one.rows(m.Organization)
    assert organisation.settings == {"kept": 1}
    await one.on_the_map(one.conn, one.org_login, "7")
    for _ in range(2):
        await touches.backfill_touches()
        assert (await _backfilled(one), len(await one.rows(m.WorldTouch))) == (True, 1)
    assert await one.touched() == {(INVOICE, "7", "changed")}
    assert await one.told() == [("agent_changed", "7")]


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

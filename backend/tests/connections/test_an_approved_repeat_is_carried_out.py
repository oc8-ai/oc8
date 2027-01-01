"""A conversation keeps one task for as long as it lasts, and a change may be wanted again in
it: Monday, then Tuesday, then Monday. Whoever says yes to a card gets what it says done,
once: never the result of an earlier one instead, and never twice for one yes."""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import func, select

from oc8 import models as m
from oc8.agent.engine import run_agent
from oc8.agent.harness.calls import call_sig
from oc8.agent.tool_idempotency import REPLAY_NOTE, record_invocation, replayed_result
from oc8.capas.discovery import invalidate_discovery_cache
from oc8.config import get_settings
from oc8.copilot.direct_access import ALREADY_WAITS
from oc8.data_rights.decide import Reader
from oc8.modelrouter import ToolCall
from oc8.modelrouter.types import CompletionResult, Usage
from oc8.runtime.approval_resume import live_decisions
from tests.agent.test_engine_direct_access import _copilot, _patch
from tests.agent.test_engine_parallel_reads import (
    _fixture,
    _RecordingServer,
    _ScriptedStream,
    _StubSession,
    _turn,
)
from tests.api.test_internal_agent import (
    _as_stream,
    _EmptySchemaSession,
    _mcp_backed_run,
    _post_step,
    _post_tool,
)
from tests.api.test_mcp_gateway import _FakeMcp, _rpc, _seed, _token
from tests.approvals.test_tool_allow_rules import _rule
from tests.conftest import AppSessionFactory
from tests.connections.own_login import KEY, bridges, own_office, ship
from tests.connections.test_own_login_rule import _cards, _go, _turn_of, _yes
from tests.copilot.direct_access_helpers import chat_run, direct_office, grant
from tests.data_rights.rights import NOBODY_ASKED
from tests.runtime.test_always_allow_chain import _execute

pytestmark = pytest.mark.asyncio

DAYS = ["Monday", "Tuesday", "Monday"]


@pytest.fixture
def _capa(
    _connection_settings: None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Iterator[None]:
    ship(tmp_path, monkeypatch)
    yield
    get_settings.cache_clear()
    invalidate_discovery_cache()


def _set(day: str) -> ToolCall:
    return ToolCall(
        id=uuid.uuid4().hex, name="update_record", arguments={"id": 7, "values": {"comment": day}}
    )


def _written(recorder: _RecordingServer) -> list[str]:
    return [args["values"]["comment"] for name, args in recorder.calls if name == "update_record"]


@pytest.mark.usefixtures("_capa")
@pytest.mark.parametrize("door", ["web", "messenger"])
async def test_monday_tuesday_monday_are_three_writes(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch, door: str
) -> None:
    recorder = _RecordingServer(delay_s=0)
    script = [turn for day in DAYS for turn in (_turn("", _set(day)), *_leg(day))]
    # The last one once more, by a leg that starts again on the same yes.
    bridges(monkeypatch, recorder, [*script, _turn("", _set("Monday"))])
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        office = await own_office(db, tenant)
        agent = await _copilot(db, office)
        for index, day in enumerate(DAYS):
            run = await _turn_of(db, office, door)
            assert (await _go(db, office, agent, run)).status == "waiting_for_approval"
            card = (await _cards(db))[-1]
            assert _written(recorder) == DAYS[:index]
            await _yes(db, office, card)
            await db.refresh(run)
            result = await _go(db, office, agent, run, resumed=True)
            assert result.status == "done" and _written(recorder) == DAYS[: index + 1], day
            assert await _kept(db) == index + 1
            assert all(REPLAY_NOTE not in str(c.get("result")) for c in result.tool_calls)
            run.state = "done"
            await db.flush()
        await db.refresh(run)
        assert (await _go(db, office, agent, run, resumed=True)).status == "waiting_for_approval"
        assert _written(recorder) == DAYS


@pytest.mark.parametrize("yes", [True, False])
async def test_a_yes_counts_though_the_rules_let_the_call_through_since(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch, yes: bool
) -> None:
    """Without one the same call as long ago is answered from then, as ever."""
    recorder = _RecordingServer(delay_s=0)

    async def _open(*_a: Any, **_kw: Any) -> _StubSession:
        return _StubSession(recorder, ["update_record"])

    def _stream(*args: Any, **kw: Any) -> Any:
        ran = kw["messages"][-1].role == "tool"
        turn = _turn("Done.") if ran else _turn("", _set("Monday"))
        return _ScriptedStream([turn if kw.get("tools") else _turn("NONE")])(*args, **kw)

    monkeypatch.setattr("oc8.agent.engine._open_mcp_session", _open)
    monkeypatch.setattr("oc8.agent.engine.stream_completion_with_fallback", _stream)
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        agent, conn = await _fixture(
            db, tenant, tool_scopes={"read": [], "modify": ["update_record"]}, approval_actions=[]
        )
        agent.definition = {**(agent.definition or {}), "autonomy": "autonomous"}
        task = m.Task(
            tenant_id=tenant,
            department_id=agent.department_id,
            assigned_agent_id=agent.id,
            title="x",
            state="in_progress",
        )
        db.add(task)
        await db.flush()
        run = m.AgentRun(
            tenant_id=tenant,
            agent_id=agent.id,
            task_id=task.id,
            source="chat",
            state="running",
            context={**NOBODY_ASKED, "task": "go"},
        )
        db.add(run)
        await db.flush()
        await _ran_before(db, run, _set("Monday"))
        decided = None
        if yes:
            _approve(run, _set("Monday"), "a1")
            await db.flush()
            decided = await live_decisions(
                db, context=run.context, tenant_id=tenant, task_id=task.id
            )
        result = await run_agent(
            db,
            agent=agent,
            task_text="go",
            tenant_id=tenant,
            run_id=run.id,
            mcp_conn=conn,
            pre_decided=decided,
        )
        assert result.status == "done"
        assert _written(recorder) == (["Monday"] if yes else [])
        assert await _kept(db) == (2 if yes else 1)


async def _kept(db: Any) -> int:
    """How many writes are remembered: each yes has one of its own."""
    written = m.ToolInvocation.tool.in_(["update_record", "create_record"])
    return await db.scalar(select(func.count()).select_from(m.ToolInvocation).where(written)) or 0


@pytest.mark.usefixtures("_capa")
async def test_a_yes_to_a_call_that_asked_a_question_first(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """It is made again by oc8 itself once the question is answered."""
    recorder = _RecordingServer(delay_s=0)
    bridges(monkeypatch, recorder, [_turn("", _set("Monday")), _turn("Done."), _turn("Done.")])
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        office = await own_office(db, tenant)
        agent = await _copilot(db, office)
        before = await _turn_of(db, office)
        await _go(db, office, agent, before)
        (old,) = await _cards(db)
        before.state = "interrupted"
        await _ran_before(db, before, _set("Monday"))
        asked = {
            "connection": KEY,
            "tool": "update_record",
            "arguments": old.payload["arguments"],
            "question": "q",
            "merged": True,
        }
        answers = [{"question": "q", "answer": "x"}]
        extra = {"pending_elicitation": asked, "clarifications": answers}
        run = await chat_run(db, office, extra=extra)
        assert (await _go(db, office, agent, run)).status == "waiting_for_approval"
        await _yes(db, office, (await _cards(db))[-1])
        await db.refresh(run)
        assert (await _go(db, office, agent, run, resumed=True)).status == "done"
        assert _written(recorder) == ["Monday"] and await _kept(db) == 2


async def test_a_yes_to_a_call_that_asked_first_in_the_isolated_loop(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[str] = []

    async def _call(*_a: Any, **_kw: Any) -> str:
        calls.append("write")
        return "written"

    monkeypatch.setattr("oc8.agent.mcp_pool.call", _call)
    monkeypatch.setattr(
        "oc8.api.v1.internal_agent.stream_completion_with_fallback", _as_stream(_says_ok)
    )
    call = ToolCall(id="c", name="create_record", arguments={"id": 7})
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        agent_id, run_id = await _mcp_backed_run(db, tenant, destructive_tools=["create_record"])
        run = await db.get_one(m.AgentRun, run_id)
        await _ran_before(db, run, call)
        _approve(run, call, "a1")
        run.context = {
            **run.context,
            "transcript": [{"role": "system", "content": "s"}, {"role": "user", "content": "u"}],
            "tool_file_arguments": {},
            "tool_file_connections": ["odoo"],
            "pending_elicitation": {
                "connection": "odoo",
                "tool": call.name,
                "arguments": call.arguments,
                "question": "q",
                "merged": True,
            },
            "clarifications": [{"question": "q", "answer": "x"}],
        }
    await _post_step(tenant, agent_id, run_id)
    async with app_session(tenant) as db:
        assert calls == ["write"] and await _kept(db) == 2


async def _says_ok(*_a: object, **_kw: object) -> CompletionResult:
    return CompletionResult(
        text="ok", tool_calls=[], usage=Usage(), stop_reason="stop", provider="p", model="m"
    )


@pytest.mark.parametrize("runs", [1, 2])
async def test_a_rule_that_always_says_yes_covers_no_repeat_of_the_same_run(
    app_session: AppSessionFactory, redis_url: str, monkeypatch: pytest.MonkeyPatch, runs: int
) -> None:
    """Nobody looked at the second one. In a later run it is wanted again."""

    def update() -> Any:
        call = ToolCall(id=uuid.uuid4().hex, name="update_record", arguments={"id": 7})
        return _turn("", call)

    # Asked, then made; within one run a second time.
    one_run = [update(), update(), *([update(), update()] if runs == 1 else []), _turn("Done.")]
    recorder = _RecordingServer(delay_s=0)
    _patch(monkeypatch, recorder, one_run * runs)
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        office = await direct_office(db, tenant)
        await grant(db, office)
        await _copilot(db, office)
        await _rule(db, office)
        said = {"operator_role": "member", "acting_token_role": "member"}
        ids = [(await chat_run(db, office, state="queued", extra=said)).id for _ in range(runs)]
    for run_id in ids:
        for _ in range(4):
            await _execute(tenant, run_id)
    assert [name for name, _args in recorder.calls] == ["update_record"] * runs
    async with app_session(tenant) as db:
        assert [(await db.get_one(m.AgentRun, run_id)).state for run_id in ids] == ["done"] * runs


def _leg(day: str) -> list[Any]:
    return [_turn("", _set(day)), _turn("Done.")]


@pytest.mark.usefixtures("_capa")
async def test_an_approved_card_not_carried_out_yet_is_still_open(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    recorder = _RecordingServer(delay_s=0)
    bridges(
        monkeypatch,
        recorder,
        [
            _turn("", _set("Monday")),
            _turn("", _set("Monday")),
            _turn("It runs in a moment."),
            *_leg("Monday"),
            _turn("", _set("Monday")),
        ],
    )
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        office = await own_office(db, tenant)
        agent = await _copilot(db, office)
        first = await _turn_of(db, office, "web")
        await _go(db, office, agent, first)
        (card,) = await _cards(db)
        await _yes(db, office, card)
        between = await _turn_of(db, office, "messenger")
        result = await _go(db, office, agent, between)
        assert result.status == "done" and ALREADY_WAITS in result.tool_calls[0]["result"]
        assert len(await _cards(db)) == 1 and _written(recorder) == []
        await db.refresh(first)
        await _go(db, office, agent, first, resumed=True)
        assert _written(recorder) == ["Monday"]
        # Carried out, though its run has not ended: wanted once more, it is asked.
        assert (await _go(db, office, agent, await _turn_of(db, office))).status == (
            "waiting_for_approval"
        )
        assert len(await _cards(db)) == 2


@pytest.mark.usefixtures("_capa")
@pytest.mark.parametrize("day", ["Monday", "Tuesday"])
async def test_a_card_changed_before_the_yes_is_open_as_it_was_changed(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch, day: str
) -> None:
    recorder = _RecordingServer(delay_s=0)
    bridges(monkeypatch, recorder, [_turn("", _set("Monday")), _turn("", _set(day)), _turn("So.")])
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        office = await own_office(db, tenant)
        agent = await _copilot(db, office)
        await _go(db, office, agent, await _turn_of(db, office))
        (card,) = await _cards(db)
        await _yes(db, office, card)
        card.payload = {**card.payload, "edited_arguments": _set("Tuesday").arguments}
        await db.flush()
        status = (await _go(db, office, agent, await _turn_of(db, office))).status
        assert status == ("done" if day == "Tuesday" else "waiting_for_approval")


def _approve(run: m.AgentRun, call: ToolCall, approval: str) -> None:
    run.context = {
        **run.context,
        "resolved_tool_approvals": [
            {
                "sig": call_sig(call),
                "tool": call.name,
                "arguments": call.arguments,
                "decision": "approve",
                "approval_id": approval,
            }
        ],
    }


@pytest.mark.parametrize("held", [True, False])
async def test_at_the_gateway(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch, held: bool
) -> None:
    """Also when the rules let the call through since somebody said yes to it."""
    monkeypatch.setattr("oc8.agent.mcp_client.McpSession", _FakeMcp)
    _FakeMcp.calls = []
    call = ToolCall(
        id="c", name="create_record", arguments={"values": {"amount_total": 4200 if held else 1}}
    )
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        agent_id, run_id, _ = await _seed(db, tenant)
        run = await db.get_one(m.AgentRun, run_id)
        await _ran_before(db, run, call)
        _approve(run, call, "a1")

    async def again() -> dict[str, Any]:
        said = {"name": call.name, "arguments": call.arguments}
        code, body = await _rpc(_token(tenant, agent_id, run_id), "tools/call", said)
        assert code == 200, body
        return dict(body["result"])

    first = await again()
    assert first["isError"] is False and REPLAY_NOTE not in first["content"][0]["text"]
    assert len(_FakeMcp.calls) == 1
    async with app_session(tenant) as db:
        assert await _kept(db) == 2
    text = (await again())["content"][0]["text"]
    assert len(_FakeMcp.calls) == 1
    assert ("approval" in text.lower()) if held else (REPLAY_NOTE in text)


@pytest.mark.parametrize("held", [True, False])
async def test_in_the_isolated_loop(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch, held: bool
) -> None:
    calls: list[str] = []

    class _Session(_EmptySchemaSession):
        async def call(self, name: str, arguments: dict[str, Any]) -> str:
            calls.append(name)
            return f"written {len(calls)}"

    monkeypatch.setattr("oc8.agent.mcp_client.McpSession", _Session)
    call = ToolCall(id="c", name="create_record", arguments={"id": 7})
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        agent_id, run_id = await _mcp_backed_run(
            db, tenant, **({"destructive_tools": ["create_record"]} if held else {})
        )
        run = await db.get_one(m.AgentRun, run_id)
        await _ran_before(db, run, call)
        _approve(run, call, "a1")
    said = {"id": 7, "justification": "wanted again"}
    code, body = await _post_tool(tenant, agent_id, run_id, "create_record", said)
    assert (code, body["status"]) == (200, "ok") and "written 1" in body["output"], body
    code, body = await _post_tool(tenant, agent_id, run_id, "create_record", said)
    assert len(calls) == 1
    if held:
        assert body["status"] == "waiting_for_approval", body
    else:  # what it did last, not the first of them
        assert "written 1" in body["output"] and REPLAY_NOTE in body["output"]


async def _ran_before(db: Any, run: m.AgentRun, call: ToolCall) -> None:
    conn = await db.scalar(select(m.McpConnection.id))
    await record_invocation(
        db,
        tenant_id=run.tenant_id,
        task_id=run.task_id,
        tool=call.name,
        arguments=call.arguments,
        result="long ago",
        connection_id=conn,
    )


async def test_a_retry_on_one_yes_finds_what_that_one_did(app_session: AppSessionFactory) -> None:
    tenant, task, conn = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    call = {
        "tenant_id": tenant,
        "task_id": task,
        "tool": "update_record",
        "arguments": {"id": 7},
        "connection_id": conn,
    }

    async def found(approval: str | None) -> str | None:
        async with app_session(tenant) as db:
            said = await replayed_result(
                db, **call, reader=Reader(automatic=True), approval=approval
            )
        return said.split("\n")[0] if said else None

    for approval, result in ((None, "one"), ("a", "two"), ("b", "three"), ("b", "four")):
        if result != "four":
            assert await found(approval) is None if approval else True
        async with app_session(tenant) as db:
            await record_invocation(db, **call, result=result, approval=approval)
    assert [await found(key) for key in ("a", "b", "c", None)] == ["two", "three", None, "three"]

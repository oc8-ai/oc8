"""A conversation keeps one task for as long as it lasts, and a change may be wanted again in
it: Monday, then Tuesday, then Monday. Whoever says yes to a card gets what it says done,
once: never the result of an earlier one instead, and never twice for one yes."""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import select

from oc8 import models as m
from oc8.agent.harness.calls import call_sig
from oc8.agent.tool_idempotency import REPLAY_NOTE, record_invocation, replayed_result
from oc8.authz.pdp import Decision, Effect
from oc8.capas.discovery import invalidate_discovery_cache
from oc8.config import get_settings
from oc8.copilot.direct_access import ALREADY_WAITS
from oc8.data_rights.decide import Reader
from oc8.modelrouter import ToolCall
from tests.agent.test_engine_direct_access import _copilot
from tests.agent.test_engine_parallel_reads import _RecordingServer, _turn
from tests.api.test_internal_agent import _EmptySchemaSession, _mcp_backed_run, _post_tool
from tests.api.test_mcp_gateway import _FakeMcp, _rpc, _seed, _token
from tests.conftest import AppSessionFactory
from tests.connections.own_login import bridges, own_office, ship
from tests.connections.test_own_login_rule import _cards, _go, _turn_of, _yes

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
            assert all(REPLAY_NOTE not in str(c.get("result")) for c in result.tool_calls)
            run.state = "done"
            await db.flush()
        await db.refresh(run)
        assert (await _go(db, office, agent, run, resumed=True)).status == "waiting_for_approval"
        assert _written(recorder) == DAYS


@pytest.mark.usefixtures("_capa")
async def test_a_yes_counts_though_the_rules_let_the_call_through_since(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    recorder = _RecordingServer(delay_s=0)
    bridges(monkeypatch, recorder, [_turn("", _set("Monday")), *_leg("Monday")])
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        office = await own_office(db, tenant)
        agent = await _copilot(db, office)
        run = await _turn_of(db, office, "web")
        await _go(db, office, agent, run)
        (card,) = await _cards(db)
        await record_invocation(
            db,
            tenant_id=tenant,
            task_id=run.task_id,
            tool="update_record",
            arguments=card.payload["arguments"],
            result="long ago",
            connection_id=uuid.UUID(card.payload["connection_id"]),
        )
        await _yes(db, office, card)
        await db.refresh(run)
        monkeypatch.setattr(
            "oc8.agent.engine._authorize", lambda *a, **kw: Decision(Effect.ALLOW, "")
        )
        await _go(db, office, agent, run, resumed=True)
        assert _written(recorder) == ["Monday"]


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

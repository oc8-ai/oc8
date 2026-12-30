"""Parallel reads under caps (spec §3.5): when caps.parallel_tool_calls is
set, a turn's leading run of ALLOW + read-tier + non-control tool calls
dispatches concurrently instead of one at a time. Everything after the
first call that breaks that run (a write, a control tool, a non-ALLOW
decision) still runs sequentially through the existing per-call loop."""

from __future__ import annotations

import asyncio
import uuid
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy import select
from tests.automatic_run import run_agent
from tests.conftest import AppSessionFactory
from tests.data_rights.rights import NOBODY_ASKED

from oc8 import models as m
from oc8.agent.harness.calls import call_sig
from oc8.modelrouter import (
    CompletionResult,
    NeutralTool,
    ToolCall,
    Usage,
    chunk_from_result,
)
from oc8.runtime.approval_resume import Decisions

pytestmark = pytest.mark.asyncio


def _turn(text: str, *calls: ToolCall) -> CompletionResult:
    return CompletionResult(
        text=text,
        tool_calls=list(calls),
        usage=Usage(tokens_in=1, tokens_out=1),
        stop_reason="tool_use" if calls else "stop",
        provider="fake",
        model="fake",
    )


class _ScriptedStream:
    """A `stream_completion_with_fallback` stand-in: pops the next scripted
    turn, same as tests/harness/test_parity.py's helper of the same name."""

    def __init__(self, script: list[CompletionResult]) -> None:
        self.script = script

    def __call__(self, *args: Any, **kw: Any) -> Any:
        async def _gen() -> Any:
            yield chunk_from_result(self.script.pop(0))

        return _gen()


class _RecordingServer:
    """Fake MCP server: records call start/end order and enforces that no
    two calls' [start, end) windows overlap unless dispatched concurrently."""

    def __init__(self, delay_s: float = 0.05, *, failures: set[str] | None = None) -> None:
        self.delay_s = delay_s
        self.failures = failures or set()
        self.windows: list[tuple[str, float, float]] = []
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def call(self, name: str, arguments: dict[str, Any]) -> str:
        self.calls.append((name, dict(arguments)))
        start = asyncio.get_event_loop().time()
        await asyncio.sleep(self.delay_s)
        end = asyncio.get_event_loop().time()
        self.windows.append((name, start, end))
        if name in self.failures:
            raise RuntimeError(f"{name} failed")
        return f"{name} result"

    def overlapping_pairs(self) -> int:
        count = 0
        for i, (_, s1, e1) in enumerate(self.windows):
            for _, s2, e2 in self.windows[i + 1 :]:
                if s1 < e2 and s2 < e1:
                    count += 1
        return count


class _StubSession:
    """The connection's tool server: a fixed tool list, calls proxied to a
    shared `_RecordingServer` so tests can inspect dispatch timing."""

    def __init__(self, recorder: _RecordingServer, tool_names: list[str]) -> None:
        self._recorder = recorder
        self.tools = [
            NeutralTool(name=n, description=n, parameters={"type": "object", "properties": {}})
            for n in tool_names
        ]

    async def __aenter__(self) -> _StubSession:
        return self

    async def __aexit__(self, *exc: Any) -> bool:
        return False

    async def call(self, name: str, arguments: dict[str, Any]) -> str:
        return await self._recorder.call(name, arguments)


def _session_factory(recorder: _RecordingServer, tool_names: list[str]) -> Any:
    def _factory(*_args: Any, **_kwargs: Any) -> _StubSession:
        return _StubSession(recorder, tool_names)

    return _factory


async def _fixture(
    db: Any,
    tenant: uuid.UUID,
    *,
    tool_scopes: dict[str, list[str]],
    approval_actions: list[str] | None = None,
    parallel_tool_calls: bool = True,
    outward_tools: list[str] | None = None,
    destructive_tools: list[str] | None = None,
    approval_templates: dict[str, str] | None = None,
    agent_definition: dict[str, Any] | None = None,
) -> tuple[m.Agent, m.McpConnection]:
    frame_policy: dict[str, Any] = {"enabled": True, "read": True, "modify": True}
    if approval_actions:
        frame_policy["approval_actions"] = approval_actions
    dept = m.Department(
        tenant_id=tenant,
        name="Ops",
        frame={"tools": {"things": frame_policy}},
    )
    db.add(dept)
    await db.flush()
    model_config = m.ModelConfig(
        tenant_id=tenant,
        provider="fake",
        model="fake",
        params={"parallel_tool_calls": parallel_tool_calls},
    )
    db.add(model_config)
    await db.flush()
    agent = m.Agent(
        tenant_id=tenant,
        department_id=dept.id,
        model_config_id=model_config.id,
        name="Nora",
        status="running",
        narrowing={},
        definition=agent_definition or {},
        presentation={},
    )
    db.add(agent)
    await db.flush()
    conn_config: dict[str, Any] = {"command": "x", "args": []}
    if outward_tools:
        conn_config["outward_tools"] = outward_tools
    if destructive_tools:
        conn_config["destructive_tools"] = destructive_tools
    if approval_templates:
        conn_config["approval_templates"] = approval_templates
    conn = m.McpConnection(
        tenant_id=tenant,
        department_id=dept.id,
        name="things",
        transport="stdio",
        server_url="stdio://things",
        connected=True,
        config=conn_config,
        scopes=tool_scopes,
    )
    db.add(conn)
    await db.flush()
    return agent, conn


async def test_destructive_gate_parks_with_preview_and_stripped_justification(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    tenant = uuid.uuid4()
    recorder = _RecordingServer()
    monkeypatch.setattr(
        "oc8.agent.mcp_client.McpSession",
        _session_factory(recorder, ["delete_a"]),
    )
    monkeypatch.setattr(
        "oc8.agent.engine.stream_completion_with_fallback",
        _ScriptedStream(
            [
                _turn(
                    "",
                    ToolCall(
                        id="c1",
                        name="delete_a",
                        arguments={"id": 7, "justification": "Duplicate record"},
                    ),
                )
            ]
        ),
    )

    async with app_session(tenant) as db:
        agent, conn = await _fixture(
            db,
            tenant,
            tool_scopes={"read": [], "modify": ["delete_a"]},
            destructive_tools=["delete_a"],
            approval_templates={"delete_a": "Allow deleting record {id}?"},
        )
        result = await run_agent(db, agent=agent, task_text="go", tenant_id=tenant, mcp_conn=conn)
        approval = (
            await db.execute(
                select(m.ApprovalRequest).where(m.ApprovalRequest.task_id == result.task_id)
            )
        ).scalar_one()
        run_id = await db.scalar(select(m.AgentRun.id).where(m.AgentRun.agent_id == agent.id))

    assert result.status == "waiting_for_approval"
    assert recorder.windows == []
    assert approval.payload == {
        "tool": "delete_a",
        "arguments": {"id": 7},
        "justification": "Duplicate record",
        "preview": "Allow deleting record 7?",
        # Raised after the B gate answered "ask": read-before-write had passed.
        "read_before_write_ok": True,
        "gate_connection": "things",
        # An always-allow rule is keyed on these and refuses a destructive tier.
        "risk_tier": "destructive",
        "connection_id": str(conn.id),
        # What it is called now, to tell a rename before the call is made.
        "connection_name": "things",
        "run_id": str(run_id),
        # Which messengers were told: none.
        "channel_handles": {},
        # Why it is held (`guardrails.card_rule`): the basic setting's plain
        # hold -- which still offers no always-allow on a destructive tier.
        "guardrail": {
            "source": "basic",
            "rule_id": None,
            "state": "approval",
            "connection": "things",
            "tool": "delete_a",
        },
    }


@pytest.mark.parametrize(
    ("verdict", "expected_calls", "expected_error"),
    [
        ("approve", 1, None),
        ("reject", 0, "operator rejected this action"),
    ],
)
async def test_resolved_b5_ask_does_not_park_again(
    app_session: AppSessionFactory,
    monkeypatch: pytest.MonkeyPatch,
    verdict: str,
    expected_calls: int,
    expected_error: str | None,
) -> None:
    tenant = uuid.uuid4()
    recorder = _RecordingServer()
    monkeypatch.setattr(
        "oc8.agent.mcp_client.McpSession",
        _session_factory(recorder, ["delete_a"]),
    )
    monkeypatch.setattr(
        "oc8.agent.engine.stream_completion_with_fallback",
        _ScriptedStream(
            [
                _turn(
                    "",
                    ToolCall(
                        id="c1",
                        name="delete_a",
                        arguments={"id": 7, "justification": "Duplicate record"},
                    ),
                ),
                _turn("All done."),
            ]
        ),
    )

    async with app_session(tenant) as db:
        agent, conn = await _fixture(
            db,
            tenant,
            tool_scopes={"read": [], "modify": ["delete_a"]},
            destructive_tools=["delete_a"],
            approval_templates={"delete_a": "Allow deleting record {id}?"},
        )
        resolved_call = ToolCall(id="resolved", name="delete_a", arguments={"id": 7})
        result = await run_agent(
            db,
            agent=agent,
            task_text="go",
            tenant_id=tenant,
            mcp_conn=conn,
            pre_decided=Decisions.of({call_sig(resolved_call): verdict}),
        )

    assert result.status == "done", result
    assert len(recorder.windows) == expected_calls
    if expected_error is not None:
        assert expected_error in result.tool_calls[0]["result"]


async def test_one_approval_runs_its_call_once_in_the_engine(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Security review of N1, in-process engine: the approval is used up by
    the call it approved, so the model repeating that call is asked again."""
    tenant = uuid.uuid4()
    recorder = _RecordingServer()
    monkeypatch.setattr(
        "oc8.agent.mcp_client.McpSession",
        _session_factory(recorder, ["delete_a"]),
    )
    call = {"id": 7, "justification": "Duplicate record"}
    monkeypatch.setattr(
        "oc8.agent.engine.stream_completion_with_fallback",
        _ScriptedStream(
            [
                _turn("", ToolCall(id="c1", name="delete_a", arguments=dict(call))),
                _turn("", ToolCall(id="c2", name="delete_a", arguments=dict(call))),
                _turn("All done."),
            ]
        ),
    )

    async with app_session(tenant) as db:
        agent, conn = await _fixture(
            db,
            tenant,
            tool_scopes={"read": [], "modify": ["delete_a"]},
            destructive_tools=["delete_a"],
            approval_templates={"delete_a": "Allow deleting record {id}?"},
        )
        resolved_call = ToolCall(id="resolved", name="delete_a", arguments={"id": 7})
        result = await run_agent(
            db,
            agent=agent,
            task_text="go",
            tenant_id=tenant,
            mcp_conn=conn,
            pre_decided=Decisions.of({call_sig(resolved_call): "approve"}),
        )

    assert result.status == "waiting_for_approval", result
    assert len(recorder.windows) == 1


@pytest.mark.parametrize("same_turn", [False, True], ids=["later turn", "same turn"])
async def test_a_reused_call_id_does_not_ride_on_an_approval(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch, same_turn: bool
) -> None:
    """Security scan: the claim was keyed on the model's call id, which is
    not unique -- a DIFFERENT call reusing the approved call's id rode on its
    claim. A claim is bound to (call id, signature), and a turn's duplicate
    ids are made unique before anything is booked against them."""
    tenant = uuid.uuid4()
    recorder = _RecordingServer()
    monkeypatch.setattr(
        "oc8.agent.mcp_client.McpSession",
        _session_factory(recorder, ["delete_a"]),
    )
    approved = ToolCall(id="c1", name="delete_a", arguments={"id": 7, "justification": "dup"})
    other = ToolCall(id="c1", name="delete_a", arguments={"id": 8, "justification": "dup"})
    turns = [_turn("", approved, other)] if same_turn else [_turn("", approved), _turn("", other)]
    monkeypatch.setattr(
        "oc8.agent.engine.stream_completion_with_fallback",
        _ScriptedStream([*turns, _turn("All done.")]),
    )

    async with app_session(tenant) as db:
        agent, conn = await _fixture(
            db,
            tenant,
            tool_scopes={"read": [], "modify": ["delete_a"]},
            destructive_tools=["delete_a"],
            approval_templates={"delete_a": "Allow deleting record {id}?"},
        )
        resolved_call = ToolCall(id="resolved", name="delete_a", arguments={"id": 7})
        result = await run_agent(
            db,
            agent=agent,
            task_text="go",
            tenant_id=tenant,
            mcp_conn=conn,
            pre_decided=Decisions.of({call_sig(resolved_call): "approve"}),
        )

    assert result.status == "waiting_for_approval", result
    assert [args["id"] for _name, args in recorder.calls] == [7]


async def test_an_approved_call_refused_before_dispatch_keeps_its_approval(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Review of round 7: the approval was claimed at decision time, so a
    call then refused before it ran -- here by the usage limit -- spent the
    person's "yes" on nothing. It is claimed just before dispatch."""
    from oc8.runtime.approval_resume import Decisions

    tenant = uuid.uuid4()
    recorder = _RecordingServer()
    monkeypatch.setattr("oc8.agent.mcp_client.McpSession", _session_factory(recorder, ["delete_a"]))
    call = ToolCall(id="c1", name="delete_a", arguments={"id": 7, "justification": "x"})
    monkeypatch.setattr(
        "oc8.agent.engine.stream_completion_with_fallback",
        _ScriptedStream([_turn("", call), _turn("All done.")]),
    )

    async def _full(**_: Any) -> Any:
        async def _settle(**_: Any) -> None:
            return None

        return SimpleNamespace(refusal="ERROR: usage limit reached", settle=_settle)

    monkeypatch.setattr("oc8.agent.engine.reserve_usage", _full)
    async with app_session(tenant) as db:
        agent, conn = await _fixture(
            db,
            tenant,
            tool_scopes={"read": [], "modify": ["delete_a"]},
            destructive_tools=["delete_a"],
            approval_templates={"delete_a": "Allow deleting record {id}?"},
        )
        sig = call_sig(ToolCall(id="r", name="delete_a", arguments={"id": 7}))
        run = m.AgentRun(
            tenant_id=tenant,
            agent_id=agent.id,
            state="running",
            context={
                **NOBODY_ASKED,
                "resolved_tool_approvals": [
                    {"sig": sig, "decision": "approve", "approval_id": "a1"}
                ],
            },
        )
        db.add(run)
        await db.flush()
        await run_agent(
            db,
            agent=agent,
            task_text="go",
            tenant_id=tenant,
            run_id=run.id,
            mcp_conn=conn,
            pre_decided=Decisions(run.context),
        )
        await db.refresh(run)
        assert recorder.calls == []
        assert not run.context.get("consumed_tool_approvals")


async def test_a_call_refused_before_dispatch_frees_its_approval_for_the_next(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Review of round 8: a call that set an approval aside and was then
    refused before dispatch kept it set aside, so an identical call later in
    the same leg found none left. Whatever does not dispatch frees it."""
    from oc8.runtime.approval_resume import Decisions

    tenant = uuid.uuid4()
    recorder = _RecordingServer()
    monkeypatch.setattr("oc8.agent.mcp_client.McpSession", _session_factory(recorder, ["delete_a"]))
    first = ToolCall(id="c1", name="delete_a", arguments={"id": 7, "justification": "x"})
    again = ToolCall(id="c2", name="delete_a", arguments={"id": 7, "justification": "x"})
    monkeypatch.setattr(
        "oc8.agent.engine.stream_completion_with_fallback",
        _ScriptedStream([_turn("", first), _turn("", again), _turn("All done.")]),
    )
    from oc8.agent import engine as engine_module

    real_reserve = engine_module.reserve_usage
    refused: list[bool] = []

    async def _full_once(**kwargs: Any) -> Any:
        if not refused:
            refused.append(True)

            async def _settle(**_: Any) -> None:
                return None

            return SimpleNamespace(refusal="ERROR: usage limit reached", settle=_settle)
        return await real_reserve(**kwargs)

    monkeypatch.setattr("oc8.agent.engine.reserve_usage", _full_once)
    async with app_session(tenant) as db:
        agent, conn = await _fixture(
            db,
            tenant,
            tool_scopes={"read": [], "modify": ["delete_a"]},
            destructive_tools=["delete_a"],
            approval_templates={"delete_a": "Allow deleting record {id}?"},
        )
        sig = call_sig(ToolCall(id="r", name="delete_a", arguments={"id": 7}))
        run = m.AgentRun(
            tenant_id=tenant,
            agent_id=agent.id,
            state="running",
            context={
                **NOBODY_ASKED,
                "resolved_tool_approvals": [
                    {"sig": sig, "decision": "approve", "approval_id": "a1"}
                ],
            },
        )
        db.add(run)
        await db.flush()
        result = await run_agent(
            db,
            agent=agent,
            task_text="go",
            tenant_id=tenant,
            run_id=run.id,
            mcp_conn=conn,
            pre_decided=Decisions(run.context),
        )

    assert result.status == "done", result
    assert [args["id"] for _name, args in recorder.calls] == [7]


async def test_a_call_id_an_earlier_leg_used_is_renamed(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Review of round 7: the engine renamed duplicate ids only within one
    leg. Like /step, it now also treats the ids earlier legs used -- their
    recorded calls, and the calls an approval was claimed for -- as taken."""
    tenant = uuid.uuid4()
    recorder = _RecordingServer()
    monkeypatch.setattr(
        "oc8.agent.mcp_client.McpSession",
        _session_factory(recorder, ["read_a", "read_b", "read_c"]),
    )
    monkeypatch.setattr(
        "oc8.agent.engine.stream_completion_with_fallback",
        _ScriptedStream(
            [
                _turn(
                    "",
                    ToolCall(id="c1", name="read_a", arguments={}),
                    ToolCall(id="c2", name="read_b", arguments={}),
                    ToolCall(id="c3", name="read_c", arguments={}),
                ),
                _turn("All done."),
            ]
        ),
    )
    async with app_session(tenant) as db:
        agent, conn = await _fixture(
            db, tenant, tool_scopes={"read": ["read_a", "read_b", "read_c"]}
        )
        run = m.AgentRun(
            tenant_id=tenant,
            agent_id=agent.id,
            state="running",
            context={
                **NOBODY_ASKED,
                "toolCalls": [
                    {
                        "id": "c2",
                        "tool": "read_b",
                        "arguments": {},
                        "step": 1,
                        "connection": "x",
                        "state": "done",
                    }
                ],
                "consumed_tool_approvals": [{"sig": "s", "key": "k", "call_id": "c1"}],
            },
        )
        db.add(run)
        await db.flush()
        result = await run_agent(
            db, agent=agent, task_text="go", tenant_id=tenant, run_id=run.id, mcp_conn=conn
        )

    assert [c.get("id") for c in result.tool_calls] == ["c1_dup1", "c2_dup1", "c3"]


async def test_leading_read_batch_dispatches_concurrently(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Three read-tier ALLOW calls in one turn overlap in wall-clock time
    when caps.parallel_tool_calls is true."""
    tenant = uuid.uuid4()
    recorder = _RecordingServer()
    monkeypatch.setattr(
        "oc8.agent.mcp_client.McpSession",
        _session_factory(recorder, ["read_a", "read_b", "read_c"]),
    )
    monkeypatch.setattr(
        "oc8.agent.engine.stream_completion_with_fallback",
        _ScriptedStream(
            [
                _turn(
                    "",
                    ToolCall(id="c1", name="read_a", arguments={}),
                    ToolCall(id="c2", name="read_b", arguments={}),
                    ToolCall(id="c3", name="read_c", arguments={}),
                ),
                _turn("All done."),
            ]
        ),
    )
    async with app_session(tenant) as db:
        agent, conn = await _fixture(
            db,
            tenant,
            tool_scopes={"read": ["read_a", "read_b", "read_c"], "modify": []},
        )
        result = await run_agent(db, agent=agent, task_text="go", tenant_id=tenant, mcp_conn=conn)

    assert result.status == "done", result
    assert recorder.overlapping_pairs() > 0
    assert [t["tool"] for t in result.tool_calls] == ["read_a", "read_b", "read_c"]


async def test_ask_prefetches_nothing_from_the_tool_server(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """/ask touches no system. The concurrent pre-pass calls the tool server
    before the per-call PEP runs, so it has to ask the mode itself -- a later
    DENY only discards an answer the system was already queried for."""
    tenant = uuid.uuid4()
    recorder = _RecordingServer()
    monkeypatch.setattr(
        "oc8.agent.mcp_client.McpSession",
        _session_factory(recorder, ["read_a", "read_b", "read_c"]),
    )
    monkeypatch.setattr(
        "oc8.agent.engine.stream_completion_with_fallback",
        _ScriptedStream(
            [
                _turn(
                    "",
                    ToolCall(id="c1", name="read_a", arguments={}),
                    ToolCall(id="c2", name="read_b", arguments={}),
                    ToolCall(id="c3", name="read_c", arguments={}),
                ),
                _turn("Answered from what I know."),
            ]
        ),
    )
    async with app_session(tenant) as db:
        agent, conn = await _fixture(
            db,
            tenant,
            tool_scopes={"read": ["read_a", "read_b", "read_c"], "modify": []},
        )
        run = m.AgentRun(
            tenant_id=tenant,
            agent_id=agent.id,
            state="running",
            context={**NOBODY_ASKED, "chat_mode": "ask"},
        )
        db.add(run)
        await db.flush()
        await run_agent(
            db, agent=agent, task_text="go", tenant_id=tenant, mcp_conn=conn, run_id=run.id
        )

    assert recorder.windows == [], "no read may reach the tool server under /ask"


async def test_precomputed_read_failure_is_shaped_and_invalidates_cache(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A failure from the concurrent pre-pass keeps its ToolError through the
    sequential bookkeeping loop, where C2 shaping and failure hooks run."""
    tenant = uuid.uuid4()
    recorder = _RecordingServer(failures={"read_a"})
    events: list[tuple[str, str | None]] = []
    invalidated: list[str | None] = []

    async def _record_event(
        _tenant_id: uuid.UUID,
        event: str,
        _payload: dict[str, Any],
        *,
        tool_name: str | None = None,
    ) -> SimpleNamespace:
        events.append((event, tool_name))
        return SimpleNamespace(blocked=False, reason=None)

    async def _record_invalidation(key: str | None) -> None:
        invalidated.append(key)

    monkeypatch.setattr(
        "oc8.agent.mcp_client.McpSession",
        _session_factory(recorder, ["read_a", "read_b"]),
    )
    monkeypatch.setattr("oc8.agent.engine.dispatch_claude_event", _record_event)
    monkeypatch.setattr("oc8.agent.engine.cache_flow.invalidate", _record_invalidation)
    monkeypatch.setattr(
        "oc8.agent.engine.stream_completion_with_fallback",
        _ScriptedStream(
            [
                _turn(
                    "",
                    ToolCall(id="c1", name="read_a", arguments={}),
                    ToolCall(id="c2", name="read_b", arguments={}),
                ),
                _turn("All done."),
            ]
        ),
    )
    async with app_session(tenant) as db:
        agent, conn = await _fixture(
            db,
            tenant,
            tool_scopes={"read": ["read_a", "read_b"], "modify": []},
        )
        result = await run_agent(db, agent=agent, task_text="go", tenant_id=tenant, mcp_conn=conn)

    assert result.status == "done", result
    assert recorder.overlapping_pairs() == 1
    failed = next(call for call in result.tool_calls if call["tool"] == "read_a")
    assert "ERROR from " in failed["result"]
    assert ("PostToolUseFailure", "read_a") in events
    assert invalidated
    assert any("ERROR from " in str(call.get("result", "")) for call in result.tool_calls)


async def test_write_call_breaks_the_batch(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A turn of [read, read, write, read] only batches the leading two
    reads -- the write and everything after it dispatch sequentially, in
    order."""
    tenant = uuid.uuid4()
    recorder = _RecordingServer()
    monkeypatch.setattr(
        "oc8.agent.mcp_client.McpSession",
        _session_factory(recorder, ["read_a", "read_b", "write_a", "read_c"]),
    )
    monkeypatch.setattr(
        "oc8.agent.engine.stream_completion_with_fallback",
        _ScriptedStream(
            [
                _turn(
                    "",
                    ToolCall(id="c1", name="read_a", arguments={}),
                    ToolCall(id="c2", name="read_b", arguments={}),
                    ToolCall(id="c3", name="write_a", arguments={}),
                    ToolCall(id="c4", name="read_c", arguments={}),
                ),
                _turn("All done."),
            ]
        ),
    )
    async with app_session(tenant) as db:
        agent, conn = await _fixture(
            db,
            tenant,
            tool_scopes={"read": ["read_a", "read_b", "read_c"], "modify": ["write_a"]},
        )
        result = await run_agent(db, agent=agent, task_text="go", tenant_id=tenant, mcp_conn=conn)

    assert result.status == "done", result
    # Only read_a/read_b (the leading run) overlap; write_a and read_c never
    # reach the pre-pass at all, so they cannot overlap with anything.
    assert recorder.overlapping_pairs() == 1
    assert [t["tool"] for t in result.tool_calls] == ["read_a", "read_b", "write_a", "read_c"]


async def test_outward_call_breaks_the_batch(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A turn of [read, read, outward-declared, read] only batches the
    leading two reads -- a call the connection declares outward (spec B8)
    breaks the run even though `required_right` would call it "read" too,
    same as a write does."""
    tenant = uuid.uuid4()
    recorder = _RecordingServer()
    monkeypatch.setattr(
        "oc8.agent.mcp_client.McpSession",
        _session_factory(recorder, ["read_a", "read_b", "send_reply", "read_c"]),
    )
    monkeypatch.setattr(
        "oc8.agent.engine.stream_completion_with_fallback",
        _ScriptedStream(
            [
                _turn(
                    "",
                    ToolCall(id="c1", name="read_a", arguments={}),
                    ToolCall(id="c2", name="read_b", arguments={}),
                    ToolCall(id="c3", name="send_reply", arguments={}),
                    ToolCall(id="c4", name="read_c", arguments={}),
                ),
                # B4: an autonomous outward call first asks the model, once,
                # for missing facts; NONE lets send_reply go ahead.
                _turn("NONE"),
                _turn("All done."),
            ]
        ),
    )
    async with app_session(tenant) as db:
        agent, conn = await _fixture(
            db,
            tenant,
            tool_scopes={
                "read": ["read_a", "read_b", "read_c", "send_reply"],
                "modify": [],
            },
            outward_tools=["send_reply"],
            agent_definition={"autonomy": "autonomous", "b5_grants": ["outward"]},
        )
        result = await run_agent(db, agent=agent, task_text="go", tenant_id=tenant, mcp_conn=conn)

    assert result.status == "done", result
    # Only read_a/read_b (the leading run) overlap; send_reply is declared
    # outward on the connection, so it and read_c after it never enter the
    # batch -- both dispatch sequentially, in order.
    assert recorder.overlapping_pairs() == 1
    assert [t["tool"] for t in result.tool_calls] == ["read_a", "read_b", "send_reply", "read_c"]


async def test_approval_required_call_breaks_the_batch(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A read-tier call that requires approval (per a guardrail) is not
    batched even though required_right would call it "read" -- REQUIRE_
    APPROVAL is not ALLOW."""
    tenant = uuid.uuid4()
    recorder = _RecordingServer()
    monkeypatch.setattr(
        "oc8.agent.mcp_client.McpSession",
        _session_factory(recorder, ["read_needs_approval", "read_ok"]),
    )
    monkeypatch.setattr(
        "oc8.agent.engine.stream_completion_with_fallback",
        _ScriptedStream(
            [
                _turn(
                    "",
                    ToolCall(id="c1", name="read_needs_approval", arguments={}),
                    ToolCall(id="c2", name="read_ok", arguments={}),
                )
            ]
        ),
    )
    async with app_session(tenant) as db:
        agent, conn = await _fixture(
            db,
            tenant,
            tool_scopes={"read": ["read_needs_approval", "read_ok"], "modify": []},
            approval_actions=["read_needs_approval"],
        )
        result = await run_agent(db, agent=agent, task_text="go", tenant_id=tenant, mcp_conn=conn)

    assert result.status == "waiting_for_approval", result
    # The call that needs approval never dispatches at all -- not batched,
    # not run sequentially either, until an operator decides it.
    assert recorder.windows == []


async def test_control_tool_never_batched(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A control tool (todo_write) never enters the read batch even when its
    name is also granted "read" on the connection -- the exclusion is on the
    tool NAME being a control tool, not on its required_right classification."""
    tenant = uuid.uuid4()
    recorder = _RecordingServer()
    monkeypatch.setattr(
        "oc8.agent.mcp_client.McpSession",
        _session_factory(recorder, ["read_a", "read_b", "read_c"]),
    )
    monkeypatch.setattr(
        "oc8.agent.engine.stream_completion_with_fallback",
        _ScriptedStream(
            [
                _turn(
                    "",
                    ToolCall(id="c1", name="read_a", arguments={}),
                    ToolCall(id="c2", name="read_b", arguments={}),
                    ToolCall(
                        id="c3",
                        name="todo_write",
                        arguments={"todos": [{"content": "look things up", "status": "completed"}]},
                    ),
                    ToolCall(id="c4", name="read_c", arguments={}),
                ),
                _turn("All done."),
            ]
        ),
    )
    async with app_session(tenant) as db:
        agent, conn = await _fixture(
            db,
            tenant,
            tool_scopes={
                "read": ["read_a", "read_b", "read_c", "todo_write"],
                "modify": [],
            },
        )
        result = await run_agent(db, agent=agent, task_text="go", tenant_id=tenant, mcp_conn=conn)

    assert result.status == "done", result
    # read_a/read_b overlap (the leading batch); todo_write never touches the
    # server at all, and read_c runs sequentially after it.
    assert recorder.overlapping_pairs() == 1
    assert [t["tool"] for t in result.tool_calls] == ["read_a", "read_b", "todo_write", "read_c"]


async def test_a_file_named_by_its_name_is_held_with_its_id(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch, minio_url: str
) -> None:
    """The in-process engine pins a file argument naming a file by its name to
    that file's id before the call is decided: the held approval names one
    file, whatever carries the name later."""
    from oc8.storage.attachments import store_attachment_bytes

    tenant = uuid.uuid4()
    recorder = _RecordingServer()

    class _FileSession(_StubSession):
        def __init__(self) -> None:
            super().__init__(recorder, [])
            self.tools = [
                NeutralTool(
                    name="replace_file",
                    description="Replace a file.",
                    parameters={"type": "object", "properties": {"file": {"type": "string"}}},
                    file_arguments=(("file",),),
                )
            ]

    monkeypatch.setattr("oc8.agent.mcp_client.McpSession", lambda *a, **k: _FileSession())
    monkeypatch.setattr(
        "oc8.agent.engine.stream_completion_with_fallback",
        _ScriptedStream(
            [_turn("", ToolCall(id="c1", name="replace_file", arguments={"file": "deck.pptx"}))]
        ),
    )
    async with app_session(tenant) as db:
        agent, conn = await _fixture(
            db,
            tenant,
            tool_scopes={"read": [], "modify": ["replace_file"]},
            destructive_tools=["replace_file"],
            approval_templates={"replace_file": "Replace the file?"},
        )
        run = m.AgentRun(
            tenant_id=tenant, agent_id=agent.id, state="running", context=dict(NOBODY_ASKED)
        )
        db.add(run)
        await db.flush()
        kept = await store_attachment_bytes(
            db,
            tenant_id=tenant,
            owner_type="agent_run",
            owner_id=run.id,
            filename="deck.pptx",
            raw=b"PK\x03\x04deck",
            content_type="application/vnd.openxmlformats-officedocument.presentationml.presentation",
        )
        agent_id, conn_id, run_id = agent.id, conn.id, run.id
    async with app_session(tenant) as db:
        agent_row = await db.get(m.Agent, agent_id)
        conn_row = await db.get(m.McpConnection, conn_id)
        assert agent_row is not None and conn_row is not None
        result = await run_agent(
            db,
            agent=agent_row,
            task_text="go",
            tenant_id=tenant,
            mcp_conn=conn_row,
            run_id=run_id,
        )
        approval = (
            await db.execute(
                select(m.ApprovalRequest).where(m.ApprovalRequest.task_id == result.task_id)
            )
        ).scalar_one()

    assert result.status == "waiting_for_approval"
    assert approval.payload["arguments"] == {"file": str(kept.id)}
    assert recorder.windows == []


async def test_a_name_no_file_carries_is_refused_before_it_is_held(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    tenant = uuid.uuid4()
    recorder = _RecordingServer()

    class _FileSession(_StubSession):
        def __init__(self) -> None:
            super().__init__(recorder, [])
            self.tools = [
                NeutralTool(
                    name="replace_file",
                    description="Replace a file.",
                    parameters={"type": "object", "properties": {"file": {"type": "string"}}},
                    file_arguments=(("file",),),
                )
            ]

    monkeypatch.setattr("oc8.agent.mcp_client.McpSession", lambda *a, **k: _FileSession())
    monkeypatch.setattr(
        "oc8.agent.engine.stream_completion_with_fallback",
        _ScriptedStream(
            [
                _turn("", ToolCall(id="c1", name="replace_file", arguments={"file": "x.pptx"})),
                _turn("Done."),
            ]
        ),
    )
    async with app_session(tenant) as db:
        agent, conn = await _fixture(
            db,
            tenant,
            tool_scopes={"read": [], "modify": ["replace_file"]},
            destructive_tools=["replace_file"],
            approval_templates={"replace_file": "Replace the file?"},
        )
        result = await run_agent(db, agent=agent, task_text="go", tenant_id=tenant, mcp_conn=conn)
        approvals = (
            (
                await db.execute(
                    select(m.ApprovalRequest).where(m.ApprovalRequest.task_id == result.task_id)
                )
            )
            .scalars()
            .all()
        )

    assert result.status != "waiting_for_approval"
    assert approvals == []
    assert recorder.windows == []

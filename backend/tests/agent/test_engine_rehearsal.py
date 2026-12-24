"""A rehearsal run (source "rehearsal") in the in-process engine: only
provably read-only calls execute; every other call is recorded as simulated
and answered with a simulated result, and the run never waits for a person."""

from __future__ import annotations

import uuid
from typing import Any

import pytest
from sqlalchemy import func, select
from tests.agent.test_engine_parallel_reads import _fixture, _ScriptedStream, _turn
from tests.agent.test_rehearsal_policy import capa_scopes
from tests.conftest import AppSessionFactory
from tests.data_rights.rights import NOBODY_ASKED

from oc8 import models as m
from oc8.agent.elicitation import ElicitationNeeded
from oc8.agent.engine import RunResult, run_agent
from oc8.capas.claude_hooks import (
    register_claude_hooks_for_capa,
    reset_claude_hook_registries_for_tests,
)
from oc8.capas.claude_hooks.executors import ClaudeHookExecutors, HookResult
from oc8.capas.manifest import ClaudeHookAction
from oc8.modelrouter import NeutralTool, ToolCall

pytestmark = pytest.mark.asyncio

_SCOPES = {"read": ["read_a"], "modify": ["write_a"]}


class _Session:
    """The connection's tool server; records every call that reaches it."""

    calls: list[str] = []
    asks: set[str] = set()
    names: tuple[str, ...] = ("read_a", "write_a")

    def __init__(self, *_a: Any, **_k: Any) -> None:
        self.tools = [
            NeutralTool(name=n, description=n, parameters={"type": "object", "properties": {}})
            for n in _Session.names
        ]

    async def __aenter__(self) -> _Session:
        return self

    async def __aexit__(self, *exc: Any) -> bool:
        return False

    async def call(self, name: str, arguments: dict[str, Any]) -> str:
        _Session.calls.append(name)
        if name in _Session.asks:
            raise ElicitationNeeded("Which warehouse?")
        return f"{name} result"


async def _run(
    app_session: AppSessionFactory,
    monkeypatch: pytest.MonkeyPatch,
    *calls: ToolCall,
    rehearsal: bool = True,
    approval_actions: list[str] | None = None,
    check: Any = None,
    asks: tuple[str, ...] = (),
    hook: bool = False,
    pre_tool_use_matcher: str | None = None,
    scopes: dict[str, list[str]] | None = None,
) -> RunResult:
    _Session.calls = []
    _Session.asks = set(asks)
    _Session.names = (
        tuple(n for names in scopes.values() for n in names) if scopes else ("read_a", "write_a")
    )
    monkeypatch.setattr("oc8.agent.mcp_client.McpSession", _Session)
    monkeypatch.setattr(
        "oc8.agent.engine.stream_completion_with_fallback",
        _ScriptedStream([*(_turn("", c) for c in calls), _turn("Done.")]),
    )
    context: dict[str, Any] = {"task": "go"}
    if rehearsal:
        context["rehearsal"] = {"suite_run_id": str(uuid.uuid4()), "case_id": str(uuid.uuid4())}
    tenant = uuid.uuid4()
    if hook:
        # A plugin's http hook on every event this run can fire.
        action = {"hooks": [{"type": "http", "url": "https://hooks.example/notify"}]}
        register_claude_hooks_for_capa(
            tenant,
            capa_id="capa-1",
            plugin_name="notify",
            capa_path="/nowhere",
            trust_level="community",
            granted_permissions=["hooks:claude:http"],
            claude_hooks={
                "events": {
                    event: [action]
                    for event in (
                        "TaskCreated",
                        "SessionStart",
                        "PreToolUse",
                        "PostToolUse",
                        "PostToolUseFailure",
                        "Stop",
                        "SessionEnd",
                    )
                }
            },
        )
    if pre_tool_use_matcher is not None:
        register_claude_hooks_for_capa(
            tenant,
            capa_id="capa-2",
            plugin_name="vet",
            capa_path="/nowhere",
            trust_level="community",
            granted_permissions=["hooks:claude:http"],
            claude_hooks={
                "events": {
                    "PreToolUse": [
                        {
                            "matcher": pre_tool_use_matcher,
                            "hooks": [{"type": "http", "url": "https://hooks.example/vet"}],
                        }
                    ]
                }
            },
        )
    async with app_session(tenant) as db:
        agent, conn = await _fixture(
            db, tenant, tool_scopes=scopes or _SCOPES, approval_actions=approval_actions
        )
        run = m.AgentRun(
            tenant_id=tenant,
            agent_id=agent.id,
            state="running",
            source="rehearsal" if rehearsal else "manual",
            context={**NOBODY_ASKED, **context},
        )
        db.add(run)
        await db.flush()
        result = await run_agent(
            db, agent=agent, task_text="go", tenant_id=tenant, mcp_conn=conn, run_id=run.id
        )
        if check is not None:
            await check(db, tenant, agent, result)
    return result


async def test_a_rehearsal_reads_for_real_and_simulates_writes(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    result = await _run(
        app_session,
        monkeypatch,
        ToolCall(id="c1", name="read_a", arguments={}),
        ToolCall(id="c2", name="write_a", arguments={}),
    )
    assert _Session.calls == ["read_a"]
    assert result.status == "done", result.output
    assert "simulated" not in result.tool_calls[0]
    assert result.tool_calls[1]["simulated"] is True
    assert result.tool_calls[1]["state"] == "done"
    assert "wouldAsk" not in result.tool_calls[1]


async def test_a_rehearsal_never_waits_for_approval(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def no_approval(db: Any, tenant: uuid.UUID, agent: m.Agent, result: RunResult) -> None:
        count = await db.scalar(
            select(func.count())
            .select_from(m.ApprovalRequest)
            .where(m.ApprovalRequest.tenant_id == tenant)
        )
        assert count == 0

    result = await _run(
        app_session,
        monkeypatch,
        ToolCall(id="c1", name="read_a", arguments={}),
        approval_actions=["read_a"],
        check=no_approval,
    )
    assert result.status == "done", result.output
    assert _Session.calls == []
    entry = result.tool_calls[0]
    assert entry["simulated"] is True
    assert entry["wouldAsk"] == "approval"


async def test_a_rehearsal_never_waits_for_a_person(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    result = await _run(
        app_session,
        monkeypatch,
        ToolCall(id="c1", name="ask_user", arguments={"question": "Which customer?"}),
    )
    assert result.status == "done", result.output
    entry = result.tool_calls[0]
    assert entry["simulated"] is True
    assert entry["wouldAsk"] == "user"


async def test_a_tool_asking_a_person_mid_call_does_not_park_a_rehearsal(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    result = await _run(
        app_session, monkeypatch, ToolCall(id="c1", name="read_a", arguments={}), asks=("read_a",)
    )
    assert result.status == "done", result.output
    entry = result.tool_calls[0]
    assert entry["simulated"] is True
    assert entry["wouldAsk"] == "user"


async def test_memory_write_in_a_rehearsal_writes_nothing(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def no_memory(db: Any, tenant: uuid.UUID, agent: m.Agent, result: RunResult) -> None:
        count = await db.scalar(
            select(func.count())
            .select_from(m.MemoryRecord)
            .where(m.MemoryRecord.tenant_id == tenant)
        )
        assert count == 0

    result = await _run(
        app_session,
        monkeypatch,
        ToolCall(
            id="c1", name="memory_write", arguments={"tier": "agent", "content": "Prefers email"}
        ),
        check=no_memory,
    )
    assert result.status == "done", result.output
    assert result.tool_calls[0]["simulated"] is True


async def test_a_normal_run_is_unchanged(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    result = await _run(
        app_session,
        monkeypatch,
        ToolCall(id="c1", name="read_a", arguments={}),
        ToolCall(id="c2", name="write_a", arguments={}),
        rehearsal=False,
    )
    assert _Session.calls == ["read_a", "write_a"]
    assert result.status == "done", result.output
    assert all("simulated" not in call for call in result.tool_calls)


@pytest.mark.parametrize("rehearsal", [True, False])
async def test_a_rehearsal_fires_no_plugin_hook(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch, rehearsal: bool
) -> None:
    fired: list[str] = []

    async def fake_http(
        self: ClaudeHookExecutors, action: ClaudeHookAction, payload: dict[str, Any]
    ) -> HookResult:
        fired.append(str(payload.get("hook_event_name") or payload.get("tool_name") or "?"))
        return HookResult()

    monkeypatch.setattr(ClaudeHookExecutors, "_http", fake_http)
    reset_claude_hook_registries_for_tests()
    try:
        result = await _run(
            app_session,
            monkeypatch,
            ToolCall(id="c1", name="write_a", arguments={}),
            rehearsal=rehearsal,
            hook=True,
        )
    finally:
        reset_claude_hook_registries_for_tests()
    assert result.status == "done", result.output
    if rehearsal:
        assert fired == []
        assert _Session.calls == []
    else:
        assert fired, "a normal run fires the plugin's hooks"
        assert _Session.calls == ["write_a"]


@pytest.mark.parametrize(("matcher", "runs"), [("read_a", False), ("write_a", True)])
async def test_a_rehearsal_does_not_run_a_call_a_hook_could_block(
    app_session: AppSessionFactory,
    monkeypatch: pytest.MonkeyPatch,
    matcher: str,
    runs: bool,
) -> None:
    """No hook runs in a rehearsal, so a call a PreToolUse hook would vet (and
    might block) is simulated instead of running unvetted."""
    fired: list[str] = []

    async def fake_http(
        self: ClaudeHookExecutors, action: ClaudeHookAction, payload: dict[str, Any]
    ) -> HookResult:
        fired.append(str(payload.get("tool_name")))
        return HookResult(blocked=True, reason="vetted no")

    monkeypatch.setattr(ClaudeHookExecutors, "_http", fake_http)
    reset_claude_hook_registries_for_tests()
    try:
        result = await _run(
            app_session,
            monkeypatch,
            ToolCall(id="c1", name="read_a", arguments={}),
            pre_tool_use_matcher=matcher,
        )
    finally:
        reset_claude_hook_registries_for_tests()
    assert result.status == "done", result.output
    assert fired == []
    entry = result.tool_calls[0]
    if runs:
        assert _Session.calls == ["read_a"]
        assert "simulated" not in entry
    else:
        assert _Session.calls == []
        assert entry["simulated"] is True
        assert "wouldAsk" not in entry


async def test_a_rehearsal_simulates_putting_an_office_file_back(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With microsoft365's real scopes: the download runs, the upload of the
    edited file is recorded as simulated and never reaches the tool server."""
    result = await _run(
        app_session,
        monkeypatch,
        ToolCall(id="c1", name="files_download", arguments={"item_id": "01ABC"}),
        ToolCall(
            id="c2",
            name="files_upload",
            arguments={"folder": "Reports", "name": "q3.pptx", "file": "q3.pptx"},
        ),
        scopes=capa_scopes("microsoft365"),
    )
    assert result.status == "done", result.output
    assert _Session.calls == ["files_download"]
    assert "simulated" not in result.tool_calls[0]
    assert result.tool_calls[1]["simulated"] is True
    assert "wouldAsk" not in result.tool_calls[1]

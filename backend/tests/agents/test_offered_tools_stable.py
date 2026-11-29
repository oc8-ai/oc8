"""The tools offered to a web Copilot turn are the same bytes on every turn of
a chat. Providers cache the prompt by prefix and the tool list sits in front of
the conversation, so one reordered or reworded tool makes every later turn pay
for the whole prefix again."""

from __future__ import annotations

import json
import uuid
from dataclasses import asdict
from typing import Any

import pytest

from oc8 import models as m
from oc8.agent.engine import run_agent
from tests.agent.test_engine_parallel_reads import (
    _fixture,
    _RecordingServer,
    _ScriptedStream,
    _session_factory,
    _turn,
)
from tests.conftest import AppSessionFactory

pytestmark = pytest.mark.asyncio


class _Stream:
    """The engine's model call, scripted, keeping each request's tool list
    exactly as it would be serialised."""

    def __init__(self, script: list[Any]) -> None:
        self._inner = _ScriptedStream(script)
        self.tool_lists: list[str] = []
        self.names: list[list[str]] = []

    def __call__(self, *args: Any, **kw: Any) -> Any:
        tools = kw.get("tools") or []
        self.tool_lists.append(json.dumps([asdict(t) for t in tools], ensure_ascii=False))
        self.names.append([t.name for t in tools])
        return self._inner(*args, **kw)


async def test_two_web_copilot_turns_are_offered_byte_identical_tools(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        "oc8.agent.mcp_client.McpSession",
        _session_factory(_RecordingServer(delay_s=0.0), ["read_a"]),
    )
    script = _Stream(
        [
            _turn("Here is the first answer, complete and clear enough to stand."),
            _turn("And here is the second answer, just as complete as the first."),
        ]
    )
    monkeypatch.setattr("oc8.agent.engine.stream_completion_with_fallback", script)
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        agent, _conn = await _fixture(db, tenant, tool_scopes={"read": ["read_a"]})
        agent.is_tenant_assistant = True
        session = m.ChatSession(tenant_id=tenant, agent_id=agent.id, member_id=uuid.uuid4())
        db.add(session)
        await db.flush()
        for said in ("Wie viel Budget ist noch übrig?", "Und welche Agenten laufen gerade?"):
            run = m.AgentRun(
                tenant_id=tenant,
                agent_id=agent.id,
                state="running",
                source="chat",
                context={
                    "task": f"user: {said}",
                    "turn_message": said,
                    "chat_session_id": str(session.id),
                    "door": "web",
                },
            )
            db.add(run)
            await db.flush()
            result = await run_agent(
                db,
                agent=agent,
                task_text=f"user: {said}",
                tenant_id=tenant,
                mcp_conn=None,
                run_id=run.id,
            )
            assert result.status == "done", result.output

    first, second = script.tool_lists
    assert script.names[0], "the turn was offered tools"
    assert "render_component" in script.names[0] and "propose_change" in script.names[0]
    assert first == second
    # No tool twice: a duplicate name is refused by some providers.
    assert len(set(script.names[0])) == len(script.names[0])

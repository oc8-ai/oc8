"""The in-process engine hands the Auto router the turn the person wrote, so
the tier follows that turn and not the request built around it."""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from typing import Any

import pytest
from tests.agent.test_engine_parallel_reads import _fixture, _RecordingServer, _session_factory
from tests.conftest import AppSessionFactory

from oc8 import models as m
from oc8.agent.engine import run_agent
from oc8.modelrouter import CompletionChunk, CompletionResult, Usage, chunk_from_result
from oc8.runtime.states import RunState

pytestmark = pytest.mark.asyncio


async def _route(
    app_session: AppSessionFactory,
    monkeypatch: pytest.MonkeyPatch,
    *,
    task_text: str,
    context: dict[str, Any],
) -> str:
    """The model the first completion of an Auto run went to."""
    tenant = uuid.uuid4()
    models: list[str] = []

    def stream(*args: Any, **kw: Any) -> AsyncIterator[CompletionChunk]:
        models.append(kw["primary"].model)

        async def _gen() -> AsyncIterator[CompletionChunk]:
            yield chunk_from_result(
                CompletionResult(
                    text="Here is a clear and complete answer to what was asked.",
                    tool_calls=[],
                    usage=Usage(1, 1),
                    stop_reason="stop",
                    provider="fake",
                    model="fake",
                )
            )

        return _gen()

    monkeypatch.setattr(
        "oc8.agent.mcp_client.McpSession", _session_factory(_RecordingServer(), ["read_a"])
    )
    monkeypatch.setattr("oc8.agent.engine.stream_completion_with_fallback", stream)
    async with app_session(tenant) as db:
        # The agent offers tools, as every Copilot turn does.
        agent, conn = await _fixture(db, tenant, tool_scopes={"read": ["read_a"], "modify": []})
        tiers = [
            m.ModelConfig(
                tenant_id=tenant, provider="ollama", model=name, locality="local", params={}
            )
            for name in ("fast-model", "balanced-model", "strong-model")
        ]
        db.add_all(tiers)
        await db.flush()
        auto = m.ModelConfig(
            tenant_id=tenant,
            provider="auto",
            model="router",
            locality="cloud",
            params={
                "tiers": {
                    "fast": str(tiers[0].id),
                    "balanced": str(tiers[1].id),
                    "strong": str(tiers[2].id),
                }
            },
        )
        db.add(auto)
        await db.flush()
        agent.model_config_id = auto.id
        run = m.AgentRun(
            tenant_id=tenant, agent_id=agent.id, state=RunState.RUNNING.value, context=context
        )
        db.add(run)
        await db.flush()
        await run_agent(
            db, agent=agent, task_text=task_text, tenant_id=tenant, run_id=run.id, mcp_conn=conn
        )
    assert models
    return models[0]


async def test_a_short_question_with_tools_offered_goes_to_the_fast_tier(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    said = "Wie viel Budget ist noch übrig?"
    assert (
        await _route(
            app_session,
            monkeypatch,
            task_text=f"user: {said}",
            context={"task": f"user: {said}", "turn_message": said},
        )
        == "fast-model"
    )


async def test_the_persons_message_is_judged_not_what_the_run_appended(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`task` carries the turn plus pinned context and a mode directive; only
    `turn_message` is what the person wrote."""
    said = "Wer ist heute im Büro?"
    appended = f"user: {said}\n\nPinned context: compare and evaluate the security audit."
    assert (
        await _route(
            app_session,
            monkeypatch,
            task_text=appended,
            context={"task": appended, "turn_message": said},
        )
        == "fast-model"
    )


async def test_a_request_to_analyse_goes_to_the_balanced_tier(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    said = "Analysiere die Umsätze und vergleiche sie mit dem Vorjahr"
    assert (
        await _route(
            app_session,
            monkeypatch,
            task_text=f"user: {said}",
            context={"task": f"user: {said}", "turn_message": said},
        )
        == "balanced-model"
    )


async def test_a_run_nobody_typed_is_judged_by_its_task_text(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    task = "Evaluate last week's tickets and compare them with the week before"
    assert (
        await _route(app_session, monkeypatch, task_text=task, context={"task": task})
        == "balanced-model"
    )
    assert (
        await _route(app_session, monkeypatch, task_text="go", context={"task": "go"})
        == "fast-model"
    )

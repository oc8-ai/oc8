"""A chat turn stopped by a run limit (oc8.agent.run_limits) still answers.

dev added two stops besides the step budget: the run's token limit and a call
repeated without progress. A run ends on them with a bare line; a chat turn
someone waits for answers through the same tool-less wrap-up as a turn that
ran out of steps, marked `ended_reason: step_limit`."""

from __future__ import annotations

import uuid
from typing import Any

import pytest

from oc8 import models as m
from oc8.agent.run_limits import NO_PROGRESS_OUTPUT, REPEAT_LIMIT, TOKEN_LIMIT_OUTPUT
from oc8.modelrouter import CompletionResult, ToolCall, Usage, chunk_from_result
from oc8.modelrouter.types import CompletionChunk
from tests.agents.test_chat_wrap_up import _run, _seed, _stop_on_call
from tests.api.test_internal_agent import _post_step
from tests.api.test_internal_agent_wrap_up import _chat_run, _earlier_call
from tests.conftest import AppSessionFactory

pytestmark = pytest.mark.asyncio


class _Same:
    """With tools: the SAME call every time (or a new one per call with
    `vary`); without tools: the wrap-up's answer."""

    def __init__(self, *, vary: bool = False) -> None:
        self.vary = vary
        self.calls: list[dict[str, Any]] = []

    def __call__(self, *args: Any, **kw: Any) -> Any:
        self.calls.append(kw)
        n = len(self.calls)
        tooled = bool(kw.get("tools"))

        async def _gen() -> Any:
            calls = (
                [ToolCall(id=f"c{n}", name="search_knowledge",
                          arguments={"q": str(n) if self.vary else "same"})]
                if tooled else []
            )  # fmt: skip
            yield chunk_from_result(
                CompletionResult(
                    text="" if tooled else "Here is what I found.", tool_calls=calls,
                    usage=Usage(tokens_in=10, tokens_out=5),
                    stop_reason="tool_use" if tooled else "stop", provider="fake", model="fake",
                )
            )  # fmt: skip

        return _gen()


async def _engine(
    app_session: AppSessionFactory,
    monkeypatch: pytest.MonkeyPatch,
    stream: _Same,
    *,
    source: str = "chat",
    definition: dict[str, Any] | None = None,
    cancel_check: Any = None,
) -> tuple[Any, dict[str, Any]]:
    monkeypatch.setattr("oc8.agent.engine.stream_completion_with_fallback", stream)
    tenant = uuid.uuid4()
    agent_id, run_id = await _seed(app_session, tenant, source=source, max_steps=40)
    async with app_session(tenant) as db:
        agent = await db.get(m.Agent, agent_id)
        assert agent is not None
        agent.definition = {"max_steps": 40, **(definition or {})}
    return await _run(app_session, tenant, agent_id, run_id, cancel_check=cancel_check)


async def test_a_chat_turn_repeating_one_call_answers_with_the_wrap_up(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    stream = _Same()
    result, ctx = await _engine(app_session, monkeypatch, stream)
    assert result.output == "Here is what I found."
    assert ctx.get("ended_reason") == "step_limit"
    tooled = [c for c in stream.calls if c["tools"]]
    assert len(tooled) == REPEAT_LIMIT and not stream.calls[-1]["tools"]
    # The steps the turn took plus the wrap-up's own.
    assert result.steps == REPEAT_LIMIT + 1


async def test_a_chat_turn_over_its_token_limit_answers_with_the_wrap_up(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    stream = _Same(vary=True)
    # 15 tokens a step: stopped before step 3, then one wrap-up call.
    result, ctx = await _engine(app_session, monkeypatch, stream, definition={"max_run_tokens": 30})
    assert result.output == "Here is what I found."
    assert ctx.get("ended_reason") == "step_limit"
    assert [bool(c["tools"]) for c in stream.calls] == [True, True, False]
    assert result.steps == 3


@pytest.mark.parametrize(
    ("definition", "vary", "line"),
    [({}, False, NO_PROGRESS_OUTPUT), ({"max_run_tokens": 30}, True, TOKEN_LIMIT_OUTPUT)],
)
async def test_an_agent_run_keeps_the_bare_line(
    app_session: AppSessionFactory,
    monkeypatch: pytest.MonkeyPatch,
    definition: dict[str, Any],
    vary: bool,
    line: str,
) -> None:
    stream = _Same(vary=vary)
    result, ctx = await _engine(
        app_session, monkeypatch, stream, source="manual", definition=definition
    )
    assert result.output == line
    assert "ended_reason" not in ctx
    assert all(c["tools"] for c in stream.calls)


async def test_a_stop_before_the_limit_wrap_up_ends_the_turn(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    stream = _Same(vary=True)
    # Polled before steps 1 and 2; the limit stops step 3 before its poll,
    # so the third poll is the one before the wrap-up.
    result, ctx = await _engine(
        app_session, monkeypatch, stream, definition={"max_run_tokens": 30},
        cancel_check=_stop_on_call(3),
    )  # fmt: skip
    assert result.status == "interrupted"
    assert all(c["tools"] for c in stream.calls)
    assert "ended_reason" not in ctx


async def test_an_isolated_chat_turn_over_a_limit_answers_with_the_wrap_up(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[dict[str, Any]] = []

    async def fake_stream(*args: object, **kw: Any) -> Any:
        calls.append(kw)
        yield CompletionChunk(text="Wrapped.", provider="fake", model="fake")
        yield CompletionChunk(usage=Usage(tokens_in=5, tokens_out=2), stop_reason="stop")

    monkeypatch.setattr("oc8.api.v1.internal_agent.stream_completion_with_fallback", fake_stream)
    tenant = uuid.uuid4()
    same = {"tool": "search_knowledge", "arguments": {"q": "same"}}
    agent_id, run_id = await _chat_run(
        app_session, tenant, steps=1, transcript=_earlier_call(),
        toolCalls=[same] * REPEAT_LIMIT,
    )  # fmt: skip
    async with app_session(tenant) as db:
        agent = await db.get(m.Agent, agent_id)
        assert agent is not None
        agent.definition = {"max_steps": 40}
    body = await _post_step(tenant, agent_id, run_id)
    assert body["text"] == "Wrapped." and body["status_override"] == "done"
    assert len(calls) == 1 and calls[0]["tools"] == []
    async with app_session(tenant) as db:
        run = await db.get(m.AgentRun, run_id)
        assert run is not None and run.context["ended_reason"] == "step_limit"
    # Retried: the stored answer, not the bare line.
    again = await _post_step(tenant, agent_id, run_id)
    assert again["text"] == "Wrapped." and len(calls) == 1


async def test_an_isolated_agent_run_over_a_limit_keeps_the_bare_line(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[dict[str, Any]] = []

    async def fake_stream(*args: object, **kw: Any) -> Any:  # pragma: no cover
        calls.append(kw)
        yield CompletionChunk(text="x")

    monkeypatch.setattr("oc8.api.v1.internal_agent.stream_completion_with_fallback", fake_stream)
    tenant = uuid.uuid4()
    same = {"tool": "search_knowledge", "arguments": {"q": "same"}}
    agent_id, run_id = await _chat_run(
        app_session, tenant, source="manual", steps=1, transcript=_earlier_call(),
        toolCalls=[same] * REPEAT_LIMIT,
    )  # fmt: skip
    async with app_session(tenant) as db:
        agent = await db.get(m.Agent, agent_id)
        assert agent is not None
        agent.definition = {"max_steps": 40}
    body = await _post_step(tenant, agent_id, run_id)
    assert body["text"] == NO_PROGRESS_OUTPUT
    assert calls == []

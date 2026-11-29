"""A chat turn never ends with an empty answer (empty-answer round).

Seen live: a provider streamed some reasoning and closed, and the turn was
stored as done with "" -- no tool had run, so the empty-step wrap-up did not
apply. A step with no text and no tool call on a turn someone waits for is
asked once more with the tools still offered; empty again, the wrap-up (and
its fallback line) answers. A quiet follow-up may still end empty."""

from __future__ import annotations

import uuid
from typing import Any

import pytest

from oc8.modelrouter import CompletionResult, ToolCall, Usage, chunk_from_result
from oc8.modelrouter.streaming import StreamEndedEarly
from tests.agents.test_chat_wrap_up import _run, _seed, _stop_on_call
from tests.conftest import AppSessionFactory

pytestmark = pytest.mark.asyncio


class _Script:
    """One action per call: "empty", "length", "ended" (the stream closed
    early), "tool", or any other string -- the answer text."""

    def __init__(self, *actions: str) -> None:
        self.actions = list(actions)
        self.calls: list[dict[str, Any]] = []

    def __call__(self, *args: Any, **kw: Any) -> Any:
        self.calls.append(kw)
        action = self.actions.pop(0) if self.actions else "unexpected"

        async def _gen() -> Any:
            if action == "ended":
                raise StreamEndedEarly("closed before the model answered")
            calls: list[ToolCall] = []
            text, stop = "", "stop"
            if action == "length":
                stop = "length"
            elif action == "tool":
                calls = [ToolCall(id="t1", name="search_knowledge", arguments={"q": "x"})]
                stop = "tool_use"
            elif action != "empty":
                text = action
            yield chunk_from_result(
                CompletionResult(
                    text=text, tool_calls=calls, usage=Usage(tokens_in=4, tokens_out=1),
                    stop_reason=stop, provider="fake", model="fake",
                )
            )  # fmt: skip

        return _gen()


async def _turn(
    app_session: AppSessionFactory,
    monkeypatch: pytest.MonkeyPatch,
    script: _Script,
    *,
    context: dict[str, Any] | None = None,
    cancel_check: Any = None,
) -> Any:
    monkeypatch.setattr("oc8.agent.engine.stream_completion_with_fallback", script)
    tenant = uuid.uuid4()
    agent_id, run_id = await _seed(app_session, tenant, max_steps=10, context=context)
    result, _ctx = await _run(app_session, tenant, agent_id, run_id, cancel_check=cancel_check)
    return result


async def test_an_empty_first_answer_is_asked_once_more_with_tools(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    script = _Script("empty", "Here is the answer.")
    result = await _turn(app_session, monkeypatch, script)
    assert result.status == "done" and result.output == "Here is the answer."
    assert len(script.calls) == 2 and all(c["tools"] for c in script.calls)


async def test_a_stream_that_ended_early_is_asked_once_more(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    script = _Script("ended", "Here is the answer.")
    result = await _turn(app_session, monkeypatch, script)
    assert result.output == "Here is the answer."


async def test_empty_twice_answers_with_the_wrap_up_not_nothing(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    script = _Script("empty", "empty", "empty")
    result = await _turn(app_session, monkeypatch, script)
    assert result.status == "done"
    assert result.output.startswith("Ich konnte diesmal keine Antwort formulieren")
    # One retry with tools, then the tool-less wrap-up -- and no more.
    assert [bool(c["tools"]) for c in script.calls] == [True, True, False]


async def test_a_length_cut_reasoning_only_answer_takes_the_same_path(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    script = _Script("length", "length", "From what I have: the plan has 3 agents.")
    result = await _turn(app_session, monkeypatch, script)
    assert result.status == "done"
    assert result.output == "From what I have: the plan has 3 agents."


async def test_a_stop_before_the_extra_call_ends_the_turn(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    script = _Script("empty", "never asked")
    result = await _turn(app_session, monkeypatch, script, cancel_check=_stop_on_call(2))
    assert result.status == "interrupted"
    assert len(script.calls) == 1


async def test_a_quiet_followup_may_end_empty(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    script = _Script("empty")
    result = await _turn(
        app_session, monkeypatch, script,
        context={"followup": {"responsibility_id": str(uuid.uuid4())}},
    )  # fmt: skip
    assert result.output == ""
    assert len(script.calls) == 1

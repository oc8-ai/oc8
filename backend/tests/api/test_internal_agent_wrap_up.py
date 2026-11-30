"""The isolated runtime's /step ends a chat turn with an answer too (spec
§11.1), in parity with the in-process engine (tests/agents/test_chat_wrap_up.py)."""

from __future__ import annotations

import uuid
from typing import Any

import pytest

from oc8 import models as m
from oc8.api.v1.internal_agent import _from_message
from oc8.modelrouter.types import CompletionChunk, NeutralMessage, ToolCall, Usage
from tests.api.test_internal_agent import _plain_agent_run, _post_step
from tests.conftest import AppSessionFactory

pytestmark = pytest.mark.asyncio


def _fake_stream(calls: list[dict[str, Any]], *, fail_wrap_up: bool = False) -> Any:
    async def fake_stream(*args: object, **kw: Any) -> Any:
        calls.append(kw)
        if not kw.get("tools"):
            if fail_wrap_up:
                raise RuntimeError("provider down")
            yield CompletionChunk(text="Wrapped.", provider="fake", model="fake")
        yield CompletionChunk(usage=Usage(tokens_in=5, tokens_out=2), stop_reason="stop")

    return fake_stream


def _earlier_call() -> list[dict[str, Any]]:
    return [
        _from_message(NeutralMessage(role="system", content="sys")),
        _from_message(NeutralMessage(role="user", content="Was ist im Free Plan enthalten?")),
        _from_message(
            NeutralMessage(
                role="assistant",
                content="",
                tool_calls=[ToolCall(id="c1", name="search_knowledge", arguments={"q": "plan"})],
            )
        ),
        _from_message(
            NeutralMessage(
                role="tool", content="nothing found", tool_call_id="c1", name="search_knowledge"
            )
        ),
    ]


async def _chat_run(
    app_session: AppSessionFactory, tenant: uuid.UUID, *, source: str = "chat", **ctx: Any
) -> tuple[uuid.UUID, uuid.UUID]:
    async with app_session(tenant) as db:
        agent, _task, run = await _plain_agent_run(db, tenant, **ctx)
        agent.definition = {"max_steps": 2}
        run.source = source
        return agent.id, run.id


async def test_a_chat_turn_out_of_steps_answers_with_the_wrap_up(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[dict[str, Any]] = []
    monkeypatch.setattr(
        "oc8.api.v1.internal_agent.stream_completion_with_fallback", _fake_stream(calls)
    )
    tenant = uuid.uuid4()
    agent_id, run_id = await _chat_run(app_session, tenant, steps=2, transcript=_earlier_call())
    body = await _post_step(tenant, agent_id, run_id)
    assert body["done"] is True
    assert body["status_override"] == "done"
    assert body["text"] == "Wrapped."
    assert len(calls) == 1 and calls[0]["tools"] == []
    assert not any(msg.tool_calls or msg.role == "tool" for msg in calls[0]["messages"])
    async with app_session(tenant) as db:
        stored = await db.get(m.AgentRun, run_id)
        assert stored is not None
        assert stored.context["ended_reason"] == "step_limit"


async def test_a_failed_wrap_up_answers_with_the_localized_line(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[dict[str, Any]] = []
    monkeypatch.setattr(
        "oc8.api.v1.internal_agent.stream_completion_with_fallback",
        _fake_stream(calls, fail_wrap_up=True),
    )
    tenant = uuid.uuid4()
    agent_id, run_id = await _chat_run(app_session, tenant, steps=2, transcript=_earlier_call())
    body = await _post_step(tenant, agent_id, run_id)
    assert body["text"].startswith("Ich konnte diesmal keine Antwort formulieren")
    assert f"oc8://run/{run_id}" in body["text"]


async def test_an_empty_step_after_tool_calls_gets_the_wrap_up(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[dict[str, Any]] = []
    monkeypatch.setattr(
        "oc8.api.v1.internal_agent.stream_completion_with_fallback", _fake_stream(calls)
    )
    tenant = uuid.uuid4()
    agent_id, run_id = await _chat_run(app_session, tenant, steps=1, transcript=_earlier_call())
    body = await _post_step(tenant, agent_id, run_id)
    assert body["done"] is True
    assert body["text"] == "Wrapped."
    # Asked once more with tools (empty-answer round), then the wrap-up.
    assert [bool(c["tools"]) for c in calls] == [True, True, False]


async def test_a_run_that_is_not_a_chat_turn_keeps_the_step_limit_line(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[dict[str, Any]] = []
    monkeypatch.setattr(
        "oc8.api.v1.internal_agent.stream_completion_with_fallback", _fake_stream(calls)
    )
    tenant = uuid.uuid4()
    agent_id, run_id = await _chat_run(
        app_session, tenant, source="manual", steps=2, transcript=_earlier_call()
    )
    body = await _post_step(tenant, agent_id, run_id)
    assert body["text"] == "Reached step limit."
    assert calls == []


async def test_the_isolated_step_offers_the_copilot_fetch_url_only_when_called_for(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Spec §11.3, parity with the engine's offer
    (tests/agents/test_fetch_url_answers.py)."""
    calls: list[dict[str, Any]] = []
    monkeypatch.setattr(
        "oc8.api.v1.internal_agent.stream_completion_with_fallback", _fake_stream(calls)
    )
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        agent, _task, run = await _plain_agent_run(db, tenant)
        agent.is_tenant_assistant = True
        run.source = "chat"
        run.context = {**run.context, "task": "Alice: Was ist im Free Plan enthalten?"}
        agent_id, run_id = agent.id, run.id
    await _post_step(tenant, agent_id, run_id)
    assert "fetch_url" not in {t.name for t in calls[0]["tools"]}


async def test_the_empty_step_wrap_up_books_its_tokens_on_the_step(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[dict[str, Any]] = []
    timings: list[dict[str, Any]] = []
    monkeypatch.setattr(
        "oc8.api.v1.internal_agent.stream_completion_with_fallback", _fake_stream(calls)
    )

    async def capture(*_a: Any, timing: dict[str, Any], **_kw: Any) -> None:
        timings.append(timing)

    monkeypatch.setattr("oc8.api.v1.internal_agent.publish_run_step_timing", capture)
    tenant = uuid.uuid4()
    agent_id, run_id = await _chat_run(app_session, tenant, steps=1, transcript=_earlier_call())
    await _post_step(tenant, agent_id, run_id)
    # The step's own call, its one empty-answer retry and the wrap-up
    # (5 in each), all on one step.
    assert sum(int(t.get("tokensIn") or 0) for t in timings) == 15


async def test_a_retried_step_after_the_wrap_up_returns_the_same_answer(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[dict[str, Any]] = []
    monkeypatch.setattr(
        "oc8.api.v1.internal_agent.stream_completion_with_fallback", _fake_stream(calls)
    )
    tenant = uuid.uuid4()
    agent_id, run_id = await _chat_run(app_session, tenant, steps=2, transcript=_earlier_call())
    first = await _post_step(tenant, agent_id, run_id)
    again = await _post_step(tenant, agent_id, run_id)
    assert first["text"] == again["text"] == "Wrapped."
    assert len(calls) == 1


async def test_a_stop_during_the_empty_step_gets_no_wrap_up(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The person pressed Stop while the step's own model call ran: the
    top-of-step probe already passed, so /step asks again before the
    wrap-up and ends the run interrupted, with no billed completion."""
    from oc8.runtime.cancellation import RunStop

    calls: list[dict[str, Any]] = []
    monkeypatch.setattr(
        "oc8.api.v1.internal_agent.stream_completion_with_fallback", _fake_stream(calls)
    )
    probes = {"n": 0}

    async def stop_second_time(_db: Any, _run: Any) -> Any:
        probes["n"] += 1
        if probes["n"] < 2:
            return None
        return RunStop(kind="operator", reason="Run cancelled by operator.", recorded_kind=None)

    monkeypatch.setattr("oc8.api.v1.internal_agent.run_stop", stop_second_time)
    tenant = uuid.uuid4()
    agent_id, run_id = await _chat_run(app_session, tenant, steps=1, transcript=_earlier_call())
    body = await _post_step(tenant, agent_id, run_id)
    assert body["status_override"] == "interrupted"
    assert [bool(c["tools"]) for c in calls] == [True]


def _scripted(calls: list[dict[str, Any]], *actions: str) -> Any:
    """One action per call: "empty" or the answer text."""
    queue = list(actions)

    async def fake_stream(*args: object, **kw: Any) -> Any:
        calls.append(kw)
        action = queue.pop(0) if queue else "unexpected"
        if action != "empty":
            yield CompletionChunk(text=action, provider="fake", model="fake")
        yield CompletionChunk(usage=Usage(tokens_in=5, tokens_out=2), stop_reason="stop")

    return fake_stream


def _question_only() -> list[dict[str, Any]]:
    return _earlier_call()[:2]


async def test_an_empty_first_step_with_no_tools_is_asked_once_more(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[dict[str, Any]] = []
    monkeypatch.setattr(
        "oc8.api.v1.internal_agent.stream_completion_with_fallback",
        _scripted(calls, "empty", "The answer."),
    )
    tenant = uuid.uuid4()
    agent_id, run_id = await _chat_run(app_session, tenant, steps=0, transcript=_question_only())
    body = await _post_step(tenant, agent_id, run_id)
    assert body["text"] == "The answer."
    assert [bool(c["tools"]) for c in calls] == [True, True]


async def test_empty_twice_in_isolation_answers_with_the_fallback_line(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[dict[str, Any]] = []
    monkeypatch.setattr(
        "oc8.api.v1.internal_agent.stream_completion_with_fallback",
        _scripted(calls, "empty", "empty", "empty"),
    )
    tenant = uuid.uuid4()
    agent_id, run_id = await _chat_run(app_session, tenant, steps=0, transcript=_question_only())
    body = await _post_step(tenant, agent_id, run_id)
    assert body["text"].startswith("Ich konnte diesmal keine Antwort formulieren")
    assert [bool(c["tools"]) for c in calls] == [True, True, False]


async def test_a_stop_before_the_isolated_extra_call_ends_the_turn(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    from oc8.runtime.cancellation import RunStop

    calls: list[dict[str, Any]] = []
    monkeypatch.setattr(
        "oc8.api.v1.internal_agent.stream_completion_with_fallback",
        _scripted(calls, "empty", "never asked"),
    )
    probes = {"n": 0}

    async def stop_second_time(_db: Any, _run: Any) -> Any:
        probes["n"] += 1
        if probes["n"] < 2:
            return None
        return RunStop(kind="operator", reason="Run cancelled by operator.", recorded_kind=None)

    monkeypatch.setattr("oc8.api.v1.internal_agent.run_stop", stop_second_time)
    tenant = uuid.uuid4()
    agent_id, run_id = await _chat_run(app_session, tenant, steps=0, transcript=_question_only())
    body = await _post_step(tenant, agent_id, run_id)
    assert body["status_override"] == "interrupted"
    assert len(calls) == 1


async def test_a_quiet_followup_may_end_empty_in_isolation(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[dict[str, Any]] = []
    monkeypatch.setattr(
        "oc8.api.v1.internal_agent.stream_completion_with_fallback", _scripted(calls, "empty")
    )
    tenant = uuid.uuid4()
    agent_id, run_id = await _chat_run(
        app_session, tenant, steps=0, transcript=_question_only(),
        followup={"responsibility_id": str(uuid.uuid4())},
    )  # fmt: skip
    body = await _post_step(tenant, agent_id, run_id)
    assert body["text"] == ""
    assert len(calls) == 1


# --- a model that goes silent (the stream stall limit), as in the engine:
# --- tests/agents/test_chat_stalled_stream.py


def _silent(calls: list[dict[str, Any]], *actions: str) -> Any:
    """One action per call: "stalled", "partial" (text, then silence), "empty"
    or the answer text."""
    from oc8.modelrouter.streaming import StreamStalled

    script = list(actions)

    async def fake_stream(*args: object, **kw: Any) -> Any:
        calls.append(kw)
        action = script.pop(0) if script else "unexpected"
        if action == "stalled":
            raise StreamStalled("sent nothing", after_text=False)
        if action == "partial":
            yield CompletionChunk(text="Im Free Plan sind drei Agenten")
            raise StreamStalled("sent nothing", after_text=True)
        if action != "empty":
            yield CompletionChunk(text=action, provider="fake", model="fake")
        yield CompletionChunk(usage=Usage(tokens_in=5, tokens_out=2), stop_reason="stop")

    return fake_stream


@pytest.mark.parametrize("actions", [("stalled",), ("empty", "stalled")])
async def test_a_stalled_isolated_step_goes_straight_to_the_fallback_line(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch, actions: tuple[str, ...]
) -> None:
    """Neither asked again nor wrapped up: each would be the same wait again."""
    calls: list[dict[str, Any]] = []
    monkeypatch.setattr(
        "oc8.api.v1.internal_agent.stream_completion_with_fallback", _silent(calls, *actions)
    )
    tenant = uuid.uuid4()
    agent_id, run_id = await _chat_run(app_session, tenant, steps=0, transcript=_question_only())
    body = await _post_step(tenant, agent_id, run_id)
    assert body["text"].startswith("Ich konnte diesmal keine Antwort formulieren")
    assert len(calls) == len(actions)


async def test_an_isolated_stall_after_text_keeps_the_text_and_says_it_was_cut_off(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[dict[str, Any]] = []
    monkeypatch.setattr(
        "oc8.api.v1.internal_agent.stream_completion_with_fallback", _silent(calls, "partial")
    )
    tenant = uuid.uuid4()
    agent_id, run_id = await _chat_run(app_session, tenant, steps=0, transcript=_question_only())
    body = await _post_step(tenant, agent_id, run_id)
    assert body["text"].startswith("Im Free Plan sind drei Agenten\n\n")
    assert "Die Antwort wurde hier abgebrochen" in body["text"]
    assert len(calls) == 1

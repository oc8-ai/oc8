"""A chat turn whose model goes silent (the stream stall limit).

A provider that is dead costs the person one wait, not three: after a stall
-- or a stream that closed only after a long wait -- the turn is not asked
again and no wrap-up is attempted; the fallback line answers. A stall in the
middle of an answer keeps what was written and says it was cut off, instead
of showing half an answer followed by a second one."""

from __future__ import annotations

import uuid
from typing import Any

import pytest
from sqlalchemy import select

from oc8 import models as m
from oc8.config import get_settings
from oc8.modelrouter import CompletionChunk, CompletionResult, ToolCall, Usage, chunk_from_result
from oc8.modelrouter.streaming import StreamEndedEarly, StreamStalled
from oc8.modelrouter.types import ToolCallDelta
from tests.agents.test_chat_wrap_up import _run, _seed
from tests.conftest import AppSessionFactory

pytestmark = pytest.mark.asyncio

_FALLBACK = "Ich konnte diesmal keine Antwort formulieren"
_CUT_OFF = "Die Antwort wurde hier abgebrochen"


class _Clock:
    """The engine's clock, moved by the script instead of by waiting."""

    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


class _Script:
    """One action per model call: "stalled" (silent before any answer),
    "ended" / "ended-late" (the provider closed, at once / after a wait
    longer than the stall limit), "partial" / "partial-usage" /
    "partial-tool" (text, then silence), "empty", "tool", or the answer."""

    def __init__(self, clock: _Clock, *actions: str) -> None:
        self.clock = clock
        self.actions = list(actions)
        self.calls: list[dict[str, Any]] = []

    def __call__(self, *args: Any, **kw: Any) -> Any:
        self.calls.append(kw)
        action = self.actions.pop(0) if self.actions else "unexpected"
        limit = get_settings().model_stream_stall_seconds

        async def _gen() -> Any:
            if action == "stalled":
                self.clock.now += limit * 2
                raise StreamStalled("sent nothing", after_text=False)
            if action == "ended":
                self.clock.now += 1
                raise StreamEndedEarly("closed before the model answered")
            if action == "ended-late":
                self.clock.now += limit + 17
                raise StreamEndedEarly("closed before the model answered")
            if action.startswith("partial"):
                if action == "partial-usage":
                    yield CompletionChunk(usage=Usage(tokens_in=321, tokens_out=0))
                yield CompletionChunk(text="Im Free Plan sind drei Agenten")
                if action == "partial-tool":
                    yield CompletionChunk(
                        tool_calls=[
                            ToolCallDelta(
                                index=0, id="t1", name="search_knowledge", arguments_fragment='{"q"'
                            )
                        ]
                    )
                self.clock.now += limit
                raise StreamStalled("sent nothing", after_text=True)
            calls: list[ToolCall] = []
            text, stop = "", "stop"
            if action == "tool":
                calls = [ToolCall(id="t1", name="search_knowledge", arguments={"q": "x"})]
                stop = "tool_use"
            elif action != "empty":
                text = action
            yield chunk_from_result(
                CompletionResult(
                    text=text,
                    tool_calls=calls,
                    usage=Usage(tokens_in=4, tokens_out=1),
                    stop_reason=stop,
                    provider="fake",
                    model="fake",
                )
            )

        return _gen()


async def _turn(
    app_session: AppSessionFactory,
    monkeypatch: pytest.MonkeyPatch,
    *actions: str,
    source: str = "chat",
) -> tuple[Any, _Script, uuid.UUID]:
    clock = _Clock()
    script = _Script(clock, *actions)
    monkeypatch.setattr("oc8.agent.engine._clock", clock)
    monkeypatch.setattr("oc8.agent.engine.stream_completion_with_fallback", script)
    tenant = uuid.uuid4()
    agent_id, run_id = await _seed(app_session, tenant, max_steps=10, source=source)
    result, _ctx = await _run(app_session, tenant, agent_id, run_id)
    return result, script, tenant


async def _usage(app_session: AppSessionFactory, tenant: uuid.UUID) -> list[tuple[int, int]]:
    async with app_session(tenant) as db:
        rows = await db.execute(
            select(m.TokenUsageRecord).where(m.TokenUsageRecord.tenant_id == tenant)
        )
        return [(r.tokens_in, r.tokens_out) for r in rows.scalars().all()]


# --- a dead provider costs one wait (review I4)


async def test_a_stalled_first_step_goes_straight_to_the_fallback_line(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    result, script, _ = await _turn(app_session, monkeypatch, "stalled")
    assert result.status == "done"
    assert result.output.startswith(_FALLBACK)
    # Not asked again, and no wrap-up call either.
    assert len(script.calls) == 1


async def test_a_stream_that_closed_only_after_a_long_wait_is_not_asked_again(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    result, script, _ = await _turn(app_session, monkeypatch, "ended-late")
    assert result.output.startswith(_FALLBACK)
    assert len(script.calls) == 1


async def test_a_stream_that_closed_at_once_is_still_asked_once_more(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    result, script, _ = await _turn(app_session, monkeypatch, "ended", "Hier ist die Antwort.")
    assert result.output == "Hier ist die Antwort."
    assert len(script.calls) == 2


async def test_a_stall_on_the_second_ask_ends_the_turn_without_a_wrap_up(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    result, script, _ = await _turn(app_session, monkeypatch, "empty", "stalled")
    assert result.output.startswith(_FALLBACK)
    assert len(script.calls) == 2


async def test_a_stall_after_tools_ran_ends_the_turn_without_a_wrap_up(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    result, script, _ = await _turn(app_session, monkeypatch, "tool", "stalled")
    assert result.status == "done"
    assert result.output.startswith(_FALLBACK)
    assert len(script.calls) == 2


async def test_a_run_nobody_waits_for_still_fails_on_a_stall(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    with pytest.raises(StreamStalled):
        await _turn(app_session, monkeypatch, "stalled", source="manual")


# --- a stall in the middle of an answer (review I5)


async def test_a_stall_after_text_keeps_the_text_and_says_it_was_cut_off(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    result, script, tenant = await _turn(app_session, monkeypatch, "partial")
    assert result.status == "done"
    text, _, note = result.output.partition("\n\n")
    assert text == "Im Free Plan sind drei Agenten"
    assert _CUT_OFF in note
    # One call: neither a second answer after the half one, nor a wrap-up.
    assert len(script.calls) == 1
    # The abandoned call is booked. No figure arrived, so both are estimates.
    ((tokens_in, tokens_out),) = await _usage(app_session, tenant)
    assert tokens_in > 0 and tokens_out > 0


async def test_the_usage_an_abandoned_call_reported_is_booked_as_reported(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    result, _script, tenant = await _turn(app_session, monkeypatch, "partial-usage")
    assert _CUT_OFF in result.output
    ((tokens_in, tokens_out),) = await _usage(app_session, tenant)
    assert tokens_in == 321
    assert tokens_out > 0


async def test_a_half_written_tool_call_is_dropped_with_the_stall(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    result, script, _ = await _turn(app_session, monkeypatch, "partial-tool")
    assert result.output.startswith("Im Free Plan sind drei Agenten")
    assert _CUT_OFF in result.output
    assert len(script.calls) == 1
    assert result.tool_calls == []


async def test_a_run_nobody_waits_for_fails_on_a_stall_after_text_but_is_billed(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = _Clock()
    script = _Script(clock, "partial-usage")
    monkeypatch.setattr("oc8.agent.engine._clock", clock)
    monkeypatch.setattr("oc8.agent.engine.stream_completion_with_fallback", script)
    tenant = uuid.uuid4()
    agent_id, run_id = await _seed(app_session, tenant, max_steps=10, source="manual")
    async with app_session(tenant) as db:
        agent = await db.get(m.Agent, agent_id)
        assert agent is not None
        from oc8.agent.engine import run_agent

        with pytest.raises(StreamStalled):
            await run_agent(
                db, agent=agent, task_text="Was ist enthalten?", tenant_id=tenant, run_id=run_id
            )
        await db.commit()
    assert [tokens_in for tokens_in, _ in await _usage(app_session, tenant)] == [321]

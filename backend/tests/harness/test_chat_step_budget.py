"""Spec §11.2 and §11.5: the Assistant's chat turns run on their own, smaller
step budget, hear when 3 steps are left, and are nudged when they call the same
tool over and over with different arguments."""

from __future__ import annotations

import uuid
from typing import Any

import pytest

from oc8 import models as m
from oc8.agent.engine import _max_steps, run_agent
from oc8.agent.harness import Harness, HarnessState
from oc8.agent.harness.stages.c_reminders import SAME_TOOL_STREAK, track_same_tool_streak
from oc8.config import get_settings
from oc8.modelrouter import CompletionResult, ToolCall, Usage, chunk_from_result
from tests.conftest import AppSessionFactory


def _call(name: str = "fetch_url", **arguments: object) -> ToolCall:
    return ToolCall(id="c", name=name, arguments=dict(arguments))


def test_the_assistants_chat_turn_gets_the_chat_budget() -> None:
    settings = get_settings()
    assert settings.assistant_chat_max_steps == 25
    assert _max_steps({}, chat_assistant=True) == 25
    assert _max_steps({}) == settings.agent_max_steps
    # An explicit per-agent budget still wins.
    assert _max_steps({"max_steps": 40}, chat_assistant=True) == 40


def _streak(calls: list[tuple[int, ToolCall]], tier: str | None = "read") -> list[str | None]:
    state: dict[str, Any] = {}
    out: list[str | None] = []
    for step, call in calls:
        state, reminder = track_same_tool_streak(state, call, step_no=step, tier=tier)
        out.append(reminder)
    return out


def test_a_reading_tool_with_new_arguments_is_nudged_at_the_fourth_step() -> None:
    reminders = _streak([(n, _call(url=f"https://x/{n}")) for n in range(1, SAME_TOOL_STREAK + 2)])
    assert reminders[: SAME_TOOL_STREAK - 1] == [None] * (SAME_TOOL_STREAK - 1)
    nudge = reminders[SAME_TOOL_STREAK - 1]
    assert nudge is not None and "'fetch_url' in 4 steps in a row" in nudge
    # Advisory: a list of separate items may carry on.
    assert "If these are rewordings of one lookup" in nudge and "carry on" in nudge
    # Once per streak, not on every call after it.
    assert reminders[SAME_TOOL_STREAK] is None


def test_parallel_calls_in_one_step_count_once() -> None:
    reminders = _streak([(1, _call(url=f"https://x/{n}")) for n in range(SAME_TOOL_STREAK * 2)])
    assert reminders == [None] * (SAME_TOOL_STREAK * 2)


@pytest.mark.parametrize("tier", ["write", "destructive", "outward", None])
def test_a_bulk_write_is_never_nudged(tier: str | None) -> None:
    calls = [(n, _call("update_record", id=n)) for n in range(1, 51)]
    assert _streak(calls, tier=tier) == [None] * 50


def test_shape_counts_only_reading_tools() -> None:
    h = Harness()
    notes: list[str] = []
    for n in range(1, 10):
        h.state.step_no = n
        call = ToolCall(id="c", name="update_record", arguments={"id": n})
        notes += h.shape(call, "ok", max_steps=200, tier="write").reminders
        h.state.step_no = n
    assert not notes
    h2 = Harness()
    for n in range(1, SAME_TOOL_STREAK + 1):
        h2.state.step_no = n
        notes += h2.shape(_call(url=f"https://x/{n}"), "ok", max_steps=200).reminders
    assert any("in 4 steps in a row" in r for r in notes)


def test_identical_calls_are_left_to_the_repeat_guard() -> None:
    reminders = _streak([(n, _call(url="https://x")) for n in range(1, SAME_TOOL_STREAK + 1)])
    assert reminders[-1] is None


def test_another_tool_breaks_the_streak() -> None:
    calls = [(n, _call(url=f"https://x/{n}")) for n in range(1, SAME_TOOL_STREAK)]
    calls.append((SAME_TOOL_STREAK, _call("search_knowledge", q="x")))
    calls.append((SAME_TOOL_STREAK + 1, _call(url="https://y")))
    assert _streak(calls)[-1] is None


def test_shape_says_three_steps_are_left_once() -> None:
    h = Harness()
    h.state.step_no = 21
    assert not any("steps left" in r for r in h.shape(_call(url="a"), "x", max_steps=25).reminders)
    h.state.step_no = 22
    first = h.shape(_call("search_knowledge", q="a"), "x", max_steps=25).reminders
    second = h.shape(_call("read_context", id="b"), "x", max_steps=25).reminders
    assert any(r.startswith("3 steps left in this run's budget") for r in first)
    assert not any("answer next" in r for r in first)
    assert not any("steps left" in r for r in second)


def test_a_chat_turn_is_told_to_answer_next() -> None:
    h = Harness()
    h.state.step_no = 22
    notes = h.shape(_call(url="a"), "x", max_steps=25, answer_next=True).reminders
    assert any(r.startswith("3 steps left -- answer next") for r in notes)


def test_the_steps_left_note_survives_the_isolated_round_trip() -> None:
    h = Harness()
    h.state.step_no = 22
    h.shape(_call(url="a"), "x", max_steps=25)
    ctx: dict[str, Any] = {}
    h.store(ctx)
    again = Harness.from_run_context(ctx)
    assert again.state.steps_left_warned is True
    assert HarnessState.from_dict(again.state.to_dict()).steps_left_warned is True


class _AlwaysCalls:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    def __call__(self, *args: Any, **kw: Any) -> Any:
        self.calls.append(kw)
        n = len(self.calls)
        tooled = bool(kw.get("tools"))

        async def _gen() -> Any:
            yield chunk_from_result(
                CompletionResult(
                    text="" if tooled else "Here is what I have.",
                    tool_calls=(
                        [ToolCall(id=f"c{n}", name="no_such_tool", arguments={"n": n})]
                        if tooled
                        else []
                    ),
                    usage=Usage(tokens_in=1, tokens_out=1),
                    stop_reason="tool_use" if tooled else "stop",
                    provider="fake",
                    model="fake",
                )
            )

        return _gen()


@pytest.mark.asyncio
async def test_an_assistant_chat_turn_stops_at_the_chat_budget(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    stream = _AlwaysCalls()
    monkeypatch.setattr("oc8.agent.engine.stream_completion_with_fallback", stream)
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        dept = m.Department(tenant_id=tenant, name="Ops", frame={})
        db.add(dept)
        await db.flush()
        agent = m.Agent(
            tenant_id=tenant, department_id=dept.id, name="Copilot", is_tenant_assistant=True
        )
        db.add(agent)
        await db.flush()
        run = m.AgentRun(
            tenant_id=tenant,
            agent_id=agent.id,
            source="chat",
            state="running",
            context={"task": "What is in the free plan?"},
        )
        db.add(run)
        await db.flush()
        result = await run_agent(
            db, agent=agent, task_text="What is in the free plan?", tenant_id=tenant, run_id=run.id
        )
    tooled = [c for c in stream.calls if c["tools"]]
    assert len(tooled) == 25
    assert result.output == "Here is what I have."
    first_prompt = repr(stream.calls[0]["messages"])
    assert "Step budget: 25 steps." in first_prompt
    assert any("3 steps left" in repr(c["messages"]) for c in tooled[22:])
    assert not any("3 steps left" in repr(c["messages"]) for c in tooled[:22])

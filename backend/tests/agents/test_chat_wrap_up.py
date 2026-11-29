"""A chat turn always ends with an answer (spec §11.1): when the step loop runs
out, or the last step writes nothing after the turn's tool calls, one more
completion without tools is the reply; if that fails, a localized line with a
link to the run."""

from __future__ import annotations

import itertools
import uuid
from typing import Any

import pytest

from oc8 import models as m
from oc8.agent.engine import run_agent
from oc8.agent.harness.prompts import wrap_up_instruction
from oc8.agent.harness.wrap_up import person_language, wrap_up_messages
from oc8.modelrouter import CompletionResult, NeutralMessage, ToolCall, Usage, chunk_from_result
from oc8.notifications.events import failure_category
from tests.conftest import AppSessionFactory


class _Stream:
    """A `stream_completion_with_fallback` stand-in: with tools it keeps calling
    one (or, `empty_after` calls in, answers with nothing); without tools it is
    the wrap-up and answers `wrap_text` -- or raises when `wrap_fails`."""

    def __init__(
        self, *, wrap_text: str = "Here is what I found.", empty_after: int | None = None
    ) -> None:
        self.wrap_text = wrap_text
        self.empty_after = empty_after
        self.wrap_fails = False
        self.calls: list[dict[str, Any]] = []

    def __call__(self, *args: Any, **kw: Any) -> Any:
        self.calls.append(kw)
        tooled = bool(kw.get("tools"))
        n = len(self.calls)

        async def _gen() -> Any:
            if not tooled and self.wrap_fails:
                raise RuntimeError("provider down")
            if not tooled:
                text, calls = self.wrap_text, []
            elif self.empty_after is not None and n > self.empty_after:
                text, calls = "", []
            else:
                text = ""
                calls = [ToolCall(id=f"c{n}", name="search_knowledge", arguments={"q": str(n)})]
            yield chunk_from_result(
                CompletionResult(
                    text=text,
                    tool_calls=calls,
                    usage=Usage(tokens_in=10, tokens_out=5),
                    stop_reason="stop" if not calls else "tool_use",
                    provider="fake",
                    model="fake",
                )
            )

        return _gen()


async def _seed(
    app_session: AppSessionFactory,
    tenant: uuid.UUID,
    *,
    source: str = "chat",
    context: dict[str, Any] | None = None,
    max_steps: int = 2,
) -> tuple[uuid.UUID, uuid.UUID]:
    async with app_session(tenant) as db:
        dept = m.Department(tenant_id=tenant, name="Ops", frame={})
        db.add(dept)
        await db.flush()
        agent = m.Agent(
            tenant_id=tenant,
            department_id=dept.id,
            name="A",
            definition={"max_steps": max_steps},
        )
        db.add(agent)
        await db.flush()
        run = m.AgentRun(
            tenant_id=tenant,
            agent_id=agent.id,
            source=source,
            state="running",
            context={"task": "Was ist im Free Plan enthalten?", **(context or {})},
        )
        db.add(run)
        await db.flush()
        return agent.id, run.id


async def _run(
    app_session: AppSessionFactory,
    tenant: uuid.UUID,
    agent_id: uuid.UUID,
    run_id: uuid.UUID,
    *,
    cancel_check: Any = None,
) -> tuple[Any, dict[str, Any]]:
    async with app_session(tenant) as db:
        agent = await db.get(m.Agent, agent_id)
        assert agent is not None
        result = await run_agent(
            db,
            agent=agent,
            task_text="Was ist im Free Plan enthalten?",
            tenant_id=tenant,
            run_id=run_id,
            cancel_check=cancel_check,
        )
        run = await db.get(m.AgentRun, run_id)
        assert run is not None
        return result, dict(run.context or {})


@pytest.mark.asyncio
async def test_a_chat_turn_that_runs_out_of_steps_answers_with_the_wrap_up(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    tenant = uuid.uuid4()
    stream = _Stream()
    monkeypatch.setattr("oc8.agent.engine.stream_completion_with_fallback", stream)
    agent_id, run_id = await _seed(app_session, tenant)
    result, ctx = await _run(app_session, tenant, agent_id, run_id)
    assert result.status == "done"
    assert result.output == "Here is what I found."
    assert ctx["ended_reason"] == "step_limit"
    # Two budgeted steps with tools, then the one tool-less wrap-up.
    assert [bool(c["tools"]) for c in stream.calls] == [True, True, False]
    wrap = stream.calls[-1]["messages"]
    assert "Do not call tools" in wrap[-1].content
    assert not any(msg.role == "tool" or msg.tool_calls for msg in wrap)
    # Booked like any step: the wrap-up is metered with its own request.
    assert stream.calls[-1]["request_id"] not in {c["request_id"] for c in stream.calls[:-1]}


@pytest.mark.asyncio
async def test_a_failed_wrap_up_falls_back_to_the_localized_line(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    tenant = uuid.uuid4()
    stream = _Stream()
    stream.wrap_fails = True
    monkeypatch.setattr("oc8.agent.engine.stream_completion_with_fallback", stream)
    agent_id, run_id = await _seed(app_session, tenant)
    result, _ = await _run(app_session, tenant, agent_id, run_id)
    assert result.status == "done"
    assert result.output.startswith("Ich konnte diesmal keine Antwort formulieren")
    assert f"oc8://run/{run_id}" in result.output


@pytest.mark.asyncio
async def test_an_empty_last_step_after_tool_calls_gets_the_wrap_up(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    tenant = uuid.uuid4()
    stream = _Stream(empty_after=1)
    monkeypatch.setattr("oc8.agent.engine.stream_completion_with_fallback", stream)
    agent_id, run_id = await _seed(app_session, tenant, max_steps=10)
    result, ctx = await _run(app_session, tenant, agent_id, run_id)
    assert result.output == "Here is what I found."
    assert "ended_reason" not in ctx
    # The empty step is asked once more with tools (empty-answer round),
    # then the tool-less wrap-up answers.
    assert [bool(c["tools"]) for c in stream.calls] == [True, True, True, False]


@pytest.mark.asyncio
async def test_a_run_that_is_not_a_chat_turn_keeps_the_step_limit_line(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    tenant = uuid.uuid4()
    stream = _Stream()
    monkeypatch.setattr("oc8.agent.engine.stream_completion_with_fallback", stream)
    agent_id, run_id = await _seed(app_session, tenant, source="manual")
    result, ctx = await _run(app_session, tenant, agent_id, run_id)
    assert result.output == "Reached step limit."
    assert "ended_reason" not in ctx
    assert all(c["tools"] for c in stream.calls)


@pytest.mark.asyncio
async def test_a_quiet_follow_up_never_gets_a_wrap_up(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    tenant = uuid.uuid4()
    stream = _Stream(empty_after=1)
    monkeypatch.setattr("oc8.agent.engine.stream_completion_with_fallback", stream)
    agent_id, run_id = await _seed(
        app_session, tenant, context={"followup": {"responsibility_id": None}}, max_steps=10
    )
    result, _ = await _run(app_session, tenant, agent_id, run_id)
    assert result.output == ""
    assert all(c["tools"] for c in stream.calls)


def test_the_step_limit_marker_is_read_by_notifications() -> None:
    run = m.AgentRun(context={"ended_reason": "step_limit", "output": "Here is what I found."})
    assert failure_category(run) == "step_limit"
    # Runs recorded before the marker still read by their output.
    assert failure_category(m.AgentRun(context={"output": "Reached step limit."})) == "step_limit"


def test_the_wrap_up_transcript_carries_no_tool_blocks() -> None:
    msgs = wrap_up_messages(
        [
            NeutralMessage(role="system", content="sys"),
            NeutralMessage(role="user", content="question"),
            NeutralMessage(
                role="assistant",
                content="",
                tool_calls=[ToolCall(id="1", name="fetch_url", arguments={"url": "https://x"})],
            ),
            NeutralMessage(role="tool", content="page text", tool_call_id="1", name="fetch_url"),
        ]
    )
    # The result and the instruction are one user turn: adjacent same-role
    # turns are merged, which strict providers require.
    assert [msg.role for msg in msgs] == ["system", "user", "assistant", "user"]
    assert "fetch_url" in msgs[2].content and "https://x" in msgs[2].content
    assert msgs[3].content.startswith("[Result of fetch_url]") and "page text" in msgs[3].content
    assert msgs[3].content.endswith(wrap_up_instruction())
    assert all(not msg.tool_calls and msg.tool_call_id is None for msg in msgs)


def test_parallel_results_become_one_user_turn() -> None:
    calls = [ToolCall(id=str(n), name="search_knowledge", arguments={"q": n}) for n in range(3)]
    msgs = wrap_up_messages(
        [
            NeutralMessage(role="user", content="question"),
            NeutralMessage(role="assistant", content="", tool_calls=calls),
            *[
                NeutralMessage(
                    role="tool", content=f"hit {n}", tool_call_id=str(n), name="search_knowledge"
                )
                for n in range(3)
            ],
        ]
    )
    roles = [msg.role for msg in msgs]
    assert all(a != b for a, b in itertools.pairwise(roles)), roles
    assert all(f"hit {n}" in msgs[-1].content for n in range(3))


def test_a_long_transcript_keeps_this_turns_question_and_the_latest_work() -> None:
    from oc8.agent.harness.wrap_up import wrap_up_char_budget

    turns: list[NeutralMessage] = [
        NeutralMessage(role="system", content="sys"),
        # Earlier turns of the chat, replayed: the first to go.
        NeutralMessage(role="user", content="an old question " + "o" * 20_000),
        NeutralMessage(role="assistant", content="an old answer"),
        NeutralMessage(role="user", content="this turn's question"),
    ]
    for n in range(40):
        turns.append(
            NeutralMessage(
                role="assistant",
                content="",
                tool_calls=[ToolCall(id=str(n), name="fetch_url", arguments={"n": n})],
            )
        )
        turns.append(
            NeutralMessage(
                role="tool",
                content=f"page {n} " + "x" * 30_000,
                tool_call_id=str(n),
                name="fetch_url",
            )
        )
    window = 128_000
    msgs = wrap_up_messages(turns, context_window_tokens=window)
    text = "".join(str(x.content) for x in msgs)
    assert sum(len(str(msg.content)) for msg in msgs) <= wrap_up_char_budget(window) + 2_000
    assert msgs[0].content == "sys"
    assert "this turn's question" in text and "an old question" not in text
    assert "page 39" in str(msgs[-1].content) and "page 0 " not in text
    assert "earlier steps omitted" in text
    roles = [msg.role for msg in msgs]
    assert all(a != b for a, b in itertools.pairwise(roles)), roles
    # A smaller window cuts more.
    small = wrap_up_messages(turns, context_window_tokens=32_000)
    assert len("".join(str(x.content) for x in small)) < len(text)


@pytest.mark.parametrize(
    ("text", "lang"),
    [
        ("Was ist im Free Plan enthalten?", "de"),
        ("Welche Funktionen gibt es für Teams?", "de"),
        ("What is included in the free plan?", "en"),
        ("", "en"),
        ("Wie viele Agenten bekomme ich?", "de"),
        ("Bitte nicht vergessen", "de"),
        ("Ask Jürgen about the free plan", "en"),
        ("What did Müller say about pricing?", "en"),
        ("ok", "en"),
    ],
)
def test_the_fallback_line_follows_the_persons_language(text: str, lang: str) -> None:
    assert person_language(text) == lang


def _stop_on_call(n: int) -> Any:
    """A cancel probe that reports the person's Stop from its `n`-th poll on."""
    polls = {"n": 0}

    async def check() -> bool:
        polls["n"] += 1
        return polls["n"] >= n

    return check


@pytest.mark.asyncio
@pytest.mark.parametrize(("empty_after", "max_steps"), [(None, 2), (1, 10)])
async def test_a_stopped_turn_gets_no_wrap_up(
    app_session: AppSessionFactory,
    monkeypatch: pytest.MonkeyPatch,
    empty_after: int | None,
    max_steps: int,
) -> None:
    """Stop pressed during the last step: the loop's own probe already ran, so
    the wrap-up must ask again -- no billed completion, nothing streamed."""
    tenant = uuid.uuid4()
    stream = _Stream(empty_after=empty_after)
    monkeypatch.setattr("oc8.agent.engine.stream_completion_with_fallback", stream)
    agent_id, run_id = await _seed(app_session, tenant, max_steps=max_steps)
    # Two step-top polls pass, the third (before the wrap-up) sees the Stop.
    result, ctx = await _run(app_session, tenant, agent_id, run_id, cancel_check=_stop_on_call(3))
    assert result.status == "interrupted"
    assert all(c["tools"] for c in stream.calls)
    assert "ended_reason" not in ctx


@pytest.mark.asyncio
async def test_the_wrap_up_is_booked_like_a_step(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Same attribution as the step's own call: skill, creator, member."""
    booked: list[dict[str, Any]] = []

    async def capture(_db: Any, **kw: Any) -> None:
        booked.append(kw)

    monkeypatch.setattr("oc8.agent.engine.record_usage", capture)
    monkeypatch.setattr("oc8.agent.engine.stream_completion_with_fallback", _Stream())
    tenant = uuid.uuid4()
    agent_id, run_id = await _seed(app_session, tenant, max_steps=1)
    await _run(app_session, tenant, agent_id, run_id)
    assert len(booked) == 2
    assert set(booked[1]) == set(booked[0])


def test_a_messenger_turn_gets_the_line_without_an_app_link() -> None:
    from oc8.agent.harness.wrap_up import wrap_up_reply

    run_id = uuid.uuid4()
    web = wrap_up_reply("", turn_text="What now?", run_id=run_id)
    slack = wrap_up_reply("", turn_text="What now?", run_id=run_id, plain=True)
    assert f"oc8://run/{run_id}" in web
    assert "oc8://" not in slack and "[" not in slack
    assert slack.startswith("I couldn't put an answer together this time")


def test_the_cut_pins_the_persons_message_not_a_reminder() -> None:
    """Harness reminders are user turns too; the pinned question is the one
    the person wrote, and each gap gets its own omitted line."""
    from oc8.agent.harness.wrap_up import wrap_up_char_budget

    big = "x" * 40_000
    turns: list[NeutralMessage] = [
        NeutralMessage(role="system", content="sys"),
        NeutralMessage(role="user", content="an old question " + big),
        NeutralMessage(role="assistant", content="an old answer " + big),
        NeutralMessage(role="user", content="Alice: what is in the free plan?"),
    ]
    for n in range(30):
        turns.append(
            NeutralMessage(
                role="assistant",
                content="",
                tool_calls=[ToolCall(id=str(n), name="fetch_url", arguments={"n": n})],
            )
        )
        turns.append(
            NeutralMessage(
                role="tool", content=f"page {n} " + big, tool_call_id=str(n), name="fetch_url"
            )
        )
    turns.append(NeutralMessage(role="user", content="3 steps left -- answer next."))
    window = 128_000
    msgs = wrap_up_messages(
        turns, context_window_tokens=window, question_text="what is in the free plan?"
    )
    text = "\n".join(str(x.content) for x in msgs)
    assert "Alice: what is in the free plan?" in text
    assert "an old question" not in text and "page 0 " not in text
    assert sum(len(str(x.content)) for x in msgs) <= wrap_up_char_budget(window) + 2_000
    # Two gaps (earlier chat, then the oldest steps): two lines.
    assert text.count("earlier steps omitted") == 2

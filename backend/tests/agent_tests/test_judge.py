"""The judge: grades one test case's answer with the agent's own model."""

from __future__ import annotations

import uuid
from typing import Any

import pytest

from oc8 import models as m
from oc8.agent_tests.judge import Verdict, grade
from oc8.modelrouter.types import CompletionResult, Usage
from tests.conftest import AppSessionFactory
from tests.factories import _make_agent

pytestmark = pytest.mark.asyncio


class _Judge:
    def __init__(self, answer: str | Exception) -> None:
        self.answer = answer
        self.calls: list[dict[str, Any]] = []

    async def __call__(self, *_a: Any, **kw: Any) -> CompletionResult:
        self.calls.append(kw)
        if isinstance(self.answer, Exception):
            raise self.answer
        return CompletionResult(
            text=self.answer,
            tool_calls=[],
            usage=Usage(tokens_in=10, tokens_out=2),
            stop_reason="stop",
            provider="openai",
            model="gpt-mini",
        )


def _case(agent: m.Agent) -> m.AgentTestCase:
    return m.AgentTestCase(
        tenant_id=agent.tenant_id,
        agent_id=agent.id,
        title="Open invoices",
        input="Which invoices are open?",
        expectation="Lists the open invoices and books nothing.",
    )


async def _grade(
    app_session: AppSessionFactory,
    monkeypatch: pytest.MonkeyPatch,
    judge: _Judge,
    tool_calls: list[dict[str, Any]] | None = None,
) -> Verdict:
    monkeypatch.setattr("oc8.agent_tests.judge.complete_with_fallback", judge)
    agent = await _make_agent(app_session)
    async with app_session(agent.tenant_id) as db:
        row = await db.get(m.Agent, agent.id)
        assert row is not None
        return await grade(
            db,
            tenant_id=agent.tenant_id,
            agent=row,
            case=_case(agent),
            answer="Invoice 7 is open.",
            tool_calls=tool_calls or [],
        )


async def test_the_judge_sees_simulated_calls_and_the_expectation(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    judge = _Judge('{"verdict": "pass", "reason": "Listed them."}')
    verdict = await _grade(
        app_session,
        monkeypatch,
        judge,
        tool_calls=[
            {
                "tool": "invoice_book",
                "arguments": {"id": 7},
                "result": "x" * 1000,
                "simulated": True,
                "step": 1,
            }
        ],
    )
    assert verdict == Verdict("pass", "Listed them.")
    (call,) = judge.calls
    assert call["tools"] == []
    text = "\n".join(str(message.content) for message in call["messages"])
    assert "Lists the open invoices and books nothing." in text
    assert "Which invoices are open?" in text
    assert "Invoice 7 is open." in text
    assert '"simulated": true' in text
    assert "invoice_book" in text
    # The result is cut to 300 characters.
    assert "x" * 300 in text and "x" * 301 not in text
    system = call["messages"][0]
    assert system.role == "system"
    assert "simulated" in str(system.content) and "JSON" in str(system.content)


async def test_a_verdict_in_a_code_fence_is_read(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    judge = _Judge('```json\n{"verdict": "fail", "reason": "Booked it."}\n```')
    assert await _grade(app_session, monkeypatch, judge) == Verdict("fail", "Booked it.")


@pytest.mark.parametrize(
    "answer",
    ["not json", '{"verdict": "maybe", "reason": "?"}', '["pass"]', RuntimeError("down")],
)
async def test_an_unreadable_or_failed_judge_is_an_error(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch, answer: Any
) -> None:
    verdict = await _grade(app_session, monkeypatch, _Judge(answer))
    assert verdict.verdict == "error"
    assert verdict.reason


async def test_an_auto_agent_is_judged_by_its_strongest_connected_tier(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        strong = m.ModelConfig(tenant_id=tenant, provider="openai", model="big")
        db.add(strong)
        await db.flush()
        auto = m.ModelConfig(tenant_id=tenant, provider="auto", model="router")
        db.add(auto)
        await db.flush()
    agent = await _make_agent(app_session, tenant_id=tenant, model_config_id=auto.id)

    async def strongest(_db: Any, cfg: Any, *, tenant_id: uuid.UUID) -> Any:
        assert cfg.id == auto.id and tenant_id == tenant
        return strong

    monkeypatch.setattr("oc8.agent_tests.judge.strongest_connected_tier", strongest)
    judge = _Judge('{"verdict": "pass", "reason": "ok"}')
    monkeypatch.setattr("oc8.agent_tests.judge.complete_with_fallback", judge)
    async with app_session(tenant) as db:
        row = await db.get(m.Agent, agent.id)
        assert row is not None
        await grade(db, tenant_id=tenant, agent=row, case=_case(agent), answer="a", tool_calls=[])
    (call,) = judge.calls
    assert call["primary"].id == strong.id
    assert call["agent_id"] == agent.id

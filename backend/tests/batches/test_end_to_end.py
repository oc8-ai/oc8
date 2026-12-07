"""One batch row end to end: the in-process engine offers submit_result, the
executor ends the run, the run-end hook records the row (`driver.record_run`).
A scripted model stands in for the real one."""

from __future__ import annotations

import asyncio
import uuid
from typing import Any

import pytest

from oc8 import models as m
from oc8.agent.harness.stages.d_result import RESULT_REMINDER
from oc8.batches import driver
from oc8.config import get_settings
from oc8.modelrouter import CompletionResult, ToolCall, Usage, chunk_from_result
from oc8.runtime.executor import execute_run
from oc8.runtime.queue import RunMessage
from tests.batches.test_driver import _rows, _runs, _setup, _start
from tests.conftest import AppSessionFactory

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("redis_url")]


class _Scripted:
    """Answers each call with the next scripted reply; records what it saw."""

    def __init__(self, replies: list[CompletionResult]) -> None:
        self.replies = replies
        self.requests: list[Any] = []

    async def complete(self, req: Any) -> CompletionResult:
        self.requests.append(req)
        return self.replies[min(len(self.requests), len(self.replies)) - 1]

    async def stream(self, req: Any) -> Any:
        yield chunk_from_result(await self.complete(req))

    def reminders(self) -> int:
        """How often the result reminder was put to the model, in the last
        request (it carries the whole conversation)."""
        return sum(
            1
            for msg in self.requests[-1].messages
            if msg.role == "user" and msg.content == RESULT_REMINDER
        )


def _says(text: str) -> CompletionResult:
    return CompletionResult(
        text=text,
        tool_calls=[],
        usage=Usage(tokens_in=5, tokens_out=5),
        stop_reason="end_turn",
        provider="ollama",
        model="m",
    )


def _submits(args: dict[str, Any]) -> CompletionResult:
    return CompletionResult(
        text="",
        tool_calls=[ToolCall(id="r1", name="submit_result", arguments=args)],
        usage=Usage(tokens_in=5, tokens_out=5),
        stop_reason="tool_use",
        provider="ollama",
        model="m",
    )


async def _run_first_row(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch, router: _Scripted
) -> tuple[m.Agent, uuid.UUID]:
    monkeypatch.setattr("oc8.agent.engine.get_model_router", lambda: router)
    monkeypatch.setattr(get_settings(), "agent_isolation", False, raising=False)
    agent, _member_id, batch_id = await _setup(app_session, 2)
    await _start(app_session, agent, batch_id)
    (run,) = await _runs(app_session, agent.tenant_id)
    await execute_run(
        RunMessage(
            run_id=str(run.id), tenant_id=str(agent.tenant_id), entry_id="0-0", redelivered=False
        )
    )
    # The run-end hook records the row in a task of its own.
    await asyncio.gather(*list(driver._recording))
    return agent, batch_id


async def test_a_submitted_result_lands_on_its_row(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    router = _Scripted([_submits({"Score": 4}), _says("Rated Company 0.")])
    agent, batch_id = await _run_first_row(app_session, monkeypatch, router)

    assert "submit_result" in [t.name for t in router.requests[0].tools]
    assert router.reminders() == 0
    rows = await _rows(app_session, agent.tenant_id, batch_id, rehearsal=False)
    assert [r.status for r in rows] == ["done", "running"]
    assert rows[0].result == {"Score": 4}
    assert rows[0].error is None
    assert rows[0].tokens > 0


async def test_a_row_without_a_result_is_reminded_once_then_fails(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    router = _Scripted([_says("Company 0 looks fine.")])
    agent, batch_id = await _run_first_row(app_session, monkeypatch, router)

    assert len(router.requests) == 2
    assert router.reminders() == 1
    rows = await _rows(app_session, agent.tenant_id, batch_id, rehearsal=False)
    assert [r.status for r in rows] == ["failed", "running"]
    assert rows[0].result is None
    assert rows[0].error is not None
    assert rows[0].error.startswith(f"{driver.NO_RESULT}:")


async def test_a_run_outside_a_batch_never_rereads_itself_to_finish(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The fresh read before finishing looks for a submitted result: only a
    batch row has one to look for, so no other run pays for it."""
    from sqlalchemy.ext.asyncio import AsyncSession

    from oc8.agent.engine import run_agent
    from tests.factories import _make_agent

    router = _Scripted([_says("Done.")])
    monkeypatch.setattr("oc8.agent.engine.get_model_router", lambda: router)
    rereads: list[Any] = []
    real_get = AsyncSession.get

    async def spying_get(self: AsyncSession, entity: Any, ident: Any, **kw: Any) -> Any:
        if entity is m.AgentRun and kw.get("populate_existing"):
            rereads.append(ident)
        return await real_get(self, entity, ident, **kw)

    monkeypatch.setattr(AsyncSession, "get", spying_get)
    agent = await _make_agent(app_session, status="idle")
    async with app_session(agent.tenant_id) as db:
        live = await db.get(m.Agent, agent.id)
        assert live is not None
        run = m.AgentRun(
            tenant_id=agent.tenant_id, agent_id=agent.id, state="running", context={"task": "x"}
        )
        db.add(run)
        await db.flush()
        result = await run_agent(
            db, agent=live, task_text="x", tenant_id=agent.tenant_id, run_id=run.id
        )
    assert result.status == "done"
    assert rereads == []

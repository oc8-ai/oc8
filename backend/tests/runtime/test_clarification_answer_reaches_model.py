"""An answered `ask_user` reaches the model when the parked run resumes.

A run asks, the person answers, the run is re-queued and runs again: the
model of the resumed leg must see the answer -- plain and structured alike."""

from __future__ import annotations

import uuid
from typing import Any

import pytest

from oc8 import models as m
from oc8.config import get_settings
from oc8.connections.acting import resolve_acting_person
from oc8.data_rights.asker import resolve_asker
from oc8.modelrouter import CompletionResult, ToolCall, Usage, chunk_from_result
from oc8.runtime.clarification import resolve_clarification
from oc8.runtime.executor import execute_run
from oc8.runtime.queue import RunMessage
from oc8.runtime.repository import RunRepository
from oc8.runtime.states import RunState
from tests.conftest import AppSessionFactory

pytestmark = pytest.mark.asyncio

_REGION = {
    "id": "r",
    "prompt": "Region?",
    "kind": "single",
    "options": [{"key": "eu", "label": "EU"}, {"key": "us", "label": "US"}],
}


class _AsksThenRecords:
    """Asks once; afterwards records what it is shown and finishes."""

    def __init__(self, ask: dict[str, Any]) -> None:
        self.ask = ask
        self.calls = 0
        self.seen: list[str] = []

    async def complete(self, req: Any) -> CompletionResult:
        self.calls += 1
        if self.calls == 1:
            return CompletionResult(
                text="",
                tool_calls=[ToolCall(id="c1", name="ask_user", arguments=self.ask)],
                usage=Usage(1, 1),
                stop_reason="tool_use",
                provider="ollama",
                model="m",
            )
        self.seen.append(
            "\n".join(
                part if isinstance(part, str) else str(part)
                for msg in req.messages
                for part in ([msg.content] if isinstance(msg.content, str) else msg.content or [])
            )
        )
        return CompletionResult(
            text="done",
            tool_calls=[],
            usage=Usage(1, 1),
            stop_reason="end_turn",
            provider="ollama",
            model="m",
        )

    async def stream(self, req: Any) -> Any:
        yield chunk_from_result(await self.complete(req))


async def _ask_answer_resume(
    app_session: AppSessionFactory,
    monkeypatch: pytest.MonkeyPatch,
    *,
    ask: dict[str, Any],
    answer: str,
    answers: dict[str, list[str]] | None = None,
) -> _AsksThenRecords:
    router = _AsksThenRecords(ask)
    monkeypatch.setattr("oc8.agent.engine.get_model_router", lambda: router)
    monkeypatch.setattr(get_settings(), "agent_isolation", False, raising=False)
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        agent = m.Agent(tenant_id=tenant, department_id=uuid.uuid4(), name="Rep")
        db.add(agent)
        await db.flush()
        run = await RunRepository(db).create(
            tenant_id=tenant, agent_id=agent.id, context={"task": "plan the launch"}
        )
        run_id = run.id
    msg = RunMessage(run_id=str(run_id), tenant_id=str(tenant), entry_id="0-0", redelivered=False)
    await execute_run(msg)
    async with app_session(tenant) as db:
        parked = await db.get(m.AgentRun, run_id)
        assert parked is not None and parked.state == RunState.WAITING_FOR_INPUT.value
        await resolve_clarification(
            db, run=parked, answer=answer, answers=answers, answered_by=None
        )
    await execute_run(msg)
    return router


async def test_a_plain_answer_reaches_the_resumed_model(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    router = await _ask_answer_resume(
        app_session, monkeypatch, ask={"question": "Which order number?"}, answer="SO-4711"
    )
    assert router.seen, "the resumed leg never called the model"
    assert "SO-4711" in router.seen[0]


async def test_a_structured_answer_reaches_the_resumed_model(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    router = await _ask_answer_resume(
        app_session, monkeypatch, ask={"questions": [_REGION]}, answer="", answers={"r": ["eu"]}
    )
    assert router.seen, "the resumed leg never called the model"
    assert "EU" in router.seen[0]


@pytest.mark.parametrize("colleague", [True, False])
async def test_a_colleagues_words_end_the_persons_part_for_the_whole_resumed_leg(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch, colleague: bool
) -> None:
    """Through the real executor: what the resumed run may use is told while its
    model is called, and again once the leg's writes to the context are done."""
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        people = [
            m.OrgMember(tenant_id=tenant, subject=s, subject_uuid=uuid.uuid4(), display_name=s)
            for s in ("anna", "bob")
        ]
        agent = m.Agent(tenant_id=tenant, department_id=uuid.uuid4(), name="Rep")
        db.add_all([*people, agent])
        await db.flush()
        anna, bob = (p.id for p in people)
        context = {"task": "t", "originating_operator": "anna", "on_behalf_of": str(anna)}
        run = await RunRepository(db).create(tenant_id=tenant, agent_id=agent.id, context=context)
        run_id = run.id

    told: list[tuple[uuid.UUID | None, uuid.UUID | None]] = []

    async def tell() -> None:
        async with app_session(tenant) as db:
            row = await db.get_one(m.AgentRun, run_id)
            acting = (await resolve_acting_person(db, row)).member_id
            told.append((acting, (await resolve_asker(db, row)).member_id))

    class _Tells(_AsksThenRecords):
        async def complete(self, req: Any) -> CompletionResult:
            await tell()
            return await super().complete(req)

    router = _Tells({"question": "Which order?"})
    monkeypatch.setattr("oc8.agent.engine.get_model_router", lambda: router)
    monkeypatch.setattr(get_settings(), "agent_isolation", False, raising=False)
    msg = RunMessage(run_id=str(run_id), tenant_id=str(tenant), entry_id="0-0", redelivered=False)
    await execute_run(msg)
    async with app_session(tenant) as db:
        parked = await db.get_one(m.AgentRun, run_id)
        assert parked.state == RunState.WAITING_FOR_INPUT.value
        await resolve_clarification(
            db, run=parked, answer="all", answered_by=bob if colleague else anna
        )
    await execute_run(msg)
    await tell()
    after = (None, None) if colleague else (anna, anna)
    assert router.calls == 2
    assert told == [(anna, anna), after, after]

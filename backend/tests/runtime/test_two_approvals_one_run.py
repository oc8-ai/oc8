"""A run with more than one approval, through the real executor and engine: each
leg is told only what is still to be done. The model here does exactly what the
resume text orders, then its own plan for the leg, so a text that orders an
action again runs (or asks for) that action again."""

from __future__ import annotations

import json
import re
import uuid
from typing import Any

import pytest
from sqlalchemy import delete, func, select

from oc8 import models as m
from oc8.agent.engine import RunResult
from oc8.modelrouter import CompletionResult, ToolCall, Usage, chunk_from_result
from oc8.runtime.adapter import Oc8AgentRuntime
from oc8.runtime.approval_resume import (
    Decisions,
    call_signature,
    resolve_tool_approval,
    resume_told,
    with_actions_run,
)
from oc8.runtime.clarification import resolve_clarification
from oc8.runtime.executor import execute_run
from oc8.runtime.queue import RunMessage
from oc8.runtime.states import RunState
from tests.agent.test_engine_parallel_reads import _fixture, _RecordingServer, _session_factory
from tests.chat.test_message_tree import _commit, _reply, _send
from tests.conftest import AppSessionFactory
from tests.data_rights.rights import NOBODY_ASKED, released_chat

pytestmark = pytest.mark.asyncio

_ORDER = re.compile(r"^APPROVED — carry out exactly this action now: (\S+).*? with (\{.*\})$", re.M)
Call = tuple[str, dict[str, Any]]


class _Obedient:
    """Carries out the orders it is given, then this leg's plan."""

    def __init__(self) -> None:
        self.plan: list[Call] = []
        self.told = ""
        self._todo: list[Call] | None = None
        self._ids = 0

    def leg(self, *plan: Call) -> None:
        self.plan, self._todo = list(plan), None

    async def complete(self, req: Any) -> CompletionResult:
        if self._todo is None:
            self.told = "\n".join(str(msg.content) for msg in req.messages if msg.role == "user")
            orders = [(tool, json.loads(args)) for tool, args in _ORDER.findall(self.told)]
            self._todo = [*orders, *self.plan]
        calls = []
        if self._todo:
            tool, arguments = self._todo.pop(0)
            self._ids += 1
            calls = [ToolCall(id=f"c{self._ids}", name=tool, arguments=arguments)]
        return CompletionResult(
            text="" if calls else "Done.",
            tool_calls=calls,
            usage=Usage(tokens_in=1, tokens_out=1),
            stop_reason="tool_use" if calls else "stop",
            provider="fake",
            model="fake",
        )

    async def stream(self, req: Any) -> Any:
        yield chunk_from_result(await self.complete(req))


class _Desk:
    """A careful team lead with a helper and one connection, in one run."""

    def __init__(self, app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch) -> None:
        self.app_session = app_session
        self.tenant = uuid.uuid4()
        self.model = _Obedient()
        self.server = _RecordingServer(delay_s=0)
        monkeypatch.setattr("oc8.agent.engine.get_model_router", lambda: self.model)
        monkeypatch.setattr(
            "oc8.agent.mcp_client.McpSession", _session_factory(self.server, ["write_a"])
        )

    async def open(self, *, chat: bool = False) -> None:
        async with self.app_session(self.tenant) as db:
            agent, _conn = await _fixture(
                db, self.tenant, tool_scopes={"read": [], "modify": ["write_a"]}
            )
            agent.is_team_lead = True
            agent.guardrails = {"schema_version": 1, "basic": "vorsichtig", "rules": []}
            helper = m.Agent(
                tenant_id=self.tenant,
                department_id=agent.department_id,
                name="Otto",
                status="running",
                narrowing={},
                definition={},
                presentation={},
            )
            db.add(helper)
            await db.flush()
            self.helper_id = helper.id
            if chat:
                session = await released_chat(db, agent, "things")
                person = await db.get_one(m.OrgMember, session.member_id)
                person.subject = "op"  # who `_send` writes as
                await db.flush()
                as_person = {"acting_member": person, "operator_role": "admin"}
                _u, first = await _send(db, session, "one", **as_person)
                await _reply(db, first, "answer one")
                _u, run = await _send(db, session, "two", **as_person)
            else:
                run = m.AgentRun(
                    tenant_id=self.tenant,
                    agent_id=agent.id,
                    state=RunState.QUEUED.value,
                    context={**NOBODY_ASKED, "task": "the whole task"},
                )
                db.add(run)
                await db.flush()
            self.run_id = run.id
            await _commit(db, self.tenant)

    def core(self, text: str) -> Call:
        return "delegate_task", {"agent_id": str(self.helper_id), "task_text": text}

    async def go(self, *plan: Call, runtime: Oc8AgentRuntime | None = None) -> str:
        """One leg; the run's state after it."""
        self.model.leg(*plan)
        await execute_run(
            RunMessage(
                run_id=str(self.run_id),
                tenant_id=str(self.tenant),
                entry_id="0-0",
                redelivered=False,
            ),
            runtime=runtime or Oc8AgentRuntime(),
        )
        async with self.app_session(self.tenant) as db:
            return (await db.get_one(m.AgentRun, self.run_id)).state

    async def decide(self, *decisions: str) -> None:
        """The pending cards, oldest first."""
        async with self.app_session(self.tenant) as db:
            cards = list(
                await db.scalars(
                    select(m.ApprovalRequest)
                    .where(m.ApprovalRequest.status == "pending")
                    .order_by(m.ApprovalRequest.created_at)
                )
            )
            assert len(cards) == len(decisions), [c.payload for c in cards]
            for card, decision in zip(cards, decisions, strict=True):
                card.status = "approved" if decision == "approve" else "rejected"
                await db.flush()
                await resolve_tool_approval(db, approval=card, decision=decision)
            await _commit(db, self.tenant)

    async def done(self) -> list[str]:
        """What was carried out, in the words of each action."""
        async with self.app_session(self.tenant) as db:
            runs = await db.scalars(
                select(m.AgentRun)
                .where(m.AgentRun.agent_id == self.helper_id)
                .order_by(m.AgentRun.created_at)
            )
            started = [str(run.context["task"]) for run in runs]
        return sorted([*started, *(str(args["note"]) for _name, args in self.server.calls)])

    async def cards(self) -> int:
        async with self.app_session(self.tenant) as db:
            return int(await db.scalar(select(func.count()).select_from(m.ApprovalRequest)) or 0)


def _tool(note: str) -> Call:
    return "write_a", {"note": note}


@pytest.fixture
def desk(app_session: AppSessionFactory, redis_url: str, monkeypatch: pytest.MonkeyPatch) -> _Desk:
    return _Desk(app_session, monkeypatch)


PARKED, DONE = RunState.WAITING_FOR_APPROVAL.value, RunState.DONE.value


@pytest.mark.parametrize("chat", [False, True], ids=["task", "chat"])
@pytest.mark.parametrize("kinds", ["core-core", "core-tool", "tool-core", "tool-tool"])
async def test_the_second_approved_action_runs_and_the_first_is_not_repeated(
    desk: _Desk, kinds: str, chat: bool
) -> None:
    await desk.open(chat=chat)
    first, second = (
        desk.core(name) if kind == "core" else _tool(name)
        for kind, name in zip(kinds.split("-"), ("A", "B"), strict=True)
    )
    assert await desk.go(first) == PARKED
    await desk.decide("approve")
    assert await desk.go(second) == PARKED
    assert await desk.done() == ["A"]
    await desk.decide("approve")
    assert await desk.go() == DONE
    assert await desk.done() == ["A", "B"]
    assert await desk.cards() == 2
    assert "ALREADY CARRIED OUT — do NOT repeat this action" in desk.model.told
    assert desk.model.told.count("APPROVED — ") == 1


@pytest.mark.parametrize("kind", ["core", "tool"])
async def test_a_first_action_that_failed_is_named_as_failed(desk: _Desk, kind: str) -> None:
    await desk.open()
    if kind == "core":
        first = desk.core("A")
        async with desk.app_session(desk.tenant) as db:
            (await db.get_one(m.Agent, desk.helper_id)).status = "paused"
            await _commit(db, desk.tenant)
    else:
        first = _tool("A")
        desk.server.failures.add("write_a")
    assert await desk.go(first) == PARKED
    await desk.decide("approve")
    second = _tool("B") if kind == "core" else desk.core("B")
    assert await desk.go(second) == PARKED
    await desk.decide("approve")
    assert await desk.go() == DONE
    assert await desk.done() == (["B"] if kind == "core" else ["A", "B"])
    assert await desk.cards() == 2
    assert "ALREADY TRIED, IT FAILED — do NOT repeat this action" in desk.model.told
    assert "ALREADY CARRIED OUT" not in desk.model.told


async def test_a_rejected_first_action_stays_named_as_rejected(desk: _Desk) -> None:
    await desk.open()
    assert await desk.go(desk.core("A")) == PARKED
    await desk.decide("reject")
    assert await desk.go(desk.core("B")) == PARKED
    await desk.decide("approve")
    assert await desk.go() == DONE
    assert await desk.done() == ["B"]
    assert "REJECTED — do NOT carry out this action" in desk.model.told
    assert "ALREADY" not in desk.model.told


async def test_two_actions_decided_before_the_run_goes_on_both_run(desk: _Desk) -> None:
    await desk.open()
    assert await desk.go(desk.core("A")) == PARKED
    async with desk.app_session(desk.tenant) as db:
        # A runtime that holds several calls of one step raises one card each.
        card = (await db.scalars(select(m.ApprovalRequest))).one()
        tool, arguments = desk.core("B")
        db.add(
            m.ApprovalRequest(
                tenant_id=desk.tenant,
                agent_id=card.agent_id,
                task_id=card.task_id,
                action_type="tool_send",
                status="pending",
                payload={**card.payload, "tool": tool, "arguments": arguments},
            )
        )
        await _commit(db, desk.tenant)
    await desk.decide("approve", "approve")
    assert await desk.go() == DONE
    assert await desk.done() == ["A", "B"]
    assert desk.model.told.count("APPROVED — ") == 2
    assert "ALREADY" not in desk.model.told


@pytest.mark.parametrize("chat", [False, True], ids=["task", "chat"])
async def test_an_answer_after_a_used_approval_brings_back_the_task(
    desk: _Desk, chat: bool
) -> None:
    await desk.open(chat=chat)
    assert await desk.go(desk.core("A")) == PARKED
    await desk.decide("approve")
    asked = await desk.go(("ask_user", {"question": "Which order?"}))
    assert asked == RunState.WAITING_FOR_INPUT.value
    async with desk.app_session(desk.tenant) as db:
        run = await db.get_one(m.AgentRun, desk.run_id)
        await resolve_clarification(db, run=run, answer="SO-4711", answered_by=None)
        await _commit(db, desk.tenant)
    assert await desk.go() == DONE
    assert await desk.done() == ["A"]
    assert "SO-4711" in desk.model.told
    assert ("two" if chat else "the whole task") in desk.model.told
    assert "Resuming after a decision" not in desk.model.told
    assert "ALREADY CARRIED OUT — do NOT repeat this action" in desk.model.told


async def test_a_run_parked_before_uses_were_recorded_goes_on(desk: _Desk) -> None:
    """Parked by 0.91.3 on its second action: that release did not record that the
    first approval was used, so it covers one more call. The run ends all the same."""
    await desk.open()
    assert await desk.go(desk.core("A")) == PARKED
    await desk.decide("approve")
    assert await desk.go(desk.core("B")) == PARKED
    async with desk.app_session(desk.tenant) as db:
        run = await db.get_one(m.AgentRun, desk.run_id)
        run.context = {k: v for k, v in run.context.items() if k != "consumed_tool_approvals"}
        await db.execute(delete(m.ToolInvocation))
        await _commit(db, desk.tenant)
    await desk.decide("approve")
    assert await desk.go() == DONE
    assert await desk.done() == ["A", "A", "B"]
    assert await desk.cards() == 2


class _Other(Oc8AgentRuntime):
    """A runtime outside this process, recording the text it is given."""

    text = ""

    async def execute(self, db: Any, **kw: Any) -> RunResult:  # type: ignore[override]
        _Other.text = kw["task_text"]
        run = await db.get_one(m.AgentRun, kw["run_id"])
        return RunResult(run.task_id, kw["agent"].id, "done", "ok")


@pytest.mark.parametrize("chat", [False, True], ids=["task", "chat"])
async def test_a_runtime_outside_this_process_gets_the_same_text(
    desk: _Desk, monkeypatch: pytest.MonkeyPatch, chat: bool
) -> None:
    await desk.open(chat=chat)
    assert await desk.go(desk.core("A")) == PARKED
    await desk.decide("approve")
    assert await desk.go(desk.core("B")) == PARKED
    await desk.decide("approve")
    monkeypatch.setattr("oc8.runtime.executor.runs_in_process", lambda _runtime: False)
    await desk.go(runtime=_Other())
    assert [json.loads(a)["task_text"] for _t, a in _ORDER.findall(_Other.text)] == ["B"]
    assert "ALREADY CARRIED OUT — do NOT repeat this action" in _Other.text


# ------------------------------------------------ the text itself


def _context(*used: dict[str, Any], calls: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    entries = [
        {
            "sig": call_signature("send", {"to": to}),
            "tool": "send",
            "arguments": {"to": to},
            "decision": "approve",
            "approval_id": to,
        }
        for to in ("a", "b")
    ]
    return {
        "resolved_tool_approvals": entries,
        "consumed_tool_approvals": list(used),
        "toolCalls": calls or [],
    }


async def test_a_use_without_a_record_of_its_call_claims_no_success() -> None:
    told = resume_told(Decisions(_context({"sig": "s", "key": "a"})))
    assert told is not None
    assert (
        'ALREADY RUN, whether it worked is not known — do NOT repeat this action: send with {"to": '
        '"a"}'
    ) in told
    assert 'APPROVED — carry out exactly this action now: send with {"to": "b"}' in told


async def test_an_action_approved_anew_is_only_an_order() -> None:
    context = _context({"sig": "s", "key": "a"})
    again = {**context["resolved_tool_approvals"][0], "approval_id": "a2"}
    context["resolved_tool_approvals"].append(again)
    told = resume_told(Decisions(context))
    assert told is not None and "ALREADY" not in told
    assert told.count("APPROVED — ") == 2


async def test_nothing_left_to_tell_is_the_task_with_what_was_run() -> None:
    decisions = Decisions(_context({"sig": "s", "key": "a"}, {"sig": "s", "key": "b"}))
    assert resume_told(decisions) is None
    text = with_actions_run("the task", decisions)
    assert text.startswith("the task\n\n") and text.count("ALREADY RUN") == 2
    assert with_actions_run("the task", Decisions({})) == "the task"

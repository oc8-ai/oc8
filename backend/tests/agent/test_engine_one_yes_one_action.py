"""One yes, one action, for the tools oc8 itself carries out: a person's
approval of a held core or edition tool covers one run of it in the in-process
engine, as it does for a connection's tool. Every case is held by the engine
and decided by `resolve_tool_approval`, then the run goes on."""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

import pytest
from sqlalchemy import func, select
from tests.agent.test_engine_parallel_reads import _ScriptedStream, _turn
from tests.api.test_internal_agent import _plain_agent_run
from tests.conftest import AppSessionFactory
from tests.edition.test_edition_tools_gates import _granted, _tool

from oc8 import models as m
from oc8.agent.control_tools import ControlOutcome
from oc8.agent.engine import RunResult, run_agent
from oc8.edition.tools import EditionTool, EditionToolContext, use_edition_tools
from oc8.memory.router import resolve_memory_write_approval
from oc8.modelrouter import ToolCall
from oc8.runtime.approval_resume import Decisions, resolve_tool_approval

pytestmark = pytest.mark.asyncio

#: A basic setting that lets no write run on its own.
CAREFUL = {"schema_version": 1, "basic": "vorsichtig", "rules": []}


@dataclass
class _Held:
    """A run, the call it is held for and how often that call was carried out."""

    db: Any
    tenant: uuid.UUID
    agent: m.Agent
    run: m.AgentRun
    tool: str
    arguments: dict[str, Any]
    done: Callable[[], Awaitable[int]]
    monkeypatch: pytest.MonkeyPatch

    def call(self, call_id: str, **changed: Any) -> ToolCall:
        return ToolCall(id=call_id, name=self.tool, arguments={**self.arguments, **changed})

    async def leg(self, *steps: list[ToolCall], breaks: bool = False) -> RunResult:
        """One leg of the run; `breaks`: the model is gone after `steps`."""
        script = _ScriptedStream([*(_turn("", *calls) for calls in steps), _turn("Done.")])

        def stream(*args: Any, **kw: Any) -> Any:
            if breaks and len(script.script) == 1:
                raise ConnectionError("the worker is gone")
            return script(*args, **kw)

        self.monkeypatch.setattr("oc8.agent.engine.stream_completion_with_fallback", stream)
        result = await run_agent(
            self.db,
            agent=self.agent,
            # Another text each leg: the prompt cache would answer for the model.
            task_text=f"go {uuid.uuid4()}",
            tenant_id=self.tenant,
            mcp_conn=None,
            run_id=self.run.id,
            pre_decided=Decisions(self.run.context),
        )
        await self.db.flush()
        await self.db.refresh(self.run)
        return result

    async def cards(self) -> list[m.ApprovalRequest]:
        rows = await self.db.scalars(
            select(m.ApprovalRequest).where(m.ApprovalRequest.tenant_id == self.tenant)
        )
        return list(rows)

    async def hold_and_approve(self) -> None:
        held = await self.leg([self.call("c0")])
        assert held.status == "waiting_for_approval", held
        assert await self.done() == 0
        (card,) = await self.cards()
        assert card.action_type == "tool_send"
        self.run.state = "waiting_for_approval"
        card.status = "approved"
        await self.db.flush()
        assert await resolve_tool_approval(self.db, approval=card, decision="approve") is not None
        self.run.state = "running"
        await self.db.flush()
        await self.db.refresh(self.run)

    def used(self) -> int:
        return len(self.run.context.get("consumed_tool_approvals") or [])


async def _careful_run(db: Any, tenant: uuid.UUID) -> tuple[m.Agent, m.AgentRun]:
    agent, _task, run = await _plain_agent_run(db, tenant)
    agent.is_team_lead = True
    agent.guardrails = CAREFUL
    await db.flush()
    return agent, run


async def _delegation(db: Any, tenant: uuid.UUID, monkeypatch: pytest.MonkeyPatch) -> _Held:
    agent, run = await _careful_run(db, tenant)
    helper = m.Agent(
        tenant_id=tenant,
        department_id=agent.department_id,
        name="Otto",
        status="running",
        narrowing={},
        definition={},
        presentation={},
    )
    db.add(helper)
    await db.flush()
    helper_id = helper.id

    async def done() -> int:
        started = select(func.count()).select_from(m.AgentRun)
        return int(await db.scalar(started.where(m.AgentRun.agent_id == helper_id)) or 0)

    arguments = {"agent_id": str(helper_id), "task_text": "Send ACME the offer"}
    return _Held(db, tenant, agent, run, "delegate_task", arguments, done, monkeypatch)


async def _file(db: Any, tenant: uuid.UUID, monkeypatch: pytest.MonkeyPatch) -> _Held:
    async def stored(*_args: Any, **_kw: Any) -> None:
        return None

    monkeypatch.setattr("oc8.storage.s3.put_object", stored)
    agent, run = await _careful_run(db, tenant)

    async def done() -> int:
        files = select(func.count()).select_from(m.FileAttachment)
        return int(await db.scalar(files.where(m.FileAttachment.tenant_id == tenant)) or 0)

    arguments = {"filename": "offer.txt", "content": "100 EUR"}
    return _Held(db, tenant, agent, run, "write_output_file", arguments, done, monkeypatch)


_MAKERS = {"delegate_task": _delegation, "write_output_file": _file}


@pytest.fixture(params=sorted(_MAKERS))
def make(request: pytest.FixtureRequest) -> Any:
    return _MAKERS[request.param]


async def _asked_again(held: _Held, result: RunResult) -> None:
    assert await held.done() == 1
    assert result.status == "waiting_for_approval", result
    assert held.used() == 1
    assert [c.status for c in await held.cards()].count("pending") == 1


@pytest.mark.parametrize("when", ["one_step", "one_leg", "two_legs"])
async def test_a_second_identical_call_asks_again(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch, make: Any, when: str
) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        held = await make(db, tenant, monkeypatch)
        await held.hold_and_approve()
        first, second = held.call("c1"), held.call("c2")
        if when == "one_step":
            result = await held.leg([first, second])
        elif when == "one_leg":
            result = await held.leg([first], [second])
        else:
            assert (await held.leg([first])).status == "done"
            assert await held.done() == 1
            result = await held.leg([second])
        await _asked_again(held, result)


async def test_other_arguments_ask_and_leave_the_yes_alone(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        held = await _delegation(db, tenant, monkeypatch)
        await held.hold_and_approve()
        result = await held.leg([held.call("c1", task_text="Send ACME two offers")])
        assert result.status == "waiting_for_approval"
        assert (await held.done(), held.used()) == (0, 0)


async def test_a_leg_that_is_rolled_back_keeps_the_yes(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch, make: Any
) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        held = await make(db, tenant, monkeypatch)
        await held.hold_and_approve()
        leg = await db.begin_nested()
        with pytest.raises(ConnectionError):
            await held.leg([held.call("c1")], breaks=True)
        assert await held.done() == 1
        await leg.rollback()
        await db.refresh(held.run)
        await db.refresh(held.agent)
        assert (await held.done(), held.used()) == (0, 0)
        assert (await held.leg([held.call("c2")])).status == "done"
        assert (await held.done(), held.used()) == (1, 1)


async def test_a_call_a_hook_refuses_keeps_the_yes_for_the_next(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    from oc8.agent import engine
    from oc8.capas.claude_hooks.runner import DispatchResult

    real = engine.dispatch_claude_event
    refused: list[str] = []

    async def once(tenant_id: uuid.UUID, event: str, *args: Any, **kw: Any) -> Any:
        if event == "PreToolUse" and not refused:
            refused.append(event)
            return DispatchResult(blocked=True, reason="not now")
        return await real(tenant_id, event, *args, **kw)

    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        held = await _delegation(db, tenant, monkeypatch)
        await held.hold_and_approve()
        monkeypatch.setattr(engine, "dispatch_claude_event", once)
        result = await held.leg([held.call("c1")], [held.call("c2")])
        assert refused
        assert result.status == "done", result
        assert (await held.done(), held.used()) == (1, 1)


async def test_a_simulated_call_spends_nothing(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        held = await _delegation(db, tenant, monkeypatch)
        await held.hold_and_approve()
        held.run.source = "rehearsal"
        rehearsal = {"suite_run_id": str(uuid.uuid4()), "case_id": str(uuid.uuid4())}
        held.run.context = {**held.run.context, "rehearsal": rehearsal}
        await db.flush()
        result = await held.leg([held.call("c1")])
        assert result.status == "done", result
        assert (await held.done(), held.used()) == (0, 0)


async def test_a_yes_another_request_used_meanwhile_runs_nothing(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        held = await _delegation(db, tenant, monkeypatch)
        await held.hold_and_approve()

        async def lost(*_args: Any, **_kw: Any) -> None:
            return None

        monkeypatch.setattr("oc8.agent.engine.claim_approval", lost)
        result = await held.leg([held.call("c1")])
        assert await held.done() == 0
        assert result.tool_calls[-1]["state"] == "denied"
        assert "used by another request" in result.tool_calls[-1]["reason"]


async def test_a_call_that_fails_says_that_the_yes_is_used_up(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """It ran, so the approval is spent; the record and the model say so
    together with the reason, and an identical call asks again."""
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        held = await _delegation(db, tenant, monkeypatch)
        await held.hold_and_approve()
        helper = await db.get(m.Agent, uuid.UUID(held.arguments["agent_id"]))
        helper.status = "paused"
        await db.flush()
        result = await held.leg([held.call("c1")], [held.call("c2")])
        assert (await held.done(), held.used()) == (0, 1)
        assert result.status == "waiting_for_approval"
        failed = next(c for c in result.tool_calls if c["id"] == "c1")
        assert failed["state"] == "failed"
        assert "the approval given for it is used up" in failed["result"]
        assert "Check first whether it took effect" in failed["result"]
        assert "is paused" in failed["result"]


async def test_a_call_that_needed_no_yes_fails_as_before(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        held = await _delegation(db, tenant, monkeypatch)
        held.agent.guardrails = {**CAREFUL, "basic": "ausgewogen"}
        helper = await db.get(m.Agent, uuid.UUID(held.arguments["agent_id"]))
        helper.status = "paused"
        await db.flush()
        result = await held.leg([held.call("c1")])
        assert "is paused" in result.tool_calls[-1]["result"]
        assert "approval" not in result.tool_calls[-1]["result"]


async def _page(db: Any, tenant: uuid.UUID, monkeypatch: pytest.MonkeyPatch) -> _Held:
    """`fetch_url` on a host that is asked for and never answers."""
    from oc8.knowledge.connectors.base import ConnectorError

    tried: list[str] = []

    async def down(url: str, **_kw: Any) -> tuple[str, str]:
        tried.append(url)
        raise ConnectorError("HTTP 503")

    monkeypatch.setattr("oc8.knowledge.connectors.fetcher.safe_fetch", down)
    agent, run = await _careful_run(db, tenant)

    async def done() -> int:
        return len(tried)

    arguments = {"url": "https://example.com/a"}
    return _Held(db, tenant, agent, run, "fetch_url", arguments, done, monkeypatch)


@pytest.mark.parametrize("make_one", [_file, _page], ids=["file", "page"])
async def test_two_sessions_at_once_share_one_yes(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch, make_one: Any
) -> None:
    """Two workers on one stored run, each with its own copy of the approval:
    one carries the call out, the other asks."""
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        held = await make_one(db, tenant, monkeypatch)
        await held.hold_and_approve()
        agent_id, run_id = held.agent.id, held.run.id
        await db.commit()

    read = asyncio.Barrier(2)

    def stream(*args: Any, **kw: Any) -> Any:
        messages = kw.get("messages") or next(a for a in args if isinstance(a, list))
        called = any(message.role == "tool" for message in messages)
        turn = _turn("Done.") if called else _turn("", held.call(f"c{uuid.uuid4().hex}"))
        return _ScriptedStream([turn])(*args, **kw)

    monkeypatch.setattr("oc8.agent.engine.stream_completion_with_fallback", stream)

    async def worker() -> str:
        async with app_session(tenant) as db:
            run = await db.get_one(m.AgentRun, run_id)
            agent = await db.get_one(m.Agent, agent_id)
            decided = Decisions(run.context)
            await read.wait()
            result = await run_agent(
                db,
                agent=agent,
                task_text=f"go {uuid.uuid4()}",
                tenant_id=tenant,
                mcp_conn=None,
                run_id=run_id,
                pre_decided=decided,
            )
            return result.status

    ended = await asyncio.wait_for(asyncio.gather(worker(), worker()), 60)
    assert sorted(ended) == ["done", "waiting_for_approval"]
    async with app_session(tenant) as db:
        run = await db.get_one(m.AgentRun, run_id)
        assert len(run.context["consumed_tool_approvals"]) == 1
        if make_one is _file:
            files = select(func.count()).select_from(m.FileAttachment)
            assert await db.scalar(files.where(m.FileAttachment.tenant_id == tenant)) == 1
        else:
            assert await held.done() == 1


@pytest.mark.parametrize("fails", [False, True])
async def test_an_edition_tool_runs_once_on_one_yes(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch, fails: bool
) -> None:
    ran: list[str] = []

    async def publish(ctx: EditionToolContext) -> ControlOutcome:
        ran.append(str(ctx.arguments["title"]))
        if fails:
            raise RuntimeError("no such page")
        return ControlOutcome(output="Published.")

    async def done() -> int:
        return len(ran)

    edition = EditionTool(
        tool=_tool("publish_page"), execute=publish, capability="enterprise.canvas", writes=True
    )
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        agent, run = await _careful_run(db, tenant)
        arguments = {"title": "Prices"}
        held = _Held(db, tenant, agent, run, "publish_page", arguments, done, monkeypatch)
        with use_edition_tools([edition], _granted):
            await held.hold_and_approve()
            result = await held.leg([held.call("c1"), held.call("c2")])
        await _asked_again(held, result)
        first = next(c for c in result.tool_calls if c["id"] == "c1")
        assert ("the approval given for it is used up" in first["result"]) is fails


async def test_a_held_note_is_written_once_by_its_own_card(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        agent, run = await _careful_run(db, tenant)

        async def done() -> int:
            notes = select(func.count()).select_from(m.MemoryRecord)
            return int(await db.scalar(notes.where(m.MemoryRecord.tenant_id == tenant)) or 0)

        arguments = {"tier": "agent", "content": "ACME pays late"}
        held = _Held(db, tenant, agent, run, "memory_write", arguments, done, monkeypatch)
        assert (await held.leg([held.call("c1")])).status == "waiting_for_approval"
        (card,) = await held.cards()
        assert card.action_type == "memory_write"
        note = await resolve_memory_write_approval(db, approval_request=card, decision="approve")
        assert note.status == "approved"
        assert (await done(), held.used()) == (1, 0)


async def test_a_question_parks_the_run_and_leaves_an_open_yes_alone(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        held = await _delegation(db, tenant, monkeypatch)
        await held.hold_and_approve()
        ask = ToolCall(id="q1", name="ask_user", arguments={"question": "Which offer?"})
        assert (await held.leg([ask])).status == "waiting_for_input"
        assert (await held.done(), held.used()) == (0, 0)
        assert (await held.leg([held.call("c1")])).status == "done"
        assert (await held.done(), held.used()) == (1, 1)

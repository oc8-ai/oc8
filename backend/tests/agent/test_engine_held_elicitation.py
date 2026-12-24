"""In-process engine: an answered elicitation is decided again before it runs.

A connection call that asked the operator a question is held on the run and
re-run with the answer on the next leg. That re-run is a NEW call -- the answer
is merged into its arguments -- so the PEP and the B gate decide it as they
would any call, and one they would hold for a human is parked for an approval
of the merged call.
"""

from __future__ import annotations

import uuid
from typing import Any

import pytest
from sqlalchemy import select
from tests.agent.test_engine_parallel_reads import _fixture, _ScriptedStream, _turn
from tests.conftest import AppSessionFactory
from tests.data_rights.rights import NOBODY_ASKED

from oc8 import models as m
from oc8.agent.elicitation import ElicitationNeeded
from oc8.agent.engine import run_agent
from oc8.agent.harness.calls import call_sig
from oc8.modelrouter import NeutralTool, ToolCall
from oc8.runtime.approval_resume import Decisions

pytestmark = pytest.mark.asyncio

HELD = {"model": "sale.order"}
#: The tenant of the latest `_resume`, to read its audit trail back.
_LAST: dict[str, uuid.UUID] = {}
FOCUS = {"entity_field": "model", "id_fields": ["id"], "labels": {"sale.order": "Order"}}


class _Server:
    """One fake tool server per connection command; records what ran where."""

    ran: list[tuple[str, str, dict[str, Any]]] = []
    tools_by_command: dict[str, list[str]] = {}
    asks: set[str] = set()

    def __init__(self, command: str = "", *a: Any, **kw: Any) -> None:
        self._command = command
        self.tools = [
            NeutralTool(name=n, description=n, parameters={"type": "object", "properties": {}})
            for n in type(self).tools_by_command.get(command, ["write_a"])
        ]

    async def __aenter__(self) -> _Server:
        return self

    async def __aexit__(self, *exc: Any) -> bool:
        return False

    async def call(self, name: str, arguments: dict[str, Any]) -> str:
        if name in type(self).asks:
            raise ElicitationNeeded("Which customer?")
        type(self).ran.append((self._command, name, dict(arguments)))
        return "done"


def _reset(monkeypatch: pytest.MonkeyPatch, script: list[Any]) -> None:
    _Server.ran = []
    _Server.tools_by_command = {}
    _Server.asks = set()
    monkeypatch.setattr("oc8.agent.mcp_client.McpSession", _Server)
    monkeypatch.setattr("oc8.agent.engine.stream_completion_with_fallback", _ScriptedStream(script))


async def _resume(
    app_session: AppSessionFactory,
    monkeypatch: pytest.MonkeyPatch,
    *,
    answer: str,
    mode: str | None = None,
    autonomy: str = "default",
    approval_actions: list[str] | None = None,
    approved_original: bool = False,
    focused: bool = False,
    proof: bool = False,
    limits: list[dict[str, Any]] | None = None,
) -> tuple[Any, list[Any], dict[str, Any]]:
    _reset(monkeypatch, [_turn("Done.")])
    tenant = uuid.uuid4()
    _LAST["tenant"] = tenant
    async with app_session(tenant) as db:
        agent, conn = await _fixture(
            db,
            tenant,
            tool_scopes={"read": [], "modify": ["write_a"]},
            approval_actions=approval_actions,
            parallel_tool_calls=False,
            agent_definition={"autonomy": autonomy},
        )
        if limits is not None:
            dept = await db.get(m.Department, agent.department_id)
            assert dept is not None
            tools = dict(dept.frame["tools"])
            tools["things"] = {**tools["things"], "limits": limits}
            dept.frame = {**dept.frame, "tools": tools}
            await db.flush()
        held = {**HELD, "id": 115} if focused else HELD
        if focused:
            # A single-record identity, so read-before-write applies.
            conn.config = {**conn.config, "focus_spec": FOCUS}
            await db.flush()
        context: dict[str, Any] = {
            "pending_elicitation": {
                "connection": "things",
                "tool": "write_a",
                "arguments": held,
                "question": "Which customer?",
            },
            "clarifications": [{"question": "Which customer?", "answer": answer}],
        }
        if mode is not None:
            context["chat_mode"] = mode
        if proof:
            context["resolved_tool_approvals"] = [
                {
                    "sig": call_sig(ToolCall(id="x", name="write_a", arguments=held)),
                    "tool": "write_a",
                    "arguments": held,
                    "decision": "approve",
                    "read_before_write_ok": True,
                    "gate_connection": "things",
                }
            ]
        run = m.AgentRun(
            tenant_id=tenant,
            agent_id=agent.id,
            state="running",
            context={**NOBODY_ASKED, **context},
        )
        db.add(run)
        await db.flush()
        pre = (
            Decisions.of({call_sig(ToolCall(id="x", name="write_a", arguments=held)): "approve"})
            if approved_original
            else None
        )
        result = await run_agent(
            db,
            agent=agent,
            task_text="go",
            tenant_id=tenant,
            mcp_conn=conn,
            run_id=run.id,
            pre_decided=pre,
        )
        approvals = (
            (
                await db.execute(
                    select(m.ApprovalRequest).where(m.ApprovalRequest.tenant_id == tenant)
                )
            )
            .scalars()
            .all()
        )
        await db.flush()
        await db.refresh(run)
        return result, list(approvals), dict(run.context)


async def test_plan_does_not_run_an_answered_write(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    result, approvals, ctx = await _resume(app_session, monkeypatch, answer="ACME", mode="plan")
    assert _Server.ran == []
    assert approvals == []
    assert "pending_elicitation" not in ctx
    assert result.status == "done"


async def test_a_frame_that_holds_the_write_parks_the_merged_call(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    result, approvals, ctx = await _resume(
        app_session, monkeypatch, answer="ACME", approval_actions=["modify"]
    )
    merged = {**HELD, "elicitation_answer": "ACME"}
    assert _Server.ran == []
    assert result.status == "waiting_for_approval"
    assert [a.payload["arguments"] for a in approvals] == [merged]
    assert ctx["pending_elicitation"]["arguments"] == merged


async def test_an_approval_of_the_original_call_does_not_cover_the_answered_one(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    result, approvals, _ctx = await _resume(
        app_session, monkeypatch, answer="ACME", autonomy="conservative", approved_original=True
    )
    assert _Server.ran == []
    assert result.status == "waiting_for_approval"
    assert [a.payload["arguments"] for a in approvals] == [{**HELD, "elicitation_answer": "ACME"}]


async def test_an_approval_stands_when_the_answer_leaves_the_call_unchanged(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    result, approvals, ctx = await _resume(
        app_session,
        monkeypatch,
        answer='{"model": "sale.order"}',
        autonomy="conservative",
        approved_original=True,
    )
    assert _Server.ran == [("x", "write_a", HELD)]
    assert approvals == []
    assert "pending_elicitation" not in ctx
    assert result.status == "done"


async def test_a_question_from_a_second_connection_is_held_under_that_connection(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The held call names the connection it ran on -- not the run's first one
    -- so the answer goes back to the system that asked."""
    _reset(
        monkeypatch,
        [_turn("", ToolCall(id="c1", name="write_b", arguments={"model": "x"}))],
    )
    _Server.tools_by_command = {"x": ["write_a"], "y": ["write_b"]}
    _Server.asks = {"write_b"}
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        agent, conn = await _fixture(
            db, tenant, tool_scopes={"read": [], "modify": ["write_a"]}, parallel_tool_calls=False
        )
        dept = await db.get(m.Department, agent.department_id)
        assert dept is not None
        dept.frame = {
            "tools": {
                **dept.frame["tools"],
                "other": {"enabled": True, "read": True, "modify": True},
            }
        }
        other = m.McpConnection(
            tenant_id=tenant,
            department_id=agent.department_id,
            name="other",
            transport="stdio",
            server_url="stdio://other",
            connected=True,
            config={"command": "y", "args": []},
            scopes={"read": [], "modify": ["write_b"]},
        )
        db.add(other)
        run = m.AgentRun(
            tenant_id=tenant, agent_id=agent.id, state="running", context=dict(NOBODY_ASKED)
        )
        db.add(run)
        await db.flush()
        result = await run_agent(
            db,
            agent=agent,
            task_text="go",
            tenant_id=tenant,
            mcp_conns=[conn, other],
            run_id=run.id,
        )
        await db.flush()
        await db.refresh(run)
        assert result.status == "waiting_for_input", result
        assert run.context["pending_elicitation"]["connection"] == "other"


# ------------------------------------------------- end to end, across three legs


async def test_a_held_call_keeps_its_skills_guardrail_and_runs_once_after_approval(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Leg 1: a skill with a value guardrail (> 100) is active; the write asks
    a question. Leg 2 starts with no active skills -- the answer lifts the
    value to 500, and the guardrail stored with the call still parks it for an
    approval of the merged call. Leg 3: approved, exactly that call runs, once.
    Leg 4: the model repeats it; the approval still matches, and the earlier
    result is replayed rather than written again."""
    from tests.agents.test_skill_invocation import (
        SKILL_DEF,
        _setup,
        call_skill,
        call_tool,
        install,
        stop,
    )

    class _AskingToolset:
        def __init__(self) -> None:
            self.tools = [
                NeutralTool(
                    name="fs_write",
                    description="write a file",
                    parameters={"type": "object", "properties": {}},
                )
            ]
            self.ran: list[dict[str, Any]] = []
            self.asked = False

        async def call(self, name: str, arguments: dict[str, Any]) -> str:
            if not self.asked:
                self.asked = True
                raise ElicitationNeeded("How much?")
            self.ran.append(dict(arguments))
            return "written"

    install(
        monkeypatch,
        [
            call_skill(),
            call_tool("fs_write", value_eur=50),
            stop(),
            # Leg 4: the model repeats the approved merged call verbatim.
            call_tool("fs_write", value_eur=500),
            stop(),
        ],
    )
    toolset = _AskingToolset()
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        agent, _skill, version = await _setup(db, tenant)
        version.definition = {
            **SKILL_DEF,
            "guardrails": [
                {
                    "type": "value_threshold",
                    "action": "send_action",
                    "metric": "value_eur",
                    "gt": 100,
                    "then": "require_approval",
                }
            ],
        }
        dept = await db.get(m.Department, agent.department_id)
        assert dept is not None
        dept.frame = {
            **dept.frame,
            "tools": {
                **dept.frame["tools"],
                "coding": {"enabled": True, "read": True, "modify": True, "approval_eur": None},
            },
        }
        run = m.AgentRun(
            tenant_id=tenant, agent_id=agent.id, state="running", context=dict(NOBODY_ASKED)
        )
        db.add(run)
        await db.flush()

        first = await run_agent(
            db, agent=agent, task_text="go", tenant_id=tenant, toolset=toolset, run_id=run.id
        )
        assert first.status == "waiting_for_input", first
        await db.flush()
        await db.refresh(run)
        # As the executor records it: later legs resume the same task.
        run.task_id = first.task_id
        run.context = {
            **run.context,
            "clarifications": [{"question": "How much?", "answer": '{"value_eur": 500}'}],
        }
        await db.flush()

        second = await run_agent(
            db, agent=agent, task_text="go", tenant_id=tenant, toolset=toolset, run_id=run.id
        )
        assert second.status == "waiting_for_approval", second
        assert toolset.ran == []
        held_for = select(m.ApprovalRequest).where(m.ApprovalRequest.tenant_id == tenant)
        approvals = (await db.execute(held_for)).scalars().all()
        assert [a.payload["arguments"] for a in approvals] == [{"value_eur": 500}]

        merged = call_sig(ToolCall(id="x", name="fs_write", arguments={"value_eur": 500}))
        third = await run_agent(
            db,
            agent=agent,
            task_text="go",
            tenant_id=tenant,
            toolset=toolset,
            run_id=run.id,
            pre_decided=Decisions.of({merged: "approve"}),
        )
        assert third.status == "done", third
        assert toolset.ran == [{"value_eur": 500}]
        await db.flush()
        await db.refresh(run)
        assert "pending_elicitation" not in run.context

        # The approval holds for the whole run, so only replay-safety stops an
        # identical later call from writing a second time.
        fourth = await run_agent(
            db,
            agent=agent,
            task_text="go",
            tenant_id=tenant,
            toolset=toolset,
            run_id=run.id,
            pre_decided=Decisions.of({merged: "approve"}),
        )
        assert fourth.status == "done", fourth
        assert toolset.ran == [{"value_eur": 500}], "replayed, not executed again"
        assert "replay" in fourth.tool_calls[-1]["result"]


async def test_a_proven_approval_waives_read_before_write_on_the_held_rerun(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The held re-run starts with a fresh ledger. An approval raised after the
    B gate had passed the call carries the proof: the call runs, and the use is
    recorded durably so the approval cannot be spent again in a later leg."""
    result, _approvals, ctx = await _resume(
        app_session,
        monkeypatch,
        answer='{"model": "sale.order", "id": 115}',
        autonomy="conservative",
        approved_original=True,
        focused=True,
        proof=True,
    )
    assert _Server.ran == [("x", "write_a", {**HELD, "id": 115})]
    assert result.status == "done"
    # Used up by the run it covered (claimed before it ran), so a later leg
    # cannot spend it again.
    assert [c["sig"] for c in ctx["consumed_tool_approvals"]] == [
        call_sig(ToolCall(id="x", name="write_a", arguments={**HELD, "id": 115}))
    ]


async def test_an_unproven_approval_does_not_waive_read_before_write_on_the_held_rerun(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    _result, _approvals, ctx = await _resume(
        app_session,
        monkeypatch,
        answer='{"model": "sale.order", "id": 115}',
        autonomy="conservative",
        approved_original=True,
        focused=True,
        proof=False,
    )
    assert _Server.ran == []
    assert "waived_read_before_write" not in ctx
    assert not ctx.get("consumed_tool_approvals")


async def test_an_answered_call_over_the_usage_limit_is_refused(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The held re-run is a new call: it is counted, and refused when full."""
    result, approvals, ctx = await _resume(
        app_session,
        monkeypatch,
        answer="ACME",
        autonomy="autonomous",
        limits=[{"tools": ["write_a"], "max": 0}],
    )
    assert _Server.ran == []
    assert approvals == []
    assert "pending_elicitation" not in ctx
    assert "Daily limit of 0 reached for write_a" in str(result.tool_calls)


async def _tool_results(app_session: AppSessionFactory, tenant: uuid.UUID) -> list[Any]:
    async with app_session(tenant) as db:
        return list(
            (
                await db.execute(
                    select(m.AuditEvent).where(
                        m.AuditEvent.tenant_id == tenant,
                        m.AuditEvent.action == "tool.result:write_a",
                    )
                )
            )
            .scalars()
            .all()
        )


async def test_a_held_rerun_refused_by_the_usage_limit_is_not_audited_as_run(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The usage limit refused the held re-run before it went out: no
    `tool.result` event, and the timeline says denied, not failed."""
    result, _approvals, _ctx = await _resume(
        app_session,
        monkeypatch,
        answer="ACME",
        autonomy="autonomous",
        limits=[{"tools": ["write_a"], "max": 0}],
    )
    assert _Server.ran == []
    (entry,) = [c for c in result.tool_calls if c["tool"] == "write_a"]
    assert entry["state"] == "denied"
    assert await _tool_results(app_session, _LAST["tenant"]) == []


async def test_a_held_rerun_whose_approval_was_used_elsewhere_is_not_audited_as_run(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A racing request claimed the approval first: the held re-run does not
    run, so it is neither audited as a result nor shown as dispatched."""

    async def lost(*a: Any, **kw: Any) -> None:
        return None

    monkeypatch.setattr("oc8.agent.engine.claim_approval", lost)
    result, _approvals, _ctx = await _resume(
        app_session,
        monkeypatch,
        answer='{"model": "sale.order"}',
        autonomy="conservative",
        approved_original=True,
    )
    assert _Server.ran == []
    (entry,) = [c for c in result.tool_calls if c["tool"] == "write_a"]
    assert entry["state"] == "denied"
    assert await _tool_results(app_session, _LAST["tenant"]) == []

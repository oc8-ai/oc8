"""resolve_tool_approval records the operator's verdict on the run and re-queues
it; the resume instruction + pre-decided map steer/execute exactly the decided
calls."""

from __future__ import annotations

import datetime as dt
import re
import uuid
from typing import Any

import pytest

from oc8 import models as m
from oc8.agent.engine import RunResult
from oc8.agent.harness.caps import ModelCaps
from oc8.agent.preamble import build_run_preamble
from oc8.chat.digest import build_work_digest
from oc8.chat.replay import chat_replay_of
from oc8.copilot.direct_access import direct_access_resume_note
from oc8.data_rights.touched import COLLEAGUES, entries_of
from oc8.runtime.adapter import Oc8AgentRuntime
from oc8.runtime.approval_resume import (
    call_signature,
    pre_decided_map,
    rejection_text,
    resolve_tool_approval,
    resume_instruction,
)
from oc8.runtime.executor import execute_run
from oc8.runtime.queue import RunMessage
from oc8.runtime.repository import RunRepository
from oc8.runtime.run_context import merge_context
from oc8.runtime.states import RunState
from tests.agents.test_preamble import _fixed_retrieval
from tests.chat.test_message_tree import _commit, _reply, _send, _session
from tests.conftest import AppSessionFactory

_NONCE = re.compile(r"\b[0-9a-f]{16}\b")

pytestmark = pytest.mark.asyncio


async def _suspended_run(session: AppSessionFactory, tenant: uuid.UUID):
    async with session(tenant) as db:
        dept = m.Department(tenant_id=tenant, name="D", frame={})
        db.add(dept)
        await db.flush()
        agent = m.Agent(
            tenant_id=tenant,
            department_id=dept.id,
            name="A",
            status="waiting_for_approval",
            narrowing={},
            definition={},
        )
        db.add(agent)
        await db.flush()
        task = m.Task(
            tenant_id=tenant, department_id=dept.id, title="t", state="waiting_for_approval"
        )
        db.add(task)
        await db.flush()
        run = m.AgentRun(
            tenant_id=tenant,
            agent_id=agent.id,
            task_id=task.id,
            state=RunState.WAITING_FOR_APPROVAL.value,
            context={"task": "original"},
        )
        db.add(run)
        await db.flush()
        return run.id, task.id


async def test_approve_records_verdict_and_requeues(app_session: AppSessionFactory) -> None:
    tenant = uuid.uuid4()
    run_id, task_id = await _suspended_run(app_session, tenant)
    args = {"model": "sale.order", "values": {"x": 1}}
    async with app_session(tenant) as db:
        ar = m.ApprovalRequest(
            tenant_id=tenant,
            agent_id=uuid.uuid4(),
            task_id=task_id,
            action_type="tool_send",
            status="approved",
            payload={"tool": "create_record", "arguments": args},
        )
        db.add(ar)
        await db.flush()
        run = await resolve_tool_approval(db, approval=ar, decision="approve")
        assert run is not None and run.id == run_id
        assert run.state == RunState.QUEUED.value
        entries = run.context["resolved_tool_approvals"]
        assert entries[0]["decision"] == "approve"
        assert entries[0]["sig"] == call_signature("create_record", args)


@pytest.mark.parametrize(
    ("card", "stored"),
    [
        ({"connection_id": "c-1"}, {"connection_id": "c-1"}),
        ({"connection_id": None}, {"connection_id": None}),
        ({}, {}),
    ],
    ids=["a-connection", "a-core-tool", "unknown"],
)
async def test_a_decision_keeps_the_connection_of_its_card(
    app_session: AppSessionFactory, card: dict[str, Any], stored: dict[str, Any]
) -> None:
    """Both entries of an edited call: the one refused and the one approved."""
    tenant = uuid.uuid4()
    run_id, task_id = await _suspended_run(app_session, tenant)
    async with app_session(tenant) as db:
        ar = m.ApprovalRequest(
            tenant_id=tenant,
            agent_id=uuid.uuid4(),
            task_id=task_id,
            action_type="tool_send",
            status="approved",
            payload={"tool": "mail_send", "arguments": {"body": "a"}, **card},
        )
        db.add(ar)
        await db.flush()
        await resolve_tool_approval(
            db, approval=ar, decision="approve", edited_arguments={"body": "b"}
        )
        run = await db.get_one(m.AgentRun, run_id)
        entries = run.context["resolved_tool_approvals"]
    assert [e["decision"] for e in entries] == ["reject", "approve"]
    for entry in entries:
        assert {k: v for k, v in entry.items() if k == "connection_id"} == stored


@pytest.mark.parametrize("edited", [None, {"body": "b"}])
async def test_who_edited_a_call_is_marked_as_of_a_colleague(
    app_session: AppSessionFactory, edited: dict[str, Any] | None
) -> None:
    """The model is told their name (`rejection_text`); of a plain yes, nobody's."""
    tenant = uuid.uuid4()
    run_id, task_id = await _suspended_run(app_session, tenant)
    async with app_session(tenant) as db:
        card = await _card(db, tenant, task_id, {"body": "a"}, uuid.uuid4())
        await resolve_tool_approval(db, approval=card, decision="approve", edited_arguments=edited)
        run = await db.get_one(m.AgentRun, run_id)
        assert (COLLEAGUES in entries_of(run.context)) is (edited is not None)


async def test_no_resume_when_run_not_waiting(app_session: AppSessionFactory) -> None:
    tenant = uuid.uuid4()
    _run_id, task_id = await _suspended_run(app_session, tenant)
    async with app_session(tenant) as db:
        run = (
            await db.execute(m.AgentRun.__table__.select().where(m.AgentRun.task_id == task_id))
        ).first()
        # Flip the run out of waiting so resume must decline.
        r = await db.get(m.AgentRun, run.id)
        r.state = RunState.DONE.value
        await db.flush()
        ar = m.ApprovalRequest(
            tenant_id=tenant,
            agent_id=uuid.uuid4(),
            task_id=task_id,
            action_type="tool_send",
            status="approved",
            payload={"tool": "create_record", "arguments": {}},
        )
        db.add(ar)
        await db.flush()
        assert await resolve_tool_approval(db, approval=ar, decision="approve") is None


async def _second_turn(
    session: AppSessionFactory, tenant: uuid.UUID
) -> tuple[uuid.UUID, uuid.UUID, uuid.UUID]:
    """A chat's two turns on ONE task: turn 1 finished, turn 2 parked on a
    held write. Returns (turn 1 run, turn 2 run, task)."""
    turn2_id, task_id = await _suspended_run(session, tenant)
    async with session(tenant) as db:
        turn2 = await db.get(m.AgentRun, turn2_id)
        assert turn2 is not None
        turn1 = m.AgentRun(
            tenant_id=tenant,
            agent_id=turn2.agent_id,
            task_id=task_id,
            state=RunState.DONE.value,
            context={"task": "turn 1"},
            created_at=turn2.created_at - dt.timedelta(minutes=1),
        )
        db.add(turn1)
        await db.flush()
        return turn1.id, turn2_id, task_id


@pytest.mark.parametrize("decision", ["approve", "reject"])
async def test_a_second_turn_approval_resumes_the_run_that_raised_it(
    app_session: AppSessionFactory, decision: str
) -> None:
    """E2E F6: both turns of an agent chat share one task, so a lookup by task
    matched two runs (500 MultipleResultsFound) and the run parked forever."""
    tenant = uuid.uuid4()
    _turn1, turn2, task_id = await _second_turn(app_session, tenant)
    async with app_session(tenant) as db:
        ar = m.ApprovalRequest(
            tenant_id=tenant,
            agent_id=uuid.uuid4(),
            task_id=task_id,
            action_type="tool_send",
            status="pending",
            payload={"tool": "mail_send", "arguments": {"to": "x"}, "run_id": str(turn2)},
        )
        db.add(ar)
        await db.flush()
        run = await resolve_tool_approval(db, approval=ar, decision=decision)
        assert run is not None and run.id == turn2
        assert run.state == RunState.QUEUED.value
        assert run.context["resolved_tool_approvals"][0]["decision"] == decision


async def test_an_approval_without_run_id_resumes_the_task_run_that_raised_it(
    app_session: AppSessionFactory,
) -> None:
    """A card raised before its raiser named the run (still pending across the
    upgrade): the run that raised it is the task's latest run started before
    it, never "any run of the task"."""
    tenant = uuid.uuid4()
    _turn1, turn2, task_id = await _second_turn(app_session, tenant)
    async with app_session(tenant) as db:
        ar = m.ApprovalRequest(
            tenant_id=tenant,
            agent_id=uuid.uuid4(),
            task_id=task_id,
            action_type="tool_send",
            status="pending",
            payload={"tool": "mail_send", "arguments": {}},
        )
        db.add(ar)
        await db.flush()
        run = await resolve_tool_approval(db, approval=ar, decision="approve")
        assert run is not None and run.id == turn2


def test_resume_instruction_lists_approved_and_rejected() -> None:
    entries = [
        {"sig": "a", "tool": "create_record", "arguments": {"v": 1}, "decision": "approve"},
        {"sig": "b", "tool": "update_record", "arguments": {"v": 2}, "decision": "reject"},
    ]
    text = resume_instruction(entries)
    assert "APPROVED" in text and "create_record" in text
    assert "REJECTED" in text and "update_record" in text
    assert pre_decided_map(entries) == {"a": "approve", "b": "reject"}


async def test_resume_instruction_is_english_and_carries_the_reason() -> None:
    entries = [
        {"sig": "a", "tool": "create_record", "arguments": {"v": 1}, "decision": "approve"},
        {
            "sig": "b",
            "tool": "update_record",
            "arguments": {"v": 2},
            "decision": "reject",
            "reason": "wrong customer",
            "decided_by_name": "Ada Admin",
        },
        {"sig": "c", "tool": "delete_record", "arguments": {"v": 3}, "decision": "reject"},
    ]
    assert resume_instruction(entries) == "\n".join(
        [
            "Resuming after a decision. A person decided one or more actions. Do NOT "
            "repeat earlier steps (no new searches, no new notes).",
            'APPROVED — carry out exactly this action now: create_record with {"v": 1}',
            'REJECTED — do NOT carry out this action: update_record with {"v": 2} — rejected '
            "by Ada Admin: wrong customer. Adjust your approach instead of retrying the same "
            "call.",
            'REJECTED — do NOT carry out this action: delete_record with {"v": 3}',
            "Then sum up in 1-2 sentences and call no further tools.",
        ]
    )
    assert rejection_text(entries[2]) == "operator rejected this action"
    # A reason without a name the model may be told.
    assert rejection_text({**entries[1], "decided_by_name": ""}) == (
        "rejected by a reviewer: wrong customer. "
        "Adjust your approach instead of retrying the same call."
    )


async def _decider(db: Any, tenant: uuid.UUID, name: str) -> m.OrgMember:
    member = m.OrgMember(
        tenant_id=tenant, subject=f"s-{uuid.uuid4()}", subject_uuid=uuid.uuid4(), display_name=name
    )
    db.add(member)
    await db.flush()
    return member


@pytest.mark.parametrize(
    ("display_name", "told"), [("Ada Admin", "Ada Admin"), ("ada@example.com", "")]
)
async def test_reason_is_capped_at_500_chars_on_one_line(
    app_session: AppSessionFactory, display_name: str, told: str
) -> None:
    tenant = uuid.uuid4()
    _run_id, task_id = await _suspended_run(app_session, tenant)
    async with app_session(tenant) as db:
        decider = await _decider(db, tenant, display_name)
        ar = m.ApprovalRequest(
            tenant_id=tenant,
            agent_id=uuid.uuid4(),
            task_id=task_id,
            action_type="tool_send",
            status="rejected",
            payload={"tool": "update_record", "arguments": {}},
            reason="wrong\ncustomer\t" + "x" * 600,
            decided_by=decider.id,
        )
        db.add(ar)
        await db.flush()
        run = await resolve_tool_approval(db, approval=ar, decision="reject")
        assert run is not None
        (entry,) = run.context["resolved_tool_approvals"]
    assert entry["reason"].startswith("wrong customer xxx")
    assert len(entry["reason"]) == 500 and "\n" not in entry["reason"]
    # Never an email address: the model is told a neutral word instead.
    assert entry["decided_by_name"] == told
    assert rejection_text(entry).startswith(f"rejected by {told or 'a reviewer'}: wrong customer")


async def test_an_approval_without_reason_or_decider_records_empty_strings(
    app_session: AppSessionFactory,
) -> None:
    tenant = uuid.uuid4()
    _run_id, task_id = await _suspended_run(app_session, tenant)
    async with app_session(tenant) as db:
        ar = m.ApprovalRequest(
            tenant_id=tenant,
            agent_id=uuid.uuid4(),
            task_id=task_id,
            action_type="tool_send",
            status="rejected",
            payload={"tool": "update_record", "arguments": {}},
        )
        db.add(ar)
        await db.flush()
        run = await resolve_tool_approval(db, approval=ar, decision="reject")
        assert run is not None
        (entry,) = run.context["resolved_tool_approvals"]
    assert (entry["reason"], entry["decided_by_name"]) == ("", "")
    assert rejection_text(entry) == "operator rejected this action"


class _InProcess(Oc8AgentRuntime):
    """The in-process engine's door, recording what the executor hands it."""

    def __init__(self, task_id: uuid.UUID | None) -> None:
        self.task_id = task_id
        self.seen: dict[str, Any] = {}

    async def execute(self, db: Any, **kw: Any) -> RunResult:  # type: ignore[override]
        self.seen = kw
        return RunResult(
            task_id=self.task_id or uuid.uuid4(),
            agent_id=kw["agent"].id,
            status="done",
            output="ok",
        )


#: What the run did before it parked: a read, then the held write.
_CALLS = [
    {"tool": "search_records", "arguments": {"q": "ACME"}, "state": "done", "result": "3 rows"},
    {"tool": "update_record", "arguments": {"id": 7}, "state": "awaiting_approval"},
]


async def _parked_chat_leg(
    app_session: AppSessionFactory, tenant: uuid.UUID, *, woken_by: str
) -> tuple[uuid.UUID, uuid.UUID | None, str]:
    """A chat's second turn, parked on a held write after a read, then woken
    by `woken_by`; returns the run, its task and what the leg must be told."""
    async with app_session(tenant) as db:
        session = await _session(db, tenant)
        _u1, run1 = await _send(db, session, "one")
        await _reply(db, run1, "answer one")
        _u2, run = await _send(db, session, "two")
        run.state = RunState.WAITING_FOR_APPROVAL.value
        await merge_context(db, run, {"toolCalls": _CALLS})
        if woken_by == "approval":
            ada = await _decider(db, tenant, "Ada Admin")
            ar = m.ApprovalRequest(
                tenant_id=tenant,
                agent_id=session.agent_id,
                task_id=run.task_id,
                action_type="tool_send",
                status="rejected",
                payload={"tool": "update_record", "arguments": {"id": 7}, "run_id": str(run.id)},
                reason="wrong customer",
                decided_by=ada.id,
            )
            db.add(ar)
            await db.flush()
            assert await resolve_tool_approval(db, approval=ar, decision="reject") is not None
            told = resume_instruction(run.context["resolved_tool_approvals"])
            assert "rejected by Ada Admin: wrong customer." in told
        else:
            access = {"tool_key": "things", "label": "Things", "decision": "approve"}
            await merge_context(db, run, {"resolved_direct_access": access})
            await RunRepository(db).transition(run, RunState.QUEUED)
            told = direct_access_resume_note(access)
        run_id, task_id = run.id, session.task_id
        await _commit(db, tenant)
    return run_id, task_id, told


async def _resumed_preamble(
    app_session: AppSessionFactory, tenant: uuid.UUID, run_id: uuid.UUID, seen: dict[str, Any]
) -> list[Any]:
    """The preamble the in-process engine builds from what it was handed."""
    async with app_session(tenant) as db:
        run = await db.get(m.AgentRun, run_id)
        assert run is not None
        agent = await db.get(m.Agent, run.agent_id)
        assert agent is not None
        pre = await build_run_preamble(
            db,
            agent=agent,
            tenant_id=tenant,
            task_text=seen["task_text"],
            frame={},
            model_locality="cloud",
            caps=ModelCaps(),
            max_steps=40,
            run_id=run.id,
            replay=chat_replay_of(run.context),
            resume=seen["resume"],
        )
    return pre.messages


@pytest.mark.parametrize("woken_by", ["approval", "direct_access"])
async def test_a_resumed_chat_leg_keeps_the_conversation(
    app_session: AppSessionFactory,
    redis_url: str,
    monkeypatch: pytest.MonkeyPatch,
    woken_by: str,
) -> None:
    """The leg after a decision still has the conversation and the person's
    new turn; what the run did before the pause and the decision follow
    them, after the cached prefix."""
    _fixed_retrieval(monkeypatch, [])
    tenant = uuid.uuid4()
    run_id, task_id, told = await _parked_chat_leg(app_session, tenant, woken_by=woken_by)
    runtime = _InProcess(task_id)
    await execute_run(
        RunMessage(run_id=str(run_id), tenant_id=str(tenant), entry_id="0-0", redelivered=False),
        runtime=runtime,
    )
    assert runtime.seen["task_text"] == "User: two", "the turn is kept, not replaced"
    messages = await _resumed_preamble(app_session, tenant, run_id, runtime.seen)

    turns = [msg for msg in messages if msg.role != "system"]
    assert [msg.role for msg in turns] == ["user", "assistant", "user", "assistant", "user"]
    assert turns[0].content == "one"
    assert str(turns[1].content).startswith("answer one")
    assert re.search(r"\ntwo\n</person_message[^\n]*>$", str(turns[2].content))
    # The digest's fence takes a fresh nonce each time it is built.
    assert _NONCE.sub("N", str(turns[3].content)) == _NONCE.sub(
        "N", build_work_digest(_CALLS, run_id=run_id, restricted=False) or ""
    )
    assert turns[4].content == told
    marked = [i for i, msg in enumerate(messages) if msg.cache_breakpoint]
    assert marked[-1] == len(messages) - 4, "the replayed turns stay the last marked prefix"


async def test_a_resumed_chat_leg_without_tool_calls_says_so(
    app_session: AppSessionFactory, redis_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    _fixed_retrieval(monkeypatch, [])
    tenant = uuid.uuid4()
    run_id, task_id, _told = await _parked_chat_leg(app_session, tenant, woken_by="direct_access")
    async with app_session(tenant) as db:
        run = await db.get(m.AgentRun, run_id)
        assert run is not None
        await merge_context(db, run, {"toolCalls": []})
        await _commit(db, tenant)
    runtime = _InProcess(task_id)
    await execute_run(
        RunMessage(run_id=str(run_id), tenant_id=str(tenant), entry_id="0-0", redelivered=False),
        runtime=runtime,
    )
    assert runtime.seen["resume"].own_work_digest is None
    messages = await _resumed_preamble(app_session, tenant, run_id, runtime.seen)
    assert messages[-2].role == "assistant"
    assert messages[-2].content == "[no tool calls yet]"


async def test_a_failing_digest_never_fails_the_resumed_leg(
    app_session: AppSessionFactory, redis_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    def _boom(*_a: Any, **_kw: Any) -> Any:
        raise RuntimeError("digest unreadable")

    monkeypatch.setattr("oc8.runtime.executor.build_work_digest", _boom)
    tenant = uuid.uuid4()
    run_id, task_id, told = await _parked_chat_leg(app_session, tenant, woken_by="approval")
    runtime = _InProcess(task_id)
    await execute_run(
        RunMessage(run_id=str(run_id), tenant_id=str(tenant), entry_id="0-0", redelivered=False),
        runtime=runtime,
    )
    resume = runtime.seen["resume"]
    assert (resume.own_work_digest, resume.instruction) == (None, told)


async def test_a_non_chat_resume_keeps_todays_shape(
    app_session: AppSessionFactory, redis_url: str
) -> None:
    """A trigger run has no conversation to keep: the resume instruction is
    still its whole task, now in English, and no resume is handed on."""
    tenant = uuid.uuid4()
    run_id, task_id = await _suspended_run(app_session, tenant)
    async with app_session(tenant) as db:
        ar = m.ApprovalRequest(
            tenant_id=tenant,
            agent_id=uuid.uuid4(),
            task_id=task_id,
            action_type="tool_send",
            status="approved",
            payload={"tool": "create_record", "arguments": {"v": 1}},
        )
        db.add(ar)
        await db.flush()
        run = await resolve_tool_approval(db, approval=ar, decision="approve")
        assert run is not None
        entries = run.context["resolved_tool_approvals"]
        await _commit(db, tenant)
    runtime = _InProcess(task_id)
    await execute_run(
        RunMessage(run_id=str(run_id), tenant_id=str(tenant), entry_id="0-0", redelivered=False),
        runtime=runtime,
    )
    assert runtime.seen["task_text"] == resume_instruction(entries)
    assert runtime.seen["task_text"].startswith("Resuming after a decision.")
    assert "resume" not in runtime.seen


def test_checked_edit_allows_only_a_messages_text() -> None:
    from oc8.runtime.approval_resume import InvalidEdit, checked_edit

    held = {"to": ["a@b.de"], "subject": "Hi", "body": "Hallo"}
    assert checked_edit(held, None) is None
    assert checked_edit(held, dict(held)) is None, "unchanged is no edit"
    assert checked_edit(held, {**held, "body": "Servus"}) == {**held, "body": "Servus"}
    for bad in ({**held, "to": ["x@y.de"]}, {"body": "x"}, {**held, "cc": []}):
        with pytest.raises(InvalidEdit):
            checked_edit(held, bad)


def test_resume_instruction_names_the_edited_call_not_the_held_one() -> None:
    held = {"to": ["a@b.de"], "body": "Hallo"}
    edited = {"to": ["a@b.de"], "body": "Servus"}
    text = resume_instruction(
        [
            {"tool": "mail_reply", "arguments": held, "decision": "reject", "edited_to": edited},
            {"tool": "mail_reply", "arguments": edited, "decision": "approve"},
        ]
    )
    assert "REPLACED" in text and '"Hallo"' in text
    assert (
        "APPROVED — carry out exactly this action now: "
        'mail_reply with {"to": ["a@b.de"], "body": "Servus"}'
    ) in text


async def _card(
    db: Any, tenant: uuid.UUID, task_id: uuid.UUID, arguments: dict[str, Any], on: uuid.UUID
) -> m.ApprovalRequest:
    """`send_note`, held on the connection `on`."""
    card = m.ApprovalRequest(
        tenant_id=tenant,
        agent_id=uuid.uuid4(),
        task_id=task_id,
        action_type="tool_send",
        status="approved",
        payload={"tool": "send_note", "arguments": arguments, "connection_id": str(on)},
    )
    db.add(card)
    await db.flush()
    return card


@pytest.mark.parametrize("on", [0, 1])
@pytest.mark.parametrize("decision", ["approve", "reject", "edit"])
async def test_the_resumed_leg_is_told_which_of_two_systems(
    app_session: AppSessionFactory, decision: str, on: int
) -> None:
    """The bare tool name would send the call to whichever system the model
    picks (it only knows `north__send_note` and `south__send_note`)."""
    tenant = uuid.uuid4()
    run_id, task_id = await _suspended_run(app_session, tenant)
    names = ["north", "south"]
    routes = {f"{name}__send_note": [name, "send_note"] for name in names}
    async with app_session(tenant) as db:
        rows = [
            m.McpConnection(tenant_id=tenant, name=name, server_url="", connected=True)
            for name in names
        ]
        db.add_all(rows)
        await db.flush()
        run = await db.get_one(m.AgentRun, run_id)
        await merge_context(db, run, {"tool_routes": {**routes, "only_south": ["south", "only"]}})
        approval = await _card(db, tenant, task_id, {"body": "Hi"}, rows[on].id)
        await resolve_tool_approval(
            db,
            approval=approval,
            decision="reject" if decision == "reject" else "approve",
            edited_arguments={"body": "Hello"} if decision == "edit" else None,
        )
        entries = run.context["resolved_tool_approvals"]
        told = resume_instruction(entries)
        assert told.count(f'send_note on the system "{names[on]}" with') == len(entries)
        assert f'"{names[1 - on]}"' not in told
        if decision == "edit":
            assert f'send_note on the system "{names[on]}" with' in rejection_text(entries[0])


async def test_a_tool_only_one_system_offers_is_named_alone(app_session: AppSessionFactory) -> None:
    tenant = uuid.uuid4()
    run_id, task_id = await _suspended_run(app_session, tenant)
    async with app_session(tenant) as db:
        conn = m.McpConnection(tenant_id=tenant, name="north", server_url="", connected=True)
        db.add(conn)
        await db.flush()
        run = await db.get_one(m.AgentRun, run_id)
        routes = {"send_note": ["north", "send_note"], "read_note": ["south", "read_note"]}
        await merge_context(db, run, {"tool_routes": routes})
        approval = await _card(db, tenant, task_id, {}, conn.id)
        await resolve_tool_approval(db, approval=approval, decision="approve")
        told = resume_instruction(run.context["resolved_tool_approvals"])
    assert "send_note with {}" in told

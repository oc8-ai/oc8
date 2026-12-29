"""A person's yes to one held change carries that one call, also when the access it was held
under has ended by itself since: nothing else runs on it, and everything but the end is asked
anew. An access they took back carries nothing."""

from __future__ import annotations

import datetime as dt
import uuid
from typing import Any

import pytest
from sqlalchemy import delete, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from tests.agent.test_engine_direct_access import (
    _ORDER,
    _copilot,
    _focused,
    _held,
    _patch,
    _run,
)
from tests.agent.test_engine_parallel_reads import _RecordingServer, _turn
from tests.conftest import AppSessionFactory
from tests.copilot.direct_access_helpers import (
    READ_ONLY,
    READ_WRITE,
    DirectOffice,
    chat_run,
    direct_office,
    grant,
)
from tests.copilot.test_direct_access_department_stage import _approver, _human

from oc8 import models as m
from oc8.agent.engine import run_agent
from oc8.approvals import EffectRefused, decide_approval
from oc8.connections.direct_access import active_grants, revoke_grant
from oc8.modelrouter import ToolCall
from oc8.runtime.approval_resume import Decisions, HeldCall, claim_approval, live_decisions

pytestmark = pytest.mark.asyncio


def _update(call_id: str, **changed: Any) -> ToolCall:
    return ToolCall(id=call_id, name="update_record", arguments={**_ORDER, **changed})


def _script(*second_leg: Any) -> list[Any]:
    return [
        _turn("", ToolCall(id="c1", name="get_record", arguments=dict(_ORDER))),
        _turn("", _update("c2")),
        *second_leg,
        *[_turn("done") for _ in range(8)],
    ]


async def _parked(
    db: AsyncSession, tenant: uuid.UUID, *, policy: dict[str, Any] | None = None
) -> tuple[DirectOffice, m.Agent, m.AgentRun, m.DirectAccessGrant, m.ApprovalRequest]:
    """The main conversation, with a read record and its change waiting for the person."""
    office = await direct_office(db, tenant, policy=policy)
    await _focused(db, office)
    await db.execute(
        update(m.ChatSession).where(m.ChatSession.id == office.session_id).values(main=True)
    )
    row = await grant(db, office)
    agent = await _copilot(db, office)
    run = await chat_run(db, office)
    leg = await _run(db, office, agent, run)
    assert leg.status == "waiting_for_approval"
    run.state = "waiting_for_approval"
    await db.flush()
    return office, agent, run, row, await _held(db)


async def _end(db: AsyncSession, row: m.DirectAccessGrant) -> None:
    row.expires_at = dt.datetime.now(dt.UTC) - dt.timedelta(minutes=1)
    await db.flush()


async def _yes(db: AsyncSession, office: DirectOffice, card: m.ApprovalRequest) -> Any:
    anna = await _human(db, office.tenant, office.subject, "member")
    return await decide_approval(db, card, decision="approve", tenant_id=office.tenant, actor=anna)


async def _resume(db: AsyncSession, office: DirectOffice, agent: m.Agent, run: m.AgentRun) -> Any:
    await db.refresh(run)
    decided = await live_decisions(
        db, context=run.context, tenant_id=office.tenant, task_id=run.task_id
    )
    return await run_agent(
        db,
        agent=agent,
        task_text="resume",
        tenant_id=office.tenant,
        run_id=run.id,
        pre_decided=decided,
    )


async def _cards(db: AsyncSession) -> int:
    return int(
        await db.scalar(
            select(func.count())
            .select_from(m.ApprovalRequest)
            .where(m.ApprovalRequest.action_type == "tool_send")
        )
        or 0
    )


def _made(recorder: _RecordingServer) -> list[str]:
    return [name for name, _s, _e in recorder.windows]


@pytest.mark.parametrize("ends", ["before the yes", "after the yes"])
async def test_the_approved_change_is_made_after_the_access_ended(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch, ends: str
) -> None:
    recorder = _RecordingServer(delay_s=0)
    _patch(monkeypatch, recorder, _script(_turn("", _update("c3"))))
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        office, agent, run, row, card = await _parked(db, tenant)
        if ends == "before the yes":
            await _end(db, row)
        assert (await _yes(db, office, card)).resumed_run_id == run.id
        if ends == "after the yes":
            await _end(db, row)
        result = await _resume(db, office, agent, run)
        await db.refresh(run)
        assert len(run.context["consumed_tool_approvals"]) == 1
        # It renews nothing.
        assert await active_grants(db, session_id=office.session_id) == []
        assert await _cards(db) == 1
    assert _made(recorder) == ["get_record", "update_record"]
    assert result.status == "done"


async def test_no_other_call_runs_on_that_yes(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """In the same turn after it: the same change again, another one, a read, and a read of a
    resource. None is made, and none raises a card."""
    recorder = _RecordingServer(delay_s=0)
    _patch(
        monkeypatch,
        recorder,
        _script(
            _turn(
                "",
                ToolCall(id="r0", name="search_records", arguments={"q": "x"}),
                _update("c3"),
                _update("c4"),
                _update("c5", id=116),
                ToolCall(id="r1", name="get_record", arguments=dict(_ORDER)),
                ToolCall(
                    id="r2",
                    name="read_resource",
                    arguments={"connection": "things", "uri": "things://all"},
                ),
            )
        ),
    )
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        office, agent, run, row, card = await _parked(db, tenant)
        await _end(db, row)
        await _yes(db, office, card)
        result = await _resume(db, office, agent, run)
        assert await _cards(db) == 1
    assert _made(recorder) == ["get_record", "update_record"]
    told = {str(e["id"]): str(e["result"]) for e in result.tool_calls}
    assert "no direct access" not in told["c3"]
    for other in ("r0", "c4", "c5", "r1", "r2"):
        assert "no direct access to 'things'" in told[other]


async def test_a_changed_call_is_not_the_approved_one(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    recorder = _RecordingServer(delay_s=0)
    _patch(monkeypatch, recorder, _script(_turn("", _update("c3", note="more"))))
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        office, agent, run, row, card = await _parked(db, tenant)
        await _end(db, row)
        await _yes(db, office, card)
        await _resume(db, office, agent, run)
        assert await _cards(db) == 1
    assert _made(recorder) == ["get_record"]


@pytest.mark.parametrize("gone", ["seat", "policy", "system", "member"])
async def test_everything_but_the_end_is_asked_anew(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch, gone: str
) -> None:
    recorder = _RecordingServer(delay_s=0)
    _patch(monkeypatch, recorder, _script(_turn("", _update("c3"))))
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        office, agent, run, row, card = await _parked(db, tenant)
        await _end(db, row)
        await _yes(db, office, card)
        if gone == "seat":
            await db.execute(
                delete(m.OrgMemberDepartment).where(
                    m.OrgMemberDepartment.member_id == office.member_id
                )
            )
        elif gone == "policy":
            dept = await db.get(m.Department, office.department_id)
            assert dept is not None
            dept.frame = {"tools": {"things": dict(READ_ONLY)}}
        elif gone == "system":
            conn = await db.get(m.McpConnection, office.connection_id)
            assert conn is not None
            conn.connected = False
        else:
            member = await db.get(m.OrgMember, office.member_id)
            assert member is not None
            member.deleted_at = dt.datetime.now(dt.UTC)
        await db.flush()
        await _resume(db, office, agent, run)
        assert await _cards(db) == 1
    assert _made(recorder) == ["get_record"]


async def test_an_access_taken_back_refuses_the_yes(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    recorder = _RecordingServer(delay_s=0)
    _patch(monkeypatch, recorder, _script())
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        office, _, _, row, card = await _parked(db, tenant)
        await revoke_grant(db, grant=row, member_id=office.member_id)
        with pytest.raises(EffectRefused, match="direct_access_revoked"):
            await _yes(db, office, card)
        await db.refresh(card)
        assert card.status == "pending"
        # "No" stays possible.
        anna = await _human(db, tenant, office.subject, "member")
        done = await decide_approval(db, card, decision="reject", tenant_id=tenant, actor=anna)
        assert done.approval.status == "rejected"


@pytest.mark.parametrize("also_ended", [False, True])
async def test_an_access_taken_back_after_the_yes_stops_the_call(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch, also_ended: bool
) -> None:
    recorder = _RecordingServer(delay_s=0)
    _patch(monkeypatch, recorder, _script(_turn("", _update("c3"))))
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        office, agent, run, row, card = await _parked(db, tenant)
        await _yes(db, office, card)
        await revoke_grant(db, grant=row, member_id=office.member_id)
        if also_ended:
            await _end(db, row)
        await _resume(db, office, agent, run)
    assert _made(recorder) == ["get_record"]


async def test_the_departments_yes_carries_it_too(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A department's policy holds the change as well: its answer may come a day later."""
    recorder = _RecordingServer(delay_s=0)
    _patch(monkeypatch, recorder, _script(_turn("", _update("c3"), _update("c4"))))
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        office, agent, run, row, card = await _parked(
            db, tenant, policy={**READ_WRITE, "approval_actions": ["modify"]}
        )
        await _yes(db, office, card)
        stage = (
            await db.execute(
                select(m.ApprovalRequest).where(
                    m.ApprovalRequest.action_type == "tool_send",
                    m.ApprovalRequest.id != card.id,
                )
            )
        ).scalar_one()
        await _end(db, row)
        hos = await _approver(db, office)
        await decide_approval(db, stage, decision="approve", tenant_id=tenant, actor=hos)
        await _resume(db, office, agent, run)
        assert await _cards(db) == 2
    assert _made(recorder) == ["get_record", "update_record"]


async def test_the_departments_yes_is_refused_once_the_person_took_it_back(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    recorder = _RecordingServer(delay_s=0)
    _patch(monkeypatch, recorder, _script())
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        office, _, _, row, card = await _parked(
            db, tenant, policy={**READ_WRITE, "approval_actions": ["modify"]}
        )
        await _yes(db, office, card)
        await revoke_grant(db, grant=row, member_id=office.member_id)
        stage = (
            await db.execute(
                select(m.ApprovalRequest).where(
                    m.ApprovalRequest.action_type == "tool_send",
                    m.ApprovalRequest.id != card.id,
                )
            )
        ).scalar_one()
        hos = await _approver(db, office)
        with pytest.raises(EffectRefused, match="direct_access_revoked"):
            await decide_approval(db, stage, decision="approve", tenant_id=tenant, actor=hos)


async def test_the_answered_call_a_person_approved_is_made_too(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The system asked something first: the call with the answer in it is what they approved."""
    recorder = _RecordingServer(delay_s=0)
    _patch(monkeypatch, recorder, [_turn("done") for _ in range(6)])
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        office = await direct_office(db, tenant)
        row = await grant(db, office)
        agent = await _copilot(db, office)
        pending = {
            "connection": "things",
            "tool": "update_record",
            "arguments": {"id": 7},
            "question": "Which customer?",
        }
        answered = [{"question": "Which customer?", "answer": "ACME"}]
        run = await chat_run(
            db, office, extra={"pending_elicitation": pending, "clarifications": answered}
        )
        assert (await _run(db, office, agent, run)).status == "waiting_for_approval"
        run.state = "waiting_for_approval"
        await _end(db, row)
        await _yes(db, office, await _held(db))
        await _resume(db, office, agent, run)
        await _resume(db, office, agent, run)
        assert await _cards(db) == 1
    assert _made(recorder) == ["update_record"]


READS_HELD: dict[str, Any] = {**READ_WRITE, "approval_actions": ["read"]}


def _search(call_id: str, q: str = "XYZ") -> ToolCall:
    return ToolCall(id=call_id, name="search_records", arguments={"q": q})


def _answered(tool: str) -> dict[str, Any]:
    """The system asked something about a call, and the person answered."""
    return {
        "pending_elicitation": {
            "connection": "things",
            "tool": tool,
            "arguments": {"q": "XYZ"},
            "question": "Which customer?",
        },
        "clarifications": [{"question": "Which customer?", "answer": "ACME"}],
    }


async def _both_say_yes(db: AsyncSession, office: DirectOffice, card: m.ApprovalRequest) -> None:
    await _yes(db, office, card)
    stage = (
        await db.execute(
            select(m.ApprovalRequest).where(
                m.ApprovalRequest.action_type == "tool_send",
                m.ApprovalRequest.id != card.id,
            )
        )
    ).scalar_one()
    hos = await _approver(db, office)
    await decide_approval(db, stage, decision="approve", tenant_id=office.tenant, actor=hos)


@pytest.mark.parametrize("answered", [False, True])
async def test_a_read_that_needs_no_approval_any_more_still_uses_its_yes_up(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch, answered: bool
) -> None:
    """A department's policy held the read and asks no more when it runs. Nothing but the yes
    lets it through after the end, so it runs once, not as often as it is asked for."""
    recorder = _RecordingServer(delay_s=0)
    first = [] if answered else [_turn("", _search("a1"))]
    _opened, _bus, stream = _patch(monkeypatch, recorder, [*first, _turn("done"), _turn("done")])
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        office = await direct_office(db, tenant, policy=READS_HELD)
        row = await grant(db, office)
        agent = await _copilot(db, office)
        run = await chat_run(db, office, extra=_answered("search_records") if answered else None)
        assert (await _run(db, office, agent, run)).status == "waiting_for_approval"
        run.state = "waiting_for_approval"
        card = await _held(db)
        await _both_say_yes(db, office, card)
        await _end(db, row)
        dept = await db.get(m.Department, office.department_id)
        assert dept is not None
        dept.frame = {"tools": {"things": dict(READ_WRITE)}}
        await db.flush()
        same = ToolCall(id="b0", name="search_records", arguments=dict(card.payload["arguments"]))
        again = [
            _turn("", ToolCall(id=i, name=same.name, arguments=dict(same.arguments)))
            for i in ("b1", "b2")
        ]
        stream.script[:] = [*again, *[_turn("done") for _ in range(6)]]
        await _resume(db, office, agent, run)
        assert await _cards(db) == 2
    assert _made(recorder) == ["search_records"]


@pytest.mark.parametrize("answered", [False, True])
async def test_a_yes_another_request_used_meanwhile_raises_no_new_card(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch, answered: bool
) -> None:
    """The leg read its decisions, then somebody else made the call. The access has ended:
    a card would ask for something that cannot be done under it."""
    recorder = _RecordingServer(delay_s=0)
    call = ToolCall(id="c1", name="update_record", arguments={"id": 7})
    first = [] if answered else [_turn("", call)]
    _opened, _bus, stream = _patch(monkeypatch, recorder, [*first, _turn("done"), _turn("done")])
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        office = await direct_office(db, tenant)
        row = await grant(db, office)
        agent = await _copilot(db, office)
        run = await chat_run(db, office, extra=_answered("update_record") if answered else None)
        assert (await _run(db, office, agent, run)).status == "waiting_for_approval"
        run.state = "waiting_for_approval"
        card = await _held(db)
        await _end(db, row)
        await _yes(db, office, card)
        await db.refresh(run)
        mine, other = [
            await live_decisions(db, context=run.context, tenant_id=tenant, task_id=run.task_id)
            for _ in range(2)
        ]
        held = HeldCall(str(mine.resolved[0]["sig"]), str(office.connection_id))
        assert await claim_approval(db, run, other, held) is not None
        repeat = ToolCall(id="c2", name=call.name, arguments=dict(card.payload["arguments"]))
        stream.script[:] = [
            *([] if answered else [_turn("", repeat)]),
            *[_turn("done") for _ in range(6)],
        ]
        result = await run_agent(
            db,
            agent=agent,
            task_text="resume",
            tenant_id=tenant,
            run_id=run.id,
            pre_decided=mine,
        )
        assert await _cards(db) == 1
    assert result.status == "done"
    assert _made(recorder) == []


async def test_an_access_allowed_again_makes_the_card_approvable(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    recorder = _RecordingServer(delay_s=0)
    _patch(monkeypatch, recorder, _script(_turn("", _update("c3"))))
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        office, agent, run, row, card = await _parked(db, tenant)
        await revoke_grant(db, grant=row, member_id=office.member_id)
        await grant(db, office)
        assert (await _yes(db, office, card)).approval.status == "approved"
        await _resume(db, office, agent, run)
    assert _made(recorder) == ["get_record", "update_record"]


async def test_a_yes_carries_to_the_system_its_call_goes_to_alone() -> None:
    here, there = uuid.uuid4(), uuid.uuid4()

    def decided(**on: Any) -> Decisions:
        entry = {"sig": "s", "decision": "approve", **on}
        return Decisions({"resolved_tool_approvals": [entry]})

    on_here = decided(connection_id=str(here))
    assert on_here.carries(HeldCall("s", str(here)), here)
    assert not on_here.carries(HeldCall("other", str(here)), here)
    assert not on_here.carries(HeldCall("s", str(there)), there)
    # The run's system is only where a call without one would fall back to.
    assert not decided(connection_id=None).carries(HeldCall("s", None, alone=True), here)
    assert not decided().carries(HeldCall("s", "", alone=True), here)
    assert not on_here.carries(HeldCall("s", str(here)), None)

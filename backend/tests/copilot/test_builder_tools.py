"""The builder's three tools: entering the mode, reading what may be chosen,
and proposing -- web door, the session's own member, Agent mode only."""

from __future__ import annotations

import uuid
from typing import Any

import pytest
from sqlalchemy import select

from oc8 import models as m
from oc8.agent.control_tools import offered_tools
from oc8.agent.engine import _authorize, run_agent
from oc8.authz.pdp import Effect
from oc8.chat.modes import MODES
from oc8.chat.service import apply_entered_mode, record_assistant_reply
from oc8.copilot.builder_tools import execute_builder_tool
from oc8.copilot.models import CopilotProposal
from oc8.edition.tools import clean_parts
from oc8.modelrouter import CompletionResult, NeutralTool, ToolCall, Usage, chunk_from_result
from tests.audit.helpers import flush_audit
from tests.conftest import AppSessionFactory
from tests.copilot.builder_helpers import (
    BuilderOffice,
    builder_office,
    invoice_checker_ops,
    propose_as_admin,
)
from tests.guardrails.runtime_helpers import guardrails_for

COMMON: dict[str, Any] = {"assigned_skills": [], "active_skills": [], "mcp_tools": []}


def _copilot() -> m.Agent:
    return m.Agent(
        id=uuid.uuid4(),
        tenant_id=uuid.uuid4(),
        department_id=uuid.uuid4(),
        name="Copilot",
        is_tenant_assistant=True,
        is_team_lead=True,
    )


def _names(tools: list[NeutralTool]) -> set[str]:
    return {t.name for t in tools}


def test_the_copilot_is_offered_the_door_into_agent_mode() -> None:
    names = _names(offered_tools(_copilot(), copilot_door="web", **COMMON))
    assert "enter_agent_mode" in names
    assert not names & {"propose_agent", "builder_options"}


def test_agent_mode_offers_the_builder_and_no_writes() -> None:
    names = _names(
        offered_tools(_copilot(), copilot_door="web", chat_mode=MODES["agent"], **COMMON)
    )
    assert {"builder_options", "propose_agent", "ask_user"} <= names
    assert not names & {"enter_agent_mode", "propose_change", "decide_approval", "memory_write"}


@pytest.mark.parametrize("mode_key", ["plan", "ask", "summarise"])
def test_a_read_only_mode_offers_neither_the_door_nor_the_proposal(mode_key: str) -> None:
    """Ruling A22: a mode may only narrow -- /plan cannot step into Agent mode."""
    names = _names(
        offered_tools(_copilot(), copilot_door="web", chat_mode=MODES[mode_key], **COMMON)
    )
    assert not names & {"enter_agent_mode", "propose_agent", "builder_options"}


@pytest.mark.parametrize("door", ["messenger", "followup", None])
def test_builder_tools_stay_off_every_other_door(door: str | None) -> None:
    for mode in (None, MODES["agent"]):
        names = _names(offered_tools(_copilot(), copilot_door=door, chat_mode=mode, **COMMON))
        assert not names & {"propose_agent", "builder_options", "enter_agent_mode"}, (door, mode)
        if door != "followup":
            # A messenger (or unknown) door cannot answer a park either.
            assert "ask_user" not in names, (door, mode)


def test_an_ordinary_agent_gets_no_builder_tools() -> None:
    plain = m.Agent(
        id=uuid.uuid4(), tenant_id=uuid.uuid4(), department_id=uuid.uuid4(), name="Lena"
    )
    names = _names(offered_tools(plain, chat_mode=MODES["agent"], **COMMON))
    assert not names & {"propose_agent", "builder_options", "enter_agent_mode"}


@pytest.mark.parametrize(
    ("tool", "mode_key", "effect"),
    [
        ("propose_agent", "agent", Effect.ALLOW),
        ("builder_options", "agent", Effect.ALLOW),
        ("ask_user", "agent", Effect.ALLOW),
        ("propose_change", "agent", Effect.DENY),
        ("propose_agent", "plan", Effect.DENY),
        ("enter_agent_mode", None, Effect.ALLOW),
        ("enter_agent_mode", "do", Effect.ALLOW),
        ("enter_agent_mode", "plan", Effect.DENY),
        ("enter_agent_mode", "ask", Effect.DENY),
        ("enter_agent_mode", "summarise", Effect.DENY),
        ("enter_agent_mode", "agent", Effect.DENY),
        ("propose_agent", "ask", Effect.DENY),
        ("propose_agent", "summarise", Effect.DENY),
        ("builder_options", "plan", Effect.ALLOW),
    ],
)
def test_the_pep_agrees_with_the_offer(tool: str, mode_key: str | None, effect: Effect) -> None:
    decision = _authorize(
        _copilot(),
        ToolCall(id="c", name=tool, arguments={}),
        frame={"tools": {}},
        guardrails=guardrails_for({}),
        tier="write",
        input_schema=None,
        connection_key=None,
        tool_scopes=None,
        chat_mode=MODES[mode_key] if mode_key else None,
    )
    assert decision.effect is effect


async def _run(db: Any, office: BuilderOffice, **ctx: Any) -> tuple[m.AgentRun, m.Task]:
    seat = office.admin
    run = m.AgentRun(
        tenant_id=office.tenant,
        agent_id=office.assistant_id,
        source="chat",
        state="running",
        task_id=seat.task_id,
        context={
            "chat_session_id": str(seat.session_id),
            "door": "web",
            "originating_operator": seat.subject,
            "for_member": str(seat.member_id),
            "operator_role": "org_admin",
            "task": "Leg mir einen Rechnungsprüfer an",
            **ctx,
        },
    )
    db.add(run)
    await db.flush()
    task = await db.get(m.Task, seat.task_id)
    assert task is not None
    return run, task


async def _call(
    db: Any, office: BuilderOffice, run: m.AgentRun, task: m.Task, name: str, /, **args: Any
) -> Any:
    agent = await db.get(m.Agent, office.assistant_id)
    return await execute_builder_tool(
        db,
        tenant_id=office.tenant,
        agent=agent,
        task=task,
        tc=ToolCall(id="t", name=name, arguments=args),
        run_id=run.id,
    )


@pytest.mark.asyncio
async def test_enter_agent_mode_sticks_and_lists_the_options(
    app_session: AppSessionFactory,
) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        office = await builder_office(db, tenant)
        run, task = await _run(db, office)
        outcome = await _call(db, office, run, task, "enter_agent_mode")
        assert outcome is not None and not outcome.output.startswith("ERROR")
        assert "Buchhaltung" in outcome.output and str(office.model_id) in outcome.output
        assert str(office.disabled_model_id) not in outcome.output
        assert str(office.skill_version_id) in outcome.output
        assert str(office.old_skill_version_id) not in outcome.output
        assert '<builder_options nonce="' in outcome.output, "tenant data is fenced"
        assert "odoo" in outcome.output
        await db.refresh(run)
        assert run.context["chat_mode"] == "agent"
        assert "[Mode: agent]" in run.context["task"]
        session = await db.get(m.ChatSession, office.admin.session_id)
        assert session is not None
        assert session.mode is None, "the chat's row is not locked during the leg"
        # The leg's end writes it (the executor, close to its commit).
        await apply_entered_mode(db, run=run)
        assert session.mode == "agent"
        assert run.context.get("entered_mode") is None, "consumed"


@pytest.mark.asyncio
async def test_builder_options_lists_only_connected_systems(
    app_session: AppSessionFactory,
) -> None:
    """Ruling A12: a frame-enabled system with no connected connection is not
    offered -- apply would refuse it."""
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        office = await builder_office(db, tenant)
        conn = (
            await db.execute(select(m.McpConnection).where(m.McpConnection.tenant_id == tenant))
        ).scalar_one()
        conn.connected = False
        await db.flush()
        run, task = await _run(db, office, chat_mode="agent")
        outcome = await _call(db, office, run, task, "builder_options")
        assert outcome is not None and not outcome.output.startswith("ERROR")
        assert "odoo" not in outcome.output


@pytest.mark.asyncio
async def test_enter_agent_mode_is_refused_under_plan(app_session: AppSessionFactory) -> None:
    """The dispatch refuses it too, not only the PEP (Ruling A22)."""
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        office = await builder_office(db, tenant)
        run, task = await _run(db, office, chat_mode="plan")
        outcome = await _call(db, office, run, task, "enter_agent_mode")
        assert outcome is not None and outcome.output.startswith("ERROR")
        session = await db.get(m.ChatSession, office.admin.session_id)
        assert session is not None and session.mode is None
        await db.refresh(run)
        assert run.context["chat_mode"] == "plan"


@pytest.mark.asyncio
async def test_enter_agent_mode_is_refused_on_a_messenger_turn(
    app_session: AppSessionFactory,
) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        office = await builder_office(db, tenant)
        run, task = await _run(db, office, door="messenger")
        outcome = await _call(db, office, run, task, "enter_agent_mode")
        assert outcome is not None and outcome.output.startswith("ERROR")
        session = await db.get(m.ChatSession, office.admin.session_id)
        assert session is not None and session.mode is None, "A7: never set off the web"


@pytest.mark.asyncio
async def test_propose_agent_needs_agent_mode(app_session: AppSessionFactory) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        office = await builder_office(db, tenant)
        run, task = await _run(db, office)
        outcome = await _call(
            db, office, run, task, "propose_agent", operations=invoice_checker_ops(office)
        )
        assert outcome is not None and outcome.output.startswith("ERROR")
        assert (await db.execute(select(CopilotProposal))).scalars().all() == []


@pytest.mark.asyncio
async def test_propose_agent_puts_a_card_on_the_answer(app_session: AppSessionFactory) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        office = await builder_office(db, tenant)
        run, task = await _run(db, office, chat_mode="agent")
        outcome = await _call(
            db, office, run, task, "propose_agent", operations=invoice_checker_ops(office)
        )
        assert outcome is not None and not outcome.output.startswith("ERROR"), outcome.output
        proposal = (await db.execute(select(CopilotProposal))).scalar_one()
        assert proposal.kind == "agent_builder" and proposal.created_by == "admin"
        await db.refresh(run)
        assert run.context["builder_proposal_id"] == str(proposal.id)

        run.state = "done"
        await record_assistant_reply(db, run=run, output="Hier ist dein Rechnungsprüfer.")
        reply = (
            await db.execute(select(m.ChatMessage).where(m.ChatMessage.role == "assistant"))
        ).scalar_one()
        assert reply.parts == [{"type": "agent_builder", "proposalId": str(proposal.id)}]
        await db.refresh(run)
        assert run.context.get("builder_proposal_id") is None, "consumed"


@pytest.mark.asyncio
async def test_a_second_proposal_replaces_the_first_on_the_card(
    app_session: AppSessionFactory,
) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        office = await builder_office(db, tenant)
        run, task = await _run(db, office, chat_mode="agent")
        ops = invoice_checker_ops(office)
        first = await _call(db, office, run, task, "propose_agent", operations=ops)
        second = await _call(db, office, run, task, "propose_agent", operations=ops)
        assert not first.output.startswith("ERROR") and not second.output.startswith("ERROR")
        rows = (await db.execute(select(CopilotProposal))).scalars().all()
        assert sorted(r.status for r in rows) == ["draft", "superseded"]
        (draft,) = [r for r in rows if r.status == "draft"]
        await db.refresh(run)
        assert run.context["builder_proposal_id"] == str(draft.id)


@pytest.mark.asyncio
async def test_a_refused_proposal_tells_the_model_why_without_values(
    app_session: AppSessionFactory,
) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        office = await builder_office(db, tenant)
        run, task = await _run(db, office, chat_mode="agent")
        ops = invoice_checker_ops(office)
        ops[1]["modelConfigId"] = str(office.disabled_model_id)
        outcome = await _call(db, office, run, task, "propose_agent", operations=ops)
        assert outcome is not None and outcome.output.startswith("ERROR")
        assert "model_not_allowed" in outcome.output and "Rechnungsprüfer" not in outcome.output
        assert (await db.execute(select(CopilotProposal))).scalars().all() == []
        await db.refresh(run)
        assert "builder_proposal_id" not in run.context


@pytest.mark.asyncio
async def test_a_concurrent_proposal_asks_the_model_to_retry(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Task 4: losing the open-proposal race is not the model's fault -- the
    attempt is rolled back and the model is told to call again."""
    from oc8.copilot import builder_tools
    from oc8.copilot.builder_ops import BuilderInvalid

    real = builder_tools.create_builder_proposal

    async def _lost(*a: Any, **k: Any) -> Any:
        # Everything the real call does -- the prior draft superseded, the new
        # one stored -- and then the race lost at the unique index.
        await real(*a, **k)
        raise BuilderInvalid("superseded_concurrently")

    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        office = await builder_office(db, tenant)
        prior = await propose_as_admin(db, office)
        run, task = await _run(db, office, chat_mode="agent")
        monkeypatch.setattr(builder_tools, "create_builder_proposal", _lost)
        outcome = await _call(
            db,
            office,
            run,
            task,
            "propose_agent",
            operations=invoice_checker_ops(office, name="Mahnwesen"),
        )
        assert outcome is not None and outcome.output.startswith("ERROR")
        assert "again" in outcome.output and "superseded_concurrently" not in outcome.output
        rows = (await db.execute(select(CopilotProposal))).scalars().all()
        assert [r.id for r in rows] == [prior.id], "the lost attempt left nothing"
        await db.refresh(prior)
        assert prior.status == "draft" and prior.revision == 1, "the prior draft is restored"
        await db.refresh(run)
        assert "builder_proposal_id" not in run.context


@pytest.mark.asyncio
async def test_awaiting_approval_tells_the_model_to_wait(app_session: AppSessionFactory) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        office = await builder_office(db, tenant)
        pending = await propose_as_admin(db, office)
        pending.status = "awaiting_approval"
        await db.flush()
        run, task = await _run(db, office, chat_mode="agent")
        outcome = await _call(
            db, office, run, task, "propose_agent", operations=invoice_checker_ops(office)
        )
        assert outcome is not None and outcome.output.startswith("ERROR")
        assert "awaiting_approval" in outcome.output and "wait" in outcome.output


@pytest.mark.asyncio
async def test_propose_agent_named_on_a_messenger_turn_is_refused(
    app_session: AppSessionFactory,
) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        office = await builder_office(db, tenant)
        run, task = await _run(db, office, chat_mode="agent", door="messenger")
        outcome = await _call(
            db, office, run, task, "propose_agent", operations=invoice_checker_ops(office)
        )
        assert outcome is not None and outcome.output.startswith("ERROR")
        assert (await db.execute(select(CopilotProposal))).scalars().all() == []


@pytest.mark.asyncio
async def test_only_the_sessions_own_member_builds(app_session: AppSessionFactory) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        office = await builder_office(db, tenant)
        run, task = await _run(
            db, office, chat_mode="agent", originating_operator="lead", for_member=str(uuid.uuid4())
        )
        outcome = await _call(
            db, office, run, task, "propose_agent", operations=invoice_checker_ops(office)
        )
        assert outcome is not None and outcome.output.startswith("ERROR")


@pytest.mark.asyncio
async def test_an_ordinary_agent_cannot_call_the_builder(app_session: AppSessionFactory) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        office = await builder_office(db, tenant)
        run, task = await _run(db, office, chat_mode="agent")
        plain = m.Agent(tenant_id=tenant, department_id=office.department_id, name="Lena")
        db.add(plain)
        await db.flush()
        outcome = await execute_builder_tool(
            db,
            tenant_id=tenant,
            agent=plain,
            task=task,
            tc=ToolCall(id="t", name="builder_options", arguments={}),
            run_id=run.id,
        )
        assert outcome is not None and outcome.output.startswith("ERROR")


def test_an_edition_part_cannot_pose_as_the_builder_card() -> None:
    assert clean_parts([{"type": "agent_builder", "proposalId": "x"}]) == []


class _EntersThenProposesAChange:
    """One step: enter_agent_mode and propose_change side by side; then stop."""

    def __init__(self) -> None:
        self.calls = 0
        self.offered: list[set[str]] = []

    async def complete(self, req: Any) -> CompletionResult:
        self.calls += 1
        self.offered.append({t.name for t in req.tools or []})
        if self.calls == 1:
            return CompletionResult(
                text="",
                tool_calls=[
                    ToolCall(id="c1", name="enter_agent_mode", arguments={}),
                    ToolCall(
                        id="c2",
                        name="propose_change",
                        arguments={
                            "operation_type": "department.create",
                            "payload": {"name": "Einkauf"},
                        },
                    ),
                ],
                usage=Usage(1, 1),
                stop_reason="tool_use",
                provider="ollama",
                model="stub",
            )
        return CompletionResult(
            text="fertig",
            tool_calls=[],
            usage=Usage(1, 1),
            stop_reason="stop",
            provider="ollama",
            model="stub",
        )

    async def stream(self, req: Any) -> Any:
        yield chunk_from_result(await self.complete(req))


@pytest.mark.asyncio
async def test_writes_are_withheld_for_the_rest_of_the_leg_that_entered_agent_mode(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Ruling A6: once enter_agent_mode succeeds, the engine runs the rest of
    the leg in Agent mode -- the next call in the same step is decided by it,
    and the next completion is offered the builder, not the writes."""
    router = _EntersThenProposesAChange()
    monkeypatch.setattr("oc8.agent.engine.get_model_router", lambda: router)
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        office = await builder_office(db, tenant)
        run, _task = await _run(db, office)
        assistant = await db.get(m.Agent, office.assistant_id)
        assert assistant is not None
        assistant.model_config_id = office.model_id
        await db.flush()
        result = await run_agent(
            db,
            agent=assistant,
            task_text="Leg mir einen Rechnungsprüfer an",
            tenant_id=tenant,
            run_id=run.id,
            originating_operator=office.admin.subject,
        )
        proposals = (await db.execute(select(CopilotProposal))).scalars().all()
        await flush_audit(db)
        audited = await db.execute(
            select(m.AuditEvent.action, m.AuditEvent.decision).where(
                m.AuditEvent.category == "tool_action"
            )
        )
        decisions = {action: decision for action, decision in audited.all()}
    assert decisions["tool.call:propose_change"] == "deny"
    by_tool = {c["tool"]: c for c in result.tool_calls}
    assert by_tool["enter_agent_mode"]["state"] == "done"
    # Refused by the dispatch on the PEP's DENY: the engine records a
    # dispatched control tool's ERROR as "failed" (the audit above says deny).
    assert by_tool["propose_change"]["state"] == "failed"
    assert proposals == []
    assert len(router.offered) >= 2
    assert "propose_change" in router.offered[0] and "enter_agent_mode" in router.offered[0]
    assert {"propose_agent", "builder_options"} <= router.offered[1]
    assert not router.offered[1] & {"propose_change", "enter_agent_mode"}


@pytest.mark.parametrize(
    ("routed", "scopes", "mode_key"),
    [
        (False, {"modify": ["propose_agent"]}, "agent"),
        (True, {"modify": ["propose_agent"]}, "agent"),
        (True, {"modify": ["propose_agent"]}, None),
        (True, None, "agent"),
        (True, None, None),
    ],
)
def test_a_connection_tool_named_like_a_builder_tool_gets_no_core_pass(
    routed: bool, scopes: dict[str, Any] | None, mode_key: str | None
) -> None:
    """Ruling A8 at the PEP: the core propose_agent is exempt in Agent mode and
    allowed early; a connection's own tool of that name -- routed to it
    (`odoo__propose_agent`) or listed in its scopes -- gets neither and is
    decided by the frame, which grants nothing here."""
    decision = _authorize(
        _copilot(),
        ToolCall(id="c", name="propose_agent", arguments={}),
        frame={"tools": {}},
        guardrails=guardrails_for({}),
        tier="write",
        input_schema=None,
        connection_key="odoo",
        tool_scopes=scopes,
        chat_mode=MODES[mode_key] if mode_key else None,
        routed=routed,
    )
    assert decision.effect is Effect.DENY


def _flat(office: BuilderOffice, **overrides: Any) -> dict[str, Any]:
    """`invoice_checker_ops` in propose_agent's flat shape."""
    fields: dict[str, Any] = {
        "departmentId": str(office.department_id),
        "name": "Rechnungsprüfer",
        "roleTitle": "Buchhaltung",
        "mission": "Prüft jeden Morgen offene Rechnungen und meldet Auffälligkeiten.",
        "modelId": str(office.model_id),
        "skillIds": [str(office.skill_version_id)],
        "schedule": "0 7 * * 1-5",
        "taskText": "Prüfe die offenen Rechnungen.",
    }
    fields.update(overrides)
    return fields


async def _stored_steps(db: Any) -> list[dict[str, Any]]:
    from oc8.copilot.builder import load_steps
    from oc8.copilot.builder_ops import builder_operation_data

    proposal = (
        await db.execute(select(CopilotProposal).where(CopilotProposal.status == "draft"))
    ).scalar_one()
    return [builder_operation_data(s) for s in await load_steps(db, proposal)]


@pytest.mark.asyncio
async def test_a_flat_proposal_stores_what_the_explicit_one_does(
    app_session: AppSessionFactory,
) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        office = await builder_office(db, tenant)
        run, task = await _run(db, office, chat_mode="agent")
        explicit = await _call(
            db, office, run, task, "propose_agent", operations=invoice_checker_ops(office)
        )
        assert not explicit.output.startswith("ERROR"), explicit.output
        from_ops = await _stored_steps(db)
        flat = await _call(db, office, run, task, "propose_agent", **_flat(office))
        assert not flat.output.startswith("ERROR"), flat.output
        assert await _stored_steps(db) == from_ops


@pytest.mark.asyncio
async def test_a_flat_proposal_keeps_the_frame_rights_of_its_systems(
    app_session: AppSessionFactory,
) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        office = await builder_office(db, tenant)
        run, task = await _run(db, office, chat_mode="agent")
        outcome = await _call(
            db, office, run, task, "propose_agent", **_flat(office, systems=["odoo"])
        )
        assert not outcome.output.startswith("ERROR"), outcome.output
        narrowing = (await _stored_steps(db))[-1]["narrowing"]
        assert narrowing == {"tools": {"odoo": {"enabled": True, "read": True, "modify": True}}}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("overrides", "code"),
    [
        ({"mission": "Nutze password=hunter2 für Odoo."}, "secret_value"),
        ({"taskText": "Login mit api_key=sk-123456"}, "secret_value"),
        ({"modelId": "DISABLED"}, "model_not_allowed"),
        ({"systems": ["hubspot"]}, "connection_not_allowed"),
        ({"departmentId": str(uuid.uuid4())}, "department_unknown"),
        ({"model": "x"}, "unknown_field"),
    ],
)
async def test_a_flat_proposal_is_checked_as_strictly(
    app_session: AppSessionFactory, overrides: dict[str, Any], code: str
) -> None:
    """The secret gate and every selection check apply to the flat shape too."""
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        office = await builder_office(db, tenant)
        if overrides.get("modelId") == "DISABLED":
            overrides = {"modelId": str(office.disabled_model_id)}
        run, task = await _run(db, office, chat_mode="agent")
        outcome = await _call(db, office, run, task, "propose_agent", **_flat(office, **overrides))
        assert outcome is not None and outcome.output.startswith("ERROR")
        assert f"({code}" in outcome.output, outcome.output
        assert "hunter2" not in outcome.output and "sk-123456" not in outcome.output
        assert (await db.execute(select(CopilotProposal))).scalars().all() == []


# -- dashboards --------------------------------------------------------------------

_BOARD_SPEC: dict[str, Any] = {
    "datasets": [
        {
            "key": "sales",
            "label": "Sales",
            "grain": "day",
            "fields": [{"key": "amount", "label": "Amount", "type": "number"}],
        }
    ],
    "blocks": [{"type": "kpi", "dataset": "sales", "field": "amount"}],
}


async def _producer_and_board(db: Any, office: BuilderOffice) -> tuple[m.Agent, m.DataBoard]:
    agent = m.Agent(
        tenant_id=office.tenant,
        department_id=office.department_id,
        name="Zahlenwerk",
        status="idle",
        definition={},
        presentation={},
    )
    db.add(agent)
    await db.flush()
    board = m.DataBoard(
        tenant_id=office.tenant,
        department_id=office.department_id,
        agent_id=agent.id,
        title="Kassenstand",
        spec=_BOARD_SPEC,
    )
    db.add(board)
    await db.flush()
    return agent, board


def test_propose_board_is_offered_in_agent_mode_only() -> None:
    agent_mode = _names(
        offered_tools(_copilot(), copilot_door="web", chat_mode=MODES["agent"], **COMMON)
    )
    assert {"propose_board", "propose_agent", "builder_options"} <= agent_mode
    for mode_key in (None, "do", "plan", "ask", "summarise"):
        mode = MODES[mode_key] if mode_key else None
        names = _names(offered_tools(_copilot(), copilot_door="web", chat_mode=mode, **COMMON))
        assert "propose_board" not in names, mode_key
    for door in ("messenger", "followup", None):
        names = _names(
            offered_tools(_copilot(), copilot_door=door, chat_mode=MODES["agent"], **COMMON)
        )
        assert "propose_board" not in names, door


@pytest.mark.parametrize(
    ("mode_key", "effect"),
    [("agent", Effect.ALLOW), ("plan", Effect.DENY), ("ask", Effect.DENY)],
)
def test_the_pep_agrees_with_the_propose_board_offer(mode_key: str, effect: Effect) -> None:
    decision = _authorize(
        _copilot(),
        ToolCall(id="c", name="propose_board", arguments={}),
        frame={"tools": {}},
        guardrails=guardrails_for({}),
        tier="write",
        input_schema=None,
        connection_key=None,
        tool_scopes=None,
        chat_mode=MODES[mode_key],
    )
    assert decision.effect is effect


@pytest.mark.asyncio
async def test_builder_options_lists_editable_boards(app_session: AppSessionFactory) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        office = await builder_office(db, tenant)
        agent, board = await _producer_and_board(db, office)
        run, task = await _run(db, office, chat_mode="agent")
        overview = await _call(db, office, run, task, "builder_options")
        assert "Agents you may give a dashboard" not in overview.output
        assert "section dashboards" in overview.output, "the overview points there"
        outcome = await _call(db, office, run, task, "builder_options", section="dashboards")
        assert outcome is not None and not outcome.output.startswith("ERROR")
        assert "Agents you may give a dashboard (agentId | name):" in outcome.output
        assert f"- {agent.id} | Zahlenwerk" in outcome.output
        assert "Dashboards you may change (boardId | title | agent | version):" in outcome.output
        assert f"- {board.id} | Kassenstand | Zahlenwerk | 1" in outcome.output
        assert "Grains: day | week | month | moment" in outcome.output
        assert "may only add datasets and fields" in outcome.output
        assert "never store a precomputed total or count on each row" in outcome.output
        assert "KPIs first" in outcome.output and "table last" in outcome.output
        assert "artifact" not in outcome.output, "Community: no artifact block"


@pytest.mark.asyncio
async def test_builder_options_says_schedules_run_in_local_time_and_names_the_zone(
    app_session: AppSessionFactory,
) -> None:
    """Agent schedules are read in their timezone, by default the
    organisation's: the model writes the person's own clock time."""
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        office = await builder_office(db, tenant)
        org = await db.get(m.Organization, tenant)
        if org is None:
            org = m.Organization(id=tenant, slug=f"t-{tenant.hex[:8]}", name="T")
            db.add(org)
        org.timezone = "Europe/Berlin"
        await db.flush()
        run, task = await _run(db, office, chat_mode="agent")
        outcome = await _call(db, office, run, task, "builder_options")
        assert outcome is not None
        assert "run in UTC" not in outcome.output
        assert "Convert the time" not in outcome.output
        assert (
            "Schedules (schedule, cronExpression) run in their timezone, by default "
            "this organisation's: Europe/Berlin (now UTC+0"
        ) in outcome.output
        assert "in the person's local time" in outcome.output
        assert "set timezone" in outcome.output


@pytest.mark.asyncio
async def test_builder_options_lists_no_board_the_member_may_not_edit(
    app_session: AppSessionFactory,
) -> None:
    """The employee sees the department, but may not edit its agents."""
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        office = await builder_office(db, tenant)
        agent, board = await _producer_and_board(db, office)
        run, _task = await _run(db, office, chat_mode="agent")
        run.context = {
            **run.context,
            "chat_session_id": str(office.employee.session_id),
            "originating_operator": office.employee.subject,
            "for_member": str(office.employee.member_id),
            "operator_role": "member",
        }
        run.task_id = office.employee.task_id
        await db.flush()
        employee_task = await db.get(m.Task, office.employee.task_id)
        assert employee_task is not None
        outcome = await _call(
            db, office, run, employee_task, "builder_options", section="dashboards"
        )
        assert outcome is not None and not outcome.output.startswith("ERROR"), outcome.output
        assert "Dashboards you may change" in outcome.output
        assert str(agent.id) not in outcome.output and str(board.id) not in outcome.output


@pytest.mark.asyncio
async def test_propose_board_puts_a_board_card_up(app_session: AppSessionFactory) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        office = await builder_office(db, tenant)
        agent, board = await _producer_and_board(db, office)
        run, task = await _run(db, office, chat_mode="agent")
        outcome = await _call(
            db,
            office,
            run,
            task,
            "propose_board",
            agentId=str(agent.id),
            title="Neu",
            spec=_BOARD_SPEC,
            boardId="",
        )
        assert outcome is not None and not outcome.output.startswith("ERROR"), outcome.output
        assert "dashboard will show" in outcome.output
        assert (await _stored_steps(db))[0]["type"] == "board.create"
        await db.refresh(run)
        assert run.context["builder_proposal_id"]

        change = await _call(
            db, office, run, task, "propose_board", boardId=str(board.id), title="Kasse"
        )
        assert not change.output.startswith("ERROR"), change.output
        (step,) = await _stored_steps(db)
        assert step["type"] == "board.update" and step["boardId"] == str(board.id)
        assert step["title"] == "Kasse"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("arguments", "code"),
    [
        ({"title": "x"}, "missing_board_target"),
        ({"agentId": "AGENT", "restoreVersion": 1}, "missing_board_target"),
        ({"agentId": "AGENT", "title": "x", "spec": _BOARD_SPEC, "colour": "red"}, None),
        ({"agentId": "AGENT", "title": "x", "spec": {"datasets": []}}, "board_spec_invalid"),
        ({"agentId": str(uuid.uuid4()), "title": "x", "spec": _BOARD_SPEC}, "agent_unknown"),
        ({"boardId": str(uuid.uuid4())}, "board_unknown"),
    ],
)
async def test_a_refused_board_proposal_tells_the_model_why(
    app_session: AppSessionFactory, arguments: dict[str, Any], code: str | None
) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        office = await builder_office(db, tenant)
        agent, _board = await _producer_and_board(db, office)
        args = {k: (str(agent.id) if v == "AGENT" else v) for k, v in arguments.items()}
        run, task = await _run(db, office, chat_mode="agent")
        outcome = await _call(db, office, run, task, "propose_board", **args)
        assert outcome is not None and outcome.output.startswith("ERROR"), outcome.output
        expected = code or "board_unknown_field"
        assert f"({expected}" in outcome.output, outcome.output
        hint = outcome.output.split("): ", 1)[1]
        assert hint != "check the operations", "every board code has its own hint"
        assert (await db.execute(select(CopilotProposal))).scalars().all() == []


@pytest.mark.asyncio
async def test_propose_board_needs_agent_mode(app_session: AppSessionFactory) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        office = await builder_office(db, tenant)
        agent, _board = await _producer_and_board(db, office)
        run, task = await _run(db, office)
        outcome = await _call(
            db, office, run, task, "propose_board", agentId=str(agent.id), title="x"
        )
        assert outcome is not None and outcome.output.startswith("ERROR")
        assert "propose_board works in Agent mode only" in outcome.output
        assert (await db.execute(select(CopilotProposal))).scalars().all() == []


def test_every_board_refusal_code_has_a_hint() -> None:
    from oc8.copilot.builder_tools import _REFUSALS

    for code in (
        "board_spec_invalid",
        "board_builder_only",
        "board_unknown",
        "agent_unknown",
        "agent_other_department",
        "board_version_unknown",
        "artifact_not_available",
        "dataset_removed",
        "field_removed",
        "grain_changed",
        "field_type_changed",
        "currency_changed",
        "board_unknown_field",
        "missing_board_target",
    ):
        assert _REFUSALS.get(code), code


@pytest.mark.asyncio
async def test_department_view_alone_does_not_reach_a_board(
    app_session: AppSessionFactory,
) -> None:
    """A member without a seat whose role grants `department:view` neither
    sees a board in builder_options nor proposes a change to it (§6.8.2:
    boards follow `agent:view`). No built-in role holds one read without the
    other, so the flag itself is pinned by
    `test_board_reach_is_agent_view_not_department_view`."""
    from oc8.authz.permissions import DEPARTMENT, VIEW, perm
    from tests.copilot.helpers import copilot_seat

    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        office = await builder_office(db, tenant)
        agent, board = await _producer_and_board(db, office)
        reader = await copilot_seat(db, tenant, "reader")
        member = await db.get(m.OrgMember, reader.member_id)
        assert member is not None and member.role_id is not None
        db.add(
            m.RolePermission(
                tenant_id=tenant, role_id=member.role_id, permission=perm(DEPARTMENT, VIEW)
            )
        )
        await db.flush()
        run, _task = await _run(db, office, chat_mode="agent")
        run.context = {
            **run.context,
            "chat_session_id": str(reader.session_id),
            "originating_operator": reader.subject,
            "for_member": str(reader.member_id),
            "operator_role": "member",
        }
        run.task_id = reader.task_id
        await db.flush()
        reader_task = await db.get(m.Task, reader.task_id)
        assert reader_task is not None
        outcome = await _call(db, office, run, reader_task, "builder_options")
        assert outcome is not None and not outcome.output.startswith("ERROR"), outcome.output
        assert str(agent.id) not in outcome.output and str(board.id) not in outcome.output
        refused = await _call(
            db, office, run, reader_task, "propose_board", boardId=str(board.id), title="x"
        )
        assert refused is not None and "(board_unknown" in refused.output, refused.output
        assert (await db.execute(select(CopilotProposal))).scalars().all() == []


@pytest.mark.asyncio
async def test_builder_options_offers_the_artifact_block_with_canvas(
    app_session: AppSessionFactory,
) -> None:
    from oc8.edition.tools import use_edition_tools
    from oc8.licensing.capabilities import ENTERPRISE_CANVAS, Capability
    from oc8.licensing.contracts import Entitlements

    class _Canvas:
        def has(self, capability: Capability) -> bool:
            return capability == ENTERPRISE_CANVAS

        def limit(self, name: str) -> int | None:
            return None

    async def canvas(_tenant: uuid.UUID) -> Entitlements:
        return _Canvas()

    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        office = await builder_office(db, tenant)
        run, task = await _run(db, office, chat_mode="agent")
        with use_edition_tools([], canvas):
            outcome = await _call(db, office, run, task, "builder_options", section="dashboards")
        assert outcome is not None
        assert "| artifact (artifact_ref, datasets)" in outcome.output

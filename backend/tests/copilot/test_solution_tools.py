"""The Copilot's solution tools: `solution_options` (what a solution may use),
`check_flow` (the flow dry run) and `propose_solution` (one card for new
departments, agents, changes and a flow) -- the builder's door, session and
mode checks, and the person's own authority."""

from __future__ import annotations

import uuid
from typing import Any

import pytest
from sqlalchemy import select

from oc8 import models as m
from oc8.agent.assistant import _MISSION
from oc8.agent.control_tools import BUILDER_TOOL_NAMES, CONTROL_TOOL_SCHEMAS, offered_tools
from oc8.agent.engine import _authorize
from oc8.agent.harness.stages.b_risk_tier import CONTROL_TOOL_TIERS
from oc8.agent.rehearsal import SAFE_CONTROL_TOOLS, SIMULATED_CONTROL_TOOLS
from oc8.agents.versioning import publish_version
from oc8.auth.principal import Principal
from oc8.authz.pdp import Effect
from oc8.chat.modes import AGENT, MODES, WRITING_CONTROL_TOOLS, mode_refusal
from oc8.chat.service import record_assistant_reply
from oc8.collab.flow_validation import validate_flow_spec
from oc8.copilot.builder_tools import execute_builder_tool
from oc8.copilot.models import CopilotProposal
from oc8.edition.tools import CORE_PART_TYPES, clean_parts
from oc8.modelrouter import NeutralTool, ToolCall
from tests.conftest import AppSessionFactory
from tests.copilot.builder_helpers import BuilderOffice, builder_office
from tests.copilot.helpers import Seat
from tests.guardrails.runtime_helpers import guardrails_for

COMMON: dict[str, Any] = {"assigned_skills": [], "active_skills": [], "mcp_tools": []}
TOOLS = ("solution_options", "check_flow", "propose_solution")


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


# -- Registration ----------------------------------------------------------------


def test_the_solution_tools_are_builder_tools_with_schemas() -> None:
    for name in TOOLS:
        assert name in BUILDER_TOOL_NAMES, name
        assert CONTROL_TOOL_SCHEMAS[name].description, name
    assert CONTROL_TOOL_SCHEMAS["check_flow"].parameters["required"] == ["spec"]
    assert set(CONTROL_TOOL_SCHEMAS["propose_solution"].parameters["required"]) == {"summary"}


def test_the_solution_tools_are_classified_everywhere() -> None:
    assert {"solution_options", "check_flow"} <= SAFE_CONTROL_TOOLS
    assert "propose_solution" in SIMULATED_CONTROL_TOOLS
    assert CONTROL_TOOL_TIERS["solution_options"] == "read"
    assert CONTROL_TOOL_TIERS["check_flow"] == "read"
    assert CONTROL_TOOL_TIERS["propose_solution"] == "write"
    assert "propose_solution" in WRITING_CONTROL_TOOLS
    assert not {"solution_options", "check_flow"} & WRITING_CONTROL_TOOLS
    assert "propose_solution" in AGENT.permitted_writes


def test_the_solution_card_is_a_core_part() -> None:
    assert "solution" in CORE_PART_TYPES
    assert clean_parts([{"type": "solution", "proposalId": "x"}]) == []


def test_agent_mode_offers_the_solution_tools() -> None:
    names = _names(
        offered_tools(_copilot(), copilot_door="web", chat_mode=MODES["agent"], **COMMON)
    )
    assert set(TOOLS) <= names


@pytest.mark.parametrize("mode_key", [None, "plan", "ask", "do", "summarise"])
def test_the_solution_tools_stay_out_of_every_other_mode(mode_key: str | None) -> None:
    mode = MODES[mode_key] if mode_key else None
    names = _names(offered_tools(_copilot(), copilot_door="web", chat_mode=mode, **COMMON))
    assert not names & set(TOOLS), mode_key


@pytest.mark.parametrize("door", ["telegram", "followup", None])
def test_the_solution_tools_stay_off_every_other_door(door: str | None) -> None:
    names = _names(offered_tools(_copilot(), copilot_door=door, chat_mode=AGENT, **COMMON))
    assert not names & set(TOOLS), door


@pytest.mark.parametrize(
    ("tool", "mode_key", "effect"),
    [
        ("propose_solution", "agent", Effect.ALLOW),
        ("propose_solution", "plan", Effect.DENY),
        ("propose_solution", "ask", Effect.DENY),
        ("propose_solution", "summarise", Effect.DENY),
        ("solution_options", "agent", Effect.ALLOW),
        ("solution_options", "plan", Effect.ALLOW),
        ("solution_options", "summarise", Effect.DENY),
        ("check_flow", "agent", Effect.ALLOW),
        ("check_flow", "plan", Effect.ALLOW),
        ("check_flow", "summarise", Effect.DENY),
    ],
)
def test_the_pep_decides_the_solution_tools_by_mode(
    tool: str, mode_key: str, effect: Effect
) -> None:
    decision = _authorize(
        _copilot(),
        ToolCall(id="c", name=tool, arguments={}),
        frame={"tools": {}},
        guardrails=guardrails_for({}),
        tier="write",
        input_schema=None,
        connection_key=None,
        tool_scopes=None,
        chat_mode=MODES[mode_key],
    )
    assert decision.effect is effect, decision.reason
    assert (mode_refusal(MODES[mode_key], tool, tool_scopes=None) is None) is (
        effect is Effect.ALLOW
    )


def test_the_mission_has_a_solutions_section() -> None:
    for needle in (
        "Solutions",
        "simplest shape",
        "say why",
        "existing agents and skills",
        "several roles",
        "person's language",
        "propose_solution",
        "propose_agent",
        "solution_options",
        "check_flow",
        "for_each",
        "5000",
    ):
        assert needle in _MISSION, needle


def test_the_propose_solution_description_explains_refs_and_limits() -> None:
    text = CONTROL_TOOL_SCHEMAS["propose_solution"].description
    for needle in ("new:<key>", "newdept:<key>", "30 stages", "10 new agents", "agentChanges"):
        assert needle in text, needle


# -- Dispatch --------------------------------------------------------------------


async def _run(
    db: Any, office: BuilderOffice, *, seat: Seat | None = None, role: str = "org_admin", **ctx: Any
) -> tuple[m.AgentRun, m.Task]:
    seat = seat or office.admin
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
            "operator_role": role,
            "task": "Baue mir einen Angebotsprozess",
            **ctx,
        },
    )
    db.add(run)
    await db.flush()
    task = await db.get(m.Task, seat.task_id)
    assert task is not None
    return run, task


async def _call(
    db: Any,
    office: BuilderOffice,
    run: m.AgentRun,
    task: m.Task,
    name: str,
    /,
    agent: m.Agent | None = None,
    **args: Any,
) -> Any:
    agent = agent or await db.get(m.Agent, office.assistant_id)
    outcome = await execute_builder_tool(
        db,
        tenant_id=office.tenant,
        agent=agent,
        task=task,
        tc=ToolCall(id="t", name=name, arguments=args),
        run_id=run.id,
    )
    assert outcome is not None
    return outcome


async def _agent(db: Any, office: BuilderOffice, name: str, department: uuid.UUID) -> m.Agent:
    agent = m.Agent(tenant_id=office.tenant, department_id=department, name=name, status="idle")
    db.add(agent)
    await db.flush()
    await publish_version(db, agent, origin="system")
    return agent


def _agent_stage(stage_id: str, agent_ref: str, **extra: Any) -> dict[str, Any]:
    return {
        "id": stage_id,
        "kind": "agent",
        "agent": {
            "agent_id": agent_ref,
            "instruction": "Bearbeite {{customer}}",
            "result_fields": [{"name": "total", "type": "number"}],
        },
        **extra,
    }


def _spec(office: BuilderOffice, *stages: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": f"angebote-{uuid.uuid4().hex[:8]}",
        "version": "1.0.0",
        "trigger": {"event": "deal.opened", "from_department_id": str(office.department_id)},
        "stages": list(stages),
    }


def _solution(office: BuilderOffice, spec: dict[str, Any] | None = None) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "summary": "Angebote aus Anfragen",
        "rationale": "Ein neuer Agent schreibt Angebote; ein Flow startet ihn.",
        "agents": [
            {
                "key": "quoter",
                "department": str(office.department_id),
                "operations": [
                    {
                        "type": "agent.create",
                        "ref": "$new",
                        "name": "Angebotsschreiber",
                        "roleTitle": "Angebote",
                        "mission": "Schreibt Angebote aus neuen Anfragen.",
                    },
                    {
                        "type": "agent.model.switch",
                        "agentRef": "$new",
                        "modelConfigId": str(office.model_id),
                    },
                ],
            }
        ],
    }
    payload["flow"] = {"spec": spec or _spec(office, _agent_stage("quote", "new:quoter"))}
    return payload


async def _proposals(db: Any) -> list[CopilotProposal]:
    return list((await db.execute(select(CopilotProposal))).scalars().all())


@pytest.mark.asyncio
@pytest.mark.parametrize("tool", TOOLS)
async def test_each_tool_is_refused_on_a_messenger_turn(
    app_session: AppSessionFactory, tool: str
) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        office = await builder_office(db, tenant)
        run, task = await _run(db, office, chat_mode="agent", door="telegram")
        args = {"spec": _spec(office)} if tool == "check_flow" else {}
        if tool == "propose_solution":
            args = _solution(office)
        outcome = await _call(db, office, run, task, tool, **args)
        assert outcome.output.startswith("ERROR"), outcome.output
        assert await _proposals(db) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("tool", TOOLS)
async def test_each_tool_acts_only_for_the_sessions_own_member(
    app_session: AppSessionFactory, tool: str
) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        office = await builder_office(db, tenant)
        run, task = await _run(db, office, chat_mode="agent", originating_operator="lead")
        args = _solution(office) if tool == "propose_solution" else {}
        if tool == "check_flow":
            args = {"spec": _spec(office)}
        outcome = await _call(db, office, run, task, tool, **args)
        assert outcome.output.startswith("ERROR"), outcome.output
        assert await _proposals(db) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("tool", TOOLS)
async def test_each_tool_is_the_copilots_only(app_session: AppSessionFactory, tool: str) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        office = await builder_office(db, tenant)
        run, task = await _run(db, office, chat_mode="agent")
        plain = await _agent(db, office, "Lena", office.department_id)
        outcome = await _call(db, office, run, task, tool, agent=plain)
        assert outcome.output.startswith("ERROR"), outcome.output


@pytest.mark.asyncio
@pytest.mark.parametrize("tool", TOOLS)
async def test_each_tool_is_refused_under_summarise(
    app_session: AppSessionFactory, tool: str
) -> None:
    """The dispatch refuses it too, not only the PEP."""
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        office = await builder_office(db, tenant)
        run, task = await _run(db, office, chat_mode="summarise")
        args = _solution(office) if tool == "propose_solution" else {}
        outcome = await _call(db, office, run, task, tool, **args)
        assert outcome.output.startswith("ERROR"), outcome.output
        assert await _proposals(db) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", [None, "plan"])
async def test_propose_solution_needs_agent_mode(
    app_session: AppSessionFactory, mode: str | None
) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        office = await builder_office(db, tenant)
        ctx = {"chat_mode": mode} if mode else {}
        run, task = await _run(db, office, **ctx)
        outcome = await _call(db, office, run, task, "propose_solution", **_solution(office))
        assert outcome.output.startswith("ERROR"), outcome.output
        assert await _proposals(db) == []


@pytest.mark.asyncio
async def test_propose_solution_puts_a_solution_card_on_the_answer(
    app_session: AppSessionFactory,
) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        office = await builder_office(db, tenant)
        run, task = await _run(db, office, chat_mode="agent")
        outcome = await _call(db, office, run, task, "propose_solution", **_solution(office))
        assert not outcome.output.startswith("ERROR"), outcome.output
        (proposal,) = await _proposals(db)
        assert proposal.kind == "solution" and proposal.created_by == "admin"
        await db.refresh(run)
        assert run.context["solution_proposal_id"] == str(proposal.id)

        run.state = "done"
        await record_assistant_reply(db, run=run, output="Hier ist dein Angebotsprozess.")
        reply = (
            await db.execute(select(m.ChatMessage).where(m.ChatMessage.role == "assistant"))
        ).scalar_one()
        assert reply.parts == [{"type": "solution", "proposalId": str(proposal.id)}]
        await db.refresh(run)
        assert run.context.get("solution_proposal_id") is None, "consumed"


@pytest.mark.asyncio
async def test_propose_solution_refuses_an_invalid_flow_and_stores_nothing(
    app_session: AppSessionFactory,
) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        office = await builder_office(db, tenant)
        run, task = await _run(db, office, chat_mode="agent")
        spec = _spec(
            office,
            _agent_stage("a", "new:quoter", after="b.completed"),
            _agent_stage("b", "new:quoter", after="a.completed"),
        )
        outcome = await _call(db, office, run, task, "propose_solution", **_solution(office, spec))
        assert outcome.output.startswith("ERROR"), outcome.output
        assert "invalid_spec" in outcome.output and "part 'flow'" in outcome.output
        assert "propose_solution again" in outcome.output
        assert await _proposals(db) == []
        await db.refresh(run)
        assert run.context.get("solution_proposal_id") is None


@pytest.mark.asyncio
async def test_propose_solution_refuses_junk_readably(app_session: AppSessionFactory) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        office = await builder_office(db, tenant)
        run, task = await _run(db, office, chat_mode="agent")
        outcome = await _call(db, office, run, task, "propose_solution", summary="x", oops=1)
        assert outcome.output.startswith("ERROR"), outcome.output
        assert "unknown_field" in outcome.output
        assert await _proposals(db) == []


@pytest.mark.asyncio
async def test_propose_solution_works_with_the_members_own_authority(
    app_session: AppSessionFactory,
) -> None:
    """The employee (a viewer seat in Buchhaltung) cannot see Entwicklung: a
    part placed there is refused as unknown, not proposed on their behalf."""
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        office = await builder_office(db, tenant)
        run, task = await _run(db, office, seat=office.employee, role="member", chat_mode="agent")
        payload = _solution(office)
        payload["agents"][0]["department"] = str(office.other_department_id)
        outcome = await _call(db, office, run, task, "propose_solution", **payload)
        assert outcome.output.startswith("ERROR"), outcome.output
        assert "department_unknown" in outcome.output
        assert await _proposals(db) == []


# -- check_flow ------------------------------------------------------------------


async def _parity_cases(db: Any, office: BuilderOffice) -> dict[str, dict[str, Any]]:
    agent = await _agent(db, office, "Preisprüfer", office.department_id)
    return {
        "unknown_agent": _spec(office, _agent_stage("rate", str(uuid.uuid4()))),
        "unknown_handoff_type": _spec(
            office,
            {
                "id": "send",
                "kind": "handoff",
                "handoff": {
                    "type": f"nope.{uuid.uuid4().hex[:6]}",
                    "to_department_id": str(office.other_department_id),
                },
            },
        ),
        "bad_condition": _spec(
            office,
            _agent_stage("rate", str(agent.id)),
            _agent_stage("check", str(agent.id), after="rate.completed", condition="$.x ~ 5"),
        ),
        "cycle": _spec(
            office,
            _agent_stage("a", str(agent.id), after="b.completed"),
            _agent_stage("b", str(agent.id), after="a.completed"),
        ),
        "undeclared_new_agent": _spec(office, _agent_stage("rate", "new:ghost")),
        "valid": _spec(office, _agent_stage("rate", str(agent.id))),
    }


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case",
    ["unknown_agent", "unknown_handoff_type", "bad_condition", "cycle", "undeclared_new_agent"],
)
async def test_check_flow_gives_the_dry_runs_verdict(
    app_session: AppSessionFactory, case: str
) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        office = await builder_office(db, tenant)
        spec = (await _parity_cases(db, office))[case]
        run, task = await _run(db, office, chat_mode="agent")
        outcome = await _call(db, office, run, task, "check_flow", spec=spec)
        member = await db.get(m.OrgMember, office.admin.member_id)
        issues = await validate_flow_spec(
            db,
            spec,
            principal=Principal(subject="admin", tenant_id=tenant, role="org_admin"),
            member=member,
        )
        assert issues, case
        assert "would refuse" in outcome.output, outcome.output
        for issue in issues:
            assert f"{issue.code}: {issue.message}" in outcome.output, (case, outcome.output)


@pytest.mark.asyncio
async def test_check_flow_accepts_what_publishing_accepts(app_session: AppSessionFactory) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        office = await builder_office(db, tenant)
        spec = (await _parity_cases(db, office))["valid"]
        run, task = await _run(db, office, chat_mode="agent")
        outcome = await _call(db, office, run, task, "check_flow", spec=spec)
        assert outcome.output.startswith("No issues"), outcome.output


@pytest.mark.asyncio
async def test_check_flow_counts_declared_new_agents(app_session: AppSessionFactory) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        office = await builder_office(db, tenant)
        run, task = await _run(db, office, chat_mode="agent")
        spec = _spec(office, _agent_stage("quote", "new:quoter"))
        declared = await _call(
            db,
            office,
            run,
            task,
            "check_flow",
            spec=spec,
            newAgents={"quoter": str(office.department_id)},
        )
        assert declared.output.startswith("No issues"), declared.output
        in_new_department = await _call(
            db, office, run, task, "check_flow", spec=spec, newAgents={"quoter": "newdept:sales"}
        )
        assert in_new_department.output.startswith("No issues"), in_new_department.output
        undeclared = await _call(db, office, run, task, "check_flow", spec=spec)
        assert "unknown_new_agent" in undeclared.output


@pytest.mark.asyncio
async def test_check_flow_uses_the_members_own_start_reach(
    app_session: AppSessionFactory,
) -> None:
    """The employee may start no agent in Entwicklung: the same spec that is
    fine for the admin is refused for them."""
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        office = await builder_office(db, tenant)
        other = await _agent(db, office, "Entwickler", office.other_department_id)
        spec = _spec(office, _agent_stage("dev", str(other.id)))
        run, task = await _run(db, office, seat=office.employee, role="member", chat_mode="agent")
        outcome = await _call(db, office, run, task, "check_flow", spec=spec)
        assert "agent_not_startable" in outcome.output, outcome.output


@pytest.mark.asyncio
async def test_check_flow_refuses_a_spec_that_is_no_object(app_session: AppSessionFactory) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        office = await builder_office(db, tenant)
        run, task = await _run(db, office, chat_mode="agent")
        outcome = await _call(db, office, run, task, "check_flow", spec="stages: []")
        assert outcome.output.startswith("ERROR"), outcome.output
        bad_refs = await _call(
            db, office, run, task, "check_flow", spec=_spec(office), newAgents=["x"]
        )
        assert bad_refs.output.startswith("ERROR"), bad_refs.output


# -- solution_options ------------------------------------------------------------


@pytest.mark.asyncio
async def test_solution_options_adds_handoff_types_to_the_builders_overview(
    app_session: AppSessionFactory,
) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        office = await builder_office(db, tenant)
        db.add(m.HandoffType(tenant_id=tenant, name="deal.handover", payload_schema={}))
        await db.flush()
        run, task = await _run(db, office, chat_mode="agent")
        outcome = await _call(db, office, run, task, "solution_options")
        assert not outcome.output.startswith("ERROR"), outcome.output
        assert "Buchhaltung" in outcome.output and str(office.model_id) in outcome.output
        assert str(office.skill_version_id) in outcome.output
        assert "deal.handover" in outcome.output
        assert '<solution_options nonce="' in outcome.output, "tenant data is fenced"


@pytest.mark.asyncio
async def test_solution_options_lists_agents_with_skills_and_whether_they_start(
    app_session: AppSessionFactory,
) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        office = await builder_office(db, tenant)
        mine = await _agent(db, office, "Rechnungsprüfer", office.department_id)
        db.add(
            m.SkillAssignment(
                tenant_id=tenant, agent_id=mine.id, skill_version_id=office.skill_version_id
            )
        )
        other = await _agent(db, office, "Entwickler", office.other_department_id)
        await db.flush()

        run, task = await _run(db, office, chat_mode="agent")
        admin = await _call(db, office, run, task, "solution_options", section="agents")
        assert not admin.output.startswith("ERROR"), admin.output
        line = next(row for row in admin.output.splitlines() if str(mine.id) in row)
        assert "Rechnungsprüfer" in line and "Rechnungen prüfen" in line and "Buchhaltung" in line
        assert "starts: yes" in line
        assert str(other.id) in admin.output

        run, task = await _run(db, office, seat=office.employee, role="member", chat_mode="agent")
        employee = await _call(db, office, run, task, "solution_options", section="agents")
        assert str(other.id) not in employee.output, "never an agent they cannot see"


@pytest.mark.asyncio
async def test_solution_options_lists_flows_and_shows_one_flows_current_spec(
    app_session: AppSessionFactory,
) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        office = await builder_office(db, tenant)
        agent = await _agent(db, office, "Preisprüfer", office.department_id)
        spec = _spec(office, _agent_stage("rate", str(agent.id)))
        flow = m.Flow(tenant_id=tenant, name="Angebote")
        db.add(flow)
        await db.flush()
        version = m.FlowVersion(
            tenant_id=tenant,
            flow_id=flow.id,
            semver="1.2.0",
            spec=spec,
            artifact_hash=uuid.uuid4().bytes,
        )
        db.add(version)
        await db.flush()
        flow.current_version_id = version.id
        archived = m.Flow(tenant_id=tenant, name="Alt", archived_at=version.created_at)
        db.add(archived)
        await db.flush()

        run, task = await _run(db, office, chat_mode="agent")
        listing = await _call(db, office, run, task, "solution_options", section="flows")
        assert not listing.output.startswith("ERROR"), listing.output
        line = next(row for row in listing.output.splitlines() if str(flow.id) in row)
        assert "Angebote" in line and "1.2.0" in line and "1 stage" in line
        assert str(archived.id) not in listing.output

        one = await _call(
            db, office, run, task, "solution_options", section="flows", flowId=str(flow.id)
        )
        assert '"rate"' in one.output and str(agent.id) in one.output, one.output
        assert "1.2.0" in one.output

        run, task = await _run(db, office, seat=office.employee, role="member", chat_mode="agent")
        hidden = await _call(db, office, run, task, "solution_options", section="flows")
        assert str(flow.id) not in hidden.output, "flows need flow:view"


@pytest.mark.asyncio
async def test_solution_options_refuses_an_unknown_section(app_session: AppSessionFactory) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        office = await builder_office(db, tenant)
        run, task = await _run(db, office, chat_mode="agent")
        outcome = await _call(db, office, run, task, "solution_options", section="secrets")
        assert outcome.output.startswith("ERROR"), outcome.output

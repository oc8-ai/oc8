"""The Copilot's solution tools: `solution_options` (what a solution may use),
`check_flow` (the flow dry run) and `propose_solution` (one card for new
departments, agents, changes and a flow) -- the builder's door, session and
mode checks, and the person's own authority."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Any

import pytest
from sqlalchemy import select

from oc8 import models as m
from oc8.agent.assistant import _MISSION
from oc8.agent.control_tools import BUILDER_TOOL_NAMES, CONTROL_TOOL_SCHEMAS, offered_tools
from oc8.agent.engine import _authorize
from oc8.agent.harness.stages.b_risk_tier import CONTROL_TOOL_TIERS
from oc8.agent.harness.stages.c_spill import SPILL_THRESHOLD_CHARS
from oc8.agent.rehearsal import SAFE_CONTROL_TOOLS, SIMULATED_CONTROL_TOOLS
from oc8.agents.versioning import publish_version
from oc8.auth.principal import Principal
from oc8.authz.pdp import Effect
from oc8.authz.permissions import RUN_START
from oc8.chat.modes import AGENT, MODES, WRITING_CONTROL_TOOLS, mode_refusal
from oc8.chat.service import record_assistant_reply
from oc8.collab.flow_validation import validate_flow_spec
from oc8.copilot.builder_tools import execute_builder_tool
from oc8.copilot.models import CopilotProposal
from oc8.copilot.solutions import MAX_FLOW_STAGES, MAX_PAYLOAD_BYTES
from oc8.edition.tools import CORE_PART_TYPES, clean_parts
from oc8.modelrouter import NeutralTool, ToolCall
from tests.conftest import AppSessionFactory
from tests.copilot.builder_helpers import (
    BuilderOffice,
    builder_office,
    copilot_run,
    flow_agent_stage,
    flow_spec,
    invoice_checker_ops,
    one_agent_solution,
)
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


@pytest.mark.parametrize("door", ["messenger", "followup", None])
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
        "trigger",
    ):
        assert needle in _MISSION, needle
    assert "flow's triggers" in _MISSION


def test_the_propose_solution_description_explains_refs_and_limits() -> None:
    text = CONTROL_TOOL_SCHEMAS["propose_solution"].description
    for needle in ("new:<key>", "newdept:<key>", "30 stages", "10 new agents", "agentChanges"):
        assert needle in text, needle
    flow = CONTROL_TOOL_SCHEMAS["propose_solution"].parameters["properties"]["flow"]
    assert "triggers" in flow["properties"]
    assert "switched off" in flow["properties"]["triggers"]["description"]
    sections = CONTROL_TOOL_SCHEMAS["solution_options"].parameters["properties"]["section"]
    assert "triggers" in sections["enum"]


# -- Dispatch --------------------------------------------------------------------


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
        run, task = await copilot_run(db, office, chat_mode="agent", door="messenger")
        args = {"spec": flow_spec(office)} if tool == "check_flow" else {}
        if tool == "propose_solution":
            args = one_agent_solution(office)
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
        run, task = await copilot_run(
            db, office, chat_mode="agent", originating_operator="lead", for_member=str(uuid.uuid4())
        )
        args = one_agent_solution(office) if tool == "propose_solution" else {}
        if tool == "check_flow":
            args = {"spec": flow_spec(office)}
        outcome = await _call(db, office, run, task, tool, **args)
        assert outcome.output.startswith("ERROR"), outcome.output
        assert await _proposals(db) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("tool", TOOLS)
async def test_each_tool_is_the_copilots_only(app_session: AppSessionFactory, tool: str) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        office = await builder_office(db, tenant)
        run, task = await copilot_run(db, office, chat_mode="agent")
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
        run, task = await copilot_run(db, office, chat_mode="summarise")
        args = one_agent_solution(office) if tool == "propose_solution" else {}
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
        run, task = await copilot_run(db, office, **ctx)
        outcome = await _call(
            db, office, run, task, "propose_solution", **one_agent_solution(office)
        )
        assert outcome.output.startswith("ERROR"), outcome.output
        assert await _proposals(db) == []


@pytest.mark.asyncio
async def test_propose_solution_puts_a_solution_card_on_the_answer(
    app_session: AppSessionFactory,
) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        office = await builder_office(db, tenant)
        run, task = await copilot_run(db, office, chat_mode="agent")
        outcome = await _call(
            db, office, run, task, "propose_solution", **one_agent_solution(office)
        )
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
        run, task = await copilot_run(db, office, chat_mode="agent")
        spec = flow_spec(
            office,
            flow_agent_stage("a", "new:quoter", after="b.completed"),
            flow_agent_stage("b", "new:quoter", after="a.completed"),
        )
        outcome = await _call(
            db, office, run, task, "propose_solution", **one_agent_solution(office, spec)
        )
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
        run, task = await copilot_run(db, office, chat_mode="agent")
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
        run, task = await copilot_run(
            db, office, seat=office.employee, role="member", chat_mode="agent"
        )
        payload = one_agent_solution(office)
        payload["agents"][0]["department"] = str(office.other_department_id)
        outcome = await _call(db, office, run, task, "propose_solution", **payload)
        assert outcome.output.startswith("ERROR"), outcome.output
        assert "department_unknown" in outcome.output
        assert await _proposals(db) == []


# -- check_flow ------------------------------------------------------------------


async def _parity_cases(db: Any, office: BuilderOffice) -> dict[str, dict[str, Any]]:
    agent = await _agent(db, office, "Preisprüfer", office.department_id)
    return {
        "unknown_agent": flow_spec(office, flow_agent_stage("rate", str(uuid.uuid4()))),
        "unknown_handoff_type": flow_spec(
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
        "bad_condition": flow_spec(
            office,
            flow_agent_stage("rate", str(agent.id)),
            flow_agent_stage("check", str(agent.id), after="rate.completed", condition="$.x ~ 5"),
        ),
        "cycle": flow_spec(
            office,
            flow_agent_stage("a", str(agent.id), after="b.completed"),
            flow_agent_stage("b", str(agent.id), after="a.completed"),
        ),
        "undeclared_new_agent": flow_spec(office, flow_agent_stage("rate", "new:ghost")),
        "valid": flow_spec(office, flow_agent_stage("rate", str(agent.id))),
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
        run, task = await copilot_run(db, office, chat_mode="agent")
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
        run, task = await copilot_run(db, office, chat_mode="agent")
        outcome = await _call(db, office, run, task, "check_flow", spec=spec)
        assert outcome.output.startswith("No issues"), outcome.output


@pytest.mark.asyncio
async def test_check_flow_counts_declared_new_agents(app_session: AppSessionFactory) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        office = await builder_office(db, tenant)
        run, task = await copilot_run(db, office, chat_mode="agent")
        spec = flow_spec(office, flow_agent_stage("quote", "new:quoter"))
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
    fine for the admin is refused for them -- by the agent's id, since they
    may not see the agent, never by its name."""
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        office = await builder_office(db, tenant)
        other = await _agent(db, office, "Entwickler", office.other_department_id)
        spec = flow_spec(office, flow_agent_stage("dev", str(other.id)))
        run, task = await copilot_run(
            db, office, seat=office.employee, role="member", chat_mode="agent"
        )
        outcome = await _call(db, office, run, task, "check_flow", spec=spec)
        assert "agent_not_startable" in outcome.output, outcome.output
        assert "Entwickler" not in outcome.output, outcome.output
        assert f"may not start the agent {other.id}" in outcome.output, outcome.output


async def _may_start_runs(db: Any, office: BuilderOffice, seat: Any) -> None:
    member = await db.get(m.OrgMember, seat.member_id)
    db.add(m.RolePermission(tenant_id=office.tenant, role_id=member.role_id, permission=RUN_START))
    await db.flush()


async def _toggle_flow_manage(db: Any, office: BuilderOffice, seat: Any) -> None:
    row = (
        await db.execute(
            select(m.OrgMemberDepartment).where(
                m.OrgMemberDepartment.member_id == seat.member_id,
                m.OrgMemberDepartment.department_id == office.department_id,
            )
        )
    ).scalar_one()
    row.flow_manage = True
    await db.flush()


@pytest.mark.asyncio
async def test_check_flow_asks_for_the_right_to_manage_flows_there(
    app_session: AppSessionFactory,
) -> None:
    """Publishing refuses a seat without Manage flows in the spec's From
    department (403 flow_department_forbidden): the dry run says so instead
    of promising that publishing would accept it."""
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        office = await builder_office(db, tenant)
        agent = await _agent(db, office, "Preisprüfer", office.department_id)
        spec = flow_spec(office, flow_agent_stage("rate", str(agent.id)))
        await _may_start_runs(db, office, office.lead)
        run, task = await copilot_run(
            db, office, seat=office.lead, role="member", chat_mode="agent"
        )
        refused = await _call(db, office, run, task, "check_flow", spec=spec)
        assert "would refuse" in refused.output, refused.output
        assert "flow_department_forbidden" in refused.output, refused.output
        assert "Buchhaltung" in refused.output, refused.output

        await _toggle_flow_manage(db, office, office.lead)
        allowed = await _call(db, office, run, task, "check_flow", spec=spec)
        assert allowed.output.startswith("No issues"), allowed.output


@pytest.mark.asyncio
async def test_check_flow_asks_for_the_right_in_the_edited_flows_department(
    app_session: AppSessionFactory,
) -> None:
    """An edit moves the flow out of its current department: publishing
    needs management rights there too, which the lead lacks -- and the
    department they cannot see stays unnamed."""
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        office = await builder_office(db, tenant)
        await _toggle_flow_manage(db, office, office.lead)
        await _may_start_runs(db, office, office.lead)
        agent = await _agent(db, office, "Preisprüfer", office.department_id)
        spec = flow_spec(office, flow_agent_stage("rate", str(agent.id)))
        flow = await _flow(db, office, spec)
        flow.name = spec["id"]
        version = await db.get(m.FlowVersion, flow.current_version_id)
        version.department_id = office.other_department_id
        await db.flush()
        run, task = await copilot_run(
            db, office, seat=office.lead, role="member", chat_mode="agent"
        )
        by_id = await _call(db, office, run, task, "check_flow", spec=spec, flowId=str(flow.id))
        assert "flow_department_forbidden" in by_id.output, by_id.output
        assert "Entwicklung" not in by_id.output, by_id.output
        by_name = await _call(db, office, run, task, "check_flow", spec=spec)
        assert "flow_department_forbidden" in by_name.output, by_name.output


@pytest.mark.asyncio
async def test_check_flow_refuses_a_spec_that_is_no_object(app_session: AppSessionFactory) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        office = await builder_office(db, tenant)
        run, task = await copilot_run(db, office, chat_mode="agent")
        outcome = await _call(db, office, run, task, "check_flow", spec="stages: []")
        assert outcome.output.startswith("ERROR"), outcome.output
        bad_refs = await _call(
            db, office, run, task, "check_flow", spec=flow_spec(office), newAgents=["x"]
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
        run, task = await copilot_run(db, office, chat_mode="agent")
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

        run, task = await copilot_run(db, office, chat_mode="agent")
        admin = await _call(db, office, run, task, "solution_options", section="agents")
        assert not admin.output.startswith("ERROR"), admin.output
        line = next(row for row in admin.output.splitlines() if str(mine.id) in row)
        assert "Rechnungsprüfer" in line and "Rechnungen prüfen" in line and "Buchhaltung" in line
        assert "starts: yes" in line
        assert str(other.id) in admin.output

        run, task = await copilot_run(
            db, office, seat=office.employee, role="member", chat_mode="agent"
        )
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
        spec = flow_spec(office, flow_agent_stage("rate", str(agent.id)))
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

        run, task = await copilot_run(db, office, chat_mode="agent")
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

        run, task = await copilot_run(
            db, office, seat=office.employee, role="member", chat_mode="agent"
        )
        hidden = await _call(db, office, run, task, "solution_options", section="flows")
        assert str(flow.id) not in hidden.output, "flows need flow:view"


@pytest.mark.asyncio
async def test_solution_options_lists_trigger_kinds_events_and_sources(
    app_session: AppSessionFactory,
) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        office = await builder_office(db, tenant)
        agent = await _agent(db, office, "Preisprüfer", office.department_id)
        flow = m.Flow(tenant_id=tenant, name="Angebote")
        db.add(flow)
        await db.flush()
        run, task = await copilot_run(db, office, chat_mode="agent")
        listing = await _call(db, office, run, task, "solution_options", section="triggers")
        out = listing.output
        assert not out.startswith("ERROR"), out
        for needle in ("cron", "webhook", "agent_run.finished", "flow_run.finished", "off"):
            assert needle in out, needle
        assert "signal.received" not in out
        line = next(row for row in out.splitlines() if str(agent.id) in row)
        assert "Preisprüfer" in line
        assert str(flow.id) in out
        assert '<solution_options nonce="' in out, "tenant data is fenced"

        run, task = await copilot_run(
            db, office, seat=office.employee, role="member", chat_mode="agent"
        )
        hidden = await _call(db, office, run, task, "solution_options", section="triggers")
        assert str(flow.id) not in hidden.output, "flows need flow:view"


@pytest.mark.asyncio
async def test_propose_solution_names_the_triggers_that_cannot_be_created(
    app_session: AppSessionFactory,
) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        office = await builder_office(db, tenant)
        run, task = await copilot_run(db, office, chat_mode="agent")
        solution = one_agent_solution(office)
        solution["flow"]["triggers"] = [{"kind": "cron", "cronExpression": "nie"}]
        outcome = await _call(db, office, run, task, "propose_solution", **solution)
        assert not outcome.output.startswith("ERROR"), outcome.output
        assert "trigger 1 cannot be created" in outcome.output
        assert "switched off" in outcome.output


@pytest.mark.asyncio
async def test_solution_options_refuses_an_unknown_section(app_session: AppSessionFactory) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        office = await builder_office(db, tenant)
        run, task = await copilot_run(db, office, chat_mode="agent")
        outcome = await _call(db, office, run, task, "solution_options", section="secrets")
        assert outcome.output.startswith("ERROR"), outcome.output


# -- One open card per chat --------------------------------------------------------


async def _reply_parts(db: Any, run: m.AgentRun) -> list[dict[str, Any]]:
    run.state = "done"
    await record_assistant_reply(db, run=run, output="Hier ist dein Vorschlag.")
    reply = (
        await db.execute(
            select(m.ChatMessage).where(
                m.ChatMessage.role == "assistant", m.ChatMessage.run_id == run.id
            )
        )
    ).scalar_one()
    return list(reply.parts or [])


@pytest.mark.asyncio
async def test_a_solution_supersedes_the_open_builder_draft(
    app_session: AppSessionFactory,
) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        office = await builder_office(db, tenant)
        first, task = await copilot_run(db, office, chat_mode="agent")
        built = await _call(
            db, office, first, task, "propose_agent", operations=invoice_checker_ops(office)
        )
        assert not built.output.startswith("ERROR"), built.output
        second, task = await copilot_run(db, office, chat_mode="agent")
        solved = await _call(
            db, office, second, task, "propose_solution", **one_agent_solution(office)
        )
        assert not solved.output.startswith("ERROR"), solved.output
        by_kind = {p.kind: p.status for p in await _proposals(db)}
        assert by_kind == {"agent_builder": "superseded", "solution": "draft"}


@pytest.mark.asyncio
async def test_a_builder_proposal_supersedes_the_open_solution_draft(
    app_session: AppSessionFactory,
) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        office = await builder_office(db, tenant)
        first, task = await copilot_run(db, office, chat_mode="agent")
        solved = await _call(
            db, office, first, task, "propose_solution", **one_agent_solution(office)
        )
        assert not solved.output.startswith("ERROR"), solved.output
        second, task = await copilot_run(db, office, chat_mode="agent")
        built = await _call(
            db, office, second, task, "propose_agent", operations=invoice_checker_ops(office)
        )
        assert not built.output.startswith("ERROR"), built.output
        by_kind = {p.kind: p.status for p in await _proposals(db)}
        assert by_kind == {"agent_builder": "draft", "solution": "superseded"}


@pytest.mark.asyncio
@pytest.mark.parametrize("order", ["builder_first", "solution_first"])
async def test_both_cards_in_one_turn_show_only_the_open_one(
    app_session: AppSessionFactory, order: str
) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        office = await builder_office(db, tenant)
        run, task = await copilot_run(db, office, chat_mode="agent")
        calls = [
            ("propose_agent", {"operations": invoice_checker_ops(office)}),
            ("propose_solution", one_agent_solution(office)),
        ]
        if order == "solution_first":
            calls.reverse()
        for name, args in calls:
            outcome = await _call(db, office, run, task, name, **args)
            assert not outcome.output.startswith("ERROR"), outcome.output
        (open_card,) = [p for p in await _proposals(db) if p.status == "draft"]
        expected = "solution" if order == "builder_first" else "agent_builder"
        assert open_card.kind == expected
        parts = await _reply_parts(db, run)
        assert parts == [{"type": expected, "proposalId": str(open_card.id)}]
        await db.refresh(run)
        assert run.context.get("builder_proposal_id") is None
        assert run.context.get("solution_proposal_id") is None


# -- Bounds ------------------------------------------------------------------------


async def _flow(db: Any, office: BuilderOffice, spec: dict[str, Any]) -> m.Flow:
    flow = m.Flow(tenant_id=office.tenant, name=f"Flow {uuid.uuid4().hex[:6]}")
    db.add(flow)
    await db.flush()
    version = m.FlowVersion(
        tenant_id=office.tenant,
        flow_id=flow.id,
        semver="1.0.0",
        spec=spec,
        artifact_hash=uuid.uuid4().bytes,
    )
    db.add(version)
    await db.flush()
    flow.current_version_id = version.id
    await db.flush()
    return flow


def _chain(office: BuilderOffice, agent_id: str, count: int, text: str = "x") -> dict[str, Any]:
    stages = [
        flow_agent_stage(f"s{i}", agent_id, **({"after": f"s{i - 1}.completed"} if i else {}))
        for i in range(count)
    ]
    for stage in stages:
        stage["agent"]["instruction"] = text
    return flow_spec(office, *stages)


@pytest.mark.asyncio
async def test_a_flow_beyond_the_stage_limit_is_shown_as_an_outline(
    app_session: AppSessionFactory,
) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        office = await builder_office(db, tenant)
        agent = await _agent(db, office, "Preisprüfer", office.department_id)
        flow = await _flow(db, office, _chain(office, str(agent.id), MAX_FLOW_STAGES + 1))
        run, task = await copilot_run(db, office, chat_mode="agent")
        outcome = await _call(
            db, office, run, task, "solution_options", section="flows", flowId=str(flow.id)
        )
        assert "cannot be changed through a solution" in outcome.output, outcome.output
        assert f"s1 | agent | {agent.id} | s0.completed | -" in outcome.output
        assert '"instruction"' not in outcome.output, "no spec, only its outline"


@pytest.mark.asyncio
async def test_a_spec_too_large_to_show_is_outlined_within_the_budget(
    app_session: AppSessionFactory,
) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        office = await builder_office(db, tenant)
        agent = await _agent(db, office, "Preisprüfer", office.department_id)
        flow = await _flow(db, office, _chain(office, str(agent.id), 5, "Prüfe " * 400))
        run, task = await copilot_run(db, office, chat_mode="agent")
        outcome = await _call(
            db, office, run, task, "solution_options", section="flows", flowId=str(flow.id)
        )
        assert "too large to edit here" in outcome.output, outcome.output
        assert f"s4 | agent | {agent.id} | s3.completed | -" in outcome.output
        assert len(outcome.output) <= SPILL_THRESHOLD_CHARS


@pytest.mark.asyncio
async def test_a_stored_spec_without_a_stage_list_still_lists(
    app_session: AppSessionFactory,
) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        office = await builder_office(db, tenant)
        odd = await _flow(db, office, {"id": "odd", "version": "1.0.0", "stages": {}})
        run, task = await copilot_run(db, office, chat_mode="agent")
        outcome = await _call(db, office, run, task, "solution_options", section="flows")
        line = next(row for row in outcome.output.splitlines() if str(odd.id) in row)
        assert line.endswith("| - | may change: yes"), line


@pytest.mark.asyncio
@pytest.mark.parametrize("flow_id", ["nope", "unknown"])
async def test_a_bad_flow_id_is_refused(app_session: AppSessionFactory, flow_id: str) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        office = await builder_office(db, tenant)
        run, task = await copilot_run(db, office, chat_mode="agent")
        value = str(uuid.uuid4()) if flow_id == "unknown" else flow_id
        outcome = await _call(
            db, office, run, task, "solution_options", section="flows", flowId=value
        )
        assert outcome.output.startswith("ERROR"), outcome.output


@pytest.mark.asyncio
async def test_check_flow_names_the_stage_limit_and_refuses_an_oversized_spec(
    app_session: AppSessionFactory,
) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        office = await builder_office(db, tenant)
        agent = await _agent(db, office, "Preisprüfer", office.department_id)
        run, task = await copilot_run(db, office, chat_mode="agent")
        long = await _call(
            db,
            office,
            run,
            task,
            "check_flow",
            spec=_chain(office, str(agent.id), MAX_FLOW_STAGES + 1),
        )
        assert "too_many_stages" in long.output, long.output
        huge = _chain(office, str(agent.id), 2)
        huge["stages"][0]["title"] = "x" * (MAX_PAYLOAD_BYTES + 1)
        oversized = await _call(db, office, run, task, "check_flow", spec=huge)
        assert oversized.output.startswith("ERROR") and "larger than" in oversized.output


@pytest.mark.asyncio
async def test_a_cut_list_names_the_tool_that_narrows_it(app_session: AppSessionFactory) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        office = await builder_office(db, tenant)
        db.add_all(
            [
                m.Agent(
                    tenant_id=tenant,
                    department_id=office.department_id,
                    name=f"Agent mit einem recht langen Namen {i:03d}",
                    status="idle",
                )
                for i in range(120)
            ]
        )
        await db.flush()
        run, task = await copilot_run(db, office, chat_mode="agent")
        outcome = await _call(db, office, run, task, "solution_options", section="agents")
        assert "more: call solution_options with query" in outcome.output, outcome.output[-300:]
        assert "builder_options" not in outcome.output


@pytest.mark.asyncio
async def test_check_flow_names_a_handoff_department_propose_would_refuse(
    app_session: AppSessionFactory,
) -> None:
    """check_flow reports what propose_solution refuses beyond publishing: a
    handoff to an archived department, so the model fixes it first."""
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        office = await builder_office(db, tenant)
        type_name = f"deal.{uuid.uuid4().hex[:6]}"
        db.add(m.HandoffType(tenant_id=tenant, name=type_name, payload_schema={}))
        other = await db.get(m.Department, office.other_department_id)
        assert other is not None
        other.deleted_at = datetime.now(tz=UTC)
        await db.flush()
        spec = flow_spec(
            office,
            {
                "id": "send",
                "kind": "handoff",
                "handoff": {"type": type_name, "to_department_id": str(other.id)},
            },
        )
        run, task = await copilot_run(db, office, chat_mode="agent")
        outcome = await _call(db, office, run, task, "check_flow", spec=spec)
        assert "would refuse" in outcome.output, outcome.output
        assert "handoff_department_unusable: stage 'send'" in outcome.output
        assert "was archived" in outcome.output

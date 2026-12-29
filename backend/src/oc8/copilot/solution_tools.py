"""Executors for the Copilot's solution tools: `solution_options`, `check_flow`
and `propose_solution` (Copilot solution architect).

`execute_builder_tool` runs the door, session and mode checks before it hands
a call here, exactly as for the builder's own tools; everything below acts
with the authority of the member behind the chat (`authority_for_member`),
never the model's. Nothing here publishes or applies: `propose_solution`
stores a card the person applies (`copilot.solutions.apply_solution`).
"""

from __future__ import annotations

import datetime as dt
import json
import uuid
from collections.abc import Mapping
from typing import Any, Final

from sqlalchemy import case, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m
from oc8.agent.control_tools import ControlOutcome
from oc8.agents.repo import agent_runnable_in, start_reach, visible_agents
from oc8.auth.principal import Principal
from oc8.authz.authority import Authority, authority_for_member
from oc8.authz.flow_access import (
    flow_department,
    flow_manage_departments,
    manages_all_flow_triggers,
    may_manage_flow,
    may_manage_flow_triggers_anywhere,
    may_view_flow,
    may_view_flows_anywhere,
    viewable_flow_departments,
)
from oc8.authz.scope import AgentActor, DepartmentScope
from oc8.collab.flow_validation import (
    NEW_DEPARTMENT_PREFIX,
    handoff_department_issues,
    validate_flow_spec,
)
from oc8.copilot.builder_tools import (
    OPTIONS_BUDGET,
    OptionsBlock,
    builder_options_text,
    gather_options,
    matches_query,
    reads_every_agent,
    reads_every_department,
    render_options,
    render_overview,
)
from oc8.copilot.models import CopilotProposal
from oc8.copilot.solution_triggers import TRIGGER_REFUSALS_KEY, spec_department
from oc8.copilot.solutions import (
    MAX_FLOW_STAGES,
    MAX_PAYLOAD_BYTES,
    SolutionInvalid,
    agent_namer,
    create_solution_proposal,
    department_namer,
    flow_manage_refusals,
    named_department,
)
from oc8.copilot.tools import uuid_or_none
from oc8.departments.repo import visible_departments
from oc8.runtime.fencing import fence, one_line
from oc8.runtime.run_context import merge_context

TAG: Final = "solution_options"
OVERVIEW: Final = "overview"
AGENTS: Final = "agents"
FLOWS: Final = "flows"
TRIGGERS: Final = "triggers"
#: builder_options' own sections, answered by it.
BUILDER_SECTIONS: Final = ("tools", "dashboards")
SECTIONS: Final = (OVERVIEW, AGENTS, FLOWS, TRIGGERS, *BUILDER_SECTIONS)

#: How many handoff types the overview names.
_HANDOFF_TYPES_SHOWN: Final = 30
#: How many skills an agent line names.
_SKILLS_SHOWN: Final = 6
#: How many issues one answer lists; the rest are counted.
_ISSUES_SHOWN: Final = 40

_SOLUTION_HEAD: Final = (
    "In a solution a new department is a departments part, named "
    "newdept:<key> by its agents; a new agent is an agents part, named "
    "new:<key> in a flow. Sections: agents (existing agents, their skills and "
    "whether the person may start them), flows (existing flows; flowId shows "
    "one's current spec), triggers (what may start a flow)."
)

#: Losing the open-proposal race to a concurrent call is not the model's fault.
_RETRY: Final = (
    "ERROR: this conversation's solution was being changed at the same moment "
    "(applied or replaced), so nothing was saved. Call propose_solution again "
    "with the same arguments."
)


def _principal(actor: AgentActor, tenant_id: uuid.UUID, token_role: str | None) -> Principal:
    """The member as a request of theirs would carry them (`_find_templates`'
    shape): without a token role only an assigned role counts."""
    return Principal(
        subject=actor.member.subject,
        tenant_id=tenant_id,
        role=token_role or "",
        kind="operator",
        email=actor.member.email,
    )


# -- solution_options -------------------------------------------------------------


async def solution_options_text(
    db: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    actor: AgentActor,
    token_role: str | None,
    section: str = OVERVIEW,
    query: str = "",
    flow_id: uuid.UUID | None = None,
    budget: int = OPTIONS_BUDGET,
    run: m.AgentRun | None = None,
) -> str:
    """What a solution may use, fenced, about `budget` characters (a flow's
    spec is shown whole when it fits, else as an outline). A superset of
    `builder_options_text`: the same lists, plus handoff types, the agents
    the member can see and whether they may start them, and the flows."""
    if section in BUILDER_SECTIONS:
        return await builder_options_text(
            db,
            tenant_id=tenant_id,
            actor=actor,
            token_role=token_role,
            section=section,
            query=query,
            run=run,
        )
    authority = await authority_for_member(db, actor.member, token_role=token_role)
    query = one_line(query, 80) if query else ""
    if section == AGENTS:
        return await _agents_text(db, actor=actor, authority=authority, query=query, budget=budget)
    if section == TRIGGERS:
        return await _triggers_text(
            db, tenant_id=tenant_id, actor=actor, authority=authority, query=query, budget=budget
        )
    if section == FLOWS:
        if flow_id is not None:
            return await _flow_text(
                db,
                tenant_id=tenant_id,
                authority=authority,
                scope=actor.scope,
                flow_id=flow_id,
                budget=budget,
            )
        return await _flows_text(
            db,
            tenant_id=tenant_id,
            authority=authority,
            scope=actor.scope,
            query=query,
            budget=budget,
        )
    options = await gather_options(
        db, tenant_id=tenant_id, actor=actor, authority=authority, with_tools=True
    )
    names = list(
        (
            await db.execute(
                select(m.HandoffType.name)
                .where(m.HandoffType.tenant_id == tenant_id)
                .order_by(m.HandoffType.name)
            )
        ).scalars()
    )
    shown = [one_line(n, 60) for n in names if matches_query(query, n)][:_HANDOFF_TYPES_SHOWN]
    more = len(names) - len(shown)
    handoffs = "Handoff types (handoff stages): " + (", ".join(shown) or "none registered")
    if more > 0 and not query:
        handoffs += f" (+{more} more)"
    return render_overview(options, query, budget, tag=TAG, extra=(_SOLUTION_HEAD, handoffs))


async def _agents_text(
    db: AsyncSession, *, actor: AgentActor, authority: Authority, query: str, budget: int
) -> str:
    """Every agent the member can see (`agent:view`, as the builder's
    dashboards section), with its department, skills and whether the member
    may start it -- the run route's own answer, which a flow's agent stage
    asks again (`agent_runnable_in`)."""
    agents, _total = await visible_agents(
        db, scope=actor.scope, tenant_wide=reads_every_agent(authority)
    )
    agents = [a for a in agents if not a.is_tenant_assistant]
    reach = await start_reach(db, authority=authority, scope=actor.scope)
    # Department names through the scoped repository: one the member cannot
    # see reads as "-".
    departments, _count = await visible_departments(
        db, scope=actor.scope, tenant_wide=reads_every_department(authority)
    )
    department_names = {dept.id: dept.name for dept in departments}
    skills: dict[uuid.UUID, list[str]] = {}
    if agents:
        assigned = await db.execute(
            select(m.SkillAssignment.agent_id, m.Skill.name)
            .join(m.SkillVersion, m.SkillVersion.id == m.SkillAssignment.skill_version_id)
            .join(m.Skill, m.Skill.id == m.SkillVersion.skill_id)
            .where(
                m.SkillAssignment.agent_id.in_([a.id for a in agents]),
                m.SkillAssignment.enabled.is_(True),
            )
            .order_by(m.Skill.name)
        )
        for agent_id, name in assigned.all():
            if agent_id is not None:
                skills.setdefault(agent_id, []).append(one_line(name, 60))
    lines = []
    for agent in sorted(agents, key=lambda a: a.name.lower()):
        dept = department_names.get(agent.department_id, "-")
        own = skills.get(agent.id, [])
        if not matches_query(query, agent.name, agent.role_title, dept, *own):
            continue
        listed = ", ".join(own[:_SKILLS_SHOWN]) or "-"
        if len(own) > _SKILLS_SHOWN:
            listed += f" (+{len(own) - _SKILLS_SHOWN} more)"
        starts = "yes" if agent_runnable_in(reach, agent) else "no"
        lines.append(
            f"- {agent.id} | {one_line(agent.name, 80)} | {one_line(agent.role_title, 60) or '-'} "
            f"| {one_line(dept, 80)} | starts: {starts} | skills: {listed}"
        )
    head = [f"Filtered by query: {query}"] if query else []
    block: OptionsBlock = (
        "Agents (agentId | name | role | department | may the person start it | skills). "
        "A flow may run only agents with starts: yes:",
        lines,
        True,
    )
    return render_options(head, [block], [], budget, tag=TAG)


_NO_FLOWS: Final = "This person may not see flows; propose a new flow instead."
_NO_FLOW: Final = "ERROR: no such flow; pick a flowId from solution_options, section flows"


def _seen_flows(stmt: Any, authority: Authority, scope: DepartmentScope) -> Any:
    """`stmt` (over `Flow` joined to its current `FlowVersion`) narrowed to the
    flows the person may see (`may_view_flow`), in the statement, so a flow
    they may not see is never read. None when they see none."""
    departments = viewable_flow_departments(authority, scope)
    if departments is None:
        return stmt
    if not departments:
        return None
    return stmt.where(m.FlowVersion.department_id.in_(departments))


async def _flows_text(
    db: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    authority: Authority,
    scope: DepartmentScope,
    query: str,
    budget: int,
) -> str:
    """The flows the person may see (`may_view_flow` by each one's owning
    department), and whether they may change one (`may_manage_flow`)."""
    if not may_view_flows_anywhere(authority, scope):
        return fence(_NO_FLOWS, tag=TAG)
    stmt = _seen_flows(
        select(
            m.Flow.id,
            m.Flow.name,
            m.FlowVersion.semver,
            m.FlowVersion.department_id,
            # Counted only where `stages` is an array: jsonb_array_length
            # raises on anything else, and a stored spec is not re-parsed here.
            case(
                (
                    func.jsonb_typeof(m.FlowVersion.spec["stages"]) == "array",
                    func.jsonb_array_length(m.FlowVersion.spec["stages"]),
                ),
                else_=None,
            ),
        )
        .outerjoin(m.FlowVersion, m.FlowVersion.id == m.Flow.current_version_id)
        .where(m.Flow.tenant_id == tenant_id, m.Flow.archived_at.is_(None))
        .order_by(m.Flow.name),
        authority,
        scope,
    )
    lines = []
    for flow_id, name, semver, owner, stages in (
        (await db.execute(stmt)).all() if stmt is not None else []
    ):
        if not matches_query(query, name):
            continue
        count = f"{stages} stage{'' if stages == 1 else 's'}" if stages is not None else "-"
        changes = "yes" if may_manage_flow(authority, scope, owner) else "no"
        lines.append(
            f"- {flow_id} | {one_line(name, 80)} | {semver or 'no version yet'} | {count} "
            f"| may change: {changes}"
        )
    head = [f"Filtered by query: {query}"] if query else []
    block: OptionsBlock = (
        "Flows (flowId | name | current version | stages | may the person change it). "
        "Propose a change only of one with may change: yes:",
        lines,
        True,
    )
    tail = ["To change one, call solution_options with section flows and its flowId."]
    return render_options(head, [block], tail, budget, tag=TAG)


async def _flow_text(
    db: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    authority: Authority,
    scope: DepartmentScope,
    flow_id: uuid.UUID,
    budget: int,
) -> str:
    """One flow's current spec to change it, whole when it fits `budget` and
    a solution may hold it; otherwise its stage outline and where to change it.
    Only a flow the person may see; one they may not is "no such flow"."""
    if not may_view_flows_anywhere(authority, scope):
        return fence(_NO_FLOWS, tag=TAG)
    row = (
        await db.execute(
            select(m.Flow, m.FlowVersion)
            .outerjoin(m.FlowVersion, m.FlowVersion.id == m.Flow.current_version_id)
            .where(
                m.Flow.id == flow_id,
                m.Flow.tenant_id == tenant_id,
                m.Flow.archived_at.is_(None),
            )
        )
    ).first()
    if row is None:
        return _NO_FLOW
    flow, version = row
    owner = await flow_department(db, flow)
    if not may_view_flow(authority, scope, owner):
        return _NO_FLOW
    if version is None:
        return fence(f"Flow {flow.id} | {one_line(flow.name, 80)} has no version yet.", tag=TAG)
    head = f"Flow {flow.id}, current version {version.semver}."
    if not may_manage_flow(authority, scope, owner):
        head += (
            " This person may not change it (no right to manage flows in its "
            "department): do not propose an edit of it."
        )
    stages = version.spec.get("stages") if isinstance(version.spec, dict) else None
    stages = stages if isinstance(stages, list) else []
    if len(stages) > MAX_FLOW_STAGES:
        return (
            f"{head} It has {len(stages)} stages, more than the {MAX_FLOW_STAGES} a "
            "solution may hold, so it cannot be changed through a solution; tell the "
            "person to change it in the flow editor (/flows).\n"
            + fence(_outline(stages, budget - 600), tag=TAG)
        )
    spec = json.dumps(version.spec, ensure_ascii=False, separators=(",", ":"))
    if len(spec) > budget:
        return (
            f"{head} Its spec is too large to edit here; tell the person to change "
            "it in the flow editor (/flows). Its stages (id | kind | agent_id | after "
            "| condition):\n" + fence(_outline(stages, budget - 600), tag=TAG)
        )
    return (
        f"{head} To change it, pass flow {{spec, flowId}} to propose_solution with "
        f"the whole changed spec and a higher version than {version.semver}.\n"
        + fence(spec, tag=TAG)
    )


_TRIGGER_KINDS: Final = (
    "A flow part's triggers[] say what starts the flow. Each is created switched "
    "off: the person switches it on in the flow editor (Starts) after publishing. "
    "Kinds (fields as the flow trigger API takes them):",
    "- cron: cronExpression (5 fields), timezone (IANA; the organisation's when left out)",
    "- webhook: a secret URL the person gets in the editor (New URL)",
    "- event: eventSource and eventType of a capa event below; agentId is the "
    "listening agent, one the flow runs (its id or new:<key>); eventConfig its settings",
    "- agent_run.finished: eventConfig {source_agent_id: an agent below or new:<key>, "
    "outcome: completed | failed | any}",
    "- flow_run.finished: eventConfig {source_flow_id: a flow below, never the flow "
    "itself, status: completed | failed | rejected | any, condition: '$.path op literal'}",
    "Any trigger may take name and startData {map: {field: '$.event.<path>'}, "
    "fixed: {field: value}}: the start data the flow gets.",
)


_NO_TRIGGERS: Final = (
    "This person may set up no flow's trigger (that needs flow:manage with "
    "trigger:manage, or the Manage flows switch on a seat): propose the flow "
    "without triggers and say who can add them."
)
_TOGGLED_TRIGGERS: Final = (
    "This person may change every flow but set up triggers only on flows owned by "
    "the departments where their seat has the Manage flows switch: "
)
_SOME_TRIGGERS: Final = (
    "This person may set up triggers only on flows of the departments where "
    "they manage flows (section flows: may change: yes)."
)


async def _triggers_text(
    db: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    actor: AgentActor,
    authority: Authority,
    query: str,
    budget: int,
) -> str:
    """What may start a flow: the trigger kinds, the capa events of this
    organisation (`GET /trigger-events`' catalogue), the agents whose finished
    runs the member may read (`run:view` reach, as saving checks) and the
    flows whose finished runs they may listen to (those they see:
    `may_view_flow`). Says so when the member may set up no flow's trigger
    (`may_manage_flow_triggers_anywhere`)."""
    from oc8.agents.repo import run_reach, run_reachable_agent_ids
    from oc8.authz.permissions import RUN, VIEW, perm
    from oc8.automation import catalogue

    events = []
    for event in await catalogue.list_installed_automation_events(db):
        if event.source == "core":
            continue
        if not matches_query(query, event.type, event.label, event.source):
            continue
        settings = ", ".join(one_line(f.key, 40) for f in event.config) or "-"
        how = "polled" if event.polled else "pushed" if event.pushed else "event"
        events.append(
            f"- {one_line(event.source, 60)} | {one_line(event.type, 80)} | "
            f"{one_line(event.label, 80)} | {how} | settings: {settings}"
        )
    reach = await run_reach(db, authority=authority, scope=actor.scope, permission=perm(RUN, VIEW))
    rows = (
        await db.execute(
            select(m.Agent.id, m.Agent.name)
            .where(
                m.Agent.tenant_id == tenant_id,
                m.Agent.deleted_at.is_(None),
                m.Agent.is_tenant_assistant.is_(False),
            )
            .order_by(m.Agent.name, m.Agent.id)
        )
    ).all()
    seen = await run_reachable_agent_ids(
        db, reach=reach, tenant_id=tenant_id, agent_ids=[row.id for row in rows]
    )
    agents = [
        f"- {row.id} | {one_line(row.name, 80)}"
        for row in rows
        if row.id in seen and matches_query(query, row.name)
    ]
    blocks: list[OptionsBlock] = [
        ("Capa events (eventSource | eventType | label | how | settings):", events, True),
        ("Agents whose finished runs may start a flow (agentId | name):", agents, True),
    ]
    stmt = _seen_flows(
        select(m.Flow.id, m.Flow.name)
        .outerjoin(m.FlowVersion, m.FlowVersion.id == m.Flow.current_version_id)
        .where(m.Flow.tenant_id == tenant_id, m.Flow.archived_at.is_(None))
        .order_by(m.Flow.name),
        authority,
        actor.scope,
    )
    if stmt is not None:
        flows = (await db.execute(stmt)).all()
        blocks.append(
            (
                "Flows whose finished runs may start a flow (flowId | name):",
                [
                    f"- {row.id} | {one_line(row.name, 80)}"
                    for row in flows
                    if matches_query(query, row.name)
                ],
                True,
            )
        )
    head = [*_TRIGGER_KINDS, *([f"Filtered by query: {query}"] if query else [])]
    if not may_manage_flow_triggers_anywhere(authority, actor.scope):
        head.insert(0, _NO_TRIGGERS)
    elif flow_manage_departments(authority, actor.scope) is not None:
        head.insert(0, _SOME_TRIGGERS)
    elif not manages_all_flow_triggers(authority):
        # flow:manage tenant-wide without trigger:manage: every flow may
        # change, but triggers only where a seat has the flow toggle.
        names = [
            await named_department(db, authority, actor.scope, department_id, tenant_id)
            or str(department_id)
            for department_id in sorted(actor.scope.flow_manage_departments, key=str)
        ]
        head.insert(0, _TOGGLED_TRIGGERS + ", ".join(names) + ".")
    return render_options(head, blocks, [], budget, tag=TAG)


def _outline(stages: list[Any], limit: int) -> str:
    """One line per stage: id | kind | agent_id | after | condition, at most
    `limit` characters; the stages left out are counted."""
    lines: list[str] = []
    used = 0
    for stage in stages:
        if not isinstance(stage, dict):
            continue
        body = stage.get(str(stage.get("kind") or "handoff"))
        agent_id = body.get("agent_id") if isinstance(body, dict) else None
        after = stage.get("after_all") or stage.get("after") or "-"
        if isinstance(after, list):
            after = ", ".join(str(a) for a in after)
        lines.append(
            " | ".join(
                one_line(str(value), 120)
                for value in (
                    stage.get("id", "?"),
                    stage.get("kind", "handoff"),
                    agent_id or "-",
                    after,
                    stage.get("condition") or "-",
                )
            )
        )
        used += len(lines[-1]) + 1
        if used > limit:
            lines[-1] = f"+{len(stages) - len(lines) + 1} more stages"
            break
    return "\n".join(lines)


# -- check_flow -------------------------------------------------------------------


def _new_agents(raw: object) -> dict[str, uuid.UUID | str] | None:
    """`newAgents` as the dry run takes it: key -> a department id or
    `newdept:<key>`. None when it is not an object of strings."""
    if raw is None:
        return {}
    if not isinstance(raw, Mapping):
        return None
    out: dict[str, uuid.UUID | str] = {}
    for key, value in raw.items():
        if not isinstance(key, str) or not isinstance(value, str):
            return None
        if value.startswith(NEW_DEPARTMENT_PREFIX):
            out[key] = value
        else:
            # A malformed id stays a string: the dry run names it as an issue.
            out[key] = uuid_or_none(value) or value
    return out


def _too_large(value: object) -> bool:
    return len(json.dumps(value, ensure_ascii=False, default=str)) > MAX_PAYLOAD_BYTES


def _issue_lines(lines: list[str]) -> list[str]:
    shown = lines[:_ISSUES_SHOWN]
    if len(lines) > len(shown):
        shown.append(f"- +{len(lines) - len(shown)} more; fix these first")
    return shown


async def _edited_flow_id(
    db: AsyncSession, spec: Mapping[str, Any], raw_flow_id: object, tenant_id: uuid.UUID
) -> uuid.UUID | None:
    """The flow publishing would write onto: `flowId` when given, else the
    flow already named by the spec's id, as `POST /flows` takes it."""
    if isinstance(raw_flow_id, str) and (given := uuid_or_none(raw_flow_id)) is not None:
        return given
    name = spec.get("id")
    if not isinstance(name, str):
        return None
    flow_id: uuid.UUID | None = (
        await db.execute(
            select(m.Flow.id).where(m.Flow.tenant_id == tenant_id, m.Flow.name == name)
        )
    ).scalar_one_or_none()
    return flow_id


async def _manage_issues(
    db: AsyncSession,
    authority: Authority,
    actor: AgentActor,
    spec: Mapping[str, Any],
    raw_flow_id: object,
    tenant_id: uuid.UUID,
) -> list[str]:
    """Where publishing would refuse this person the right to manage flows
    (403 flow_department_forbidden): the spec's From department and, for an
    edit, the department owning the flow now. A spec naming no usable From
    department is already an issue of the dry run, so it is not asked here.
    A department is named only when the person may see it."""
    if spec_department(spec) is None:
        return []
    flow_id = await _edited_flow_id(db, spec, raw_flow_id, tenant_id)
    lines: list[str] = []
    for department_id in await flow_manage_refusals(
        db, authority, actor.scope, spec, flow_id, tenant_id
    ):
        name = await named_department(db, authority, actor.scope, department_id, tenant_id)
        where = f"the department '{name}'" if name else "this flow's department"
        lines.append(
            f"- flow_department_forbidden: this person may not manage flows in {where}; "
            "publishing needs flow:manage or the Manage flows switch on a seat there"
        )
    return lines


async def check_flow_text(
    db: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    actor: AgentActor,
    token_role: str | None,
    arguments: Mapping[str, Any],
) -> str:
    """`validate_flow_spec` for the member behind the chat: the verdict
    publishing would give, issue for issue, including the right to manage
    flows in the spec's department (and the edited flow's), plus what
    propose_solution checks beyond it: the stage limit and a handoff's
    department."""
    spec = arguments.get("spec")
    if not isinstance(spec, dict):
        return "ERROR: spec is the flow spec as an object"
    declared = _new_agents(arguments.get("newAgents"))
    if declared is None:
        return (
            "ERROR: newAgents maps each new:<key> to the department it is created "
            "in: a department id or newdept:<key>"
        )
    if _too_large(spec):
        return f"ERROR: the spec is larger than {MAX_PAYLOAD_BYTES} bytes; simplify it"
    authority = await authority_for_member(db, actor.member, token_role=token_role)
    sees_department = department_namer(authority, actor.scope, actor.member.id)
    issues = await validate_flow_spec(
        db,
        spec,
        principal=_principal(actor, tenant_id, token_role),
        member=actor.member,
        extra_agents=declared,
        sees_department=sees_department,
        sees_agent=agent_namer(db, authority, actor.scope, actor.member.id),
    )
    lines = [f"- {issue.code}: {issue.message}" for issue in issues]
    # Stricter than publishing, as propose_solution is: where a handoff goes
    # must be able to receive it.
    lines += [
        f"- {issue.code}: stage '{issue.stage_id}': {issue.message} "
        "(propose_solution refuses a handoff to a missing, archived or personal department)"
        for issue in await handoff_department_issues(
            db, spec, tenant_id, sees_department=sees_department
        )
    ]
    lines += await _manage_issues(db, authority, actor, spec, arguments.get("flowId"), tenant_id)
    stages = spec.get("stages")
    if isinstance(stages, list) and len(stages) > MAX_FLOW_STAGES:
        lines.append(f"- too_many_stages: a solution's flow has at most {MAX_FLOW_STAGES} stages")
    if not lines:
        return (
            "No issues: publishing would accept this spec for this person "
            "(apart from its name and version)."
        )
    return "Publishing would refuse this spec:\n" + fence(
        "\n".join(_issue_lines(lines)), tag="check_flow"
    )


# -- propose_solution -------------------------------------------------------------


async def propose_solution(
    db: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    actor: AgentActor,
    token_role: str | None,
    run: m.AgentRun,
    session_id: uuid.UUID,
    arguments: Mapping[str, Any],
) -> ControlOutcome:
    """Store the solution as a card for the member's chat, or tell the model
    every issue to fix. A refused solution leaves nothing behind."""
    try:
        proposal = await create_solution_proposal(
            db,
            principal=_principal(actor, tenant_id, token_role),
            member=actor.member,
            session_id=session_id,
            payload=dict(arguments),
            now=dt.datetime.now(tz=dt.UTC),
            run_id=run.id,
        )
    except SolutionInvalid as exc:
        if exc.code == "superseded_concurrently":
            return ControlOutcome(output=_RETRY)
        if exc.code == "awaiting_approval":
            return ControlOutcome(
                output=(
                    "ERROR: the solution was not saved. The previous proposal in this "
                    "chat is waiting for approval; tell the person to wait for the "
                    "decision before you propose a solution. Do not retry."
                )
            )
        lines = [f"- {issue.message}" for issue in exc.issues] or [f"- {exc.code}"]
        return ControlOutcome(
            output=(
                "ERROR: the solution was not saved. Fix these issues and call "
                "propose_solution again:\n"
                + fence("\n".join(_issue_lines(lines)), tag="propose_solution")
            )
        )
    # record_assistant_reply turns this into the answer's solution part.
    await merge_context(db, run, {"solution_proposal_id": str(proposal.id)})
    return ControlOutcome(
        output=(
            f"Solution {proposal.id} is shown to the person as a card. Nothing is "
            "created until they apply it there; parts they may not apply are marked. "
            "Say in two or three sentences what the solution does and why this "
            "shape; do not repeat the card." + _trigger_lines(proposal)
        )
    )


def _trigger_lines(proposal: CopilotProposal) -> str:
    """What the model should know of the flow's triggers: they come switched
    off, and which cannot be created and why -- to fix with another call, or
    to tell the person."""
    flow = (proposal.result or {}).get("flow")
    triggers = flow.get("triggers") if isinstance(flow, dict) else None
    if not triggers:
        return ""
    refusals = (proposal.result or {}).get(TRIGGER_REFUSALS_KEY) or []
    lines = [
        f"- trigger {index + 1} cannot be created: {one_line(str(reason), 300)}"
        for index, reason in enumerate(refusals)
        if reason
    ]
    text = (
        " The flow's triggers are created switched off; say that the person "
        "switches them on in the flow editor after publishing."
    )
    if lines:
        text += (
            " These are listed on the card as cannot be created; fix them with "
            "another propose_solution call, or tell the person:\n"
            + fence("\n".join(_issue_lines(lines)), tag="propose_solution")
        )
    return text

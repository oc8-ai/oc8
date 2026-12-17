"""The publish rules of a flow spec as a dry run: every reason publishing
would refuse it, collected instead of raised.

`validate_flow_spec` is what `POST /flows` checks before it looks at names and
versions: the spec parses as a new version (`parse_flow_spec(publishing=True)`:
shape, graph, conditions), the flow's owning department
(`trigger.from_department_id`) and every approval stage's are usable,
the member may start every agent the spec runs, and every handoff stage names
a registered type. The route maps the issues back to its HTTP refusals, so a
spec the dry run accepts is one publishing accepts (apart from the name clash
and the duplicate version).

Placeholder refs. A Copilot solution may draft a flow whose agent stages run
agents it has yet to create: `agent_id: "new:<key>"`. `FlowSpec` keeps its
UUID-typed `agent_id` (a published spec never holds a placeholder), so the dry
run swaps each placeholder for a stand-in UUID before parsing and swaps it
back in every message. A declared key (`extra_agents`) counts as reachable
when its department is usable (it exists in the tenant, is live and nobody's
personal one -- the approval stage's rule) and the member may create agents
there; an undeclared one is an issue. The department may itself be one the
solution creates (`newdept:<key>`): then only who may create departments and
agents outside any seat reaches it (`copilot.builder.may_create_in`'s rule).
Publishing passes no `extra_agents`, so it refuses every placeholder.
"""

from __future__ import annotations

import copy
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m
from oc8.auth.principal import Principal
from oc8.collab.flow_agent_stage import SeesAgent, check_start_reach
from oc8.collab.flow_spec import FlowSpec, FlowSpecError, parse_flow_spec
from oc8.models.core import DEPARTMENT_KIND_PERSONAL

#: The prefix of a placeholder agent ref.
NEW_AGENT_PREFIX = "new:"
#: The prefix of a placeholder agent's department the solution creates.
NEW_DEPARTMENT_PREFIX = "newdept:"

INVALID_SPEC = "invalid_spec"
UNKNOWN_NEW_AGENT = "unknown_new_agent"
FLOW_DEPARTMENT_UNUSABLE = "flow_department_unusable"
DEPARTMENT_UNUSABLE = "approval_department_unusable"
HANDOFF_DEPARTMENT_UNUSABLE = "handoff_department_unusable"
AGENT_NOT_STARTABLE = "agent_not_startable"
UNKNOWN_HANDOFF_TYPE = "unknown_handoff_type"

_AGENT_BODIES = ("agent", "for_each")

#: Where a placeholder agent will be created: an existing department's id, or
#: `newdept:<key>` for a department the same solution creates.
NewAgentDepartment = uuid.UUID | str


#: Whether the caller may read a department's name. Publishing (a
#: `flow:manage` holder) names every department; the Copilot names only what
#: the person behind it may see, and words the rest by id.
SeesDepartment = Callable[[m.Department], bool]


@dataclass(frozen=True)
class FlowIssue:
    """One reason publishing would refuse a spec. `ref` is what the issue is
    about, when it is about something: the agent id (or `new:<key>`), the
    handoff type, the department id."""

    code: str
    stage_id: str | None
    message: str
    ref: str | None = None


async def validate_flow_spec(
    db: AsyncSession,
    spec: dict[str, Any],
    *,
    principal: Principal,
    member: m.OrgMember | None,
    extra_agents: Mapping[str, NewAgentDepartment] | None = None,
    sees_department: SeesDepartment | None = None,
    sees_agent: SeesAgent | None = None,
) -> list[FlowIssue]:
    """Every reason `POST /flows` would refuse `spec` for `member` (the
    caller's live token in `principal`), before the name and version checks.
    `extra_agents` maps placeholder keys (`new:<key>`) to the department the
    agent will be created in: an existing one's id, or `newdept:<key>` for one
    the same solution creates. Empty when publishing would accept it.
    `sees_department` keeps a department's name out of the messages for a
    caller who may not see it, `sees_agent` an agent's likewise; without
    them every name is given, as publishing always has."""
    declared = dict(extra_agents or {})
    data, stand_ins, issues = _swap_placeholders(spec, declared)
    try:
        parsed = parse_flow_spec(data, publishing=True)
    except FlowSpecError as exc:
        return [*issues, FlowIssue(INVALID_SPEC, None, _parse_message(exc, stand_ins))]
    issues += await flow_department_issues(
        db, parsed, principal.tenant_id, sees_department=sees_department
    )
    issues += await department_issues(
        db, parsed, principal.tenant_id, sees_department=sees_department
    )
    issues += await agent_issues(
        db,
        parsed,
        principal=principal,
        member=member,
        new_agents={
            stand_in: (key, declared[key]) for stand_in, key in stand_ins.items() if key in declared
        },
        unknown=frozenset(stand_in for stand_in, key in stand_ins.items() if key not in declared),
        sees_department=sees_department,
        sees_agent=sees_agent,
    )
    issues += await handoff_issues(db, parsed)
    return issues


def _swap_placeholders(
    spec: dict[str, Any], declared: Mapping[str, NewAgentDepartment]
) -> tuple[dict[str, Any], dict[uuid.UUID, str], list[FlowIssue]]:
    """A copy of `spec` with each `new:<key>` agent ref replaced by a stand-in
    UUID (one per key), the stand-ins by key, and an issue for each stage
    whose key is not declared."""
    data = copy.deepcopy(spec)
    stand_ins: dict[str, uuid.UUID] = {}
    issues: list[FlowIssue] = []
    stages = data.get("stages") if isinstance(data, dict) else None
    for stage in stages if isinstance(stages, list) else []:
        if not isinstance(stage, dict):
            continue
        for name in _AGENT_BODIES:
            body = stage.get(name)
            ref = body.get("agent_id") if isinstance(body, dict) else None
            if not isinstance(ref, str) or not ref.startswith(NEW_AGENT_PREFIX):
                continue
            key = ref.removeprefix(NEW_AGENT_PREFIX)
            if key not in declared:
                stage_id = stage.get("id")
                issues.append(
                    FlowIssue(
                        UNKNOWN_NEW_AGENT,
                        stage_id if isinstance(stage_id, str) else None,
                        f"stage '{stage_id}': '{ref}' is not an agent this solution creates",
                        ref,
                    )
                )
            stand_in = stand_ins.setdefault(key, uuid.uuid4())
            assert isinstance(body, dict)
            body["agent_id"] = str(stand_in)
    return data, {v: k for k, v in stand_ins.items()}, issues


def _parse_message(exc: FlowSpecError, stand_ins: Mapping[uuid.UUID, str]) -> str:
    """The parse error as publishing words it. With stand-ins in the spec,
    without the echoed input values: pydantic cuts long ones short, which
    could show part of a stand-in nobody can map back to its placeholder."""
    cause = exc.__cause__
    if not stand_ins or not isinstance(cause, ValidationError):
        return str(exc)
    message = "; ".join(
        f"{'.'.join(str(part) for part in error['loc'])}: {error['msg']}"
        for error in cause.errors()
    )
    for stand_in, key in stand_ins.items():
        message = message.replace(str(stand_in), f"{NEW_AGENT_PREFIX}{key}")
    return message


async def flow_department_issues(
    db: AsyncSession,
    spec: FlowSpec,
    tenant_id: uuid.UUID,
    *,
    sees_department: SeesDepartment | None = None,
) -> list[FlowIssue]:
    """The flow's owning department (`trigger.from_department_id`) does not
    exist in the tenant, was archived, or is somebody's personal department.
    It decides who may see and manage the flow (`oc8.authz.flow_access`), so
    publishing never records one that could not hold a seat."""
    dept_id = spec.trigger.from_department_id
    reason = await _department_refusal(db, dept_id, tenant_id, sees_department)
    if reason is None:
        return []
    return [FlowIssue(FLOW_DEPARTMENT_UNUSABLE, None, reason, str(dept_id))]


async def department_issues(
    db: AsyncSession,
    spec: FlowSpec,
    tenant_id: uuid.UUID,
    *,
    sees_department: SeesDepartment | None = None,
) -> list[FlowIssue]:
    """An approval stage asking a department that does not exist, was
    archived, or is somebody's personal department."""
    issues: list[FlowIssue] = []
    for stage in spec.stages:
        if stage.approval is None:
            continue
        dept_id = stage.approval.department_id
        reason = await _department_refusal(db, dept_id, tenant_id, sees_department)
        if reason is not None:
            issues.append(FlowIssue(DEPARTMENT_UNUSABLE, stage.id, reason, str(dept_id)))
    return issues


async def handoff_department_issues(
    db: AsyncSession,
    spec: Mapping[str, Any],
    tenant_id: uuid.UUID,
    *,
    sees_department: SeesDepartment | None = None,
) -> list[FlowIssue]:
    """A handoff stage handing to a department that does not exist, was
    archived, or is somebody's personal department -- the approval
    department's rule. Stricter than publishing, which has never checked a
    handoff's department (published flows rely on that): the Copilot checks
    it on what it proposes. Reads the raw spec; a malformed id is the parse's
    issue, not this one's."""
    stages = spec.get("stages")
    issues: list[FlowIssue] = []
    for stage in stages if isinstance(stages, list) else []:
        handoff = stage.get("handoff") if isinstance(stage, dict) else None
        if not isinstance(handoff, dict):
            continue
        try:
            dept_id = uuid.UUID(str(handoff.get("to_department_id")))
        except ValueError:
            continue
        reason = await _department_refusal(db, dept_id, tenant_id, sees_department)
        if reason is not None:
            stage_id = stage.get("id")
            issues.append(
                FlowIssue(
                    HANDOFF_DEPARTMENT_UNUSABLE,
                    stage_id if isinstance(stage_id, str) else None,
                    reason,
                    str(dept_id),
                )
            )
    return issues


async def _department_refusal(
    db: AsyncSession,
    dept_id: uuid.UUID,
    tenant_id: uuid.UUID,
    sees_department: SeesDepartment | None = None,
) -> str | None:
    """Why a flow cannot use the department `dept_id`: it does not exist in
    the tenant, was archived, or is somebody's personal department -- by
    name, unless `sees_department` says the caller may not see it (a
    personal department's name is usually a person's)."""
    department = (
        await db.execute(
            select(m.Department).where(
                m.Department.id == dept_id, m.Department.tenant_id == tenant_id
            )
        )
    ).scalar_one_or_none()
    if department is None:
        return f"The department {dept_id} does not exist"
    named = sees_department is None or sees_department(department)
    which = f"'{department.name}'" if named else str(dept_id)
    if department.deleted_at is not None:
        return f"The department {which} was archived"
    if department.kind == DEPARTMENT_KIND_PERSONAL:
        return f"The department {which} is a personal department"
    return None


async def agent_issues(
    db: AsyncSession,
    spec: FlowSpec,
    *,
    principal: Principal,
    member: m.OrgMember | None,
    new_agents: Mapping[uuid.UUID, tuple[str, NewAgentDepartment]] | None = None,
    unknown: frozenset[uuid.UUID] = frozenset(),
    sees_department: SeesDepartment | None = None,
    sees_agent: SeesAgent | None = None,
) -> list[FlowIssue]:
    """One issue per agent of the spec's agent and for-each stages that
    `member` may not start, with the reason, at the first stage that runs it.
    Checked as such a stage is when it fires, with the caller's own live token
    role: fails closed. A stand-in of a placeholder (`new_agents`: key and
    department) needs the right to create agents in that department; one of
    an undeclared placeholder (`unknown`) is already an issue. `sees_agent`
    words an agent its reader may not see by its id, never its name."""
    new_agents = new_agents or {}
    first_stage: dict[uuid.UUID, str] = {}
    for stage in spec.stages:
        body = stage.agent or stage.for_each
        if body is not None and body.agent_id not in unknown:
            first_stage.setdefault(body.agent_id, stage.id)
    issues: list[FlowIssue] = []
    for agent_id, stage_id in first_stage.items():
        placeholder = new_agents.get(agent_id)
        ref = f"{NEW_AGENT_PREFIX}{placeholder[0]}" if placeholder else str(agent_id)
        if member is None:
            reasons = ["Only a member may run agents in a flow"]
        elif placeholder is not None:
            reasons = await _new_agent_refusal(
                db, member, principal, ref, placeholder[1], sees_department
            )
        else:
            reasons = await check_start_reach(
                db,
                member_id=member.id,
                agent_ids=[agent_id],
                token_role=principal.role,
                sees_agent=sees_agent,
            )
        if reasons:
            issues.append(FlowIssue(AGENT_NOT_STARTABLE, stage_id, reasons[0], ref))
    return issues


async def _new_agent_refusal(
    db: AsyncSession,
    member: m.OrgMember,
    principal: Principal,
    ref: str,
    department: NewAgentDepartment,
    sees_department: SeesDepartment | None = None,
) -> list[str]:
    """Why `member` may not create the agent `ref` where it goes: a department
    that is not usable, or the builder's own agent-write rule on the member's
    live token role -- in a department the solution creates, the right to
    create departments and agents outside any seat (`may_create_in`)."""
    from oc8.agents.repo import start_reach
    from oc8.authz.authority import authority_for_member
    from oc8.authz.scope import may_create_agent, may_create_department, scope_for_member

    department_id: uuid.UUID | None = None
    if isinstance(department, uuid.UUID):
        reason = await _department_refusal(db, department, principal.tenant_id, sees_department)
        if reason is not None:
            return [f"The agent '{ref}' cannot be created there: {reason}"]
        department_id = department
    elif not (
        department.startswith(NEW_DEPARTMENT_PREFIX)
        and department.removeprefix(NEW_DEPARTMENT_PREFIX)
    ):
        return [f"The agent '{ref}' names no department it could be created in"]
    authority = await authority_for_member(db, member, token_role=principal.role)
    scope = await scope_for_member(db, member, token_role=principal.role)
    if department_id is None:
        allowed = may_create_department(authority) and may_create_agent(authority, scope, None)
    else:
        allowed = may_create_agent(authority, scope, department_id)
    if not allowed:
        return [f"You may not create the agent '{ref}' in its department"]
    # Once created, the agent must also be one the member may START, or the
    # same spec with the real id would be refused on apply and on publish
    # (`check_start_reach`): their `run:start` reach, asked of its department.
    reach = await start_reach(db, authority=authority, scope=scope)
    if department_id is None:
        startable = reach.every_agent
    elif reach.personal_refused is not None and department_id in reach.personal_refused:
        startable = False
    else:
        startable = reach.every_agent or department_id in reach.departments
    if not startable:
        return [f"You may not start the agent '{ref}' in its department"]
    return []


async def handoff_issues(db: AsyncSession, spec: FlowSpec) -> list[FlowIssue]:
    """A handoff stage naming a type the tenant has not registered. The
    engine looks the type up by name when the stage fires and fails the run
    without it; types are the tenant's own rows, and one a live flow names
    cannot be deleted, so what passes here still exists when the run starts."""
    names = {s.handoff.type for s in spec.stages if s.handoff is not None}
    if not names:
        return []
    known = set(
        (
            await db.execute(select(m.HandoffType.name).where(m.HandoffType.name.in_(names)))
        ).scalars()
    )
    return [
        FlowIssue(
            UNKNOWN_HANDOFF_TYPE,
            s.id,
            f"stage '{s.id}': unknown handoff type '{s.handoff.type}'",
            s.handoff.type,
        )
        for s in spec.stages
        if s.handoff is not None and s.handoff.type not in known
    ]

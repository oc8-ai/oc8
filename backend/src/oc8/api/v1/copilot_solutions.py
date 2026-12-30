"""`/copilot/solutions/*` and `/copilot/flow-drafts/*` -- the solution card's
routes and the flow draft the editor opens (`oc8.copilot.solutions`).

All of it is the chat owner's alone: for anybody else a solution does not
exist (404). Apply is the person's own decision, part by part, as far as their
own permissions reach; the flow draft is never published here -- the editor
loads it (`flow:manage`) and the person publishes it there. Everything expires
with the proposal, seven days after it was made."""

from __future__ import annotations

import datetime as dt
import uuid
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Annotated, Any, Final

from fastapi import APIRouter, Depends, HTTPException, Request, status
from pydantic import Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m
from oc8.agents.hire import hire_is_gated, require_hire_approval
from oc8.api.deps import (
    DbSession,
    require_departmental,
    require_flow_write,
    require_permission,
)
from oc8.api.v1._changes import change_dto
from oc8.api.v1._trigger_names import TriggerNames
from oc8.api.v1.flows import _may_not_manage_here
from oc8.authz.authority import Authority, authority_for_principal, tenant_wide_read
from oc8.authz.flow_access import may_manage_flow
from oc8.authz.permissions import AGENT, COPILOT_USE, DEPARTMENT, VIEW, perm
from oc8.authz.scope import DepartmentScope, HumanActor
from oc8.collab.flow_triggers import SOURCE_AGENT_KEY, SOURCE_FLOW_KEY
from oc8.collab.flow_validation import NEW_AGENT_PREFIX
from oc8.copilot.builder import (
    SOLUTION_KIND,
    TRIGGER_NEEDS_LOGIN,
    announce_solution,
    expire_if_due,
    is_blocked,
)
from oc8.copilot.capabilities import (
    AgentModelSwitch,
    AgentSkillAssign,
    Operation,
    TriggerCreate,
    operation_data,
)
from oc8.copilot.models import CopilotProposal
from oc8.copilot.solution_triggers import (
    ON_PUBLISH,
    TRIGGER_REFUSALS_KEY,
    TRIGGERS_KEY,
    missing_permissions,
    needs_message,
    part_departments,
)
from oc8.copilot.solutions import (
    FLOW_PART,
    STATE_REFUSALS,
    AgentPart,
    Solution,
    SolutionInvalid,
    Verdict,
    apply_solution,
    flow_draft,
    flow_draft_expires_at,
    load_solution,
    owned_by,
    sees_flow,
    solution_verdicts,
    tenant_row,
)
from oc8.departments.repo import visible_department
from oc8.events.sources import polled_event_spec
from oc8.ids import uuid_or_none
from oc8.schemas.base import CamelModel
from oc8.schemas.dto import (
    BuilderTriggerDTO,
    ChangeDTO,
    FlowDraftDTO,
    SolutionCreatedDTO,
    SolutionDTO,
    SolutionFlowDiffDTO,
    SolutionFlowTriggerDTO,
    SolutionIssueDTO,
    SolutionPartDTO,
    SolutionSkippedDTO,
    SolutionStageDTO,
    SolutionUnpublishedDTO,
)
from oc8.triggers.zones import organisation_timezone

router = APIRouter()

_Actor = Annotated[
    HumanActor, Depends(require_departmental(perm(AGENT, VIEW), or_tenant_wide=COPILOT_USE))
]
_NOT_FOUND: Final = "solution not found"
_DRAFT_NOT_FOUND: Final = "flow draft not found"


class ApplySolutionIn(CamelModel):
    #: The part keys to apply; every part when left out.
    include: list[str] | None = Field(default=None, max_length=64)


def _now() -> dt.datetime:
    return dt.datetime.now(tz=dt.UTC)


def _refused(exc: SolutionInvalid) -> HTTPException:
    if exc.code == "not_found":
        return HTTPException(status.HTTP_404_NOT_FOUND, _NOT_FOUND)
    code = (
        status.HTTP_409_CONFLICT
        if exc.code in STATE_REFUSALS
        else status.HTTP_422_UNPROCESSABLE_CONTENT
    )
    return HTTPException(
        code,
        {"error": f"solution:{exc.code}", "issues": [issue.as_json() for issue in exc.issues]},
    )


async def _owned(db: AsyncSession, actor: HumanActor, proposal_id: uuid.UUID) -> CopilotProposal:
    """The caller's own solution, expired first when it is due; 404 for
    anybody else's, another tenant's, or another kind of proposal."""
    proposal = await tenant_row(db, CopilotProposal, proposal_id, actor.principal.tenant_id)
    if (
        proposal is None
        or proposal.kind != SOLUTION_KIND
        or not await owned_by(db, proposal, actor.member)
    ):
        raise HTTPException(status.HTTP_404_NOT_FOUND, _NOT_FOUND)
    if expire_if_due(proposal, now=_now()):
        await db.flush()
    return proposal


#: A pre-apply warning on an agent part: the tenant's hire gate will hold the
#: new agent until somebody approves its hire.
HIRE_APPROVAL: Final = "hire_approval"


@dataclass(frozen=True)
class _Reader:
    """What the reader of a card may see beyond their own solution."""

    scope: DepartmentScope
    #: Tenant-wide `department:view`: every standard department's name.
    sees_departments: bool
    #: Sight of the edited flow (`may_view_flow` by its owning department):
    #: its id, diff and staleness.
    sees_flows: bool
    #: What creating a flow's trigger asks that the reader lacks.
    trigger_needs: str | None = None
    #: The reader's authority: whose trigger sources and listeners they may see.
    authority: Authority | None = None
    #: The proposal's stored result: per-trigger refusals, the apply's outcome.
    result: Mapping[str, Any] = field(default_factory=dict)


async def _hire_gated(db: AsyncSession, agent: AgentPart, tenant_id: uuid.UUID) -> bool:
    """Whether the hire gate will hold this new agent (`hire_is_gated`); a
    department the solution creates is a standard one."""
    if not isinstance(agent.department, uuid.UUID):
        return await require_hire_approval(db, tenant_id=tenant_id)
    department = await tenant_row(db, m.Department, agent.department, tenant_id)
    return department is not None and await hire_is_gated(
        db, tenant_id=tenant_id, department=department
    )


async def _agent_setup(db: AsyncSession, agent: AgentPart, tenant_id: uuid.UUID) -> dict[str, Any]:
    """A new agent's model, skills and triggers, as its builder card reads
    them -- a trigger's task is in the part's `changes` -- and what
    applying it will leave to do: a hire approval, or a trigger on a polled
    event, which a brand-new agent has no login to listen on yet (the builder
    then creates it without that trigger)."""
    model: str | None = None
    skills: list[str] = []
    triggers: list[BuilderTriggerDTO] = []
    warnings: list[str] = []
    if await _hire_gated(db, agent, tenant_id):
        warnings.append(HIRE_APPROVAL)
    for step in agent.steps:
        op = step.operation
        if isinstance(op, AgentModelSwitch):
            mc = await tenant_row(db, m.ModelConfig, op.modelConfigId, tenant_id)
            model = (mc.display_name or mc.model) if mc is not None else None
        elif isinstance(op, AgentSkillAssign):
            version = await tenant_row(db, m.SkillVersion, op.skillVersionId, tenant_id)
            skill = (
                await tenant_row(db, m.Skill, version.skill_id, tenant_id)
                if version is not None
                else None
            )
            if skill is not None:
                skills.append(skill.name)
        elif isinstance(op, TriggerCreate):
            if (
                op.kind == "event"
                and op.eventSource
                and op.eventType
                and TRIGGER_NEEDS_LOGIN not in warnings
            ):
                polled = await polled_event_spec(db, op.eventSource, op.eventType)
                if polled is not None and polled.tool_key is not None:
                    warnings.append(TRIGGER_NEEDS_LOGIN)
            zone = None
            if op.kind == "cron":
                zone = op.timezone or await organisation_timezone(db, tenant_id)
            triggers.append(
                BuilderTriggerDTO(
                    kind=op.kind,
                    cron_expression=op.cronExpression,
                    timezone=zone,
                    event_source=op.eventSource,
                    event_type=op.eventType,
                    task_text="",
                )
            )
    return {"model": model, "skills": skills, "triggers": triggers, "warnings": warnings}


#: A department the reader may not see, in a stage's target.
OTHER_DEPARTMENT: Final = "other_department"


async def _stage_target(
    db: AsyncSession,
    stage: dict[str, Any],
    new_agents: dict[str, str],
    tenant_id: uuid.UUID,
    reader: _Reader,
) -> str:
    """Who a stage asks, by name: a new agent's planned name, never `new:`;
    a department -- an approval's, a handoff's receiver -- by name only when
    the reader may see it, else `OTHER_DEPARTMENT` (the card words it)."""

    def as_id(raw: object) -> uuid.UUID | None:
        try:
            return uuid.UUID(str(raw))
        except ValueError:
            return None

    async def named(model: type[m.Agent] | type[m.Department], raw: object) -> str:
        row_id = as_id(raw)
        if row_id is None:
            return ""
        if model is m.Department:
            department = await visible_department(
                db,
                scope=reader.scope,
                tenant_wide=reader.sees_departments,
                department_id=row_id,
            )
            return department.name if department is not None else OTHER_DEPARTMENT
        row = await tenant_row(db, model, row_id, tenant_id)
        return row.name if row is not None else ""

    kind = stage.get("kind") or "handoff"
    body = stage.get(kind)
    if not isinstance(body, dict):
        return ""
    if kind in ("agent", "for_each"):
        ref = body.get("agent_id")
        if isinstance(ref, str) and ref.startswith(NEW_AGENT_PREFIX):
            return new_agents.get(ref.removeprefix(NEW_AGENT_PREFIX), "")
        return await named(m.Agent, ref)
    if kind == "approval":
        return await named(m.Department, body.get("department_id"))
    return await named(m.Department, body.get("to_department_id"))


def _handoff_type(stage: dict[str, Any]) -> str | None:
    handoff = stage.get("handoff")
    kind = stage.get("kind") or "handoff"
    if kind != "handoff" or not isinstance(handoff, dict):
        return None
    name = handoff.get("type")
    return name if isinstance(name, str) else None


def _stages(spec: dict[str, Any]) -> list[dict[str, Any]]:
    stages = spec.get("stages")
    return [s for s in stages if isinstance(s, dict)] if isinstance(stages, list) else []


async def _flow_extra(
    db: AsyncSession, solution: Solution, tenant_id: uuid.UUID, reader: _Reader
) -> dict[str, Any]:
    """The flow part's stage list, and for an edit what it changes against
    the version it was planned on, and whether a newer one is out since --
    the edited flow's own details only for who may see it (`sees_flow`)."""
    flow = solution.flow
    assert flow is not None
    new_agents = {agent.key: agent.create.name for agent in solution.agents}
    stages = [
        SolutionStageDTO(
            id=str(stage.get("id") or ""),
            kind=str(stage.get("kind") or "handoff"),
            title=stage["title"] if isinstance(stage.get("title"), str) else None,
            target=await _stage_target(db, stage, new_agents, tenant_id, reader),
            handoff_type=_handoff_type(stage),
        )
        for stage in _stages(flow.spec)
    ]
    extra: dict[str, Any] = {"stages": stages, "edits_flow": flow.flow_id is not None}
    if flow.triggers:
        extra["flow_triggers"] = await _flow_triggers(db, solution, tenant_id, reader)
    if flow.flow_id is None or not reader.sees_flows:
        return extra
    extra["flow_id"] = str(flow.flow_id)
    existing = await tenant_row(db, m.Flow, flow.flow_id, tenant_id)
    current = (
        await tenant_row(db, m.FlowVersion, existing.current_version_id, tenant_id)
        if existing is not None and existing.current_version_id is not None
        else None
    )
    extra["stale"] = (
        current is not None and flow.base_semver is not None and current.semver != flow.base_semver
    )
    base = current
    if extra["stale"]:
        base = (
            await db.execute(
                select(m.FlowVersion).where(
                    m.FlowVersion.tenant_id == tenant_id,
                    m.FlowVersion.flow_id == flow.flow_id,
                    m.FlowVersion.semver == flow.base_semver,
                )
            )
        ).scalar_one_or_none()
    if base is not None:
        before = {str(s.get("id")): s for s in _stages(base.spec)}
        after = {str(s.get("id")): s for s in _stages(flow.spec)}
        extra["diff"] = SolutionFlowDiffDTO(
            added=[k for k in after if k not in before],
            changed=[k for k in after if k in before and after[k] != before[k]],
            removed=[k for k in before if k not in after],
        )
    return extra


async def _flow_triggers(
    db: AsyncSession, solution: Solution, tenant_id: uuid.UUID, reader: _Reader
) -> list[SolutionFlowTriggerDTO]:
    """The flow part's triggers as the card lists them: a listener or a
    finished-event's source by name (a new agent's planned name, a flow's
    only to who may see flows), whether each can be created, what the reader
    lacks for it, and what apply did with it."""
    flow = solution.flow
    assert flow is not None
    new_agents = {agent.key: agent.create.name for agent in solution.agents}
    stored = reader.result.get(TRIGGER_REFUSALS_KEY)
    refusals = stored if isinstance(stored, list) else []
    applied = reader.result.get("applied")
    outcomes = {
        entry.get("index"): entry
        for entry in (applied.get("triggers") or [] if isinstance(applied, dict) else [])
        if isinstance(entry, dict)
    }

    names = await TriggerNames.for_reader(
        db, tenant_id=tenant_id, scope=reader.scope, authority=reader.authority
    )

    async def source_agent_name(ref: object) -> str | None:
        if isinstance(ref, str) and ref.startswith(NEW_AGENT_PREFIX):
            return new_agents.get(ref.removeprefix(NEW_AGENT_PREFIX))
        return await names.source_agent(ref)

    async def listener_name(ref: object) -> str | None:
        if isinstance(ref, str) and ref.startswith(NEW_AGENT_PREFIX):
            return new_agents.get(ref.removeprefix(NEW_AGENT_PREFIX))
        return await names.listener(ref)

    def text(trigger: Mapping[str, Any], key: str) -> str | None:
        value = trigger.get(key)
        return value if isinstance(value, str) else None

    out = []
    for index, trigger in enumerate(flow.triggers):
        config = trigger.get("eventConfig")
        config = config if isinstance(config, Mapping) else {}
        source = None
        if SOURCE_AGENT_KEY in config:
            source = await source_agent_name(config[SOURCE_AGENT_KEY])
        elif SOURCE_FLOW_KEY in config:
            source = await names.flow(config[SOURCE_FLOW_KEY])
        refusal = refusals[index] if index < len(refusals) else None
        outcome = outcomes.get(index) or {}
        needs = reader.trigger_needs if refusal is None and not outcome else None
        out.append(
            SolutionFlowTriggerDTO(
                index=index,
                kind=text(trigger, "kind"),
                name=text(trigger, "name"),
                cron_expression=text(trigger, "cronExpression"),
                timezone=text(trigger, "timezone"),
                event_source=text(trigger, "eventSource"),
                event_type=text(trigger, "eventType"),
                listener=(
                    await listener_name(trigger["agentId"]) if trigger.get("agentId") else None
                ),
                source=source,
                refusal=refusal if isinstance(refusal, str) else None,
                needs=needs or outcome.get("needs"),
                message=(needs_message(needs) if needs is not None else outcome.get("message")),
                status=outcome.get("status"),
                reason=outcome.get("reason"),
            )
        )
    return out


async def _parts(
    db: AsyncSession,
    solution: Solution,
    verdicts: dict[str, Verdict],
    solution_tenant: uuid.UUID,
    reader: _Reader,
) -> list[SolutionPartDTO]:
    parts: list[SolutionPartDTO] = []

    def part(key: str, title: str, detail: str, **extra: Any) -> SolutionPartDTO:
        verdict = verdicts[key]
        return SolutionPartDTO(
            key=key,
            kind=verdict.kind,
            title=title,
            detail=detail,
            department_id=str(verdict.department_id) if verdict.department_id else None,
            department_name=verdict.department_name,
            allowed=verdict.allowed,
            needs=verdict.needs,
            message=verdict.message,
            depends_on=verdict.depends_on,
            blocked_by=verdict.blocked_by,
            unpublished=verdict.unpublished,
            **extra,
        )

    async def changes(key: str, *operations: Operation) -> list[ChangeDTO]:
        """The part says itself which agent or department it is."""
        read = reader.result.get("rules")
        found = read.get(key) if isinstance(read, Mapping) else None
        return [
            await change_dto(
                db,
                operation_data(operation),
                found if isinstance(found, Mapping) else {},
                tenant_id=solution_tenant,
                without=frozenset({"agentId", "departmentId"}),
            )
            for operation in operations
        ]

    for department in solution.departments:
        parts.append(
            part(
                department.key,
                department.operation.name,
                department.operation.goal,
                changes=await changes(department.key, department.operation),
            )
        )
    for agent in solution.agents:
        create = agent.create
        parts.append(
            part(
                agent.key,
                create.name,
                create.roleTitle,
                new_department=agent.new_department,
                changes=await changes(agent.key, *(step.operation for step in agent.steps)),
                **await _agent_setup(db, agent, solution_tenant),
            )
        )
    for change in solution.changes:
        target = await tenant_row(db, m.Agent, change.agent_id, solution_tenant)
        parts.append(
            part(
                change.key,
                target.name if target is not None else "",
                change.operation.type,
                changes=await changes(change.key, change.operation),
            )
        )
    if solution.flow is not None:
        spec = solution.flow.spec
        stages = spec.get("stages")
        parts.append(
            part(
                FLOW_PART,
                str(spec.get("id") or ""),
                f"{len(stages) if isinstance(stages, list) else 0} stages",
                **await _flow_extra(db, solution, solution_tenant, reader),
            )
        )
    return parts


async def _dto(
    request: Request, db: AsyncSession, actor: HumanActor, proposal: CopilotProposal
) -> SolutionDTO:
    if await is_blocked(db, proposal):
        return SolutionDTO(
            id=str(proposal.id),
            status=proposal.status,
            session_id=str(proposal.session_id) if proposal.session_id else None,
            expires_at=proposal.expires_at.isoformat() if proposal.expires_at else None,
            hidden_because="blocked",
        )
    try:
        solution = await load_solution(db, proposal)
    except SolutionInvalid:
        raise HTTPException(status.HTTP_404_NOT_FOUND, _NOT_FOUND) from None
    authority = await authority_for_principal(request, db, actor.principal)
    verdicts = await solution_verdicts(
        db,
        solution,
        tenant_id=proposal.tenant_id,
        authority=authority,
        scope=actor.scope,
    )
    flow = solution.flow
    sees_edited = flow is not None and (
        flow.flow_id is not None
        and await sees_flow(db, authority, actor.scope, flow.flow_id, proposal.tenant_id)
    )
    trigger_needs = (
        missing_permissions(
            authority,
            actor.scope,
            await part_departments(db, flow.spec, flow.flow_id, proposal.tenant_id),
        )
        if flow is not None
        else None
    )
    result = proposal.result or {}
    applied = result.get("applied") if isinstance(result.get("applied"), dict) else None
    stored_issues = result.get("issues")
    issues = stored_issues if isinstance(stored_issues, list) else []
    refusal = result.get("refusal")
    failed_part = result.get("failedPart")
    failed_step = result.get("failedStep")
    failed_reason = result.get("failedReason")
    stored_notices = result.get("notices")
    notices = {
        str(part): [code for code in codes if isinstance(code, str)]
        for part, codes in (stored_notices.items() if isinstance(stored_notices, dict) else ())
        if isinstance(codes, list)
    }
    return SolutionDTO(
        id=str(proposal.id),
        status=proposal.status,
        session_id=str(proposal.session_id) if proposal.session_id else None,
        summary=solution.summary,
        rationale=solution.rationale,
        expires_at=proposal.expires_at.isoformat() if proposal.expires_at else None,
        parts=await _parts(
            db,
            solution,
            verdicts,
            proposal.tenant_id,
            _Reader(
                scope=actor.scope,
                sees_departments=tenant_wide_read(authority, perm(DEPARTMENT, VIEW)),
                sees_flows=sees_edited,
                trigger_needs=trigger_needs,
                authority=authority,
                result=proposal.result or {},
            ),
        ),
        may_apply=proposal.status == "draft" and any(v.allowed for v in verdicts.values()),
        created=SolutionCreatedDTO(**applied["created"]) if applied else None,
        skipped=[SolutionSkippedDTO(**entry) for entry in applied["skipped"]] if applied else [],
        unpublished=[SolutionUnpublishedDTO(**entry) for entry in applied.get("unpublished") or []]
        if applied
        else [],
        flow_draft_id=applied.get("flowDraftId") if applied else None,
        refusal=refusal if isinstance(refusal, str) else None,
        failed_part=failed_part if isinstance(failed_part, str) else None,
        failed_step=failed_step if isinstance(failed_step, int) else None,
        failed_reason=failed_reason if isinstance(failed_reason, str) else None,
        issues=[SolutionIssueDTO(**issue) for issue in issues if isinstance(issue, dict)],
        notices=notices,
    )


@router.get(
    "/copilot/solutions/{proposal_id}",
    response_model=SolutionDTO,
    dependencies=[Depends(require_permission(COPILOT_USE))],
)
async def get_solution(
    request: Request, proposal_id: uuid.UUID, db: DbSession, actor: _Actor
) -> SolutionDTO:
    proposal = await _owned(db, actor, proposal_id)
    dto = await _dto(request, db, actor, proposal)
    await db.commit()  # keep a lazy expiry
    return dto


@router.post(
    "/copilot/solutions/{proposal_id}/apply",
    response_model=SolutionDTO,
    dependencies=[Depends(require_permission(COPILOT_USE))],
)
async def apply_solution_route(
    request: Request,
    proposal_id: uuid.UUID,
    db: DbSession,
    actor: _Actor,
    body: ApplySolutionIn | None = None,
) -> SolutionDTO:
    """Apply every included part the caller may apply; the rest is reported
    as skipped. A refusal (and the part to blame) stays on the proposal."""
    proposal = await _owned(db, actor, proposal_id)
    try:
        await apply_solution(
            db,
            principal=actor.principal,
            member=actor.member,
            proposal_id=proposal.id,
            include=body.include if body is not None else None,
            now=_now(),
        )
    except SolutionInvalid as exc:
        await announce_solution(db, proposal)
        await db.commit()
        raise _refused(exc) from None
    dto = await _dto(request, db, actor, proposal)
    # The owner's other tabs show the outcome too.
    await announce_solution(db, proposal)
    await db.commit()
    return dto


@router.get(
    "/copilot/flow-drafts/{proposal_id}",
    response_model=FlowDraftDTO,
    dependencies=[Depends(require_permission(COPILOT_USE))],
)
async def get_flow_draft(
    proposal_id: uuid.UUID,
    request: Request,
    db: DbSession,
    actor: Annotated[HumanActor, Depends(require_flow_write())],
) -> FlowDraftDTO:
    """The applied solution's flow draft, with the created agents' real ids,
    for the editor to open (`?draft=`). Gone a week after the apply
    (`flow_draft_expires_at`), however long the proposal waited before.
    Only for who may publish it: management rights in the draft spec's
    owning department and, for an edit, in the one owning the flow now."""
    proposal = await tenant_row(db, CopilotProposal, proposal_id, actor.principal.tenant_id)
    if (
        proposal is None
        or proposal.kind != SOLUTION_KIND
        or not await owned_by(db, proposal, actor.member)
    ):
        raise HTTPException(status.HTTP_404_NOT_FOUND, _DRAFT_NOT_FOUND)
    draft = flow_draft(proposal)
    if draft is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, _DRAFT_NOT_FOUND)
    expires_at = flow_draft_expires_at(proposal)
    if expires_at is not None and expires_at <= _now():
        raise HTTPException(status.HTTP_410_GONE, "flow draft expired")
    if await is_blocked(db, proposal):
        raise _refused(SolutionInvalid("system_blocked"))
    flow_id = draft.get("flowId")
    authority = await authority_for_principal(request, db, actor.principal)
    spec = draft["spec"] if isinstance(draft.get("spec"), dict) else {}
    edited = uuid_or_none(flow_id) if isinstance(flow_id, str) else None
    for department_id in await part_departments(db, spec, edited, actor.principal.tenant_id):
        if not may_manage_flow(authority, actor.scope, department_id):
            raise _may_not_manage_here()
    layout = draft.get("layout")
    base = draft.get("baseSemver")
    waiting = draft.get(TRIGGERS_KEY)
    return FlowDraftDTO(
        triggers=[
            SolutionFlowTriggerDTO(
                index=int(t.get("index", i)),
                kind=t.get("kind") if isinstance(t.get("kind"), str) else None,
                name=t.get("name") if isinstance(t.get("name"), str) else None,
                event_type=t.get("eventType") if isinstance(t.get("eventType"), str) else None,
                status=ON_PUBLISH,
            )
            for i, t in enumerate(waiting if isinstance(waiting, list) else [])
            if isinstance(t, dict)
        ],
        id=str(proposal.id),
        spec=draft["spec"],
        layout=layout if isinstance(layout, dict) else None,
        flow_id=flow_id if isinstance(flow_id, str) else None,
        base_semver=base if isinstance(base, str) else None,
        expires_at=expires_at.isoformat() if expires_at else None,
    )

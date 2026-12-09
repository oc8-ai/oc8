"""Flow publish + run endpoints (§14a.5). Declarative orchestration; the engine
creates handoffs and tracks state but executes no work itself."""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import uuid
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy import func, select

from oc8 import models as m
from oc8.agents.repo import RunReach, runnable_agent_clause, start_reach
from oc8.api.deps import CurrentPrincipal, DbSession, require_permission
from oc8.approvals.repo import decided_flow_cards
from oc8.auth.principal import Principal
from oc8.authz.authority import authority_for_member
from oc8.authz.permissions import FLOW, MANAGE, RUN_START, VIEW, perm
from oc8.authz.scope import HumanActor, scope_for_member, scope_for_principal
from oc8.collab.flow_agent_stage import check_start_reach
from oc8.collab.flow_context import STARTER_TOKEN_ROLE_KEY, attempt_of, stage_state
from oc8.collab.flow_engine import CANCELLABLE, FlowError, cancel_flow_run, start_flow_run
from oc8.collab.flow_spec import FlowSpec, FlowSpecError, Stage, parse_flow_spec
from oc8.models.core import DEPARTMENT_KIND_PERSONAL
from oc8.runtime.registry import rehearsal_runtime_clause
from oc8.schemas.base import CamelModel

router = APIRouter()


class PublishFlowRequest(CamelModel):
    spec: dict[str, Any]


class StartFlowRequest(CamelModel):
    context: dict[str, Any] = {}


class FlowVersionDTO(CamelModel):
    id: str
    flow_id: str
    name: str
    semver: str


class FlowStageDTO(CamelModel):
    """One stage of a run: what the spec says of it and how far it got.
    `pending` until it fires or is skipped."""

    id: str
    kind: str
    status: str
    #: An agent stage's agent (from the spec), so a run's row links to its log.
    agent_id: str | None = None
    #: A handoff stage's gate (`auto` or `approval`): a gated one waits in My work.
    gate: str | None = None
    result: dict[str, Any] | None = None
    run_id: str | None = None
    approval_id: str | None = None
    handoff_id: str | None = None
    error: str | None = None
    fired_at: str | None = None
    after: str | list[str] | None = None
    after_all: list[str] | None = None
    condition: str | None = None
    #: An approval stage's card once it is closed: `approved`, `rejected` or
    #: `expired`, who decided (a display name; none for an expiry), when,
    #: and the note the decider wrote. Nothing more of the card.
    decision: str | None = None
    decided_by: str | None = None
    decided_at: str | None = None
    decision_note: str | None = None
    #: An agent or for-each stage's retry settings (from the spec), and for
    #: a fired agent stage the attempt it is on (1 for the first).
    retries: int | None = None
    timeout_minutes: int | None = None
    attempt: int | None = None
    #: Why the previous attempt failed, once a retry started.
    last_attempt_error: str | None = None
    #: A for-each stage's batch once created, and its counts: `total` from
    #: the start, `done` and `failed` once the stage has settled.
    batch_id: str | None = None
    done: int | None = None
    failed: int | None = None
    total: int | None = None


def _count(value: Any) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


class FlowRunDTO(CamelModel):
    id: str
    flow_version_id: str
    flow_id: str = ""
    status: str
    current_stages: list[Any]
    #: The start data and what the stages wrote; reserved `__` keys hidden.
    context: dict[str, Any] = {}
    trigger_event: str | None = None
    started_by: str | None = None
    stages: list[FlowStageDTO] = []


class FlowListDTO(CamelModel):
    id: str
    name: str
    semver: str
    #: The current version: what `POST /flow-versions/{id}/start` starts.
    version_id: str
    spec: dict[str, Any]
    run_count: int


class FlowDTO(CamelModel):
    id: str
    name: str
    archived: bool


#: Start-data keys the engine owns; a caller's values for them are dropped.
_ENGINE_KEYS = frozenset({"stages"})


def _start_data(context: dict[str, Any]) -> dict[str, Any]:
    """The caller's start data without the keys the engine owns: `stages`
    and every reserved `__` key (the starter's token role among them)."""
    return {
        key: value
        for key, value in context.items()
        if key not in _ENGINE_KEYS and not key.startswith("__")
    }


async def _caller_member(db: DbSession, principal: Principal) -> m.OrgMember | None:
    """The member behind an operator token; None for any other caller."""
    try:
        member, _scope = await scope_for_principal(db, principal, upsert=True)
    except PermissionError:
        return None
    return member


async def _refuse_unreachable_agents(
    db: DbSession, spec: FlowSpec, member: m.OrgMember | None, principal: Principal
) -> None:
    """403 listing every agent of the spec's agent stages that `member` may
    not start, each with the reason. Checked as an agent stage is when it
    fires, with the caller's own live token role: fails closed."""
    agent_ids = list(dict.fromkeys(s.agent.agent_id for s in spec.stages if s.agent is not None))
    if not agent_ids:
        return
    refused: list[dict[str, str]] = []
    for agent_id in agent_ids:
        if member is None:
            reasons = ["Only a member may run agents in a flow"]
        else:
            reasons = await check_start_reach(
                db, member_id=member.id, agent_ids=[agent_id], token_role=principal.role
            )
        if reasons:
            refused.append({"agentId": str(agent_id), "reason": reasons[0]})
    if refused:
        raise HTTPException(
            status.HTTP_403_FORBIDDEN,
            {
                "error": "agents_not_startable",
                "message": "You may not start every agent this flow runs",
                "agents": refused,
            },
        )


async def _refuse_unusable_departments(db: DbSession, spec: FlowSpec, tenant_id: uuid.UUID) -> None:
    """400 when an approval stage asks a department that does not exist, was
    archived, or is somebody's personal department."""
    refused: list[dict[str, str]] = []
    for stage in spec.stages:
        if stage.approval is None:
            continue
        dept_id = stage.approval.department_id
        department = (
            await db.execute(
                select(m.Department).where(
                    m.Department.id == dept_id, m.Department.tenant_id == tenant_id
                )
            )
        ).scalar_one_or_none()
        if department is None:
            reason = f"The department {dept_id} does not exist"
        elif department.deleted_at is not None:
            reason = f"The department '{department.name}' was archived"
        elif department.kind == DEPARTMENT_KIND_PERSONAL:
            reason = f"The department '{department.name}' is a personal department"
        else:
            continue
        refused.append({"stageId": stage.id, "reason": reason})
    if refused:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            {
                "error": "approval_department_unusable",
                "message": "; ".join(f"stage '{r['stageId']}': {r['reason']}" for r in refused),
                "stages": refused,
            },
        )


def _hash(spec: dict[str, Any]) -> bytes:
    canonical = json.dumps(spec, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).digest()


@router.post(
    "/flows",
    response_model=FlowVersionDTO,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(require_permission(perm(FLOW, MANAGE)))],
)
async def publish(
    body: PublishFlowRequest, db: DbSession, principal: CurrentPrincipal
) -> FlowVersionDTO:
    try:
        spec = parse_flow_spec(body.spec, publishing=True)
    except FlowSpecError as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(exc)) from exc
    await _refuse_unusable_departments(db, spec, principal.tenant_id)
    await _refuse_unreachable_agents(db, spec, await _caller_member(db, principal), principal)

    flow = (
        await db.execute(
            select(m.Flow).where(m.Flow.tenant_id == principal.tenant_id, m.Flow.name == spec.id)
        )
    ).scalar_one_or_none()
    if flow is None:
        flow = m.Flow(tenant_id=principal.tenant_id, name=spec.id)
        db.add(flow)
        await db.flush()

    existing = (
        await db.execute(
            select(m.FlowVersion).where(
                m.FlowVersion.flow_id == flow.id, m.FlowVersion.semver == spec.version
            )
        )
    ).scalar_one_or_none()
    if existing is not None:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST, f"flow version {spec.version} already exists"
        )

    version = m.FlowVersion(
        tenant_id=principal.tenant_id,
        flow_id=flow.id,
        semver=spec.version,
        spec=body.spec,
        artifact_hash=_hash(body.spec),
    )
    db.add(version)
    await db.flush()
    flow.current_version_id = version.id
    # Publishing a new version of an archived flow brings it back: the name is
    # unique per tenant, so this is the only way to reuse it.
    flow.archived_at = None
    await db.flush()
    return FlowVersionDTO(
        id=str(version.id), flow_id=str(flow.id), name=flow.name, semver=version.semver
    )


@router.post(
    "/flow-versions/{version_id}/start",
    response_model=FlowRunDTO,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(require_permission(RUN_START))],
)
async def start(
    version_id: uuid.UUID, body: StartFlowRequest, db: DbSession, principal: CurrentPrincipal
) -> FlowRunDTO:
    version = await db.get(m.FlowVersion, version_id)
    if version is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "flow version not found")
    flow = await db.get(m.Flow, version.flow_id)
    if flow is not None and flow.archived_at is not None:
        raise HTTPException(
            status.HTTP_409_CONFLICT, "this flow is archived; publish it again to start it"
        )
    spec = parse_flow_spec(version.spec)
    await _refuse_unusable_departments(db, spec, principal.tenant_id)
    member = await _caller_member(db, principal)
    await _refuse_unreachable_agents(db, spec, member, principal)
    context = _start_data(body.context)
    if member is not None:
        # The starter's own live token role, never the caller's say-so:
        # `_start_data` dropped any value the caller sent for it.
        context[STARTER_TOKEN_ROLE_KEY] = principal.role
    try:
        run = await start_flow_run(
            db,
            tenant_id=principal.tenant_id,
            flow_version=version,
            spec=spec,
            context=context,
            started_by=member.id if member is not None else None,
        )
    except FlowError as exc:
        # A stage naming a handoff type that no longer exists, or a condition
        # the engine cannot read: the caller's flow, not a server fault.
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(exc)) from exc
    return await _run_dto(db, run, await _approval_reader(db, principal))


@router.get(
    "/flow-runs/{run_id}",
    response_model=FlowRunDTO,
    dependencies=[Depends(require_permission(perm(FLOW, VIEW)))],
)
async def get_run(run_id: uuid.UUID, db: DbSession, principal: CurrentPrincipal) -> FlowRunDTO:
    run = await db.get(m.FlowRun, run_id)
    if run is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "flow run not found")
    return await _run_dto(db, run, await _approval_reader(db, principal))


@router.post(
    "/flow-runs/{run_id}/cancel",
    response_model=FlowRunDTO,
    dependencies=[Depends(require_permission(perm(FLOW, MANAGE)))],
)
async def cancel_run(run_id: uuid.UUID, db: DbSession, principal: CurrentPrincipal) -> FlowRunDTO:
    """Stop a running flow: its open handoffs are rejected and the agent runs
    working them cancelled. 409 once the run has ended.

    Gated on `flow:manage` like publish and archive, NOT on `run:control`: the
    cancel rejects handoffs and stops agent runs in every department the flow
    reaches, and `run:control` is delegatable to a role whose reach is one
    department's seats. Neither door it would bypass (handoff reject, agent run
    cancel) admits such a caller outside its reach."""
    run = await db.get(m.FlowRun, run_id, with_for_update=True)
    if run is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "flow run not found")
    try:
        await cancel_flow_run(db, run, principal=principal)
    except FlowError as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, str(exc)) from exc
    return await _run_dto(db, run, await _approval_reader(db, principal))


@router.get(
    "/flow-runs",
    response_model=list[FlowRunDTO],
    dependencies=[Depends(require_permission(perm(FLOW, VIEW)))],
)
async def list_runs(db: DbSession, principal: CurrentPrincipal) -> list[FlowRunDTO]:
    rows = (await db.execute(select(m.FlowRun))).scalars().all()
    reader = await _approval_reader(db, principal)
    # Every run's cards in one query, not one per run.
    decisions = await _decisions(db, reader, set().union(*(_card_ids(r) for r in rows)))
    return [await _run_dto(db, r, reader, decisions) for r in rows]


class StartableAgentDTO(CamelModel):
    id: str
    name: str


def _escape_like(value: str) -> str:
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


@router.get(
    "/flows/startable-agents",
    response_model=list[StartableAgentDTO],
    dependencies=[Depends(require_permission(perm(FLOW, MANAGE)))],
)
async def startable_agents(
    db: DbSession,
    principal: CurrentPrincipal,
    q: Annotated[str, Query(max_length=200)] = "",
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
) -> list[StartableAgentDTO]:
    """The agents the caller may put in an agent stage: what publishing a
    flow with them would admit (`_refuse_unreachable_agents`). Published, on
    a built-in runtime, and inside the caller's own start reach, computed
    once from their live token role. Only flow authors need it.

    By name, the first `limit` whose name contains `q` (case aside). Every
    rule is in the one SQL statement (`startable_agent_rows`), so an agent
    the caller may not start never makes a page short."""
    member = await _caller_member(db, principal)
    if member is None:
        return []
    reach = await start_reach(
        db,
        authority=await authority_for_member(db, member, token_role=principal.role),
        scope=await scope_for_member(db, member, token_role=principal.role),
    )
    rows = await startable_agent_rows(
        db, tenant_id=principal.tenant_id, reach=reach, q=q, limit=limit
    )
    return [StartableAgentDTO(id=str(agent.id), name=agent.name) for agent in rows]


async def startable_agent_rows(
    db: DbSession, *, tenant_id: uuid.UUID, reach: RunReach, q: str, limit: int
) -> list[m.Agent]:
    """The first `limit` agents by name, whose name contains `q`, that an
    agent stage may run under `reach`, cut in ONE statement: published, not
    the tenant assistant, startable (`runnable_agent_clause`, which is
    `agent_runnable_in`) and on a runtime that honours rehearsal
    (`rehearsal_runtime_clause`, which is `runtime_supports_rehearsal`)."""
    query = (
        select(m.Agent)
        .where(
            m.Agent.tenant_id == tenant_id,
            m.Agent.is_tenant_assistant.is_(False),
            m.Agent.current_version_id.is_not(None),
            runnable_agent_clause(reach),
            rehearsal_runtime_clause(),
        )
        .order_by(func.lower(m.Agent.name), m.Agent.name, m.Agent.id)
        .limit(limit)
    )
    typed = q.strip()
    if typed:
        query = query.where(m.Agent.name.ilike(f"%{_escape_like(typed)}%", escape="\\"))
    return list((await db.execute(query)).scalars().all())


@router.get(
    "/flows",
    response_model=list[FlowListDTO],
    dependencies=[Depends(require_permission(perm(FLOW, VIEW)))],
)
async def list_flows(db: DbSession, principal: CurrentPrincipal) -> list[FlowListDTO]:
    flows = (await db.execute(select(m.Flow).where(m.Flow.archived_at.is_(None)))).scalars().all()
    out: list[FlowListDTO] = []
    for flow in flows:
        version = (
            await db.get(m.FlowVersion, flow.current_version_id)
            if flow.current_version_id
            else None
        )
        if version is None:
            continue
        run_count = (
            await db.execute(
                select(func.count())
                .select_from(m.FlowRun)
                .where(m.FlowRun.flow_version_id == version.id)
            )
        ).scalar_one()
        out.append(
            FlowListDTO(
                id=str(flow.id),
                name=flow.name,
                semver=version.semver,
                version_id=str(version.id),
                spec=version.spec,
                run_count=int(run_count),
            )
        )
    return out


@router.post(
    "/flows/{flow_id}/archive",
    response_model=FlowDTO,
    dependencies=[Depends(require_permission(perm(FLOW, MANAGE)))],
)
async def archive_flow(flow_id: uuid.UUID, db: DbSession, principal: CurrentPrincipal) -> FlowDTO:
    """Hide a flow, stop new runs of it and cancel the runs still going.

    The open runs are cancelled in the same request (same path as
    `POST /flow-runs/{id}/cancel`): an archived flow leaves the list, and with
    it the only place its runs could be reached to stop them. Ended runs keep
    their history. Idempotent."""
    flow = await db.get(m.Flow, flow_id)
    if flow is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "flow not found")
    if flow.archived_at is None:
        flow.archived_at = dt.datetime.now(tz=dt.UTC)
        await db.flush()
    open_runs = (
        (
            await db.execute(
                select(m.FlowRun)
                .join(m.FlowVersion, m.FlowVersion.id == m.FlowRun.flow_version_id)
                .where(m.FlowVersion.flow_id == flow.id, m.FlowRun.status.in_(CANCELLABLE))
                .with_for_update(of=m.FlowRun)
            )
        )
        .scalars()
        .all()
    )
    for run in open_runs:
        await cancel_flow_run(db, run, principal=principal)
    return FlowDTO(id=str(flow.id), name=flow.name, archived=True)


def _text(value: Any) -> str | None:
    return None if value is None else str(value)


def _stage_dto(run: m.FlowRun, stage_id: str, kind: str, **spec_fields: Any) -> FlowStageDTO:
    state = stage_state(run, stage_id)
    result = state.get("result")
    kind = str(state.get("kind") or kind)
    table = result if kind == "for_each" and isinstance(result, dict) else {}
    return FlowStageDTO(
        id=stage_id,
        kind=kind,
        status=str(state.get("status") or "pending"),
        result=result if isinstance(result, dict) else None,
        run_id=_text(state.get("run_id")),
        approval_id=_text(state.get("approval_id")),
        handoff_id=_text(state.get("handoff_id")),
        error=_text(state.get("error")),
        last_attempt_error=_text(state.get("last_attempt_error")),
        fired_at=_text(state.get("fired_at")),
        attempt=attempt_of(state) if kind == "agent" and state.get("fired_at") else None,
        batch_id=_text(state.get("batch_id")),
        done=_count(table.get("done")),
        failed=_count(table.get("failed")),
        total=_count(table.get("total", state.get("items_count"))),
        **spec_fields,
    )


def _retry_fields(stage: Stage) -> dict[str, int | None]:
    """An agent or for-each stage's `retries` and `timeout_minutes`."""
    body = stage.agent or stage.for_each
    if body is None:
        return {}
    return {"retries": body.retries, "timeout_minutes": body.timeout_minutes}


def _stage_dtos(run: m.FlowRun, version: m.FlowVersion | None) -> list[FlowStageDTO]:
    """Every stage of the run's spec in spec order, or, when the stored spec
    no longer parses, the stages the run recorded."""
    try:
        spec = parse_flow_spec(version.spec) if version is not None else None
    except FlowSpecError:
        spec = None
    if spec is not None:
        return [
            _stage_dto(
                run,
                s.id,
                s.kind,
                agent_id=str(s.agent.agent_id) if s.agent is not None else None,
                gate=s.handoff.gate if s.handoff is not None else None,
                after=s.after,
                after_all=s.after_all,
                condition=s.condition,
                **_retry_fields(s),
            )
            for s in spec.stages
        ]
    recorded = (run.context or {}).get("stages") or {}
    return [_stage_dto(run, str(stage_id), "handoff") for stage_id in recorded]


async def _approval_reader(db: DbSession, principal: Principal) -> HumanActor | None:
    """The caller as an approvals reader, or None for a caller who is no
    member (who then sees no decision details)."""
    try:
        member, scope = await scope_for_principal(db, principal, upsert=True)
    except PermissionError:
        return None
    if member is None:
        return None
    return HumanActor(principal=principal, member=member, scope=scope)


#: How a card was decided: `(status, decided_at, reason, decider's name)`.
_Decision = tuple[str, dt.datetime | None, str | None, str | None]


def _card_ids(run: m.FlowRun) -> set[uuid.UUID]:
    """The approval cards a run's stages raised, from its recorded state."""
    ids: set[uuid.UUID] = set()
    for state in ((run.context or {}).get("stages") or {}).values():
        raw = state.get("approval_id") if isinstance(state, dict) else None
        if raw is None:
            continue
        try:
            ids.add(uuid.UUID(str(raw)))
        except ValueError:
            continue
    return ids


async def _decisions(
    db: DbSession, reader: HumanActor | None, card_ids: set[uuid.UUID]
) -> dict[uuid.UUID, _Decision]:
    """How each of these closed cards was decided, in ONE query, and only for
    the cards `reader` may see in the approvals inbox (`decided_flow_cards`)."""
    if not card_ids or reader is None:
        return {}
    rows = await decided_flow_cards(db, card_ids, actor=reader)
    return {row[0]: (row[1], row[2], row[3], row[4]) for row in rows}


def _with_decisions(
    stages: list[FlowStageDTO], decisions: dict[uuid.UUID, _Decision]
) -> list[FlowStageDTO]:
    """Each closed approval stage with how its card was decided, when the
    reader may see it. The stage's own status shows either way."""
    out: list[FlowStageDTO] = []
    for stage in stages:
        try:
            card = uuid.UUID(stage.approval_id) if stage.approval_id else None
        except ValueError:
            card = None
        found = decisions.get(card) if card is not None and stage.kind == "approval" else None
        if found is None:
            out.append(stage)
            continue
        decision, decided_at, reason, decider = found
        out.append(
            stage.model_copy(
                update={
                    "decision": decision,
                    "decided_by": decider or None,
                    "decided_at": decided_at.isoformat() if decided_at is not None else None,
                    "decision_note": reason or None,
                }
            )
        )
    return out


async def _run_dto(
    db: DbSession,
    run: m.FlowRun,
    reader: HumanActor | None,
    decisions: dict[uuid.UUID, _Decision] | None = None,
) -> FlowRunDTO:
    """A run as `reader` (`_approval_reader`) sees it. `decisions` are its
    cards' (`_decisions`), read here when not given: a list reads every
    run's at once."""
    version = await db.get(m.FlowVersion, run.flow_version_id)
    if decisions is None:
        decisions = await _decisions(db, reader, _card_ids(run))
    return FlowRunDTO(
        id=str(run.id),
        flow_version_id=str(run.flow_version_id),
        flow_id=str(version.flow_id) if version is not None else "",
        status=run.status,
        current_stages=list(run.current_stages),
        context={k: v for k, v in (run.context or {}).items() if not k.startswith("__")},
        trigger_event=run.trigger_event,
        started_by=str(run.started_by) if run.started_by is not None else None,
        stages=_with_decisions(_stage_dtos(run, version), decisions),
    )

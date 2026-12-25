"""Flow publish + run endpoints (§14a.5). Declarative orchestration; the engine
creates handoffs and tracks state but executes no work itself."""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import re
import uuid
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response, status
from pydantic import AfterValidator, Field
from sqlalchemy import and_, func, select, tuple_, update

from oc8 import models as m
from oc8.agents.repo import (
    RunReach,
    agents_whose_work_is_visible,
    resolve_run_reach,
    run_reachable_agent_ids,
    runnable_agent_clause,
    start_reach,
)
from oc8.api.deps import (
    CurrentPrincipal,
    DbSession,
    require_flow_read,
    require_flow_write,
    require_permission,
)
from oc8.api.v1.agent_batches import _safe_filename, batch_results, results_response
from oc8.approvals.repo import decided_flow_cards, visible_flow_cards
from oc8.audit import append_event
from oc8.auth.principal import Principal
from oc8.authz.authority import (
    Authority,
    authority_for_member,
    authority_for_principal,
    tenant_wide_read,
)
from oc8.authz.flow_access import (
    FLOW_VIEW,
    flow_department,
    flow_departments,
    manages_all_flows,
    may_manage_flow,
    may_manage_flow_triggers,
    may_view_flow,
    viewable_flow_departments,
)
from oc8.authz.permissions import AGENT, RUN, RUN_START, VIEW, perm
from oc8.authz.scope import HumanActor, scope_for_member, scope_for_principal
from oc8.collab.flow_context import (
    EVENT_FIELDS_KEY,
    EVENT_KEY,
    HISTORY_KEY,
    REPEAT_KEY,
    STARTER_TOKEN_ROLE_KEY,
    attempt_of,
    clean_start_data,
    round_of,
    stage_state,
)
from oc8.collab.flow_engine import CANCELLABLE, FlowError, cancel_flow_run, start_flow_run
from oc8.collab.flow_finished import (
    AGENT_RUN_FINISHED,
    CORE_SOURCE,
    FINISHED_EVENT_TYPES,
    FLOW_RUN_FINISHED,
    creator_sees_source,
)
from oc8.collab.flow_for_each_stage import ITEMS_COUNT_KEY
from oc8.collab.flow_spec import (
    FlowSpec,
    FlowSpecError,
    Stage,
    parse_flow_spec,
    repeat_rule_of,
)
from oc8.collab.flow_triggers import FLOW_ARCHIVED, pause_triggers_without_flow_rights
from oc8.collab.flow_validation import (
    AGENT_NOT_STARTABLE,
    DEPARTMENT_UNUSABLE,
    FLOW_DEPARTMENT_UNUSABLE,
    INVALID_SPEC,
    UNKNOWN_HANDOFF_TYPE,
    UNKNOWN_NEW_AGENT,
    FlowIssue,
    agent_issues,
    department_issues,
    validate_flow_spec,
)
from oc8.copilot.solution_triggers import create_draft_triggers
from oc8.copilot.solutions import agent_namer, department_namer
from oc8.data_rights.results import flow_start_hidden, stages_hidden
from oc8.db.lists import one_of
from oc8.ids import uuid_or_none
from oc8.modelrouter.subscription_guard import (
    SubscriptionModelNotManualOnly,
    assert_flow_manual_only_compatible,
    flow_has_enabled_trigger,
)
from oc8.runtime.registry import rehearsal_runtime_clause
from oc8.schemas.base import CamelModel
from oc8.schemas.dto import SolutionFlowTriggerDTO

router = APIRouter()


MAX_LAYOUT_STAGES = 200
LAYOUT_LIMIT = 100_000.0
_STAGE_KEY = re.compile(r"^[\w-]+$")


class LayoutPoint(CamelModel):
    x: Annotated[float, Field(ge=-LAYOUT_LIMIT, le=LAYOUT_LIMIT, allow_inf_nan=False)]
    y: Annotated[float, Field(ge=-LAYOUT_LIMIT, le=LAYOUT_LIMIT, allow_inf_nan=False)]


def _checked_layout(value: dict[str, LayoutPoint]) -> dict[str, LayoutPoint]:
    if len(value) > MAX_LAYOUT_STAGES:
        raise ValueError(f"a layout holds at most {MAX_LAYOUT_STAGES} stages")
    for key in value:
        if not _STAGE_KEY.fullmatch(key):
            raise ValueError(f"'{key}' is not a stage id")
    return value


Layout = Annotated[dict[str, LayoutPoint], AfterValidator(_checked_layout)]


def _layout_for(layout: Layout | None, stage_ids: Iterable[str]) -> dict[str, Any] | None:
    """The layout as stored: only the stages the flow has."""
    if layout is None:
        return None
    known = set(stage_ids)
    return {k: {"x": p.x, "y": p.y} for k, p in layout.items() if k in known}


class PublishFlowRequest(CamelModel):
    spec: dict[str, Any]
    #: Where the canvas drew the stages. Kept beside the versions, not in the
    #: spec: it never changes the artifact hash.
    layout: Layout | None = None
    #: The flow this version belongs to, when the editor republishes one. A
    #: flow is not always named after its spec id (seeded and plugin flows carry
    #: a display name), so the name alone cannot find it. Without it the flow is
    #: the one named after the spec id, or a new one.
    flow_id: uuid.UUID | None = None
    #: The Copilot flow draft this publishes (`GET /copilot/flow-drafts/{id}`):
    #: its first publish creates the triggers it waits with, switched off.
    copilot_draft_id: uuid.UUID | None = None


class FlowLayoutRequest(CamelModel):
    layout: Layout


class FlowLayoutDTO(CamelModel):
    layout: dict[str, Any]


class StartFlowRequest(CamelModel):
    context: dict[str, Any] = {}


class FlowVersionDTO(CamelModel):
    id: str
    flow_id: str
    name: str
    semver: str
    #: The Copilot draft's triggers this publish created (switched off), or
    #: why one was not.
    copilot_triggers: list[SolutionFlowTriggerDTO] = []


class FlowStageRepeatDTO(CamelModel):
    """A stage's repeat rule (from the spec): when it ends with `when`, the
    run goes back to `back_to`, at most `max` times."""

    back_to: str
    when: str
    max: int


class FlowStageRoundDTO(CamelModel):
    """An earlier round of a stage, as it ended when the run went back.

    `reason` is why that round sent the run back (on the stage whose rule
    did): an agent or for-each stage's error, shown like its `error`; an
    approval's note only to a reader who may see its card, like the
    `decision*` fields of an approval stage's round."""

    round: int
    status: str | None = None
    result: dict[str, Any] | None = None
    error: str | None = None
    run_id: str | None = None
    approval_id: str | None = None
    batch_id: str | None = None
    handoff_id: str | None = None
    at: str | None = None
    reason: str | None = None
    decision: str | None = None
    decided_by: str | None = None
    decided_at: str | None = None
    decision_note: str | None = None


class FlowStageDTO(CamelModel):
    """One stage of a run: what the spec says of it and how far it got.
    `pending` until it fires or is skipped."""

    id: str
    kind: str
    status: str
    #: The stage's readable name from the spec; the UI shows the id without one.
    title: str | None = None
    #: An agent stage's agent (from the spec), so a run's row links to its log.
    agent_id: str | None = None
    #: A handoff stage's gate (`auto` or `approval`): a gated one waits in My work.
    gate: str | None = None
    result: dict[str, Any] | None = None
    run_id: str | None = None
    approval_id: str | None = None
    handoff_id: str | None = None
    error: str | None = None
    #: Why an agent stage's run ended without a result, as a code the UI
    #: words in the reader's language (`{"code": "answer_budget", "tokens":
    #: 8192}`); none when the run's end says nothing more than `error`.
    failure: dict[str, Any] | None = None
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
    #: A for-each stage's tokens per item (its batch's cap is this times
    #: its items, at most the batch ceiling).
    max_tokens_per_item: int | None = None
    attempt: int | None = None
    #: Why the previous attempt failed, once a retry started.
    last_attempt_error: str | None = None
    last_attempt_failure: dict[str, Any] | None = None
    #: A for-each stage's batch once created, and its counts: live from the
    #: batch while the stage runs, from its result once it has settled.
    batch_id: str | None = None
    done: int | None = None
    failed: int | None = None
    total: int | None = None
    #: A settled for-each stage's table: its first rows, and whether rows
    #: or text were left out (the export has them all).
    rows: list[dict[str, Any]] | None = None
    truncated: bool | None = None
    #: How many items the for-each stage runs, once it started.
    items_count: int | None = None
    #: The for-each stage's batch's status, and why it is paused (only while
    #: it is: e.g. `agent_paused` for a used-up budget).
    batch_status: str | None = None
    paused_reason: str | None = None
    #: Whether the reader may open the batch in the agent's Batch tab (they
    #: may see the agent's runs). A for-each stage's table and its export
    #: (`GET /flow-runs/{id}/stages/{stage}/table`) need only `flow:view`.
    can_open_batch: bool | None = None
    #: For an approval stage waiting on its card: whether the reader may
    #: see that card (`approvals.repo.visible_to`), so open it in My work.
    can_open_card: bool | None = None
    #: The round the stage is in (1 until a repeat sent the run back over
    #: it), and for a stage inside a repeat rule's round set the most rounds
    #: it can have (the rule's `max` + 1); None outside every round set.
    round: int = 1
    max_rounds: int | None = None
    #: The stage's own repeat rule, if it has one.
    repeat: FlowStageRepeatDTO | None = None
    #: The stage's earlier rounds, oldest first.
    history: list[FlowStageRoundDTO] = []
    #: The stage ran an agent in a department the reader cannot see: it
    #: shows its status (and what the spec says of it) and nothing it did --
    #: no result, table, error, attempts or earlier rounds' details.
    hidden: bool = False


def _count(value: Any) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


class FlowRunRoundDTO(CamelModel):
    """Where a repeat rule is: its current round and the most it can reach
    (the rule's `max` + 1, as a stage's `max_rounds`)."""

    round: int
    max_rounds: int


class StartedByTriggerDTO(CamelModel):
    id: str
    kind: str
    name: str | None = None
    event_source: str | None = None
    event_type: str | None = None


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
    #: The trigger that started the run (`collab.flow_triggers`); None for a
    #: run started by hand or through the API.
    started_by_trigger_id: str | None = None
    #: What that trigger is, to show "Started by ..."; None when it is gone.
    started_by_trigger: StartedByTriggerDTO | None = None
    stages: list[FlowStageDTO] = []
    #: The repeat rules that sent the run back, by the stage that has the
    #: rule. Why they did shows per stage (`history`), to who may see it.
    rounds: dict[str, FlowRunRoundDTO] = {}
    #: The flow's saved canvas layout (its current one, not the version's).
    layout: dict[str, Any] | None = None
    #: Whether the reader may cancel this run: `may_manage_flow` in the run's
    #: OWN version's department, as the cancel route judges it.
    may_cancel: bool = False


class FlowListDTO(CamelModel):
    id: str
    name: str
    semver: str
    #: The current version: what `POST /flow-versions/{id}/start` starts.
    version_id: str
    spec: dict[str, Any]
    run_count: int
    #: How many versions the flow has: the editor publishes a non-semver
    #: current version's successor as `1.0.<version_count + 1>`.
    version_count: int = 0
    #: Where the canvas draws each stage (`{stage_id: {x, y}}`), if saved.
    layout: dict[str, Any] | None = None
    #: Whether the reader may manage this flow: publish, archive, lay it out,
    #: cancel its runs (`flow_access.may_manage_flow` in its department).
    may_manage: bool = False
    #: Whether the reader may add, edit or remove this flow's triggers
    #: (`flow_access.may_manage_flow_triggers`: tenant-wide it also needs
    #: `trigger:manage`).
    may_manage_triggers: bool = False


class FlowDTO(CamelModel):
    id: str
    name: str
    archived: bool


async def _caller_member(db: DbSession, principal: Principal) -> m.OrgMember | None:
    """The member behind an operator token; None for any other caller."""
    try:
        member, _scope = await scope_for_principal(db, principal, upsert=True)
    except PermissionError:
        return None
    return member


def _refusal_for(issues: list[FlowIssue]) -> HTTPException | None:
    """The HTTP refusal for a dry run's issues (`validate_flow_spec`), in the
    order publishing has always checked: the spec itself, its approval
    departments, its agents, its handoff types. None when there are none."""
    for code in (INVALID_SPEC, UNKNOWN_NEW_AGENT):
        for issue in issues:
            if issue.code == code:
                return HTTPException(status.HTTP_400_BAD_REQUEST, issue.message)
    for issue in issues:
        if issue.code == FLOW_DEPARTMENT_UNUSABLE:
            return HTTPException(
                status.HTTP_400_BAD_REQUEST,
                {
                    "error": FLOW_DEPARTMENT_UNUSABLE,
                    "message": f"The flow's department: {issue.message}",
                    "departmentId": issue.ref,
                },
            )
    departments = [i for i in issues if i.code == DEPARTMENT_UNUSABLE]
    if departments:
        return HTTPException(
            status.HTTP_400_BAD_REQUEST,
            {
                "error": "approval_department_unusable",
                "message": "; ".join(f"stage '{i.stage_id}': {i.message}" for i in departments),
                "stages": [{"stageId": i.stage_id, "reason": i.message} for i in departments],
            },
        )
    agents = [i for i in issues if i.code == AGENT_NOT_STARTABLE]
    if agents:
        return HTTPException(
            status.HTTP_403_FORBIDDEN,
            {
                "error": "agents_not_startable",
                "message": "You may not start every agent this flow runs",
                "agents": [{"agentId": i.ref, "reason": i.message} for i in agents],
            },
        )
    handoffs = [i for i in issues if i.code == UNKNOWN_HANDOFF_TYPE]
    if handoffs:
        return HTTPException(
            status.HTTP_400_BAD_REQUEST,
            {
                "error": "unknown_handoff_type",
                "message": "; ".join(i.message for i in handoffs),
                "stages": [{"stageId": i.stage_id, "type": i.ref} for i in handoffs],
            },
        )
    return None


def _refuse(issues: list[FlowIssue]) -> None:
    refusal = _refusal_for(issues)
    if refusal is not None:
        raise refusal


async def _flow_to_republish(db: DbSession, flow_id: uuid.UUID, tenant_id: uuid.UUID) -> m.Flow:
    """The flow a republish names, locked so two publishes onto it queue. 404
    when it is not the tenant's or was archived, like the layout write."""
    flow = (
        await db.execute(
            select(m.Flow)
            .where(m.Flow.id == flow_id, m.Flow.tenant_id == tenant_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    if flow is None or flow.archived_at is not None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "flow not found")
    return flow


def _hash(spec: dict[str, Any]) -> bytes:
    canonical = json.dumps(spec, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).digest()


_FLOW_NOT_FOUND = "flow not found"
_RUN_NOT_FOUND = "flow run not found"


def _may_not_manage_here() -> HTTPException:
    return HTTPException(
        status.HTTP_403_FORBIDDEN,
        {
            "error": "flow_department_forbidden",
            "message": "You may not manage flows in this department",
        },
    )


async def _authorize_existing_flow(
    db: DbSession,
    authority: Authority,
    actor: HumanActor,
    flow: m.Flow,
    *,
    by_id: bool,
) -> None:
    """May `actor` publish onto `flow` as it stands? Its owner now is its
    current version's department -- the OLD one on a move. Not found where
    the caller may not even see a flow named by id, so the refusal confirms
    nothing; refused otherwise (a flow found by its name is taken either
    way)."""
    owner = await flow_department(db, flow)
    if by_id:
        _authorize_manage(authority, actor, owner, not_found=_FLOW_NOT_FOUND)
    elif not may_manage_flow(authority, actor.scope, owner):
        raise _may_not_manage_here()


def _authorize_manage(
    authority: Authority, actor: HumanActor, owner: uuid.UUID | None, *, not_found: str
) -> None:
    """May `actor` manage what department `owner` owns (a flow, or a run of
    one)? The departmental routes' shape: 404 -- like a missing one -- where
    the caller may not even see it, so the refusal confirms nothing; 403
    where they see it but may not manage it."""
    if may_manage_flow(authority, actor.scope, owner):
        return
    if not may_view_flow(authority, actor.scope, owner):
        raise HTTPException(status.HTTP_404_NOT_FOUND, not_found)
    raise _may_not_manage_here()


@router.post(
    "/flows",
    response_model=FlowVersionDTO,
    status_code=status.HTTP_201_CREATED,
)
async def publish(
    body: PublishFlowRequest,
    db: DbSession,
    request: Request,
    actor: Annotated[HumanActor, Depends(require_flow_write())],
) -> FlowVersionDTO:
    """Publish a flow version. Who may: tenant-wide `flow:manage`, or the
    `flow_manage` seat toggle in the spec's owning department -- and, onto an
    existing flow, in the department that owns it now (`oc8.authz.flow_access`)."""
    principal = actor.principal
    authority = await authority_for_principal(request, db, principal)
    # A seat holder is told the names of the departments and agents they may
    # see, and ids for the rest; a tenant-wide manager, as always, every name.
    tenant_wide = manages_all_flows(authority)
    _refuse(
        await validate_flow_spec(
            db,
            body.spec,
            principal=principal,
            member=actor.member,
            sees_department=(
                None if tenant_wide else department_namer(authority, actor.scope, actor.member.id)
            ),
            sees_agent=(
                None if tenant_wide else agent_namer(db, authority, actor.scope, actor.member.id)
            ),
        )
    )
    spec = parse_flow_spec(body.spec, publishing=True)
    # Validated above: live, non-personal, this tenant's.
    department_id = spec.trigger.from_department_id
    if not may_manage_flow(authority, actor.scope, department_id):
        raise _may_not_manage_here()

    named = (
        await db.execute(
            select(m.Flow).where(m.Flow.tenant_id == principal.tenant_id, m.Flow.name == spec.id)
        )
    ).scalar_one_or_none()
    if body.flow_id is None:
        flow = named
        if flow is not None:
            # 403, never 404, by name: the name is unique per tenant, so a
            # not-found would hide nothing and only confuse a retry.
            await _authorize_existing_flow(db, authority, actor, flow, by_id=False)
    else:
        flow = await _flow_to_republish(db, body.flow_id, principal.tenant_id)
        await _authorize_existing_flow(db, authority, actor, flow, by_id=True)
        if named is not None and named.id != flow.id and named.archived_at is None:
            # Both would claim the spec id; a fork is "save as new flow". An
            # archived one does not count: archiving a duplicate is how a
            # tenant lets the original take its versions again.
            raise HTTPException(
                status.HTTP_400_BAD_REQUEST,
                f"another flow is already named '{spec.id}'",
            )
    if flow is None:
        flow = m.Flow(tenant_id=principal.tenant_id, name=spec.id)
        db.add(flow)
        await db.flush()
    if body.layout is not None:
        flow.layout = _layout_for(body.layout, (st.id for st in spec.stages))
    if await flow_has_enabled_trigger(db, flow.id):
        # A trigger will start this version unattended: none of its agents
        # may sign in with a personal ChatGPT subscription.
        try:
            await assert_flow_manual_only_compatible(db, flow_id=flow.id, spec=body.spec)
        except SubscriptionModelNotManualOnly as exc:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, str(exc)) from exc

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

    republished = flow.current_version_id is not None
    previous_owner = await flow_department(db, flow) if republished else None
    version = m.FlowVersion(
        tenant_id=principal.tenant_id,
        flow_id=flow.id,
        semver=spec.version,
        spec=body.spec,
        artifact_hash=_hash(body.spec),
        department_id=department_id,
    )
    db.add(version)
    await db.flush()
    flow.current_version_id = version.id
    # Publishing a new version of an archived flow brings it back: the name is
    # unique per tenant, so this is the only way to reuse it.
    flow.archived_at = None
    await db.flush()
    if republished and previous_owner != department_id:
        # Moved: a trigger whose creator does not manage the new department's
        # flows pauses now, not at its next fire.
        await pause_triggers_without_flow_rights(db, principal.tenant_id, flow_id=flow.id)
    created: list[SolutionFlowTriggerDTO] = []
    if body.copilot_draft_id is not None:
        created = [
            SolutionFlowTriggerDTO(**_snake(entry))
            for entry in await create_draft_triggers(
                db,
                principal=principal,
                member=actor.member,
                proposal_id=body.copilot_draft_id,
                flow=flow,
                now=dt.datetime.now(tz=dt.UTC),
            )
        ]
    return FlowVersionDTO(
        id=str(version.id),
        flow_id=str(flow.id),
        name=flow.name,
        semver=version.semver,
        copilot_triggers=created,
    )


def _snake(entry: dict[str, Any]) -> dict[str, Any]:
    """A `create_draft_triggers` entry as the DTO's fields."""
    return {
        "index": entry["index"],
        "kind": entry.get("kind"),
        "name": entry.get("name"),
        "status": entry.get("status"),
        "reason": entry.get("reason"),
        "needs": entry.get("needs"),
        "message": entry.get("message"),
    }


@router.post(
    "/flow-versions/{version_id}/start",
    response_model=FlowRunDTO,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(require_permission(RUN_START))],
)
async def start(
    version_id: uuid.UUID,
    body: StartFlowRequest,
    request: Request,
    db: DbSession,
    principal: CurrentPrincipal,
) -> FlowRunDTO:
    """Start a run of this version. Not found -- like a missing version --
    for a caller who may not see the version's department (`may_view_flow`;
    a caller who is no member, only by tenant-wide `flow:view`), before
    anything else is said of it. A refusal names only the agents the caller
    may see (`agent_namer`), the rest by id, like publish."""
    authority = await authority_for_principal(request, db, principal)
    try:
        member, scope = await scope_for_principal(db, principal, upsert=True)
    except PermissionError:
        member, scope = None, None
    version = await db.get(m.FlowVersion, version_id)
    visible = version is not None and (
        may_view_flow(authority, scope, version.department_id)
        if scope is not None
        else tenant_wide_read(authority, FLOW_VIEW)
    )
    if version is None or not visible:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "flow version not found")
    flow = await db.get(m.Flow, version.flow_id)
    if flow is not None and flow.archived_at is not None:
        raise HTTPException(
            status.HTTP_409_CONFLICT, "this flow is archived; publish it again to start it"
        )
    spec = parse_flow_spec(version.spec)
    _refuse(
        [
            *await department_issues(db, spec, principal.tenant_id),
            *await agent_issues(
                db,
                spec,
                principal=principal,
                member=member,
                sees_agent=(
                    agent_namer(db, authority, scope, member.id)
                    if member is not None and scope is not None
                    else None
                ),
            ),
        ]
    )
    context = clean_start_data(body.context)
    if member is not None:
        # The starter's own live token role, never the caller's say-so:
        # `clean_start_data` dropped any value the caller sent for it.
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
    return await _one_run_dto(request, db, run, principal)


@router.get("/flow-runs/{run_id}", response_model=FlowRunDTO)
async def get_run(
    run_id: uuid.UUID,
    request: Request,
    db: DbSession,
    actor: Annotated[HumanActor, Depends(require_flow_read())],
) -> FlowRunDTO:
    """One run, to whoever may see its flow version's department; 404 for
    the rest, like a missing one."""
    run = await _visible_run(request, db, actor, run_id)
    return await _one_run_dto(request, db, run, actor.principal)


@router.get("/flow-runs/{run_id}/stages/{stage_id}/table")
async def stage_table(
    run_id: uuid.UUID,
    stage_id: str,
    request: Request,
    db: DbSession,
    actor: Annotated[HumanActor, Depends(require_flow_read())],
    format: Literal["csv", "xlsx"] = "csv",
) -> Response:
    """A for-each stage's whole table (every item, its result, status and
    error), as the batch's own download writes it. Whoever may see the flow
    run may download it (its department's seat, or `flow:view` tenant-wide)
    -- unless the stage is hidden from them (its agent's department is one
    they cannot see), which is not found like a stage without a table. Each
    row links to its run only for a reader who may see the agent's runs. 404
    for a stage that is no for-each stage or has no batch (yet)."""
    principal = actor.principal
    run = await _visible_run(request, db, actor, run_id)
    state = stage_state(run, stage_id)
    batch_id = uuid_or_none(state.get("batch_id")) if state.get("kind") == "for_each" else None
    batch = (
        None
        if batch_id is None
        else (
            await db.execute(
                select(m.AgentBatch).where(
                    m.AgentBatch.id == batch_id,
                    m.AgentBatch.tenant_id == principal.tenant_id,
                    m.AgentBatch.flow_run_id == run.id,
                    m.AgentBatch.flow_stage_id == stage_id,
                )
            )
        ).scalar_one_or_none()
    )
    if batch is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "this stage has no table")
    sight = await _sight(request, db, actor.principal, actor, [run], also=[batch.agent_id])
    if sight.hides("for_each", str(batch.agent_id)):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "this stage has no table")
    openable = await _openable_agents(request, db, actor, {batch.agent_id})
    data = await batch_results(
        request,
        db,
        batch,
        fmt=format,
        link_runs=batch.agent_id in openable,
        member_id=actor.member.id,
    )
    await append_event(
        db,
        tenant_id=principal.tenant_id,
        actor_type="operator",
        actor_id=None,
        category="admin",
        action="flow_run.table_download",
        resource={
            "flow_run_id": str(run.id),
            "stage_id": stage_id,
            "batch_id": str(batch.id),
            "format": format,
        },
        principal=principal,
    )
    flow_name = await db.scalar(
        select(m.Flow.name)
        .join(m.FlowVersion, m.FlowVersion.flow_id == m.Flow.id)
        .where(m.FlowVersion.id == run.flow_version_id)
    )
    filename = _safe_filename(f"{flow_name or 'flow'}-{stage_id}", "flow")
    return results_response(data, format, f"{filename}-results.{format}")


@router.post("/flow-runs/{run_id}/cancel", response_model=FlowRunDTO)
async def cancel_run(
    run_id: uuid.UUID,
    request: Request,
    db: DbSession,
    actor: Annotated[HumanActor, Depends(require_flow_write())],
) -> FlowRunDTO:
    """Stop a running flow: its open handoffs are rejected and the agent runs
    working them cancelled. 409 once the run has ended.

    Gated on managing the flow like publish and archive -- tenant-wide
    `flow:manage`, or the `flow_manage` toggle in the run's own version's
    department -- NOT on `run:control`: the cancel rejects handoffs and stops
    agent runs in every department the flow reaches (cross-department effects
    stay allowed to whoever manages the flow), and `run:control` is
    delegatable to a role whose reach is one department's seats. 404 where
    the caller may not see the run, 403 where they see it but may not manage
    it."""
    principal = actor.principal
    run = await db.get(m.FlowRun, run_id, with_for_update=True)
    if run is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, _RUN_NOT_FOUND)
    owners = await _run_owners(db, [run])
    authority = await authority_for_principal(request, db, principal)
    _authorize_manage(authority, actor, owners[run.id], not_found=_RUN_NOT_FOUND)
    try:
        await cancel_flow_run(db, run, principal=principal)
    except FlowError as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, str(exc)) from exc
    return await _one_run_dto(request, db, run, principal)


@router.get("/flow-runs", response_model=list[FlowRunDTO])
async def list_runs(
    request: Request,
    db: DbSession,
    actor: Annotated[HumanActor, Depends(require_flow_read())],
    flow_id: Annotated[uuid.UUID | None, Query(alias="flowId")] = None,
    before: uuid.UUID | None = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 100,
) -> list[FlowRunDTO]:
    """The runs whose own version's department the caller may see (every run
    for a tenant-wide `flow:view` holder), the newest first, of one flow with
    `flowId`. A page holds `limit` of them; the next one starts after the last
    run of this one (`before`), and none is left when a page is not full."""
    authority = await authority_for_principal(request, db, actor.principal)
    query = select(m.FlowRun)
    departments = viewable_flow_departments(authority, actor.scope)
    if departments is not None or flow_id is not None:
        query = query.join(m.FlowVersion, m.FlowVersion.id == m.FlowRun.flow_version_id)
    if departments is not None:
        # Narrowed in the statement: a run's own version's department.
        query = query.where(m.FlowVersion.department_id.in_(departments))
    if flow_id is not None:
        query = query.where(m.FlowVersion.flow_id == flow_id)
    place = (m.FlowRun.created_at, m.FlowRun.id)
    if before is not None:
        # Of the caller's own runs too: any other id is the end of the list.
        last = query.with_only_columns(*place).where(m.FlowRun.id == before)
        query = query.where(tuple_(*place) < last.scalar_subquery())
    query = query.order_by(*(column.desc() for column in place)).limit(limit)
    rows = (await db.execute(query)).scalars().all() if departments != frozenset() else []
    # Loads the runs' versions in one query for the DTOs.
    owners = await _run_owners(db, rows)
    cancellable = frozenset(
        r.id for r in rows if may_manage_flow(authority, actor.scope, owners[r.id])
    )
    reader: HumanActor | None = actor
    # Every run's cards in one query, not one per run; so their batches.
    decisions = await _decisions(db, reader, set().union(*(_card_ids(r) for r in rows)))
    openable = await _openable_cards(db, reader, set().union(*(_pending_cards(r) for r in rows)))
    batches = await _batch_view(request, db, reader, rows)
    layouts = await _layouts_of(db, rows)
    triggers = await _triggers_of(db, rows)
    sight = await _sight(request, db, actor.principal, actor, rows)
    return [
        await _run_dto(
            db, r, reader, decisions, batches, sight, openable, layouts, triggers, cancellable
        )
        for r in rows
    ]


async def _run_owners(
    db: DbSession, runs: Iterable[m.FlowRun]
) -> dict[uuid.UUID, uuid.UUID | None]:
    """Each run's owning department: its OWN version's, not its flow's
    current one. One query, which also loads the versions for the DTOs."""
    runs = list(runs)
    version_ids = {r.flow_version_id for r in runs}
    versions: dict[uuid.UUID, m.FlowVersion] = {}
    if version_ids:
        found = await db.execute(select(m.FlowVersion).where(one_of(m.FlowVersion.id, version_ids)))
        versions = {v.id: v for v in found.scalars()}
    out: dict[uuid.UUID, uuid.UUID | None] = {}
    for run in runs:
        version = versions.get(run.flow_version_id)
        out[run.id] = version.department_id if version is not None else None
    return out


async def _visible_run(
    request: Request, db: DbSession, actor: HumanActor, run_id: uuid.UUID
) -> m.FlowRun:
    """The run, if the caller may see its own version's department; 404 for
    one they may not, exactly like a missing one."""
    run = await db.get(m.FlowRun, run_id)
    if run is None or run.tenant_id != actor.principal.tenant_id:
        raise HTTPException(status.HTTP_404_NOT_FOUND, _RUN_NOT_FOUND)
    owners = await _run_owners(db, [run])
    authority = await authority_for_principal(request, db, actor.principal)
    if not may_view_flow(authority, actor.scope, owners[run.id]):
        raise HTTPException(status.HTTP_404_NOT_FOUND, _RUN_NOT_FOUND)
    return run


async def _triggers_of(db: DbSession, runs: Iterable[m.FlowRun]) -> dict[uuid.UUID, m.Trigger]:
    """The triggers that started any of the runs, in one query."""
    ids = {r.started_by_trigger_id for r in runs if r.started_by_trigger_id is not None}
    if not ids:
        return {}
    rows = (await db.execute(select(m.Trigger).where(one_of(m.Trigger.id, ids)))).scalars()
    return {t.id: t for t in rows}


def _started_by_trigger(
    run: m.FlowRun, triggers: dict[uuid.UUID, m.Trigger]
) -> StartedByTriggerDTO | None:
    trigger = triggers.get(run.started_by_trigger_id) if run.started_by_trigger_id else None
    if trigger is None:
        return None
    return StartedByTriggerDTO(
        id=str(trigger.id),
        kind=trigger.kind,
        name=trigger.name,
        event_source=trigger.event_source,
        event_type=trigger.event_type,
    )


async def _layouts_of(db: DbSession, runs: Iterable[m.FlowRun]) -> dict[uuid.UUID, Any]:
    """The layout of every flow the runs belong to, in two queries."""
    version_ids = {r.flow_version_id for r in runs}
    if not version_ids:
        return {}
    flow_ids = (
        await db.execute(select(m.FlowVersion.flow_id).where(one_of(m.FlowVersion.id, version_ids)))
    ).scalars()
    rows = await db.execute(
        select(m.Flow.id, m.Flow.layout).where(one_of(m.Flow.id, set(flow_ids)))
    )
    return {fid: layout for fid, layout in rows}


class StartableAgentDTO(CamelModel):
    id: str
    name: str
    #: The agent's department, which the stage picker shows beside its name.
    department_id: str


def _escape_like(value: str) -> str:
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


@router.get("/flows/startable-agents", response_model=list[StartableAgentDTO])
async def startable_agents(
    db: DbSession,
    actor: Annotated[HumanActor, Depends(require_flow_write())],
    q: Annotated[str, Query(max_length=200)] = "",
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
) -> list[StartableAgentDTO]:
    """The agents the caller may put in an agent stage: what publishing a
    flow with them would admit (`flow_validation.agent_issues`). Published, on
    a built-in runtime, and inside the caller's own start reach, computed
    once from their live token role. Only flow authors need it.

    By name, the first `limit` whose name contains `q` (case aside). Every
    rule is in the one SQL statement (`startable_agent_rows`), so an agent
    the caller may not start never makes a page short. Open to whoever
    manages flows anywhere (`require_flow_write`)."""
    principal, member = actor.principal, actor.member
    reach = await start_reach(
        db,
        authority=await authority_for_member(db, member, token_role=principal.role),
        scope=await scope_for_member(db, member, token_role=principal.role),
    )
    rows = await startable_agent_rows(
        db, tenant_id=principal.tenant_id, reach=reach, q=q, limit=limit
    )
    return [
        StartableAgentDTO(id=str(agent.id), name=agent.name, department_id=str(agent.department_id))
        for agent in rows
    ]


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


@router.get("/flows", response_model=list[FlowListDTO])
async def list_flows(
    request: Request,
    db: DbSession,
    actor: Annotated[HumanActor, Depends(require_flow_read())],
) -> list[FlowListDTO]:
    """The live flows the caller may see -- their departments' (every flow,
    the ownerless ones too, for a tenant-wide `flow:view` holder) -- each
    saying whether the caller may manage it."""
    authority = await authority_for_principal(request, db, actor.principal)
    live = (await db.execute(select(m.Flow).where(m.Flow.archived_at.is_(None)))).scalars().all()
    # Every flow's owning department in one query, not one per flow.
    owners = await flow_departments(db, live)
    flows = [f for f in live if may_view_flow(authority, actor.scope, owners[f.id])]
    # Every listed flow's version count in one query, not one per flow.
    version_counts: dict[uuid.UUID, int] = (
        {
            flow_id: int(count)
            for flow_id, count in (
                await db.execute(
                    select(m.FlowVersion.flow_id, func.count())
                    .where(one_of(m.FlowVersion.flow_id, [f.id for f in flows]))
                    .group_by(m.FlowVersion.flow_id)
                )
            ).all()
        }
        if flows
        else {}
    )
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
                version_count=version_counts.get(flow.id, 0),
                layout=flow.layout,
                may_manage=may_manage_flow(authority, actor.scope, owners[flow.id]),
                may_manage_triggers=may_manage_flow_triggers(
                    authority, actor.scope, owners[flow.id]
                ),
            )
        )
    return out


@router.put("/flows/{flow_id}/layout", response_model=FlowLayoutDTO)
async def put_layout(
    flow_id: uuid.UUID,
    body: FlowLayoutRequest,
    request: Request,
    db: DbSession,
    actor: Annotated[HumanActor, Depends(require_flow_write())],
) -> FlowLayoutDTO:
    """Save where the canvas draws the flow's stages. Positions of stages the
    current version does not have are dropped. Creates no version. Whoever
    manages the flow in its department may (404 where they may not see it,
    403 where they may not manage it)."""
    # Lock the flow so a concurrent publish cannot add a stage between the
    # read of its version and this write.
    flow = (
        await db.execute(
            select(m.Flow)
            .where(m.Flow.id == flow_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    if flow is None or flow.archived_at is not None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, _FLOW_NOT_FOUND)
    authority = await authority_for_principal(request, db, actor.principal)
    _authorize_manage(authority, actor, await flow_department(db, flow), not_found=_FLOW_NOT_FOUND)
    version = (
        await db.get(m.FlowVersion, flow.current_version_id) if flow.current_version_id else None
    )
    spec = _spec_of(version)
    stored = _layout_for(body.layout, (st.id for st in spec.stages) if spec else ()) or {}
    flow.layout = stored
    await db.flush()
    return FlowLayoutDTO(layout=stored)


@router.post("/flows/{flow_id}/archive", response_model=FlowDTO)
async def archive_flow(
    flow_id: uuid.UUID,
    request: Request,
    db: DbSession,
    actor: Annotated[HumanActor, Depends(require_flow_write())],
) -> FlowDTO:
    """Hide a flow, stop new runs of it and cancel the runs still going.

    The open runs are cancelled in the same request (same path as
    `POST /flow-runs/{id}/cancel`): an archived flow leaves the list, and with
    it the only place its runs could be reached to stop them. Ended runs keep
    their history. Its triggers are switched off. Idempotent. Whoever
    manages the flow in its department may -- its runs' cross-department
    effects included (404 where they may not see it, 403 where they may not
    manage it).

    Each open run is judged by its OWN version's department, as its cancel
    would be: after a move an older run may belong to the old department.
    One the caller may not manage refuses the whole archive before anything
    changes, with 403 `open_runs_in_other_department`."""
    principal = actor.principal
    flow = await db.get(m.Flow, flow_id)
    if flow is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, _FLOW_NOT_FOUND)
    authority = await authority_for_principal(request, db, principal)
    _authorize_manage(authority, actor, await flow_department(db, flow), not_found=_FLOW_NOT_FOUND)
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
    _authorize_open_runs(authority, actor, await _run_owners(db, open_runs))
    if flow.archived_at is None:
        flow.archived_at = dt.datetime.now(tz=dt.UTC)
        await db.flush()
    # Its triggers go off with it, showing why; a fire would only skip. The
    # editor still lists them, to be removed or switched on once it is back.
    await db.execute(
        update(m.Trigger)
        .where(m.Trigger.flow_id == flow.id, m.Trigger.enabled.is_(True))
        .values(enabled=False, last_skip_reason=FLOW_ARCHIVED)
    )
    for run in open_runs:
        await cancel_flow_run(db, run, principal=principal)
    return FlowDTO(id=str(flow.id), name=flow.name, archived=True)


def _authorize_open_runs(
    authority: Authority, actor: HumanActor, owners: dict[uuid.UUID, uuid.UUID | None]
) -> None:
    """May `actor` cancel every one of these open runs (by their own
    departments, `_run_owners`)? 403 `open_runs_in_other_department` if not."""
    refused = [o for o in owners.values() if not may_manage_flow(authority, actor.scope, o)]
    if not refused:
        return
    # 403 even where that department is not visible: the flow is, and a 404
    # would claim it is missing.
    raise HTTPException(
        status.HTTP_403_FORBIDDEN,
        {
            "error": "open_runs_in_other_department",
            "message": "This flow has open runs in a department where you may not manage flows",
        },
    )


def _text(value: Any) -> str | None:
    return None if value is None else str(value)


def _failure(value: Any) -> dict[str, Any] | None:
    """A recorded failure code, or None when there is none to word."""
    return value if isinstance(value, dict) and isinstance(value.get("code"), str) else None


@dataclass(frozen=True)
class _BatchStats:
    agent_id: uuid.UUID
    status: str
    pause_reason: str | None
    #: Row status -> how many rows have it (rehearsal rows aside).
    counts: dict[str, int]


@dataclass(frozen=True)
class _BatchView:
    """What the run DTOs show of their for-each stages' batches: each
    batch's live state, and the agents whose batches the reader may open."""

    stats: dict[uuid.UUID, _BatchStats] = field(default_factory=dict)
    openable: frozenset[uuid.UUID] = frozenset()


#: The stage kinds that run an agent, whose work a reader may not see.
_AGENT_KINDS = frozenset({"agent", "for_each"})


@dataclass(frozen=True)
class _Sight:
    """Whose work a reader may see in a run: the agents of its stages whose
    departments they see (`agents_whose_work_is_visible`). A stage that ran
    any other agent shows its status only -- in the run DTO, the run list
    and the table download alike (`hides`). Deny by default: an agent stage
    whose agent is not known (its version's spec no longer parses) is hidden
    from everyone, an org admin too -- it may have run a personal agent."""

    agents: frozenset[uuid.UUID] = frozenset()
    #: By run, the stages that read data the reader may not see (`stages_hidden`).
    withheld: Mapping[uuid.UUID, frozenset[str]] = field(default_factory=dict)

    def hides(self, kind: str, agent_id: str | None) -> bool:
        if kind not in _AGENT_KINDS:
            return False
        agent = uuid_or_none(agent_id)
        return agent is None or agent not in self.agents


async def _sight(
    request: Request,
    db: DbSession,
    principal: Principal,
    reader: HumanActor | None,
    runs: Iterable[m.FlowRun],
    *,
    also: Iterable[uuid.UUID] = (),
) -> _Sight:
    """What `reader` sees of the runs' agent stages, in one query for every
    agent the runs' specs name (and `also`: a batch's own agent). A caller
    who is no member sees what tenant-wide `agent:view` shows, if they hold
    it."""
    runs = list(runs)
    authority = await authority_for_principal(request, db, principal)
    tenant_wide = tenant_wide_read(authority, perm(AGENT, VIEW))
    agent_ids: set[uuid.UUID] = set(also)
    specs: dict[uuid.UUID, FlowSpec | None] = {}
    for run in runs:
        if run.flow_version_id not in specs:
            specs[run.flow_version_id] = _spec_of(await db.get(m.FlowVersion, run.flow_version_id))
    for spec in specs.values():
        for stage in spec.stages if spec is not None else ():
            body = stage.agent or stage.for_each
            if body is not None:
                agent_ids.add(body.agent_id)
    visible = await agents_whose_work_is_visible(
        db,
        viewable=reader.scope.viewable if reader is not None else frozenset(),
        tenant_wide=tenant_wide,
        member_id=reader.member.id if reader is not None else None,
        agent_ids=agent_ids,
    )
    member_id = reader.member.id if reader is not None else None
    withheld = await stages_hidden(db, runs, member_id=member_id)
    return _Sight(agents=visible, withheld=withheld)


def _hidden(stage: FlowStageDTO) -> FlowStageDTO:
    """A stage as a reader who may not see its agent's work sees it: its
    status, round and what the spec says of it; nothing the agent did."""
    return stage.model_copy(
        update={
            "hidden": True,
            "result": None,
            "run_id": None,
            "batch_id": None,
            "handoff_id": None,
            "error": None,
            "failure": None,
            "attempt": None,
            "last_attempt_error": None,
            "last_attempt_failure": None,
            "done": None,
            "failed": None,
            "total": None,
            "rows": None,
            "truncated": None,
            "items_count": None,
            "batch_status": None,
            "paused_reason": None,
            "can_open_batch": None,
            "history": [FlowStageRoundDTO(round=h.round, status=h.status) for h in stage.history],
        }
    )


def _visible_context(context: dict[str, Any] | None, hidden: set[str]) -> dict[str, Any]:
    """The run's context as the DTO shows it: no reserved `__` key, and of a
    hidden stage's recorded state only its kind and status."""
    out = {k: v for k, v in (context or {}).items() if not k.startswith("__")}
    stages = out.get("stages")
    if hidden and isinstance(stages, dict):
        out["stages"] = {
            stage_id: (
                {"kind": state.get("kind"), "status": state.get("status")}
                if stage_id in hidden and isinstance(state, dict)
                else state
            )
            for stage_id, state in stages.items()
        }
    return out


def _event_trigger(run: m.FlowRun, triggers: dict[uuid.UUID, m.Trigger]) -> m.Trigger | None:
    return triggers.get(run.started_by_trigger_id) if run.started_by_trigger_id else None


async def _sees_event(
    db: DbSession,
    run: m.FlowRun,
    reader: HumanActor | None,
    triggers: dict[uuid.UUID, m.Trigger],
) -> bool:
    """May `reader` read the event that started `run`? A finished-event
    trigger hands the run another agent's or flow's answer: only who may
    read that source's runs reads it (`creator_sees_source`, asked for the
    reader), however they see the run. Deny by default where the trigger
    is gone, so its source is not known; any other start shows as ever."""
    if run.started_by_trigger_id is None:
        return True
    trigger = _event_trigger(run, triggers)
    if trigger is not None and (
        trigger.event_source != CORE_SOURCE or trigger.event_type not in FINISHED_EVENT_TYPES
    ):
        return True
    if trigger is None or reader is None:
        return False
    return await creator_sees_source(db, trigger, reader.member)


def _without_event(
    context: dict[str, Any], run: m.FlowRun, triggers: dict[uuid.UUID, m.Trigger]
) -> dict[str, Any]:
    """The context with its event reduced to the event type and the kind of
    its source, and without the fields the trigger mapped from it."""
    trigger = _event_trigger(run, triggers)
    mapped = (run.context or {}).get(EVENT_FIELDS_KEY)
    dropped = set(mapped) if isinstance(mapped, list) else set()
    out = {k: v for k, v in context.items() if k not in dropped}
    if EVENT_KEY in out:
        event_type = trigger.event_type if trigger is not None else None
        source = {AGENT_RUN_FINISHED: "agent", FLOW_RUN_FINISHED: "flow"}.get(event_type or "")
        out[EVENT_KEY] = {"type": event_type, "source": source}
    return out


def _batch_ids(runs: Iterable[m.FlowRun]) -> dict[uuid.UUID, uuid.UUID]:
    """Every batch the runs' stages name -> its run."""
    out: dict[uuid.UUID, uuid.UUID] = {}
    for run in runs:
        for state in ((run.context or {}).get("stages") or {}).values():
            batch_id = uuid_or_none(state.get("batch_id")) if isinstance(state, dict) else None
            if batch_id is not None:
                out[batch_id] = run.id
    return out


async def _batch_stats(
    db: DbSession, batches: dict[uuid.UUID, uuid.UUID]
) -> dict[uuid.UUID, _BatchStats]:
    """Each batch's status, pause reason and row counts by status, in ONE
    query for every batch however many stages and runs name them. Only a
    batch its flow run owns counts."""
    if not batches:
        return {}
    rows = await db.execute(
        select(
            m.AgentBatch.id,
            m.AgentBatch.flow_run_id,
            m.AgentBatch.agent_id,
            m.AgentBatch.status,
            m.AgentBatch.pause_reason,
            m.AgentBatchRow.status,
            func.count(m.AgentBatchRow.id),
        )
        .select_from(m.AgentBatch)
        .outerjoin(
            m.AgentBatchRow,
            and_(
                m.AgentBatchRow.batch_id == m.AgentBatch.id,
                m.AgentBatchRow.rehearsal.is_(False),
            ),
        )
        .where(one_of(m.AgentBatch.id, batches))
        .group_by(m.AgentBatch.id, m.AgentBatchRow.status)
    )
    out: dict[uuid.UUID, _BatchStats] = {}
    for batch_id, flow_run_id, agent_id, status_, pause_reason, row_status, count in rows:
        if flow_run_id != batches[batch_id]:
            continue
        stats = out.setdefault(batch_id, _BatchStats(agent_id, status_, pause_reason, {}))
        if row_status is not None:
            stats.counts[row_status] = int(count)
    return out


async def _openable_agents(
    request: Request, db: DbSession, reader: HumanActor | None, agent_ids: set[uuid.UUID]
) -> set[uuid.UUID]:
    """Which of `agent_ids` the reader may open a batch of: the batch routes'
    own check (`require_departmental(run:view)`, then the agent inside the
    reader's `run:view` reach)."""
    if reader is None or not agent_ids:
        return set()
    permission = perm(RUN, VIEW)
    authority = await authority_for_principal(request, db, reader.principal)
    if permission not in authority.tenant_wide and not reader.scope.holds_anywhere(permission):
        return set()
    reach = await resolve_run_reach(request, db, reader, permission)
    return await run_reachable_agent_ids(
        db, reach=reach, tenant_id=reader.principal.tenant_id, agent_ids=agent_ids
    )


async def _batch_view(
    request: Request, db: DbSession, reader: HumanActor | None, runs: Iterable[m.FlowRun]
) -> _BatchView:
    stats = await _batch_stats(db, _batch_ids(runs))
    openable = await _openable_agents(request, db, reader, {s.agent_id for s in stats.values()})
    return _BatchView(stats=stats, openable=frozenset(openable))


def _for_each_fields(
    state: dict[str, Any], table: dict[str, Any], view: _BatchView
) -> dict[str, Any]:
    """A for-each stage's batch, counts, table and pause state: the counts
    live from its batch while it runs (or once it ended without a table),
    from its result once settled."""
    batch_id = uuid_or_none(state.get("batch_id"))
    live = view.stats.get(batch_id) if batch_id is not None else None
    items_count = _count(state.get(ITEMS_COUNT_KEY))
    done: int | None
    failed: int | None
    total: int | None
    if live is not None and (state.get("status") == "running" or "done" not in table):
        # Running, or ended without a table (stopped before one was kept):
        # the counts its batch got to.
        done, failed = live.counts.get("done", 0), live.counts.get("failed", 0)
        total = sum(live.counts.values()) or items_count
    else:
        done, failed = _count(table.get("done")), _count(table.get("failed"))
        total = _count(table.get("total", items_count))
    rows = table.get("rows")
    truncated = table.get("truncated")
    return {
        "done": done,
        "failed": failed,
        "total": total,
        "rows": rows if isinstance(rows, list) else None,
        "truncated": truncated if isinstance(truncated, bool) else None,
        "items_count": items_count,
        "batch_status": live.status if live is not None else None,
        "paused_reason": (
            live.pause_reason if live is not None and live.status == "paused" else None
        ),
        "can_open_batch": live is not None and live.agent_id in view.openable,
    }


def _decision_fields(found: _Decision | None) -> dict[str, Any]:
    """How a card was decided, as a stage or a round shows it: nothing for a
    card the reader may not see (or that is still open)."""
    if found is None:
        return {}
    decision, decided_at, reason, decider = found
    return {
        "decision": decision,
        "decided_by": decider or None,
        "decided_at": decided_at.isoformat() if decided_at is not None else None,
        "decision_note": reason or None,
    }


def _history(
    run: m.FlowRun, stage_id: str, kind: str, decisions: dict[uuid.UUID, _Decision]
) -> list[FlowStageRoundDTO]:
    """A stage's earlier rounds (`__history`), oldest first. An approval's
    decision shows only when its card is among `decisions` (the ones the
    reader may see), and its reason when that has one (they may read it); an
    error's reason shows like the error."""
    histories = (run.context or {}).get(HISTORY_KEY)
    entries = histories.get(stage_id) if isinstance(histories, dict) else None
    out: list[FlowStageRoundDTO] = []
    for entry in entries if isinstance(entries, list) else []:
        if not isinstance(entry, dict):
            continue
        card = uuid_or_none(entry.get("approval_id"))
        found = decisions.get(card) if card is not None else None
        source = entry.get("reason_source")
        shown = source == "error" or (source == "approval" and found is not None and bool(found[2]))
        result = entry.get("result")
        out.append(
            FlowStageRoundDTO(
                round=round_of(entry),
                status=_text(entry.get("status")),
                result=result if isinstance(result, dict) else None,
                error=_text(entry.get("error")),
                run_id=_text(entry.get("run_id")),
                approval_id=_text(entry.get("approval_id")),
                batch_id=_text(entry.get("batch_id")),
                handoff_id=_text(entry.get("handoff_id")),
                at=_text(entry.get("at")),
                reason=(_text(entry.get("reason")) or None) if shown else None,
                **(_decision_fields(found) if kind == "approval" else {}),
            )
        )
    return out


def _stage_dto(
    run: m.FlowRun,
    stage_id: str,
    kind: str,
    view: _BatchView,
    decisions: dict[uuid.UUID, _Decision],
    **spec_fields: Any,
) -> FlowStageDTO:
    state = stage_state(run, stage_id)
    result = state.get("result")
    kind = str(state.get("kind") or kind)
    table = result if kind == "for_each" and isinstance(result, dict) else {}
    for_each = _for_each_fields(state, table, view) if kind == "for_each" else {}
    return FlowStageDTO(
        id=stage_id,
        kind=kind,
        status=str(state.get("status") or "pending"),
        result=result if isinstance(result, dict) else None,
        run_id=_text(state.get("run_id")),
        approval_id=_text(state.get("approval_id")),
        handoff_id=_text(state.get("handoff_id")),
        error=_text(state.get("error")),
        failure=_failure(state.get("failure")),
        last_attempt_error=_text(state.get("last_attempt_error")),
        last_attempt_failure=_failure(state.get("last_attempt_failure")),
        fired_at=_text(state.get("fired_at")),
        attempt=attempt_of(state) if kind == "agent" and state.get("fired_at") else None,
        batch_id=_text(state.get("batch_id")),
        round=round_of(state),
        history=_history(run, stage_id, kind, decisions),
        **for_each,
        **spec_fields,
    )


def _retry_fields(stage: Stage) -> dict[str, int | None]:
    """An agent or for-each stage's `retries` and `timeout_minutes`, and a
    for-each stage's `max_tokens_per_item`."""
    body = stage.agent or stage.for_each
    if body is None:
        return {}
    fields = {"retries": body.retries, "timeout_minutes": body.timeout_minutes}
    if stage.for_each is not None:
        fields["max_tokens_per_item"] = stage.for_each.max_tokens_per_item
    return fields


def _repeat_fields(spec: FlowSpec, stage: Stage) -> dict[str, Any]:
    """A stage's own repeat rule, and the most rounds of the rule whose
    round set holds it (none outside every round set)."""
    rule = repeat_rule_of(spec, stage.id)
    own = stage.repeat
    return {
        "max_rounds": rule.repeat.max + 1 if rule is not None and rule.repeat else None,
        "repeat": (
            FlowStageRepeatDTO(back_to=own.back_to, when=own.when, max=own.max)
            if own is not None
            else None
        ),
    }


def _spec_of(version: m.FlowVersion | None) -> FlowSpec | None:
    """The version's spec, or None when there is none or it no longer parses."""
    try:
        return parse_flow_spec(version.spec) if version is not None else None
    except FlowSpecError:
        return None


def _stage_dtos(
    run: m.FlowRun,
    spec: FlowSpec | None,
    view: _BatchView,
    decisions: dict[uuid.UUID, _Decision],
) -> list[FlowStageDTO]:
    """Every stage of the run's spec in spec order, or, without a spec (one
    that no longer parses), the stages the run recorded. `decisions` are the
    cards the reader may see, for the rounds' reasons."""
    if spec is not None:
        return [
            _stage_dto(
                run,
                s.id,
                s.kind,
                view,
                decisions,
                title=s.title,
                agent_id=str(body.agent_id) if (body := s.agent or s.for_each) else None,
                gate=s.handoff.gate if s.handoff is not None else None,
                after=s.after,
                after_all=s.after_all,
                condition=s.condition,
                **_retry_fields(s),
                **_repeat_fields(spec, s),
            )
            for s in spec.stages
        ]
    recorded = (run.context or {}).get("stages") or {}
    return [_stage_dto(run, str(stage_id), "handoff", view, decisions) for stage_id in recorded]


def _rounds(run: m.FlowRun, spec: FlowSpec | None) -> dict[str, FlowRunRoundDTO]:
    """The rules that sent the run back: their round and the most rounds."""
    rules = (run.context or {}).get(REPEAT_KEY)
    if spec is None or not isinstance(rules, dict):
        return {}
    out: dict[str, FlowRunRoundDTO] = {}
    for stage in spec.stages:
        current = rules.get(stage.id)
        if stage.repeat is not None and isinstance(current, dict):
            out[stage.id] = FlowRunRoundDTO(
                round=round_of(current), max_rounds=stage.repeat.max + 1
            )
    return out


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
    """The approval cards a run's stages raised, from its recorded state:
    the current round's and every earlier round's (`__history`)."""
    context = run.context or {}
    states: list[Any] = list((context.get("stages") or {}).values())
    histories = context.get(HISTORY_KEY)
    if isinstance(histories, dict):
        for entries in histories.values():
            states.extend(entries if isinstance(entries, list) else [])
    ids: set[uuid.UUID] = set()
    for state in states:
        card = uuid_or_none(state.get("approval_id")) if isinstance(state, dict) else None
        if card is not None:
            ids.add(card)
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


def _pending_cards(run: m.FlowRun) -> set[uuid.UUID]:
    """The cards of the run's approval stages still waiting on them."""
    stages = (run.context or {}).get("stages") or {}
    ids: set[uuid.UUID] = set()
    for state in stages.values():
        if isinstance(state, dict) and state.get("status") == "waiting":
            card = uuid_or_none(state.get("approval_id"))
            if card is not None:
                ids.add(card)
    return ids


async def _openable_cards(
    db: DbSession, reader: HumanActor | None, card_ids: set[uuid.UUID]
) -> frozenset[uuid.UUID]:
    """Which of these pending cards `reader` may see, in ONE query."""
    if not card_ids or reader is None:
        return frozenset()
    return frozenset(await visible_flow_cards(db, card_ids, actor=reader))


def _with_card_access(
    stages: list[FlowStageDTO], openable: frozenset[uuid.UUID]
) -> list[FlowStageDTO]:
    """Each approval stage waiting on its card says whether the reader may
    open that card (`openable`); every other stage says nothing."""
    out: list[FlowStageDTO] = []
    for stage in stages:
        card = uuid_or_none(stage.approval_id)
        if stage.kind == "approval" and stage.status == "waiting" and card is not None:
            stage = stage.model_copy(update={"can_open_card": card in openable})
        out.append(stage)
    return out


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
        out.append(stage.model_copy(update=_decision_fields(found)) if found else stage)
    return out


async def _one_run_dto(
    request: Request, db: DbSession, run: m.FlowRun, principal: Principal
) -> FlowRunDTO:
    reader = await _approval_reader(db, principal)
    cancellable: frozenset[uuid.UUID] = frozenset()
    if reader is not None:
        owners = await _run_owners(db, [run])
        authority = await authority_for_principal(request, db, principal)
        if may_manage_flow(authority, reader.scope, owners[run.id]):
            cancellable = frozenset({run.id})
    return await _run_dto(
        db,
        run,
        reader,
        await _decisions(db, reader, _card_ids(run)),
        await _batch_view(request, db, reader, [run]),
        await _sight(request, db, principal, reader, [run]),
        await _openable_cards(db, reader, _pending_cards(run)),
        cancellable=cancellable,
    )


async def _run_dto(
    db: DbSession,
    run: m.FlowRun,
    reader: HumanActor | None,
    decisions: dict[uuid.UUID, _Decision],
    batches: _BatchView,
    sight: _Sight,
    openable: frozenset[uuid.UUID] = frozenset(),
    layouts: dict[uuid.UUID, Any] | None = None,
    triggers: dict[uuid.UUID, m.Trigger] | None = None,
    cancellable: frozenset[uuid.UUID] = frozenset(),
) -> FlowRunDTO:
    """A run as `reader` (`_approval_reader`) sees it, given its cards'
    decisions (`_decisions`), its batches (`_batch_view`), whose agents'
    work it may see (`_sight`) and the pending cards the reader may open
    (`_openable_cards`): a list reads every run's of each at once.

    The ONE place a stage is hidden: every route that returns a run comes
    through here, so a stage whose agent, or the data it read, the reader may
    not see shows its status only (`_hidden`), in the stages and in the context alike."""
    version = await db.get(m.FlowVersion, run.flow_version_id)
    spec = _spec_of(version)
    if layouts is not None:
        layout = layouts.get(version.flow_id) if version is not None else None
    else:
        flow = await db.get(m.Flow, version.flow_id) if version is not None else None
        layout = flow.layout if flow is not None else None
    withheld = sight.withheld.get(run.id, frozenset())
    stages = [
        _hidden(stage) if stage.id in withheld or sight.hides(stage.kind, stage.agent_id) else stage
        for stage in _with_card_access(
            _with_decisions(_stage_dtos(run, spec, batches, decisions), decisions), openable
        )
    ]
    hidden = {stage.id for stage in stages if stage.hidden}
    triggers = triggers if triggers is not None else await _triggers_of(db, [run])
    context = _visible_context(run.context, hidden)
    if not await _sees_event(db, run, reader, triggers) or await flow_start_hidden(
        db, run, member_id=reader.member.id if reader is not None else None
    ):
        context = _without_event(context, run, triggers)
    return FlowRunDTO(
        id=str(run.id),
        flow_version_id=str(run.flow_version_id),
        flow_id=str(version.flow_id) if version is not None else "",
        status=run.status,
        current_stages=list(run.current_stages),
        context=context,
        trigger_event=run.trigger_event,
        started_by=str(run.started_by) if run.started_by is not None else None,
        started_by_trigger_id=(
            str(run.started_by_trigger_id) if run.started_by_trigger_id is not None else None
        ),
        started_by_trigger=_started_by_trigger(run, triggers),
        stages=stages,
        rounds=_rounds(run, spec),
        layout=layout,
        may_cancel=run.id in cancellable,
    )

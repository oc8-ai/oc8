"""Agent read endpoints (list + detail with effective permissions).

Both routes are `require_departmental(perm(AGENT, VIEW))` -- READ graduates for
any live seat, with no toggle (decision 2 of the department-scoped-agent-
authority design): `agent:view` joined `SEAT_PERMISSIONS`'s view level for both
seat roles, so the existing, unmodified `require_departmental` gate is enough;
no new gate shape was needed for the read side. Both bodies go through
`agents.repo.visible_agent(s)` -- the scoped repository funnel -- rather than a
raw `select(m.Agent)`, which is what makes `tests/agents/test_reads_go_
through_the_scoped_repository.py`'s sweep pass for this module: a screen that
reads an `Agent` outside this file has to walk around the funnel to do it, and
that sweep is what makes doing so a decision instead of a typo.

`tenant_wide` is resolved via `authz.authority.tenant_wide_read`, not by testing
`perm(AGENT, VIEW) in authority.tenant_wide` directly: that string is now
DELEGATABLE (a tenant-defined role may hold it), and a role assignment must
never widen a caller past `scope.viewable` -- `tenant_wide_read` admits only a
genuinely tenant-wide grant (the token floor, or an explicitly assigned
`builtin=True` role), the same "company-wide role, not a composed one" fact
`actor.scope.is_unrestricted` (`approval:view_any`, a different grant entirely)
answers for approvals.
"""

from __future__ import annotations

import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from sqlalchemy import func, not_, select

from oc8 import models as m
from oc8.agent.usage_limits import current_usage
from oc8.agent_tests.suites import suites_of_versions
from oc8.agents.repo import resolve_start_reach, startable_agents, visible_agent, visible_agents
from oc8.agents.versioning import (
    diff_payloads,
    draft_diff,
    draft_status,
    snapshot_agent,
    version_payload,
)
from oc8.api.deps import DbSession, authorize_in_department, require_departmental
from oc8.api.v1._serializers import (
    agent_to_dto,
    agent_version_to_dto,
    agent_version_to_summary_dto,
    without_agent_content,
)
from oc8.api.v1.files import _attachment_dto
from oc8.authz.authority import authority_for_principal, tenant_wide_read
from oc8.authz.pdp import ToolPolicy, tool_policy_source
from oc8.authz.permissions import (
    AGENT,
    AGENT_VERSION,
    DEPARTMENT,
    MANAGE,
    RUN_START,
    VIEW,
    perm,
)
from oc8.authz.scope import DepartmentScope, HumanActor
from oc8.copilot.privacy import others_oscar_run
from oc8.departments.repo import department_kind, personal_content_hidden
from oc8.guardrails.runtime import assigned_policies
from oc8.modelrouter.auto_router import agent_affinity
from oc8.runtime.states import TERMINAL
from oc8.schemas.dto import (
    AgentDetailDTO,
    AgentDraftStatusDTO,
    AgentDTO,
    AgentInstructionHistoryDTO,
    AgentInstructionRevisionDTO,
    AgentToStartDTO,
    AgentVersionDiffDTO,
    AgentVersionDTO,
    AgentVersionFieldDiffDTO,
    AgentVersionSummaryDTO,
    FileAttachmentDTO,
    ToolPolicyDTO,
    ToolUsageDTO,
)
from oc8.schemas.paging import Page
from oc8.websearch.service import agent_switch as web_search_switch
from oc8.world.watch.whom import starter

router = APIRouter()


@router.get(
    "/agents",
    response_model=Page[AgentDTO],
)
async def list_agents(
    request: Request,
    db: DbSession,
    actor: Annotated[HumanActor, Depends(require_departmental(perm(AGENT, VIEW)))],
    # `Query(alias="departmentId")`: every other query/body field on the wire is
    # camelCase (`CamelModel`'s convention), and a bare `department_id` here
    # silently accepted nothing, so `?departmentId=` was intersecting against
    # `None` -- the caller's own scope, unfiltered -- rather than the requested
    # department. Caught by `tests/api/test_department_reads_department_scoped.py`.
    department_id: Annotated[uuid.UUID | None, Query(alias="departmentId")] = None,
    search: str | None = None,
    status: str | None = None,
    group_by: Annotated[str | None, Query(alias="groupBy")] = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 20,
    offset: Annotated[int, Query(ge=0)] = 0,
    include_archived: Annotated[bool, Query(alias="includeArchived")] = False,
) -> Page[AgentDTO]:
    authority = await authority_for_principal(request, db, actor.principal)
    tenant_wide = tenant_wide_read(authority, perm(AGENT, VIEW))
    rows, total = await visible_agents(
        db,
        scope=actor.scope,
        tenant_wide=tenant_wide,
        department_id=department_id,
        search=search,
        status=status,
        group_by=group_by,
        limit=limit,
        offset=offset,
        include_archived=include_archived,
    )
    return Page(items=[agent_to_dto(a) for a in rows], total_count=total)


@router.get("/agents/startable", response_model=list[AgentToStartDTO])
async def list_startable_agents(
    request: Request,
    db: DbSession,
    actor: Annotated[HumanActor, Depends(require_departmental(RUN_START))],
) -> list[AgentToStartDTO]:
    """The agents `POST /agents/{agent_id}/run` admits for the caller, by the same door and
    reach, but for Oscar. `GET /agents` lists those they may look at, which are others."""
    reach = await resolve_start_reach(request, db, actor)
    found = await startable_agents(db, reach=reach, tenant_id=actor.principal.tenant_id)
    watcher = await starter(db, actor.member.id)
    return [
        AgentToStartDTO(
            id=agent.id,
            name=agent.name,
            role_title=agent.role_title,
            status=agent.status,
            department_id=agent.department_id,
            department_name=department,
            by_watch=watcher is not None and watcher.why_not(agent) is None,
        )
        for agent, department in found
    ]


@router.get(
    "/agents/{agent_id}",
    response_model=AgentDetailDTO,
)
async def get_agent(
    agent_id: uuid.UUID,
    request: Request,
    db: DbSession,
    actor: Annotated[HumanActor, Depends(require_departmental(perm(AGENT, VIEW)))],
) -> AgentDetailDTO:
    authority = await authority_for_principal(request, db, actor.principal)
    tenant_wide = tenant_wide_read(authority, perm(AGENT, VIEW))
    agent = await visible_agent(
        db,
        scope=actor.scope,
        tenant_wide=tenant_wide,
        agent_id=agent_id,
        member_id=actor.member.id,
        manage_all=tenant_wide_read(authority, perm(DEPARTMENT, MANAGE)),
    )
    if agent is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "agent not found")
    return await _agent_detail_dto(db, agent, reader_scope=actor.scope)


_HISTORY_MAX_LIMIT = 100


@router.get(
    "/agents/{agent_id}/tool-usage",
    response_model=list[ToolUsageDTO],
)
async def get_agent_tool_usage(
    agent_id: uuid.UUID,
    request: Request,
    db: DbSession,
    actor: Annotated[HumanActor, Depends(require_departmental(perm(AGENT, VIEW)))],
) -> list[ToolUsageDTO]:
    """How much of each usage limit ("at most 50 mails a day") this agent has
    used in the current window, for the guardrail editor. A limit nothing has
    counted against yet has no row: the browser shows it as 0 used. Internal
    counters ("@"-prefixed keys, like the learning cap's "@learning") are no
    limit of the editor's and are left out."""
    authority = await authority_for_principal(request, db, actor.principal)
    tenant_wide = tenant_wide_read(authority, perm(AGENT, VIEW))
    agent = await visible_agent(
        db,
        scope=actor.scope,
        tenant_wide=tenant_wide,
        agent_id=agent_id,
        member_id=actor.member.id,
        manage_all=tenant_wide_read(authority, perm(DEPARTMENT, MANAGE)),
    )
    if agent is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "agent not found")
    usage = await current_usage(db, tenant_id=agent.tenant_id, agent_id=agent.id)
    return [
        ToolUsageDTO(
            tool_key=u.tool_key,
            tools=u.tools_key.split("/"),
            per=u.per,
            used=u.used,
            resets_at=u.resets_at,
        )
        for u in usage
        if not u.tool_key.startswith("@")
    ]


@router.get(
    "/agents/{agent_id}/instructions/history",
    response_model=AgentInstructionHistoryDTO,
)
async def get_agent_instruction_history(
    agent_id: uuid.UUID,
    request: Request,
    db: DbSession,
    actor: Annotated[HumanActor, Depends(require_departmental(perm(AGENT, VIEW)))],
    before_seq: Annotated[int | None, Query(alias="beforeSeq")] = None,
    limit: int = 20,
) -> AgentInstructionHistoryDTO:
    authority = await authority_for_principal(request, db, actor.principal)
    tenant_wide = tenant_wide_read(authority, perm(AGENT, VIEW))
    agent = await visible_agent(
        db,
        scope=actor.scope,
        tenant_wide=tenant_wide,
        agent_id=agent_id,
        member_id=actor.member.id,
        manage_all=tenant_wide_read(authority, perm(DEPARTMENT, MANAGE)),
    )
    if agent is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "agent not found")
    await _refuse_personal_content(db, actor, agent)
    limit = max(1, min(limit, _HISTORY_MAX_LIMIT))
    where = (
        m.AuditEvent.action == "agent.instructions.updated",
        m.AuditEvent.resource["agent_id"].astext == str(agent_id),
    )
    # A separate COUNT, not len(rows) -- the panel numbers versions by their
    # true position (vN downwards) even when only one page is loaded, and
    # that needs the total regardless of how much of it is on this page.
    total_count = (
        await db.execute(select(func.count()).select_from(m.AuditEvent).where(*where))
    ).scalar_one()
    stmt = select(m.AuditEvent).where(*where)
    if before_seq is not None:
        stmt = stmt.where(m.AuditEvent.seq < before_seq)
    rows = (
        (await db.execute(stmt.order_by(m.AuditEvent.seq.desc()).limit(limit + 1))).scalars().all()
    )
    page = rows[:limit]
    next_before_seq = page[-1].seq if len(rows) > limit and page else None
    return AgentInstructionHistoryDTO(
        revisions=[
            AgentInstructionRevisionDTO(
                ts=ev.ts.isoformat(),
                before=str(ev.resource.get("before", "")),
                after=str(ev.resource.get("after", "")),
                by=ev.resource.get("by"),
            )
            for ev in page
        ],
        total_count=total_count,
        next_before_seq=next_before_seq,
    )


@router.get(
    "/agents/{agent_id}/instruction-files",
    response_model=list[FileAttachmentDTO],
)
async def list_instruction_files(
    agent_id: uuid.UUID,
    request: Request,
    db: DbSession,
    actor: Annotated[HumanActor, Depends(require_departmental(perm(AGENT, VIEW)))],
) -> list[FileAttachmentDTO]:
    """Files attached to this agent's standing Instructions
    (`FileAttachment(owner_type="agent_instructions")`, Task 11) -- gated the
    same view-level way as this file's other read routes, not write-narrowed:
    the upload endpoint (`agents_write.py::upload_instruction_file`) is a
    mutation and belongs behind `authorize_agent_write`, but this is a plain
    list read, and `files.py`'s own `_owned_attachment` already applies this
    exact `visible_agent` check to GET/DELETE `/files/{id}` for the same
    owner type -- a caller who can already download or delete an individual
    file by id must not get a 403 for merely listing them."""
    authority = await authority_for_principal(request, db, actor.principal)
    tenant_wide = tenant_wide_read(authority, perm(AGENT, VIEW))
    agent = await visible_agent(
        db,
        scope=actor.scope,
        tenant_wide=tenant_wide,
        agent_id=agent_id,
        member_id=actor.member.id,
        manage_all=tenant_wide_read(authority, perm(DEPARTMENT, MANAGE)),
    )
    if agent is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "agent not found")
    await _refuse_personal_content(db, actor, agent)
    rows = (
        (
            await db.execute(
                select(m.FileAttachment)
                .where(
                    m.FileAttachment.tenant_id == actor.principal.tenant_id,
                    m.FileAttachment.owner_type == "agent_instructions",
                    m.FileAttachment.owner_id == agent.id,
                )
                .order_by(m.FileAttachment.created_at.desc())
            )
        )
        .scalars()
        .all()
    )
    return [_attachment_dto(row) for row in rows]


async def _refuse_personal_content(db: DbSession, actor: HumanActor, agent: m.Agent) -> None:
    """404 -- the same answer as a missing agent -- for a content read
    (instructions, versions, instruction files) of a personal agent by anybody
    but the owner's seat. Such a reader got here as a `department:manage`
    holder, who sees the agent's metadata and nothing it holds
    (`departments.repo.personal_content_hidden`)."""
    if agent.department_id is None:
        return
    kind = await department_kind(
        db, tenant_id=actor.principal.tenant_id, department_id=agent.department_id
    )
    if personal_content_hidden(kind=kind, department_id=agent.department_id, scope=actor.scope):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "agent not found")


async def _visible_agent_or_404(
    request: Request,
    db: DbSession,
    actor: HumanActor,
    agent_id: uuid.UUID,
    *,
    content: bool = True,
) -> m.Agent:
    """The read gate every version route repeats, in one place.

    Four routes in this file resolve the same (authority, tenant_wide,
    visible_agent, 404) sequence against `agent_version:view`. Written out four
    times, the fourth copy is where somebody eventually asks
    `tenant_wide_read` about the wrong permission.

    A version payload is the agent's content, so a personal agent read by
    anybody but its owner's seat is a 404 too. `content=False` is for
    draft-status alone: a count of changed field names, no content.

    The door admits a personal department's owner on their seat alone, so
    `agent_version:view` is asked again for THIS agent's department
    (`authorize_in_department`): the owner's seat reaches their own agents'
    versions, never those of a department they merely see.
    """
    authority = await authority_for_principal(request, db, actor.principal)
    tenant_wide = tenant_wide_read(authority, perm(AGENT_VERSION, VIEW))
    agent = await visible_agent(
        db,
        scope=actor.scope,
        tenant_wide=tenant_wide,
        agent_id=agent_id,
        member_id=actor.member.id,
        manage_all=tenant_wide_read(authority, perm(DEPARTMENT, MANAGE)),
    )
    if agent is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "agent not found")
    await authorize_in_department(
        request,
        db,
        actor.principal,
        perm(AGENT_VERSION, VIEW),
        agent.department_id,
        not_found=HTTPException(status.HTTP_404_NOT_FOUND, "agent not found"),
        scope=actor.scope,
    )
    if content:
        await _refuse_personal_content(db, actor, agent)
    return agent


async def _version_or_404(db: DbSession, agent: m.Agent, version_no: int) -> m.AgentVersion:
    """One version of THIS agent.

    The `agent_id` predicate is not optional cleanliness: `version_no` is
    unique per agent, not per tenant, so every agent in the tenant has a v1 and
    a query without it would answer with whichever one Postgres reached first.
    """
    row = (
        await db.execute(
            select(m.AgentVersion).where(
                m.AgentVersion.agent_id == agent.id,
                m.AgentVersion.version_no == version_no,
            )
        )
    ).scalar_one_or_none()
    if row is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "version not found")
    return row


#: Same ceiling as the instruction history above, and for the same reason: a
#: tenant that has published a thousand versions of one agent must not be able
#: to ask for all of them in one request.
_VERSIONS_MAX_LIMIT = 100


@router.get(
    "/agents/{agent_id}/versions",
    response_model=Page[AgentVersionSummaryDTO],
)
async def list_agent_versions(
    agent_id: uuid.UUID,
    request: Request,
    db: DbSession,
    actor: Annotated[HumanActor, Depends(require_departmental(perm(AGENT_VERSION, VIEW)))],
    limit: Annotated[int, Query(ge=1, le=_VERSIONS_MAX_LIMIT)] = 20,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> Page[AgentVersionSummaryDTO]:
    """Every published version of this agent, newest first (spec §4).

    `require_departmental` rather than `require_permission` even though no seat
    carries `agent_version:view`: the gate's job here is to resolve the
    `HumanActor` whose `scope` `visible_agent` needs, and using the departmental
    shape leaves the door open for a later slice that DOES put this string in
    `SEAT_PERMISSIONS` without rewriting the route. Today the practical effect
    is tenant-wide-only, and a seat-only caller (`dept_viewer`) gets a 403 --
    which is the intended asymmetry, not an oversight: spec §6 makes reading
    version history its own grant, and `SEAT_PERMISSIONS` is closed at four
    strings by `tests/authz/test_seat_vocabulary.py`.

    `tenant_wide_read` is asked about THIS route's permission, not about
    `agent:view`: those are different grants and a caller may hold either
    without the other.
    """
    agent = await _visible_agent_or_404(request, db, actor, agent_id)

    # `agent_version` carries no foreign key (house convention -- there are two
    # `ForeignKey()` declarations in the whole models package), so this
    # predicate is the ONLY thing scoping the query to this agent. RLS scopes it
    # to the tenant; nothing scopes it to the row but this.
    where = (m.AgentVersion.agent_id == agent.id,)
    total_count = (
        await db.execute(select(func.count()).select_from(m.AgentVersion).where(*where))
    ).scalar_one()
    rows = (
        (
            await db.execute(
                select(m.AgentVersion)
                .where(*where)
                .order_by(m.AgentVersion.version_no.desc())
                .limit(limit)
                .offset(offset)
            )
        )
        .scalars()
        .all()
    )
    # One query for every listed version's tests, not one per row.
    suites = await suites_of_versions(db, [row.id for row in rows])
    return Page(
        items=[
            agent_version_to_summary_dto(
                row, current_version_id=agent.current_version_id, test_suite=suites.get(row.id)
            )
            for row in rows
        ],
        total_count=total_count,
    )


@router.get(
    # Declared BEFORE `/versions/{version_no}` on purpose. FastAPI matches in
    # declaration order, and `{version_no}` is an `int` path param -- registered
    # first, it swallows `/versions/diff` and answers 422 ("value is not a valid
    # integer") for every request to this endpoint, with no handler ever
    # reached. Pinned by `test_the_literal_diff_segment_is_not_read_as_a_
    # version_number`.
    "/agents/{agent_id}/versions/diff",
    response_model=AgentVersionDiffDTO,
)
async def diff_agent_versions(
    agent_id: uuid.UUID,
    request: Request,
    db: DbSession,
    actor: Annotated[HumanActor, Depends(require_departmental(perm(AGENT_VERSION, VIEW)))],
    # `from` is a Python keyword, so the parameter is `from_version` with an
    # explicit alias -- the same `Query(alias=...)` shape `audit.py`'s export
    # uses for its own `from`/`to` window.
    from_version: Annotated[int, Query(alias="from", ge=1)],
    to: Annotated[int | None, Query(ge=1)] = None,
) -> AgentVersionDiffDTO:
    """Structural diff of two payloads, computed server-side (spec §2.7).

    Server-side rather than in the browser so the Review dialog, the Versions
    tab and any future compliance report render the same comparison from the
    same code -- three client-side implementations of "one level deep inside a
    JSONB field" is three chances to disagree about what changed.

    `to` omitted means the WORKING COPY, which is what the publish bar's Review
    button asks for. `to_version_no` comes back null in that case rather than
    carrying the current number: the right-hand side is an unpublished draft,
    and naming it after a published version would be a lie in the one dialog an
    operator reads before putting something into production.
    """
    agent = await _visible_agent_or_404(request, db, actor, agent_id)
    before = version_payload(await _version_or_404(db, agent, from_version))
    if to is None:
        # Against the working copy: the same exclusions the publish bar's
        # count uses (`draft_status`), so Review never lists a skill or
        # knowledge change that is already live.
        entries = draft_diff(before, await snapshot_agent(db, agent))
    else:
        entries = diff_payloads(before, version_payload(await _version_or_404(db, agent, to)))
    return AgentVersionDiffDTO(
        from_version_no=from_version,
        to_version_no=to,
        entries=[
            AgentVersionFieldDiffDTO(
                field=str(entry["field"]),
                before=entry["before"],
                after=entry["after"],
            )
            for entry in entries
        ],
    )


@router.get(
    "/agents/{agent_id}/versions/{version_no}",
    response_model=AgentVersionDTO,
)
async def get_agent_version(
    agent_id: uuid.UUID,
    version_no: int,
    request: Request,
    db: DbSession,
    actor: Annotated[HumanActor, Depends(require_departmental(perm(AGENT_VERSION, VIEW)))],
) -> AgentVersionDTO:
    """One version's full payload (spec §4).

    Addressed by `version_no` rather than by id: that is the number the
    Versions tab shows, the number `agent.version.published` records, and the
    number `rolled_back_from` names. Routing by UUID would make the UI carry
    both identifiers for one row.
    """
    agent = await _visible_agent_or_404(request, db, actor, agent_id)
    row = await _version_or_404(db, agent, version_no)
    suites = await suites_of_versions(db, [row.id])
    return agent_version_to_dto(
        row, current_version_id=agent.current_version_id, test_suite=suites.get(row.id)
    )


@router.get(
    "/agents/{agent_id}/draft-status",
    response_model=AgentDraftStatusDTO,
)
async def get_agent_draft_status(
    agent_id: uuid.UUID,
    request: Request,
    db: DbSession,
    actor: Annotated[HumanActor, Depends(require_departmental(perm(AGENT_VERSION, VIEW)))],
) -> AgentDraftStatusDTO:
    """The working copy versus the current version (spec §4).

    Its own endpoint rather than three fields on `AgentDetailDTO`, because it
    changes on a different schedule: every save to any of thirteen write
    endpoints moves it, and a publish clears it, while the rest of the detail
    payload is stable. The publish bar can invalidate this one key without
    refetching the agent's whole effective-tools computation.

    Gated on `agent_version:view` rather than `agent:view`: "how far has this
    agent drifted from what is running" is a statement about the version
    history, and spec §6 makes reading that its own grant.
    """
    agent = await _visible_agent_or_404(request, db, actor, agent_id, content=False)
    status_ = await draft_status(db, agent)
    return AgentDraftStatusDTO(
        dirty=status_.dirty,
        changed_fields=list(status_.changed_fields),
        current_version_no=status_.current_version_no,
    )


async def _agent_detail_dto(
    db: DbSession, agent: m.Agent, *, reader_scope: DepartmentScope | None
) -> AgentDetailDTO:
    """The DTO body for an agent already loaded and already authorized.

    Split out of `get_agent` so `agents_write.py`'s four internal re-serializes
    (after a write this same request just made) can call this directly instead
    of re-running the read gate on an agent the write gate already authorized --
    `require_departmental` would need a fresh `HumanActor`/`Request` shape
    `agents_write.py`'s routes have no reason to carry twice, and the agent is
    already known-visible: the write that just happened proved it.

    `reader_scope` is the reading caller's scope; for a personal agent read by
    anybody but the owner's seat, the content fields come back blank
    (`_serializers.without_agent_content`) and `content_hidden` is set.
    Required, so a new read caller has to decide. The write routes pass None:
    in a personal department only the owner's seat gets past
    `authorize_agent_write`, so the content is theirs to see.
    """
    dept = await db.get(m.Department, agent.department_id)
    hide_content = reader_scope is not None and personal_content_hidden(
        kind=dept.kind if dept else None,
        department_id=agent.department_id,
        scope=reader_scope,
    )
    frame = dept.frame if dept else {}
    dept_name = dept.name if dept else None

    # One `get` by primary key, on a row that is almost always already in the
    # identity map for this request -- the alternative is a JOIN in every one of
    # this function's five callers.
    current_version = (
        await db.get(m.AgentVersion, agent.current_version_id)
        if agent.current_version_id is not None
        else None
    )

    # The connections the agent has (assignment); what it may do there is
    # its rules (`GET /agents/{id}/guardrails`).
    effective = assigned_policies(frame or {}, agent.narrowing or {})
    overridden_keys = frozenset(agent.narrowing_overridden_keys or [])
    tool_policy_sources = {
        k: tool_policy_source(
            k,
            frame=frame,
            capa_defaults=dept.frame_capa_defaults if dept else None,
            narrowing_overridden_keys=overridden_keys,
        )
        for k in effective
    }
    # Through `ToolPolicy.from_json(v).to_json()`, not a raw `**v` passthrough:
    # a stored frame row can predate migration 0087's write/send -> modify data
    # merge (Task 3) and still carry the old keys, which `from_json` no longer
    # recognizes -- normalizing here is what keeps this from raising on an
    # unmigrated row instead of just showing modify=False for it until that
    # migration runs.
    frame_tools = {
        k: ToolPolicyDTO(**ToolPolicy.from_json(v).to_json())
        for k, v in _frame_tools_json(frame).items()
    }
    # Same normalization `narrowing_within_frame`/`effective_tool_policies`
    # already apply to this same raw dict -- a stored narrowing row can be
    # partial (only the keys a given save actually touched), so this must
    # default missing read/modify the same way, not require them present.
    raw_narrowing_tools = (agent.narrowing or {}).get("tools", {})
    narrowing_tools = {
        k: ToolPolicyDTO(**ToolPolicy.from_json(v).to_json())
        for k, v in raw_narrowing_tools.items()
        if isinstance(v, dict)
    }
    base = agent_to_dto(agent).model_dump(by_alias=False)
    # Same key `resolve_params` (modelrouter/sampling.py) reads as the
    # narrowest-first sampling source -- unset here means "inherit the
    # assigned ModelConfig's own value", not "use a framework default".
    model_params = (agent.definition or {}).get("model_params") or {}
    # The newest run that has not finished. Newest, because a run abandoned by a
    # dead worker can sit in `running` indefinitely and the one worth watching is
    # the latest; queued counts, so a scheduled fire is visible before its
    # container is even up.
    # Its state rides along: which run and where it stands is metadata an
    # admin keeps for a personal agent too (R2), unlike the run itself.
    reader = reader_scope.member_id if reader_scope is not None else None
    current_run = (
        await db.execute(
            select(m.AgentRun.id, m.AgentRun.state)
            .where(
                m.AgentRun.agent_id == agent.id,
                m.AgentRun.state.notin_([s.value for s in TERMINAL]),
                # A rehearsal (test run) is not the agent at work.
                m.AgentRun.source != "rehearsal",
                # Nor is a colleague's chat with Oscar this reader's to see.
                not_(others_oscar_run(reader)),
            )
            # id breaks the tie: created_at is the TRANSACTION time in
            # Postgres, so two runs enqueued together share it exactly. The ids
            # are time-ordered (uuid7), so this stays "newest" either way.
            .order_by(m.AgentRun.created_at.desc(), m.AgentRun.id.desc())
            .limit(1)
        )
    ).one_or_none()
    detail = AgentDetailDTO(
        **base,
        mission=agent.mission,
        department_name=dept_name,
        effective_tools={k: ToolPolicyDTO(**p.to_json()) for k, p in effective.items()},
        department_frame_tools=frame_tools,
        narrowing_tools=narrowing_tools,
        narrowing_overridden_keys=list(agent.narrowing_overridden_keys or []),
        tool_policy_sources=tool_policy_sources,
        runtime_ref=agent.runtime_ref,
        current_run_id=str(current_run.id) if current_run else None,
        current_run_state=current_run.state if current_run else None,
        temperature=model_params.get("temperature"),
        max_tokens=model_params.get("max_tokens"),
        effort=model_params.get("effort"),
        extra=model_params.get("extra") if isinstance(model_params.get("extra"), dict) else None,
        # Top-level key, unlike the four sampling fields above -- see
        # engine._max_steps and switch_model in agents_write.py.
        max_steps=(agent.definition or {}).get("max_steps"),
        max_run_tokens=(agent.definition or {}).get("max_run_tokens"),
        web_search=web_search_switch(agent.definition),
        shared_as_template=agent.shared_as_template,
        learn_from_outcomes=agent.learn_from_outcomes,
        current_version_id=(
            str(agent.current_version_id) if agent.current_version_id is not None else None
        ),
        current_version_no=(current_version.version_no if current_version is not None else None),
        auto_router_affinity_tier=_auto_affinity_tier(agent),
    )
    if hide_content:
        return without_agent_content(detail).model_copy(update={"content_hidden": True})
    return detail


def _auto_affinity_tier(agent: m.Agent) -> str | None:
    # Through the router's own reader: a value in the old format is not shown.
    tier = agent_affinity(agent).get("tier")
    return str(tier) if isinstance(tier, str) and tier else None


def _frame_tools_json(frame: dict[str, object]) -> dict[str, dict[str, object]]:
    tools = frame.get("tools", {}) if frame else {}
    return tools if isinstance(tools, dict) else {}

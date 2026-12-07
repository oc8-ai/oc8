"""Agent lifecycle and configuration writes. Every write enforces the PDP where
relevant, is gated on department-scoped agent-write authority (`require_agent_
write` / `authorize_agent_write`, `api/deps.py`), and emits an audit event.

**The ordering rule every route here obeys**: `authorize_agent_write` runs
immediately after the target department is known -- straight after `_load_agent`
(or, for `create_agent`, straight after the department existence check) -- and
strictly BEFORE any frame-derived computation (`narrowing_within_frame`,
`missing_skill_requirements`). Calling it late would let a wrong-department
toggle holder reconstruct that department's tool frame one crafted request's
422 at a time before the refusal ever fires; see `api/deps.py::
authorize_agent_write`'s docstring for the full reasoning. Do not reorder these
calls without re-reading it.
"""

from __future__ import annotations

import uuid
from dataclasses import replace
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Request, Response, UploadFile, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m
from oc8.agents.hire import create_hire_request, hire_is_gated, initial_status
from oc8.agents.presentation import show_model
from oc8.agents.publish_hooks import PublishHookFailed
from oc8.agents.retire import delete_or_archive_agent
from oc8.agents.versioning import (
    AwaitingHireApproval,
    NoChangesToPublish,
    PublishOrigin,
    apply_payload,
    draft_status,
    missing_references,
    pinned_model_config_id,
    publish_version,
    snapshot_agent,
    version_payload,
)
from oc8.api.deps import (
    DbSession,
    authorize_agent_write,
    authorize_in_department,
    require_agent_write,
    require_departmental,
)
from oc8.api.v1._serializers import agent_to_dto, agent_version_to_dto
from oc8.api.v1.agents import _agent_detail_dto
from oc8.api.v1.files import _attachment_dto, _store_upload
from oc8.audit import append_event
from oc8.auth import Principal
from oc8.authz.authority import authority_for_principal
from oc8.authz.pdp import ToolPolicy, effective_tool_policies, missing_skill_requirements
from oc8.authz.permissions import AGENT_VERSION_PUBLISH, KNOWLEDGE, MANAGE, perm
from oc8.authz.scope import HumanActor
from oc8.capas.discovery import resolve_tool_pack_connection
from oc8.capas.manifest import GuardrailAttribute
from oc8.connections.confirmation import record_created_skills
from oc8.connections.limit_tools import unknown_limit_tools
from oc8.connections.login import login_chosen
from oc8.connections.tool_connection import not_retired
from oc8.connections.usable import system_tool_scopes
from oc8.connections.value_spec import check_agent_narrowing
from oc8.copilot.guardrail_interpret import (
    GuardrailNotUnderstood,
    interpret_guardrail_definition,
    interpret_guardrails_from_instruction,
)
from oc8.departments.frames import clip_narrowing_to_frame
from oc8.departments.owner_confirmation import (
    CORE,
    SKILLS,
    TOOLS,
    OwnersChange,
    owners_change_begins,
    owners_change_done,
)
from oc8.departments.personal import (
    PersonalDepartmentRefused,
    PersonalFrameViolation,
    enforce_personal_narrowing,
    ensure_personal_capacity,
    withholds_content_from_trail,
)
from oc8.modelrouter.speech import not_a_chat_model
from oc8.modelrouter.subscription_guard import (
    SubscriptionModelNotManualOnly,
    assert_manual_only_compatible,
)
from oc8.models.core import DEPARTMENT_KIND_PERSONAL
from oc8.runtime.registry import (
    RuntimeCapabilityError,
    RuntimeNotExecutableError,
    RuntimeNotFoundError,
    assign_runtime,
    check_runtime_capabilities,
    resolve_runtime_plugin,
)
from oc8.schemas.dto import (
    AgentDetailDTO,
    AgentDTO,
    AgentVersionDTO,
    ConditionDTO,
    FileAttachmentDTO,
    FunctionGuardrailInterpretationDTO,
    GuardrailBatchInterpretationDTO,
    GuardrailInterpretationDTO,
)
from oc8.schemas.requests import (
    AgentRenameRequest,
    AgentWebSearchRequest,
    AssignSkillRequest,
    AutonomyRequest,
    CreateAgentRequest,
    GuardrailInterpretFromInstructionRequest,
    GuardrailInterpretRequest,
    InstructionsRequest,
    LifecycleRequest,
    ModelConfigRequest,
    NarrowingRequest,
    PublishAgentVersionRequest,
    RuntimeAssignRequest,
)
from oc8.websearch.service import AGENT_DEFINITION_KEY as WEB_SEARCH_DEFINITION_KEY
from oc8.websearch.service import agent_switch as web_search_switch

router = APIRouter()


def _refuse_personal_narrowing(dept: m.Department | None, narrowing: Any) -> None:
    """422 when a personal department's frame does not allow the narrowing
    (`departments.personal.enforce_personal_narrowing`); no-op elsewhere."""
    if dept is None:
        return
    try:
        enforce_personal_narrowing(dept, narrowing if isinstance(narrowing, dict) else {})
    except PersonalFrameViolation as exc:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_ENTITY,
            # No `violations`: the frontend explains a refusal from that list,
            # and there is no single tool the frame objects to here.
            {"error": "narrowing_exceeds_frame"},
        ) from exc


async def _clip_restored_narrowing(
    db: DbSession, agent: m.Agent, dept: m.Department, actor: HumanActor
) -> None:
    """Restoring an agent into a personal department drops the tools its
    narrowing holds that the frame no longer allows (the frame cascade skips
    archived agents). Published like the cascade does: only a clean agent, so
    an operator's pending draft is never pushed live -- the clip joins it."""
    if dept.kind != DEPARTMENT_KIND_PERSONAL:
        return
    frame_tools = (dept.frame or {}).get("tools") or {}
    clipped = clip_narrowing_to_frame(frame_tools, agent.narrowing)
    if clipped is None:
        return
    clean = not (await draft_status(db, agent)).dirty
    agent.narrowing = clipped
    agent.narrowing_overridden_keys = sorted(
        set(agent.narrowing_overridden_keys or []) & set(clipped.get("tools", {}))
    )
    await db.flush()
    if not clean:
        return
    try:
        await publish_version(
            db,
            agent,
            note="restored within the personal department's frame",
            published_by=actor.member.id,
            origin="system",
        )
    except NoChangesToPublish:
        return
    except PublishHookFailed as exc:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_ENTITY,
            {"error": "publish_hook_rejected", "hook": exc.hook_name, "reason": str(exc.cause)},
        ) from exc


async def _ensure_personal_capacity(db: DbSession, dept: m.Department) -> None:
    """409 when a personal department is at the tenant's agent cap."""
    try:
        await ensure_personal_capacity(db, dept)
    except PersonalDepartmentRefused as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, {"error": exc.error}) from exc


def _violation_body(violations: list[Any]) -> dict[str, Any]:
    return {
        "error": "runtime_capability_violation",
        "missing": [
            {"kind": v.kind, "missingCapability": v.missing_capability, "reason": v.reason}
            for v in violations
        ],
    }


_LIFECYCLE = {"start": "running", "pause": "paused", "stop": "stopped"}


async def _load_agent(db: DbSession, agent_id: uuid.UUID) -> m.Agent:
    agent = await db.get(m.Agent, agent_id)
    if agent is None or agent.deleted_at is not None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "agent not found")
    return agent


async def reject_unknown_limit_tools(
    db: AsyncSession, tenant_id: uuid.UUID, narrowing: Any
) -> None:
    """422 for a narrowing limit naming a tool its connection does not have."""
    raw_tools = narrowing.get("tools", {}) if isinstance(narrowing, dict) else {}
    if not isinstance(raw_tools, dict):
        return
    unknown = await unknown_limit_tools(db, tenant_id=tenant_id, tools=raw_tools)
    if unknown:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_ENTITY,
            {"error": "limit_names_unknown_tools", "violations": unknown},
        )


def reject_malformed_policies(narrowing: Any) -> None:
    """422 for a narrowing whose tool policy cannot be read back -- today, a
    malformed usage limit (`ToolPolicy.from_json` refuses it). Stored, it
    would break every run of the agent instead of this one request."""
    raw_tools = narrowing.get("tools", {}) if isinstance(narrowing, dict) else {}
    if not isinstance(raw_tools, dict):
        return
    for key, raw in raw_tools.items():
        if not isinstance(raw, dict):
            continue
        try:
            ToolPolicy.from_json(raw, strict=True)
        except ValueError as exc:
            raise HTTPException(
                status.HTTP_422_UNPROCESSABLE_ENTITY,
                {"error": "invalid_tool_policy", "tool": key, "detail": str(exc)},
            ) from exc


async def enforce_narrowing_logins(
    db: DbSession,
    *,
    tenant_id: uuid.UUID,
    agent: m.Agent,
    narrowing: dict[str, Any],
    frame: dict[str, Any],
) -> None:
    """Shared by `create_agent` and `set_narrowing`. A tool key can name a
    Credential-backed login (an `McpConnection` row with `credential_id` set
    -- Task 3's `POST /mcp/logins`, tenant-global, no manifest lookup
    involved). Enabling that key without saying which login to use would
    leave the runtime to guess; require the choice explicit instead -- no
    silent fallback (agent tool login selection design's global constraint).
    A key with no such row -- every existing, non-login tool -- is untouched.

    Also records provenance in `narrowing_overridden_keys`: a tool key is
    recorded only when its submitted value actually differs from what the
    DEPARTMENT FRAME currently grants for that key by default -- not from
    what the agent's own prior narrowing happened to hold, which would mark
    an agent's very first save as "overridden" even when the submitted value
    merely matches the frame's own default (there is no prior narrowing to
    compare against yet). Comparing against the frame is also what "has this
    agent deliberately diverged from department policy" (the "Abweichungen"
    deviation count this column exists for) actually means. Append-only
    union, never removed here -- once a save's value diverges from the frame
    default AT THE TIME of that save, the key stays marked even if a later
    frame change happens to bring the two back into alignment; that's what
    keeps `set_department_tools`'s cascade (departments.py) from re-syncing a
    key the operator has ever deliberately touched. This is the ONLY writer
    of `narrowing_overridden_keys` anywhere in the codebase; the cascade
    reads it but must never add to it -- that asymmetry is what makes "has
    this agent explicitly overridden this tool" unambiguous, instead of
    having to infer it from `narrowing["tools"][key]`'s mere presence/value,
    which the cascade also writes into and is provably not a reliable signal
    on its own (agent tool login selection design, Task 5 fix round 2).
    """
    raw_tools = narrowing.get("tools", {}) if isinstance(narrowing, dict) else {}
    if isinstance(raw_tools, dict):
        for key, raw in raw_tools.items():
            policy = ToolPolicy.from_json(raw if isinstance(raw, dict) else None)
            if not policy.enabled:
                continue
            # `.limit(1)`: this is only an existence check ("does at least
            # one login exist for this key"), not a resolution of which one
            # -- a department-scoped login (agent tool login selection
            # design) can share `name` with another login under a different
            # department_id, and a bare `.scalar_one_or_none()` here would
            # raise `MultipleResultsFound` once that happens.
            login_conn = (
                await db.execute(
                    select(m.McpConnection)
                    .where(
                        m.McpConnection.tenant_id == tenant_id,
                        m.McpConnection.name == key,
                        m.McpConnection.credential_id.is_not(None),
                    )
                    .limit(1)
                )
            ).scalar_one_or_none()
            if (
                login_conn is not None
                and not policy.connection_id
                and not await login_chosen(
                    db,
                    agent_id=agent.id,
                    department_id=agent.department_id,
                    tool_key=key,
                    login_row=login_conn,
                )
            ):
                raise HTTPException(
                    status.HTTP_422_UNPROCESSABLE_ENTITY,
                    f"tool {key!r} needs a login: set connection_id before enabling it",
                )
    if isinstance(raw_tools, dict) and raw_tools:
        frame_tools = frame.get("tools", {}) if isinstance(frame, dict) else {}
        overridden = set(agent.narrowing_overridden_keys or [])
        for key, raw in raw_tools.items():
            # A raw dict compare never matches: the frame stores
            # `default_connection_id`/`only: None`, the frontend's narrowing
            # payload stores `connection_id`/`only: []` for the same "unset"
            # meaning -- so every save marked every submitted key overridden,
            # regardless of whether its value actually diverged from the
            # frame. `ToolPolicy.from_json` is the same normalization
            # `effective_tool_policies`/`narrowing_within_frame` already
            # apply to these two dicts; comparing through it is what makes
            # this an actual value comparison instead of a shape comparison.
            #
            # Compared as the EFFECTIVE policy (frame ∩ this value), not the
            # stored value (E2E N6): a threshold the value can leave out because
            # the frame's applies anyway -- a connection with no amount to
            # compare -- is no divergence. A login (`connection_id`) other than
            # the department's default IS one: the cascade must never rewrite
            # that key and swap the agent's account (security review).
            if key not in frame_tools:
                overridden.add(key)
                continue
            frame_raw = frame_tools.get(key)
            submitted = effective_tool_policies({"tools": {key: frame_raw}}, {"tools": {key: raw}})[
                key
            ]
            current_frame = ToolPolicy.from_json(frame_raw)
            frame_login = (
                frame_raw.get("default_connection_id") or frame_raw.get("connection_id")
                if isinstance(frame_raw, dict)
                else None
            )
            own_login = submitted.connection_id
            if replace(submitted, connection_id=None) != replace(
                current_frame, connection_id=None
            ) or (own_login and str(own_login) != str(frame_login or "")):
                overridden.add(key)
        agent.narrowing_overridden_keys = sorted(overridden)


@router.post(
    "/agents",
    response_model=AgentDetailDTO,
    status_code=status.HTTP_201_CREATED,
)
async def create_agent(
    body: CreateAgentRequest,
    db: DbSession,
    request: Request,
    actor: Annotated[HumanActor, Depends(require_agent_write())],
) -> AgentDetailDTO:
    dept = await db.get(m.Department, body.department_id)
    if dept is None or dept.deleted_at is not None:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "unknown department")

    # The department is now known. Authorize BEFORE `narrowing_within_frame` --
    # its 422 carries `dept.frame`, one violation at a time, and a caller
    # refused only after that call ran could reconstruct a department she has
    # no write authority in from the shape of the refusal alone.
    await authorize_agent_write(
        request,
        db,
        actor,
        dept.id,
        not_found=HTTPException(status.HTTP_400_BAD_REQUEST, "unknown department"),
    )

    await _ensure_personal_capacity(db, dept)
    narrowing: dict[str, Any] = {}
    if body.narrowing:
        reject_malformed_policies(body.narrowing)
        _refuse_personal_narrowing(dept, body.narrowing)
        await reject_unknown_limit_tools(db, actor.principal.tenant_id, body.narrowing)
        # The same check as PUT /agents/{id}/narrowing (`connections.value_spec`).
        checked = await check_agent_narrowing(
            db,
            tenant_id=actor.principal.tenant_id,
            frame=dept.frame or {},
            narrowing=body.narrowing,
            stored=None,
        )
        if checked.violations:
            raise HTTPException(
                status.HTTP_422_UNPROCESSABLE_ENTITY,
                {
                    "error": "narrowing_exceeds_frame",
                    "violations": [v.__dict__ for v in checked.violations],
                },
            )
        _refuse_unenforceable_thresholds(checked.unenforceable)
        narrowing = checked.narrowing

    if body.model_config_id is not None and not_a_chat_model(
        await db.get(m.ModelConfig, body.model_config_id)
    ):
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_ENTITY, "a speech or decision model cannot run an agent"
        )

    principal = actor.principal
    gated = await hire_is_gated(db, tenant_id=principal.tenant_id, department=dept)
    agent = m.Agent(
        id=uuid.uuid4(),
        tenant_id=principal.tenant_id,
        department_id=body.department_id,
        name=body.name,
        role_title=body.role_title,
        mission=body.mission,
        model_config_id=body.model_config_id,
        narrowing={},
        is_team_lead=body.is_team_lead,
        status=initial_status(gated=gated),
        trust_level="first_party",
        definition={"oc8_agent": 1, "name": body.name, "mission": body.mission},
        presentation=body.presentation,
    )
    if narrowing:
        await enforce_narrowing_logins(
            db,
            tenant_id=principal.tenant_id,
            agent=agent,
            narrowing=narrowing,
            frame=dept.frame or {},
        )
        agent.narrowing = narrowing
    db.add(agent)
    db.add(m.MemoryStore(tenant_id=principal.tenant_id, tier="agent", owner_id=agent.id))
    await db.flush()

    # Only when the caller actually named a runtime. Calling the helper with None
    # here would clear a ref that was never set and audit it as `runtime.cleared`
    # -- a deliberate-looking operator action, on every single hire, that nobody
    # performed. `PUT .../runtime` with an explicit null still goes through the
    # helper, because there the clear IS the operator's request.
    if body.runtime_plugin_id is not None:
        try:
            await assign_runtime(
                db,
                tenant_id=principal.tenant_id,
                agent=agent,
                runtime_ref=body.runtime_plugin_id,
                principal=principal,
            )
        except RuntimeNotFoundError as exc:
            raise HTTPException(
                status.HTTP_404_NOT_FOUND, "runtime not found or not enabled"
            ) from exc
        except RuntimeNotExecutableError as exc:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "runtime not executable") from exc
        except RuntimeCapabilityError as exc:
            raise HTTPException(
                status.HTTP_422_UNPROCESSABLE_ENTITY, _violation_body(exc.violations)
            ) from exc

    # Publish v1 in the same transaction as the create -- after runtime
    # assignment, so a caller-requested runtime is already reflected in the
    # snapshot, and before the audit event below (skills_write.py's
    # create_skill follows the same create-and-publish-atomically shape).
    await publish_version(db, agent, published_by=actor.member.id, at_hire=True, origin="person")
    # Ruling FR-I2: in a department with an owner the agent starts from the
    # skills it was created with; one an administrator adds later waits.
    await record_created_skills(db, agent)

    if gated:
        await create_hire_request(db, agent=agent)
    await append_event(
        db,
        tenant_id=principal.tenant_id,
        actor_type="operator",
        actor_id=None,
        category="admin",
        action="agent.hire_requested" if gated else "agent.created",
        resource={"agent_id": str(agent.id), "name": agent.name, "by": principal.subject},
        principal=principal,
    )
    return await _agent_detail_dto(db, agent, reader_scope=None)


@router.post(
    "/agents/{agent_id}/lifecycle",
    response_model=AgentDTO,
)
async def lifecycle(
    agent_id: uuid.UUID,
    body: LifecycleRequest,
    db: DbSession,
    request: Request,
    actor: Annotated[HumanActor, Depends(require_agent_write())],
) -> AgentDTO:
    if body.action not in _LIFECYCLE:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "unknown lifecycle action")
    agent = await _load_agent(db, agent_id)
    await authorize_agent_write(
        request,
        db,
        actor,
        agent.department_id,
        not_found=HTTPException(status.HTTP_404_NOT_FOUND, "agent not found"),
    )
    principal = actor.principal
    if agent.status == "pending_approval":
        raise HTTPException(status.HTTP_409_CONFLICT, "agent awaiting hire approval")
    agent.status = _LIFECYCLE[body.action]
    await db.flush()
    await append_event(
        db,
        tenant_id=principal.tenant_id,
        actor_type="operator",
        actor_id=None,
        category="admin",
        action=f"agent.{body.action}",
        resource={"agent_id": str(agent.id), "status": agent.status, "by": principal.subject},
        principal=principal,
    )
    return agent_to_dto(agent)


def _refuse_unenforceable_thresholds(keys: list[str]) -> None:
    """422 for a new threshold that would never hold on a connection without
    a value spec (`connections.value_spec`). The Copilot refuses it as
    `system_no_amount_limit`."""
    if keys:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_ENTITY,
            {
                "error": "value_spec_not_supported",
                "violations": [
                    {
                        "connection": key,
                        "field": "approval_eur",
                        "reason": (
                            "this connection reports no amount, so a euro threshold "
                            "never applies: only 0 (ask every time) or the "
                            "department's value make sense"
                        ),
                    }
                    for key in keys
                ],
            },
        )


@router.put(
    "/agents/{agent_id}/narrowing",
    response_model=AgentDetailDTO,
)
async def set_narrowing(
    agent_id: uuid.UUID,
    body: NarrowingRequest,
    db: DbSession,
    request: Request,
    actor: Annotated[HumanActor, Depends(require_agent_write())],
) -> AgentDetailDTO:
    agent = await _load_agent(db, agent_id)
    await authorize_agent_write(
        request,
        db,
        actor,
        agent.department_id,
        not_found=HTTPException(status.HTTP_404_NOT_FOUND, "agent not found"),
    )
    principal = actor.principal
    dept = await db.get(m.Department, agent.department_id)
    frame = dept.frame if dept else {}
    reject_malformed_policies(body.narrowing)
    _refuse_personal_narrowing(dept, body.narrowing)
    await reject_unknown_limit_tools(db, principal.tenant_id, body.narrowing)
    # A threshold on a connection with no value_spec is judged against the
    # frame and then dropped, never refused (E2E F3): see `value_spec`.
    checked = await check_agent_narrowing(
        db,
        tenant_id=principal.tenant_id,
        frame=frame,
        narrowing=body.narrowing,
        stored=agent.narrowing,
    )
    if checked.violations:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_ENTITY,
            {
                "error": "narrowing_exceeds_frame",
                "violations": [v.__dict__ for v in checked.violations],
            },
        )
    _refuse_unenforceable_thresholds(checked.unenforceable)
    narrowing = checked.narrowing

    await enforce_narrowing_logins(
        db,
        tenant_id=principal.tenant_id,
        agent=agent,
        narrowing=narrowing,
        frame=frame,
    )
    agent.narrowing = narrowing
    await db.flush()
    await append_event(
        db,
        tenant_id=principal.tenant_id,
        actor_type="operator",
        actor_id=None,
        category="authz",
        action="agent.narrowing.updated",
        resource={"agent_id": str(agent.id), "by": principal.subject},
        principal=principal,
    )
    return await _agent_detail_dto(db, agent, reader_scope=None)


@router.post(
    "/agents/{agent_id}/narrowing/{key}/reset",
    response_model=AgentDetailDTO,
)
async def reset_agent_narrowing(
    agent_id: uuid.UUID,
    key: str,
    db: DbSession,
    request: Request,
    actor: Annotated[HumanActor, Depends(require_agent_write())],
) -> AgentDetailDTO:
    """Discard this agent's own override of one tool key, going back to
    whatever the department's current frame grants for it (Source flips back
    from "agent" to "department"/"capa_default" -- see `authz.pdp.tool_
    policy_source`). Unlike the department-level reset
    (`departments.py::reset_department_tool`), there is no separate defaults
    snapshot to restore FROM here: an agent's only two layers are its own
    narrowing and the department frame it inherits from, so "reset" simply
    means "stop narrowing this key" -- the frame itself, whatever it
    currently is, becomes this key's effective value again, with no cascade
    needed since this write touches only this one agent.

    Removing the key from `narrowing_overridden_keys` is required alongside
    removing it from `narrowing["tools"]`, not implied by the latter: a key
    can be recorded as overridden even when the agent's narrowed value
    happens to equal the frame's (`enforce_narrowing_logins`'s own
    docstring), so leaving it in `narrowing_overridden_keys` after this
    reset would make `set_department_tools`'s cascade skip this agent on the
    very next department-level change to this key.
    """
    agent = await _load_agent(db, agent_id)
    await authorize_agent_write(
        request,
        db,
        actor,
        agent.department_id,
        not_found=HTTPException(status.HTTP_404_NOT_FOUND, "agent not found"),
    )
    principal = actor.principal
    raw_tools = dict((agent.narrowing or {}).get("tools", {}))
    if key not in raw_tools:
        raise HTTPException(status.HTTP_404_NOT_FOUND, f"tool {key!r} not set on this agent")

    new_tools = dict(raw_tools)
    del new_tools[key]
    narrowing = dict(agent.narrowing or {})
    narrowing["tools"] = new_tools
    agent.narrowing = narrowing
    overridden = set(agent.narrowing_overridden_keys or [])
    overridden.discard(key)
    agent.narrowing_overridden_keys = sorted(overridden)

    await db.flush()
    await append_event(
        db,
        tenant_id=principal.tenant_id,
        actor_type="operator",
        actor_id=None,
        category="authz",
        action="agent.narrowing.reset_to_inherited",
        resource={"agent_id": str(agent.id), "key": key, "by": principal.subject},
        principal=principal,
    )
    return await _agent_detail_dto(db, agent, reader_scope=None)


async def _connection_guardrail_attributes(
    db: DbSession, *, tenant_id: uuid.UUID, connection_name: str
) -> list[GuardrailAttribute]:
    """This connection's declared `GuardrailAttribute`s (`capas/manifest.py`)
    -- the closed catalog `interpret_guardrail_definition` may build
    `with_limits` conditions from. Same connection resolution `set_narrowing`
    uses for `approval_eur`, generalized: a plugin with no matching manifest
    (or one that declares none) yields an empty list, which is exactly what
    forces the interpreter away from `with_limits`."""
    mcp_conn = (
        await db.execute(
            select(m.McpConnection)
            .where(
                m.McpConnection.tenant_id == tenant_id,
                m.McpConnection.name == connection_name,
                m.McpConnection.credential_id.is_(None),
                not_retired(),
            )
            .order_by(m.McpConnection.created_at)
            .limit(1)
        )
    ).scalar_one_or_none()
    cfg: dict[str, Any] = {}
    if mcp_conn is not None and isinstance(mcp_conn.config, dict):
        cfg = mcp_conn.config
    manifest_conn = resolve_tool_pack_connection(
        str(cfg.get("_plugin_name", "")), str(cfg.get("_connection_key", ""))
    )
    return manifest_conn.guardrail_attributes if manifest_conn is not None else []


async def _connection_tool_catalog(
    db: DbSession, *, tenant_id: uuid.UUID, connection_name: str
) -> list[str]:
    """This connection's real tool names, resolved server-side the same way
    `GET /mcp/connections/{name}/tool-names` does -- the batch interpreter
    below must never trust a client-supplied function list, since that list
    also becomes the closed enum the LLM tool call is validated against."""
    scopes = await system_tool_scopes(db, tenant_id=tenant_id, key=connection_name)
    return sorted({*scopes.get("read", []), *scopes.get("modify", [])})


@router.post(
    "/agents/{agent_id}/guardrails/interpret-from-instruction",
    response_model=GuardrailBatchInterpretationDTO,
)
async def interpret_guardrails_from_instruction_endpoint(
    agent_id: uuid.UUID,
    body: GuardrailInterpretFromInstructionRequest,
    db: DbSession,
    request: Request,
    actor: Annotated[HumanActor, Depends(require_agent_write())],
) -> GuardrailBatchInterpretationDTO:
    """Same one-shot, non-conversational contract as `interpret_guardrail`
    below, but reads the agent's own instructions instead of an
    operator-typed definition, and proposes rules for every function of one
    connection in a single call ("Copilot" button in the guardrails table).
    Nothing is written here; the operator still reviews and must explicitly
    accept each suggestion, same as the free-text interpreter."""
    agent = await _load_agent(db, agent_id)
    await authorize_agent_write(
        request,
        db,
        actor,
        agent.department_id,
        not_found=HTTPException(status.HTTP_404_NOT_FOUND, "agent not found"),
    )
    principal = actor.principal
    tool_catalog = await _connection_tool_catalog(
        db, tenant_id=principal.tenant_id, connection_name=body.connection_name
    )
    attributes = await _connection_guardrail_attributes(
        db, tenant_id=principal.tenant_id, connection_name=body.connection_name
    )
    try:
        results = await interpret_guardrails_from_instruction(
            db,
            tenant_id=principal.tenant_id,
            agent=agent,
            connection_name=body.connection_name,
            tool_catalog=tool_catalog,
            guardrail_attributes=attributes,
        )
    except GuardrailNotUnderstood as exc:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_ENTITY, {"error": "guardrail_not_understood"}
        ) from exc
    return GuardrailBatchInterpretationDTO(
        results=[
            FunctionGuardrailInterpretationDTO(
                function=r.function,
                decision=r.decision,
                conditions=[
                    ConditionDTO(
                        attribute=c.attribute,
                        datatype=c.datatype,
                        operator=c.operator,
                        value=list(c.value) if isinstance(c.value, tuple) else c.value,
                        then=c.then.value,
                    )
                    for c in r.conditions
                ],
            )
            for r in results
        ]
    )


@router.post(
    "/agents/{agent_id}/guardrails/interpret",
    response_model=GuardrailInterpretationDTO,
)
async def interpret_guardrail(
    agent_id: uuid.UUID,
    body: GuardrailInterpretRequest,
    db: DbSession,
    request: Request,
    actor: Annotated[HumanActor, Depends(require_agent_write())],
) -> GuardrailInterpretationDTO:
    """Translate a free-text guardrail definition into the generic 4-state
    decision (plus structured `Condition`s for `with_limits`) -- a pre-fill
    suggestion only, never applied or re-interpreted at runtime. Nothing is
    written here; the operator still reviews, must explicitly accept it in
    the UI, and saves through `PUT /agents/{id}/narrowing` like any other
    narrowing change."""
    agent = await _load_agent(db, agent_id)
    await authorize_agent_write(
        request,
        db,
        actor,
        agent.department_id,
        not_found=HTTPException(status.HTTP_404_NOT_FOUND, "agent not found"),
    )
    principal = actor.principal
    attributes = await _connection_guardrail_attributes(
        db, tenant_id=principal.tenant_id, connection_name=body.connection_name
    )
    try:
        interpretation = await interpret_guardrail_definition(
            db,
            tenant_id=principal.tenant_id,
            agent=agent,
            connection_name=body.connection_name,
            function=body.function,
            definition=body.definition,
            guardrail_attributes=attributes,
        )
    except GuardrailNotUnderstood as exc:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_ENTITY, {"error": "guardrail_not_understood"}
        ) from exc
    return GuardrailInterpretationDTO(
        decision=interpretation.decision,
        conditions=[
            ConditionDTO(
                attribute=c.attribute,
                datatype=c.datatype,
                operator=c.operator,
                value=list(c.value) if isinstance(c.value, tuple) else c.value,
                then=c.then.value,
            )
            for c in interpretation.conditions
        ],
    )


@router.put(
    "/agents/{agent_id}/runtime",
    response_model=AgentDetailDTO,
)
async def assign_agent_runtime(
    agent_id: uuid.UUID,
    body: RuntimeAssignRequest,
    db: DbSession,
    request: Request,
    actor: Annotated[HumanActor, Depends(require_agent_write())],
) -> AgentDetailDTO:
    agent = await _load_agent(db, agent_id)
    await authorize_agent_write(
        request,
        db,
        actor,
        agent.department_id,
        not_found=HTTPException(status.HTTP_404_NOT_FOUND, "agent not found"),
    )
    principal = actor.principal

    try:
        await assign_runtime(
            db,
            tenant_id=principal.tenant_id,
            agent=agent,
            runtime_ref=body.runtime_plugin_id,
            principal=principal,
        )
    except RuntimeNotFoundError as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "runtime not found or not enabled") from exc
    except RuntimeNotExecutableError as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "runtime not executable") from exc
    except RuntimeCapabilityError as exc:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_ENTITY, _violation_body(exc.violations)
        ) from exc

    return await _agent_detail_dto(db, agent, reader_scope=None)


@router.patch(
    "/agents/{agent_id}/model-config",
    response_model=AgentDTO,
)
async def switch_model(
    agent_id: uuid.UUID,
    body: ModelConfigRequest,
    db: DbSession,
    request: Request,
    actor: Annotated[HumanActor, Depends(require_agent_write())],
) -> AgentDTO:
    agent = await _load_agent(db, agent_id)
    await authorize_agent_write(
        request,
        db,
        actor,
        agent.department_id,
        not_found=HTTPException(status.HTTP_404_NOT_FOUND, "agent not found"),
    )
    principal = actor.principal
    mc = await db.get(m.ModelConfig, body.model_config_id)
    if mc is None:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "unknown model config")
    if not_a_chat_model(mc):
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_ENTITY, "a speech or decision model cannot run an agent"
        )
    # Unlike triggers.py's create/update guard calls (which must run AFTER
    # their own flush, because they check a Trigger row the request itself
    # just created), this check can safely run BEFORE the mutation below:
    # both `agent.id` and `mc.id` already name pre-existing, already-flushed
    # rows -- `mc` was just loaded with `db.get`, and this route never
    # creates a Trigger -- so the guard's own queries (the model's fallback
    # chain, the agent's already-enabled triggers) see identical state
    # whichever side of `agent.model_config_id = mc.id` they run on. That
    # assignment is an in-memory attribute the guard never reads. Verified
    # empirically: swapping the two lines produced the same four pass/fail
    # results (Task 11 report).
    try:
        await assert_manual_only_compatible(db, agent_id=agent.id, model_config_id=mc.id)
    except SubscriptionModelNotManualOnly as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, str(exc)) from exc
    agent.model_config_id = mc.id
    show_model(agent, mc)
    # jsonb: replaced whole, or SQLAlchemy never notices the mutation. Each
    # of the four sampling overrides is independent -- a save that doesn't
    # mention a field (not in model_fields_set) leaves whatever this agent
    # already had for it untouched, matching catalog.py's update_model's own
    # per-field semantics; a field present but null clears it back to
    # "inherit the assigned ModelConfig's own value" (resolve_params).
    definition = dict(agent.definition or {})
    model_params = dict(definition.get("model_params") or {})
    if "temperature" in body.model_fields_set:
        if body.temperature is not None:
            model_params["temperature"] = body.temperature
        else:
            model_params.pop("temperature", None)
    if "max_tokens" in body.model_fields_set:
        if body.max_tokens is not None:
            model_params["max_tokens"] = body.max_tokens
        else:
            model_params.pop("max_tokens", None)
    if "effort" in body.model_fields_set:
        if body.effort and body.effort.strip():
            model_params["effort"] = body.effort.strip()
        else:
            model_params.pop("effort", None)
    if "extra" in body.model_fields_set:
        if body.extra:
            model_params["extra"] = body.extra
        else:
            model_params.pop("extra", None)
    # `reasoning` is the chat's level and is only ever folded in at run time
    # (chat.model_choice.apply_effort_override); an agent definition never
    # stores it, whatever a stale or hand-edited row carries.
    model_params.pop("reasoning", None)
    if model_params:
        definition["model_params"] = model_params
    else:
        definition.pop("model_params", None)
    # Top-level key, not nested under model_params: engine._max_steps reads
    # agent.definition["max_steps"] directly.
    if "max_steps" in body.model_fields_set:
        if body.max_steps is not None and body.max_steps > 0:
            definition["max_steps"] = body.max_steps
        else:
            definition.pop("max_steps", None)
    if "max_run_tokens" in body.model_fields_set:
        if body.max_run_tokens is not None and body.max_run_tokens > 0:
            definition["max_run_tokens"] = body.max_run_tokens
        else:
            definition.pop("max_run_tokens", None)
    agent.definition = definition
    await db.flush()
    await append_event(
        db,
        tenant_id=principal.tenant_id,
        actor_type="operator",
        actor_id=None,
        category="admin",
        action="agent.model.switched",
        resource={"agent_id": str(agent.id), "model": mc.model, "by": principal.subject},
        principal=principal,
    )
    return agent_to_dto(agent)


@router.put(
    "/agents/{agent_id}/autonomy",
    response_model=AgentDetailDTO,
)
async def set_autonomy(
    agent_id: uuid.UUID,
    body: AutonomyRequest,
    db: DbSession,
    request: Request,
    actor: Annotated[HumanActor, Depends(require_agent_write())],
) -> AgentDetailDTO:
    """The deliberate choice that lets an agent act without asking: guardrail
    presets limit WHAT it may do, this decides whether it does it unasked.
    Written to the working copy like every other behavioural field, so it
    takes effect on publish."""
    agent = await _load_agent(db, agent_id)
    await authorize_agent_write(
        request,
        db,
        actor,
        agent.department_id,
        not_found=HTTPException(status.HTTP_404_NOT_FOUND, "agent not found"),
    )
    principal = actor.principal
    definition = dict(agent.definition or {})
    before = {"autonomy": definition.get("autonomy"), "grants": definition.get("b5_grants")}
    definition["autonomy"] = body.autonomy
    # A grant means something only under `autonomous` (posture): kept under
    # another level it would come back unnoticed the day someone picks
    # autonomous again.
    grants = sorted(set(body.grants)) if body.autonomy == "autonomous" else []
    if grants:
        definition["b5_grants"] = grants
    else:
        definition.pop("b5_grants", None)
    agent.definition = definition
    await db.flush()
    await append_event(
        db,
        tenant_id=principal.tenant_id,
        actor_type="operator",
        actor_id=None,
        category="authz",
        action="agent.autonomy.updated",
        resource={
            "agent_id": str(agent.id),
            "before": before,
            "after": {"autonomy": body.autonomy, "grants": grants},
            "by": principal.subject,
        },
        principal=principal,
    )
    return await _agent_detail_dto(db, agent, reader_scope=None)


@router.put(
    "/agents/{agent_id}/web-search",
    response_model=AgentDetailDTO,
)
async def set_web_search(
    agent_id: uuid.UUID,
    body: AgentWebSearchRequest,
    db: DbSession,
    request: Request,
    actor: Annotated[HumanActor, Depends(require_agent_write())],
) -> AgentDetailDTO:
    """Whether this agent's runs may search the web. Written to the working
    copy like every other behavioural field, so it takes effect on publish.
    The organisation's own setting stays above it: with no provider, or with
    web search switched off there, no agent searches."""
    agent = await _load_agent(db, agent_id)
    await authorize_agent_write(
        request,
        db,
        actor,
        agent.department_id,
        not_found=HTTPException(status.HTTP_404_NOT_FOUND, "agent not found"),
    )
    if agent.is_tenant_assistant:
        # Its web search is the person's "Web" switch, message by message
        # (`oc8.websearch.service.wanted`): a stored value would do nothing.
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            "The Assistant's web search is switched on per message, not per agent.",
        )
    principal = actor.principal
    definition = dict(agent.definition or {})
    before = web_search_switch(definition)
    definition[WEB_SEARCH_DEFINITION_KEY] = body.enabled
    agent.definition = definition
    await db.flush()
    await append_event(
        db,
        tenant_id=principal.tenant_id,
        actor_type="operator",
        actor_id=None,
        category="authz",
        action="agent.web_search.updated",
        resource={
            "agent_id": str(agent.id),
            "before": {"web_search": before},
            "after": {"web_search": body.enabled},
            "by": principal.subject,
        },
        principal=principal,
    )
    return await _agent_detail_dto(db, agent, reader_scope=None)


@router.patch(
    "/agents/{agent_id}/instructions",
    response_model=AgentDetailDTO,
)
async def update_instructions(
    agent_id: uuid.UUID,
    body: InstructionsRequest,
    db: DbSession,
    request: Request,
    actor: Annotated[HumanActor, Depends(require_agent_write())],
) -> AgentDetailDTO:
    agent = await _load_agent(db, agent_id)
    await authorize_agent_write(
        request,
        db,
        actor,
        agent.department_id,
        not_found=HTTPException(status.HTTP_404_NOT_FOUND, "agent not found"),
    )
    principal = actor.principal
    before = agent.mission
    agent.mission = body.instructions
    await db.flush()
    # No-op edits (before == after, e.g. Save clicked without changing
    # anything) still get a revision row -- paperclip's own bundle history
    # does the same, and a caller relying on "one Save = one entry" would
    # otherwise have to special-case it.
    await append_event(
        db,
        tenant_id=principal.tenant_id,
        actor_type="operator",
        actor_id=None,
        category="admin",
        action="agent.instructions.updated",
        resource={
            "agent_id": str(agent.id),
            "before": before,
            "after": agent.mission,
            "by": principal.subject,
        },
        principal=principal,
    )
    return await _agent_detail_dto(db, agent, reader_scope=None)


@router.patch(
    "/agents/{agent_id}/name",
    response_model=AgentDetailDTO,
)
async def rename_agent(
    agent_id: uuid.UUID,
    body: AgentRenameRequest,
    db: DbSession,
    request: Request,
    actor: Annotated[HumanActor, Depends(require_agent_write())],
) -> AgentDetailDTO:
    agent = await _load_agent(db, agent_id)
    await authorize_agent_write(
        request,
        db,
        actor,
        agent.department_id,
        not_found=HTTPException(status.HTTP_404_NOT_FOUND, "agent not found"),
    )
    principal = actor.principal
    before = agent.name
    agent.name = body.name
    await db.flush()
    await append_event(
        db,
        tenant_id=principal.tenant_id,
        actor_type="operator",
        actor_id=None,
        category="admin",
        action="agent.renamed",
        resource={"agent_id": str(agent.id), "before": before, "after": agent.name},
        principal=principal,
    )
    return await _agent_detail_dto(db, agent, reader_scope=None)


@router.post(
    "/agents/{agent_id}/instruction-files",
    response_model=FileAttachmentDTO,
    status_code=status.HTTP_201_CREATED,
)
async def upload_instruction_file(
    agent_id: uuid.UUID,
    db: DbSession,
    request: Request,
    actor: Annotated[HumanActor, Depends(require_agent_write())],
    file: UploadFile,
) -> FileAttachmentDTO:
    agent = await _load_agent(db, agent_id)
    await authorize_agent_write(
        request,
        db,
        actor,
        agent.department_id,
        not_found=HTTPException(status.HTTP_404_NOT_FOUND, "agent not found"),
    )
    row = await _store_upload(
        db,
        tenant_id=actor.principal.tenant_id,
        owner_type="agent_instructions",
        owner_id=agent.id,
        file=file,
    )
    await db.commit()
    return _attachment_dto(row)


# `list_instruction_files` (GET /agents/{agent_id}/instruction-files) lives in
# `api/v1/agents.py`, not here: it's a read, and this file's own door
# (`require_agent_write`) is for `agent:manage`-parity mutations only. See
# that module's docstring, and `_owned_attachment` in `files.py`, which
# applies the identical view-level check to the SAME owner type
# ("agent_instructions") for GET/DELETE /files/{id} -- listing must not be
# more restrictive than downloading or deleting an individual file by id.


@router.delete(
    "/agents/{agent_id}/memory/{record_id}",
    status_code=status.HTTP_204_NO_CONTENT,
)
async def delete_agent_memory(
    agent_id: uuid.UUID,
    record_id: uuid.UUID,
    db: DbSession,
    request: Request,
    actor: Annotated[HumanActor, Depends(require_agent_write())],
) -> Response:
    agent = await _load_agent(db, agent_id)
    await authorize_agent_write(
        request,
        db,
        actor,
        agent.department_id,
        not_found=HTTPException(status.HTTP_404_NOT_FOUND, "agent not found"),
    )
    principal = actor.principal
    # Scoped by store_id, not just tenant_id -- a record id that exists but
    # belongs to a DIFFERENT agent's (or the department's) store must 404
    # here the same way a foreign agent_id does, not silently delete across
    # owners just because RLS already narrowed the query to this tenant.
    store = (
        await db.execute(
            select(m.MemoryStore).where(
                m.MemoryStore.tenant_id == principal.tenant_id,
                m.MemoryStore.tier == "agent",
                m.MemoryStore.owner_id == agent_id,
            )
        )
    ).scalar_one_or_none()
    record = (
        None
        if store is None
        else (
            await db.execute(
                select(m.MemoryRecord).where(
                    m.MemoryRecord.id == record_id, m.MemoryRecord.store_id == store.id
                )
            )
        ).scalar_one_or_none()
    )
    if (
        record is not None
        and agent.is_tenant_assistant
        and "member_id" in (record.record_metadata or {})
    ):
        # A member's personal Copilot note (§7a.5): only that member deletes it,
        # through /copilot/notes. An admin here gets the same 404 as a miss.
        record = None
    if record is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "memory record not found")
    resource = {"agent_id": str(agent_id), "record_id": str(record_id)}
    if not agent.is_tenant_assistant and not await withholds_content_from_trail(db, agent.id):
        # Never a Copilot note's content in the audit trail, nor a personal
        # agent's memory (spec A4): both are personal.
        resource["content_snippet"] = record.content[:200]
    resource["by"] = principal.subject
    await db.delete(record)
    await db.flush()
    await append_event(
        db,
        tenant_id=principal.tenant_id,
        actor_type="operator",
        actor_id=None,
        category="admin",
        action="agent.memory.deleted",
        resource=resource,
        principal=principal,
    )
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post(
    "/agents/{agent_id}/skills",
    status_code=status.HTTP_201_CREATED,
)
async def assign_skill(
    agent_id: uuid.UUID,
    body: AssignSkillRequest,
    db: DbSession,
    request: Request,
    actor: Annotated[HumanActor, Depends(require_agent_write())],
) -> dict[str, str]:
    agent = await _load_agent(db, agent_id)
    await authorize_agent_write(
        request,
        db,
        actor,
        agent.department_id,
        not_found=HTTPException(status.HTTP_404_NOT_FOUND, "agent not found"),
    )
    principal = actor.principal
    change = await owners_change_begins(
        db, agent.department_id, actor.member.id, touches=frozenset({SKILLS})
    )
    version = await db.get(m.SkillVersion, body.skill_version_id)
    if version is None:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "unknown skill version")
    if not body.enabled:
        return await _switch_skill_off(db, agent, version, principal, change)
    dept = await db.get(m.Department, agent.department_id)
    frame = dept.frame if dept else {}
    requires = version.definition.get("requires", {})

    granted = await db.execute(
        select(m.KnowledgeGrant.kb_id).where(
            m.KnowledgeGrant.grantee_id.in_([agent.id, agent.department_id])
        )
    )
    granted_kb_ids = {str(k) for k in granted.scalars().all()}

    missing = missing_skill_requirements(frame, agent.narrowing, requires, granted_kb_ids)
    if missing:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_ENTITY,
            {"error": "requires_exceed_effective", "missing": [x.__dict__ for x in missing]},
        )

    resolved = await resolve_runtime_plugin(db, tenant_id=principal.tenant_id, agent=agent)
    if resolved is not None:
        _, runtime_version = resolved
        violations = check_runtime_capabilities(
            has_supervision=False,
            has_enabled_skills=True,
            runtime_capabilities=list(runtime_version.capabilities),
        )
        if violations:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, _violation_body(violations))

    # Already assigned is not an error worth a 500. The unique index reported the
    # duplicate faithfully and the exception went straight out as an Internal
    # Server Error, which tells an operator that oc8 broke rather than that
    # nothing needed doing.
    existing = (
        await db.execute(
            select(m.SkillAssignment).where(
                m.SkillAssignment.tenant_id == principal.tenant_id,
                m.SkillAssignment.agent_id == agent.id,
                m.SkillAssignment.skill_version_id == version.id,
            )
        )
    ).scalar_one_or_none()
    if existing is not None:
        if not existing.enabled:
            existing.enabled = True
            # `flush`, not `commit`: a commit inside `tenant_session` unbinds
            # `app.tenant_id` for every statement issued afterward on this same
            # session, and RLS does not raise for that -- it silently returns
            # zero rows. `get_db` commits once, when the request finishes, same
            # as every other write in this file -- the route itself never does.
            await db.flush()
        # Same shape as the fresh path, different status: a caller that says
        # "assigned" when nothing changed teaches the operator to distrust it.
        await owners_change_done(db, change)
        return {"status": "already_assigned"}

    db.add(
        m.SkillAssignment(
            tenant_id=principal.tenant_id,
            agent_id=agent.id,
            skill_version_id=version.id,
            enabled=True,
        )
    )
    await db.flush()
    await append_event(
        db,
        tenant_id=principal.tenant_id,
        actor_type="operator",
        actor_id=None,
        category="admin",
        action="skill.assigned",
        resource={"agent_id": str(agent.id), "skill_version_id": str(version.id)},
        principal=principal,
    )
    await owners_change_done(db, change)
    return {"status": "assigned"}


async def _switch_skill_off(
    db: DbSession,
    agent: m.Agent,
    version: m.SkillVersion,
    principal: Principal,
    change: OwnersChange | None,
) -> dict[str, str]:
    """An agent-scope assignment with `enabled = false`: it keeps the skill
    away from this agent even where it would reach it by itself
    (`skills.runtime.auto_assigned_skills`); deleting it switches the skill
    on again. Takes nothing the agent holds, so no requirement is checked.
    The agent's own assignment of the same version is switched off in place."""
    existing = (
        await db.execute(
            select(m.SkillAssignment).where(
                m.SkillAssignment.tenant_id == principal.tenant_id,
                m.SkillAssignment.agent_id == agent.id,
                m.SkillAssignment.skill_version_id == version.id,
            )
        )
    ).scalar_one_or_none()
    if existing is not None and not existing.enabled:
        await owners_change_done(db, change)
        return {"status": "already_disabled"}
    if existing is not None:
        existing.enabled = False
    else:
        db.add(
            m.SkillAssignment(
                tenant_id=principal.tenant_id,
                agent_id=agent.id,
                skill_version_id=version.id,
                enabled=False,
            )
        )
    await db.flush()
    await append_event(
        db,
        tenant_id=principal.tenant_id,
        actor_type="operator",
        actor_id=None,
        category="admin",
        action="skill.disabled",
        resource={"agent_id": str(agent.id), "skill_version_id": str(version.id)},
        principal=principal,
    )
    await owners_change_done(db, change)
    return {"status": "disabled"}


async def _publish_or_refuse(
    db: DbSession,
    agent: m.Agent,
    *,
    note: str | None,
    published_by: uuid.UUID,
    current_no: int | None,
    origin: PublishOrigin,
    meta: dict[str, Any] | None = None,
) -> m.AgentVersion:
    """`publish_version` with its two refusals translated to HTTP. Shared by
    publish and rollback so the two answer identically -- a rollback IS a
    publish, and a client must not need two error vocabularies for one act.

    A publish hook that refuses comes back 422, not 409: a 409 says "your view
    of the world is out of date", and a compliance gate refusing is not that --
    the request was well-formed and the state was current, and the answer is
    still no. `get_db` rolls back on any exception leaving the route, so the
    version row added inside `publish_version` (and, for a rollback, every
    working-copy write before it) never reaches the database -- which is what
    makes a hook a veto rather than a complaint after the fact.
    """
    # The owner's own publish in their personal department keeps their
    # confirmation (`owners_change_done`); anybody else's leaves it waiting.
    change = await owners_change_begins(
        db, agent.department_id, published_by, touches=frozenset({CORE, TOOLS})
    )
    try:
        version = await publish_version(
            db, agent, note=note, published_by=published_by, meta=meta, origin=origin
        )
    except AwaitingHireApproval as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, "agent awaiting hire approval") from exc
    except NoChangesToPublish as exc:
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            {"error": "no_changes_to_publish", "currentVersionNo": current_no},
        ) from exc
    except PublishHookFailed as exc:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_ENTITY,
            {
                "error": "publish_hook_rejected",
                "hook": exc.hook_name,
                "reason": str(exc.cause),
            },
        ) from exc
    await owners_change_done(db, change)
    return version


async def _current_version_no(db: DbSession, agent: m.Agent) -> int | None:
    if agent.current_version_id is None:
        return None
    current = await db.get(m.AgentVersion, agent.current_version_id)
    return current.version_no if current is not None else None


async def _authorize_publish(
    request: Request, db: DbSession, actor: HumanActor, agent: m.Agent
) -> None:
    """Publish and rollback's per-agent narrow, in one place: write authority
    over the agent (`authorize_agent_write`), then `agent_version:publish` for
    ITS department -- tenant-wide, or the owner's seat in this personal
    department (`authorize_in_department`). The door admits the owner on the
    seat alone; this is what keeps that seat out of every other department."""
    not_found = HTTPException(status.HTTP_404_NOT_FOUND, "agent not found")
    await authorize_agent_write(request, db, actor, agent.department_id, not_found=not_found)
    await authorize_in_department(
        request,
        db,
        actor.principal,
        AGENT_VERSION_PUBLISH,
        agent.department_id,
        not_found=not_found,
        scope=actor.scope,
    )


@router.post(
    "/agents/{agent_id}/versions",
    response_model=AgentVersionDTO,
    status_code=status.HTTP_201_CREATED,
    # TWO gates, and both are needed. This one is `agent_version:publish` --
    # the governed act (spec §6): an editor may change a draft with
    # `agent:manage` and still not be able to put it into production. Held
    # tenant-wide, or by the owner's seat in a personal department, which
    # `_authorize_publish` narrows to the agent's own department.
    # `require_agent_write` below is the department door, and
    # `authorize_agent_write` in the body is the per-agent narrow.
    dependencies=[Depends(require_departmental(AGENT_VERSION_PUBLISH))],
)
async def publish_agent_version(
    agent_id: uuid.UUID,
    body: PublishAgentVersionRequest,
    db: DbSession,
    request: Request,
    actor: Annotated[HumanActor, Depends(require_agent_write())],
) -> AgentVersionDTO:
    """Turn the working copy into the numbered version that runs (spec §2.7).

    Two 409s, checked in this order:

    * **stale** -- `expected_current_version_no` disagrees with what is current,
      so somebody else published while this operator was editing. The client
      must refetch.
    * **no-op** -- the snapshot hashes identically to the current version.
      There is nothing to publish and retrying will never help.

    Staleness first, because the two carry opposite instructions: a stale client
    whose draft also happens to be clean must be told to refetch, and "nothing
    to publish" would send it away still holding a version number that moved.

    `publish_version` appends `agent.version.published` itself, so this route
    appends nothing extra -- one operator action, one event.
    """
    agent = await _load_agent(db, agent_id)
    # The department is now known. Authorize BEFORE the snapshot below, which
    # reads `agent.narrowing` -- exactly the frame-derived shape a wrong-
    # department caller must not learn from a response. Same ordering rule as
    # every other route in this module; see the module docstring.
    await _authorize_publish(request, db, actor, agent)

    current_no = await _current_version_no(db, agent)
    if body.expected_current_version_no != current_no:
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            {
                "error": "stale_version",
                "expected": body.expected_current_version_no,
                "current": current_no,
            },
        )

    version = await _publish_or_refuse(
        db,
        agent,
        note=body.note,
        # `member.id`, not `principal.subject`: `published_by` is a UUID column
        # and the subject is an identity-provider string. Every other
        # attribution column in the schema names the member row.
        published_by=actor.member.id,
        current_no=current_no,
        origin="person",
    )
    await db.flush()
    return agent_version_to_dto(version, current_version_id=agent.current_version_id)


@router.post(
    "/agents/{agent_id}/versions/{version_no}/rollback",
    response_model=AgentVersionDTO,
    status_code=status.HTTP_201_CREATED,
    # `agent_version:publish`, not a permission of its own: a rollback IS a
    # publish (spec §2.7, §6). Two names for one authority would mean the first
    # tenant to grant one without the other discovers they are the same thing.
    dependencies=[Depends(require_departmental(AGENT_VERSION_PUBLISH))],
)
async def rollback_agent_version(
    agent_id: uuid.UUID,
    version_no: int,
    db: DbSession,
    request: Request,
    actor: Annotated[HumanActor, Depends(require_agent_write())],
) -> AgentVersionDTO:
    """Copy an old version onto the working copy and publish it as a NEW one.

    Deliberately not a repoint of `current_version_id`, even though the Skill
    precedent repoints (`skills_write.py::create_skill_version`). Three reasons,
    from spec §2.7 and decision 3: version numbers stay monotonic in TIME, so
    "what was live on date X" is answerable by ordering alone; the rollback
    re-enters `publish_version` and therefore re-runs the publish hooks, which a
    repoint would silently skip; and it is `git revert`, not `git reset`.

    No request body; the note is generated (`"Rollback to vN"`).

    **The working copy is overwritten**, unpublished edits included (spec §2.7:
    the payload is copied "onto the agent row"; the UI confirms with the diff
    first). Which fields were discarded is recorded on the rollback's audit
    event, so a draft is never lost without trace. Every refusal below --
    including the no-op 409 and a refusing hook, both raised AFTER the
    overwrite -- leaves the route by exception, and `get_db` rolls the whole
    transaction back, so a refused rollback never touches the draft.

    Refusals, all BEFORE anything is written:

    * **403 `knowledge:manage`** -- only when the rollback would add or remove
      one of the agent's knowledge grants. That is a grant write, and the grant
      route itself requires `knowledge:manage`; `agent_version:publish` alone
      (a department manager) must not reach it by the back door. A rollback
      that leaves the grant set unchanged needs nothing extra.
    * **422 `narrowing_exceeds_frame`** -- the restored narrowing no longer fits
      the department frame as it stands TODAY. The PDP would intersect at
      runtime anyway, but every other writer of `agent.narrowing` validates
      first, and this must not become the one door that stores an out-of-frame
      value.
    * **422 `version_references_missing`** -- the target names a knowledge
      base, skill version or model config that has since been deleted.
      Restoring it would re-create the dangling grant `delete_base` removes as
      an authz hazard; dropping it would publish a version that is not the one
      asked for. See `versioning.missing_references`.
    * **422 subscription model** -- the restored `model_config_id` is one
      `switch_model` would refuse for this agent (a ChatGPT subscription with
      an enabled trigger). Same one-door reasoning as the frame check.

    Deliberately NOT re-run, because they guard an operator's FRESH input and a
    rolled-back value already passed them when first written: `set_narrowing`'s
    `value_spec` check and `enforce_narrowing_logins`. The latter also MUTATES
    `narrowing_overridden_keys`, a versioned field this rollback is restoring,
    so running it would corrupt the provenance being recovered. Residual risk:
    a login or runtime the restored version names that has since been removed
    fails at run time, not here.
    """
    agent = await _load_agent(db, agent_id)
    # Before the target is even loaded, and long before `dept.frame` is read:
    # the 422 below carries violations derived from that frame.
    await _authorize_publish(request, db, actor, agent)
    principal = actor.principal

    target = (
        await db.execute(
            select(m.AgentVersion).where(
                m.AgentVersion.agent_id == agent.id,
                m.AgentVersion.version_no == version_no,
            )
        )
    ).scalar_one_or_none()
    if target is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "version not found")

    payload = version_payload(target)

    # A rollback that changes the agent's knowledge grants IS a grant write,
    # and `POST /knowledge/grants` requires `knowledge:manage` -- which
    # `dept_manager` holds `agent_version:publish` without. Unchecked, rollback
    # would be the side door that re-creates a grant an admin revoked (a
    # confidential base pulled after an incident) or drops one added since.
    # Only when the grant set actually CHANGES: rolling back a mission must not
    # suddenly need knowledge authority.
    live_grants = set((await snapshot_agent(db, agent))["knowledge_grants"])
    wanted_grants = {str(k) for k in payload.get("knowledge_grants") or []}
    grants_added = sorted(wanted_grants - live_grants)
    grants_removed = sorted(live_grants - wanted_grants)
    if "knowledge_grants" not in payload:
        # `apply_payload` leaves an absent key alone, so nothing would change.
        grants_added, grants_removed = [], []
    if grants_added or grants_removed:
        authority = await authority_for_principal(request, db, principal)
        if perm(KNOWLEDGE, MANAGE) not in authority.tenant_wide:
            raise HTTPException(
                status.HTTP_403_FORBIDDEN,
                f"requires permission: {perm(KNOWLEDGE, MANAGE)} "
                "(this rollback changes the agent's knowledge grants)",
            )
    dept = await db.get(m.Department, agent.department_id)
    frame = dept.frame if dept else {}
    _refuse_personal_narrowing(dept, payload.get("narrowing") or {})
    violations = (
        await check_agent_narrowing(
            db,
            tenant_id=principal.tenant_id,
            frame=frame,
            narrowing=payload.get("narrowing") or {},
            # A rollback restores the version as it was: every threshold in it
            # is the agent's own, none is new.
            stored=payload.get("narrowing") or {},
        )
    ).violations
    if violations:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_ENTITY,
            {"error": "narrowing_exceeds_frame", "violations": [v.__dict__ for v in violations]},
        )

    missing = await missing_references(db, payload)
    if missing:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_ENTITY,
            {"error": "version_references_missing", "missing": missing},
        )

    restored_model = pinned_model_config_id(payload)
    if restored_model is not None and not_a_chat_model(await db.get(m.ModelConfig, restored_model)):
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_ENTITY,
            "this version runs on a model that is now a speech or decision model, which "
            "cannot run an agent",
        )
    if restored_model != agent.model_config_id:
        try:
            await assert_manual_only_compatible(
                db, agent_id=agent.id, model_config_id=restored_model
            )
        except SubscriptionModelNotManualOnly as exc:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, str(exc)) from exc

    current_no = await _current_version_no(db, agent)
    # Read BEFORE the overwrite: this is the draft about to be discarded.
    discarded = (await draft_status(db, agent)).changed_fields

    model_before = agent.model_config_id
    await apply_payload(db, agent, payload)
    if agent.model_config_id != model_before:
        # `presentation.llm/provider` is not versioned, so nothing restored it;
        # without this the agent list keeps naming the pre-rollback model.
        show_model(
            agent,
            await db.get(m.ModelConfig, agent.model_config_id)
            if agent.model_config_id is not None
            else None,
        )
    await db.flush()
    version = await _publish_or_refuse(
        db,
        agent,
        note=f"Rollback to v{version_no}",
        published_by=actor.member.id,
        current_no=current_no,
        origin="rollback",
        # The reserved `_meta` key, which `payload_hash` excludes -- see
        # META_KEY in agents/versioning.py. Inside the hash it would break the
        # no-op 409 for every agent that has ever been rolled back.
        meta={"rolled_back_from": version_no},
    )

    # A SECOND event, on top of `publish_version`'s own
    # `agent.version.published`. The first records that a version exists; this
    # records the operator action, its target, and what it threw away.
    await append_event(
        db,
        tenant_id=principal.tenant_id,
        actor_type="operator",
        actor_id=None,
        category="admin",
        action="agent.version.rolled_back",
        resource={
            "agent_id": str(agent.id),
            "version_no": version.version_no,
            "rolled_back_from": version_no,
            "discarded_draft_fields": list(discarded),
            "knowledge_grants_added": grants_added,
            "knowledge_grants_removed": grants_removed,
            "by": principal.subject,
        },
        principal=principal,
    )
    await db.flush()
    return agent_version_to_dto(version, current_version_id=agent.current_version_id)


@router.delete(
    "/agents/{agent_id}",
    status_code=status.HTTP_200_OK,
)
async def delete_agent(
    agent_id: uuid.UUID,
    db: DbSession,
    request: Request,
    actor: Annotated[HumanActor, Depends(require_agent_write())],
) -> dict[str, str]:
    """Hard-delete when nothing depends on the agent; archive (soft-delete)
    otherwise -- a run's `agent_id` must keep pointing at a real row (same
    dependents-detection shape as `skills_write.py::delete_skill`). Either
    way the agent is retired (`oc8.agents.retire`): its triggers stop, its
    pending approvals expire and its unfinished runs are cancelled."""
    agent = await _load_agent(db, agent_id)
    await authorize_agent_write(
        request,
        db,
        actor,
        agent.department_id,
        not_found=HTTPException(status.HTTP_404_NOT_FOUND, "agent not found"),
    )
    principal = actor.principal
    outcome = await delete_or_archive_agent(db, agent, principal=principal)
    # `flush`, not `commit`: same reasoning as `assign_skill` above -- the
    # route body never commits itself, `get_db`/`tenant_session` commits once
    # when the request finishes, and a commit here would unbind `app.tenant_id`
    # for nothing this route still needs to read.
    await db.flush()
    await append_event(
        db,
        tenant_id=principal.tenant_id,
        actor_type="operator",
        actor_id=None,
        category="admin",
        action=f"agent.{outcome}",
        resource={"agent_id": str(agent_id), "by": principal.subject},
        principal=principal,
    )
    return {"outcome": outcome}


@router.post(
    "/agents/{agent_id}/restore",
    response_model=AgentDTO,
)
async def restore_agent(
    agent_id: uuid.UUID,
    db: DbSession,
    request: Request,
    actor: Annotated[HumanActor, Depends(require_agent_write())],
) -> AgentDTO:
    agent = await db.get(m.Agent, agent_id)
    if agent is None or agent.deleted_at is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "no archived agent with that id")
    await authorize_agent_write(
        request,
        db,
        actor,
        agent.department_id,
        not_found=HTTPException(status.HTTP_404_NOT_FOUND, "no archived agent with that id"),
    )
    # Restoring does NOT turn the agent's triggers back on: archiving disabled
    # them (`oc8.agents.retire`), and the operator re-enables each one through
    # the trigger route, which runs this same guard. Restoring is still the
    # moment the manual-trigger-only rule starts applying to the agent again.
    # `subscription_guard` counts archived agents on both of its directions
    # (see `assert_credential_bind_safe`), so no route should be able to leave
    # an archived agent in this state -- this is the backstop for a pairing
    # that reached the database some other way (seed, plugin, direct SQL, a
    # future write path), checked BEFORE `deleted_at` is cleared so a refusal
    # leaves the agent archived rather than live-and-unattended. `agent` is
    # already loaded, so the common case costs one chain lookup that returns
    # before any trigger row is read.
    try:
        await assert_manual_only_compatible(
            db, agent_id=agent.id, model_config_id=agent.model_config_id
        )
    except SubscriptionModelNotManualOnly as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, str(exc)) from exc
    dept = await db.get(m.Department, agent.department_id)
    if dept is not None:
        # An archived agent is skipped by the department's frame cascade, so its
        # narrowing may predate a tighter frame; and it takes a place again.
        await _ensure_personal_capacity(db, dept)
        await _clip_restored_narrowing(db, agent, dept, actor)
    principal = actor.principal
    agent.deleted_at = None
    await db.flush()
    await append_event(
        db,
        tenant_id=principal.tenant_id,
        actor_type="operator",
        actor_id=None,
        category="admin",
        action="agent.restored",
        resource={"agent_id": str(agent.id), "by": principal.subject},
        principal=principal,
    )
    # `agent_to_dto` is a pure in-memory serialization of the already-loaded
    # `agent` row (presentation/status/etc.) -- no DB read of its own, so
    # building the DTO here (never after a `db.commit()`, which this route
    # never issues) carries none of the "tenant GUC dies at commit" risk
    # `restore_skill` had to work around.
    return agent_to_dto(agent)

"""Agents as templates: the template catalog and the hire of a copy.

`GET /agent-templates/catalog` lists what the caller may start a new agent
from (`agents.template_catalog`). `POST /agents/{id}/hire-copy` starts one
from an agent (`agents.hire_copy`): one the caller sees, or one shared as a
template -- of which the caller learns nothing beyond the catalog fields, and
the source itself stays 404 for them everywhere else.

A copy is hired under `POST /agents`' department rules -- the same door
(`require_agent_write`) and the same per-department narrow
(`authorize_agent_write`) with the same refusals -- and a personal department
only as the caller's own (`owner_hire`).
"""

from __future__ import annotations

import hmac
import uuid
from dataclasses import replace
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from pydantic import ConfigDict, Field, StringConstraints

from oc8 import models as m
from oc8.agents.hire import unusable_model_reason
from oc8.agents.hire_copy import (
    SourceNotCopyable,
    copy_plan,
    dropped_rules,
    hire_copy,
    is_copyable,
    offered_logins,
    published_payload,
    trigger_token,
    usable_model,
)
from oc8.agents.repo import template_source
from oc8.agents.template_catalog import CatalogItem, catalog_for
from oc8.api.deps import (
    DbSession,
    authorize_agent_write,
    require_agent_write,
    require_departmental,
)
from oc8.api.v1._template_preview import (
    HireConnection,
    HireTriggerSettingsList,
    TemplateConnectionDTO,
    TemplateTriggerPreviewDTO,
    TriggerOffDTO,
    connection_dtos,
    trigger_settings_by_position,
    triggers_off_dtos,
)
from oc8.audit import append_event
from oc8.authz.authority import authority_for_principal, tenant_wide_read
from oc8.authz.permissions import AGENT, DEPARTMENT_OWN, VIEW, perm
from oc8.authz.scope import HumanActor
from oc8.capas.manifest import TemplateAgent
from oc8.capas.service import HireOverrides, HireReport, HireSettingsRefused, PluginError
from oc8.connections.integrations import installed_integrations
from oc8.departments.personal import PersonalDepartmentRefused, personal_defaults
from oc8.departments.personal_hire import (
    HireBindingRefused,
    resolve_department_bindings,
    resolve_hire_bindings,
    template_connections,
)
from oc8.departments.repo import live_department
from oc8.models.core import DEPARTMENT_KIND_PERSONAL
from oc8.schemas.base import CamelModel

router = APIRouter()


class CatalogItemDTO(CamelModel):
    kind: Literal["capa_installed", "capa_available", "agent", "agent_shared"]
    id: str
    label: str
    role_title: str
    summary: str
    avatar_seed: str
    scope: Literal["department", "personal"]
    department_name: str | None
    shared_by: str | None
    systems: list[str]
    has_triggers: bool
    knowledge_dropped: int
    skills_dropped: int
    requires_install: bool
    can_install: bool
    #: For an agent with triggers: send it back as the hire's `triggerToken`.
    trigger_token: str | None = None


def _item_dto(item: CatalogItem) -> CatalogItemDTO:
    return CatalogItemDTO(
        kind=item.kind,
        id=str(item.id),
        label=item.label,
        role_title=item.role_title,
        summary=item.summary,
        avatar_seed=item.avatar_seed,
        scope=item.scope,
        department_name=item.department_name,
        shared_by=item.shared_by,
        systems=list(item.systems),
        has_triggers=item.has_triggers,
        knowledge_dropped=item.knowledge_dropped,
        skills_dropped=item.skills_dropped,
        requires_install=item.requires_install,
        can_install=item.can_install,
        trigger_token=item.trigger_token,
    )


@router.get(
    "/agent-templates/catalog",
    response_model=list[CatalogItemDTO],
)
async def get_template_catalog(
    db: DbSession,
    actor: Annotated[
        HumanActor,
        # Every person: a seat that sees agents, or `department:own` (every
        # built-in human role). What each list holds is narrowed behind it.
        Depends(require_departmental(perm(AGENT, VIEW), or_tenant_wide=DEPARTMENT_OWN)),
    ],
    view: Literal["capas", "agents", "all"] = "capas",
    q: Annotated[str | None, Query(max_length=200)] = None,
) -> list[CatalogItemDTO]:
    """`capas`: the installed capa templates (today's two lists, their own
    permissions); `agents`: the agents the caller sees and those shared as
    templates; `all` (the Copilot): both, plus the capa templates not
    installed, for holders of `plugin:view`."""
    items = await catalog_for(
        db, principal=actor.principal, member=actor.member, view=view, query=q
    )
    return [_item_dto(item) for item in items]


class HireCopyRequest(CamelModel):
    model_config = ConfigDict(extra="forbid")

    department_id: uuid.UUID
    name: (
        Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)]
        | None
    ) = None
    #: What the hire wizard changed on top of the source's; None keeps the
    #: source's published value.
    role_title: Annotated[str, StringConstraints(strip_whitespace=True, max_length=200)] | None = (
        None
    )
    mission: Annotated[str, StringConstraints(max_length=20000)] | None = None
    model_config_id: uuid.UUID | None = None
    avatar_color: Annotated[str, StringConstraints(max_length=64)] | None = None
    #: The caller's logins for systems the source uses (all optional).
    optional_connections: list[HireConnection] = Field(default_factory=list, max_length=20)
    #: Binding a login of one's own shares it with the agent: required with
    #: any login in a personal department, as for the personal hire.
    confirm_share: bool = False
    #: Settings for the source's event triggers, by position in its trigger
    #: list as the catalog or the preview showed it ...
    trigger_settings: HireTriggerSettingsList = Field(default_factory=list)
    #: ... which this pins: the catalog item's or the preview's
    #: `triggerToken`. Required whenever the source has triggers.
    trigger_token: Annotated[str, StringConstraints(max_length=128)] | None = None


class DroppedDTO(CamelModel):
    knowledge: int
    skills: int
    #: The source's own rules the copy leaves out (`guardrails.save.copy_rules`).
    rules: int = 0


class HireCopyResponse(CamelModel):
    agent_id: str
    triggers_off: list[TriggerOffDTO] = []
    dropped: DroppedDTO


_SOURCE_NOT_FOUND = "agent not found"


def _copy_wording(text: str) -> str:
    """A hire refusal written for template hires, said of the agent copied."""
    return text.replace("of the template", "of the agent").replace("the template", "the agent")


async def _source_and_department(
    request: Request,
    db: DbSession,
    actor: HumanActor,
    source_id: uuid.UUID,
    department_id: uuid.UUID,
) -> tuple[m.Agent, m.Department]:
    """The source and target of a hire of a copy, each refused exactly as the
    hire refuses it -- the preview and the hire share this, so the preview
    tells nobody more than the hire would.

    Source: one the caller sees, or one shared as a template that can be
    copied; anything else 404, the same for all. One the caller sees that
    cannot be copied: 409 `source_not_copyable`. Target: as `POST /agents`
    refuses it (`authorize_agent_write`, 400 "unknown department"); a
    personal department only the caller's own, and not while the tenant has
    personal departments switched off."""
    tenant_id = actor.principal.tenant_id
    authority = await authority_for_principal(request, db, actor.principal)
    source = await template_source(
        db,
        tenant_id=tenant_id,
        scope=actor.scope,
        tenant_wide=tenant_wide_read(authority, perm(AGENT, VIEW)),
        member_id=actor.member.id,
        agent_id=source_id,
    )
    if source is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, _SOURCE_NOT_FOUND)
    if not is_copyable(source):
        raise HTTPException(status.HTTP_409_CONFLICT, {"error": "source_not_copyable"})
    unknown = HTTPException(status.HTTP_400_BAD_REQUEST, "unknown department")
    dept = await live_department(db, tenant_id=tenant_id, department_id=department_id)
    if dept is None:
        raise unknown
    await authorize_agent_write(request, db, actor, dept.id, not_found=unknown)
    if (
        dept.kind == DEPARTMENT_KIND_PERSONAL
        and not (await personal_defaults(db, tenant_id=tenant_id)).enabled
    ):
        raise HTTPException(status.HTTP_403_FORBIDDEN, {"error": "personal_departments_disabled"})
    return source, dept


def _frame_tools(dept: m.Department) -> dict[str, Any]:
    tools = (dept.frame or {}).get("tools")
    return dict(tools) if isinstance(tools, dict) else {}


class CopyTriggerPreviewDTO(TemplateTriggerPreviewDTO):
    """One of the source's triggers as the copy would start with it. Its
    position in `triggers` is what `triggerSettings` name."""

    name: str | None = None
    timezone: str | None = None
    #: An event trigger's condition in the source's words: the copy starts
    #: with it as it is (shown, not edited, in the wizard).
    precondition: str | None = None


class HireCopyPreviewDTO(CamelModel):
    """What the hire wizard fills in for a copy of one agent: the source's
    PUBLISHED name, role and mission, its triggers, the logins a hire may add
    for the chosen department, and what it leaves out for this caller."""

    name: str
    role_title: str
    mission: str
    triggers: list[CopyTriggerPreviewDTO]
    #: Send it back as the hire's `triggerToken`.
    trigger_token: str
    #: The systems a login may be chosen for, all optional; `available` for
    #: the department the preview names.
    connections_optional: list[TemplateConnectionDTO]
    dropped: DroppedDTO
    #: The model the copy runs on unless the hire picks another: the
    #: source's published one when it can run an agent here, else None (the
    #: tenant default) -- as `hire_copy` decides it.
    model_config_id: str | None = None
    model_name: str | None = None


def _trigger_dto(raw: dict[str, Any]) -> CopyTriggerPreviewDTO:
    config = raw.get("config")
    return CopyTriggerPreviewDTO(
        kind=str(raw.get("kind")),
        task_text=str(raw.get("task_text") or ""),
        cron_expression=raw.get("cron_expression"),
        source=raw.get("source"),
        event_type=raw.get("event_type"),
        config={str(k): str(v) for k, v in config.items()} if isinstance(config, dict) else None,
        name=raw.get("name"),
        timezone=raw.get("timezone"),
        precondition=raw.get("precondition"),
    )


@router.get(
    "/agents/{source_id}/hire-copy/preview",
    response_model=HireCopyPreviewDTO,
)
async def preview_hire_copy(
    source_id: uuid.UUID,
    db: DbSession,
    request: Request,
    actor: Annotated[HumanActor, Depends(require_agent_write())],
    department_id: Annotated[uuid.UUID, Query(alias="departmentId")],
) -> HireCopyPreviewDTO:
    """The hire wizard's start for a copy of `source_id` into `departmentId`.
    The same door and the same refusals as the hire
    (`POST /agents/{id}/hire-copy`). For a shared agent this shows its
    instructions in full, as sharing it says; nothing else of it."""
    source, dept = await _source_and_department(request, db, actor, source_id, department_id)
    try:
        plan = await copy_plan(db, source=source, hirer=actor.member, principal=actor.principal)
        payload = await published_payload(db, source)
    except SourceNotCopyable as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, {"error": "source_not_copyable"}) from exc
    names = offered_logins(plan, await installed_integrations(db))
    model = await usable_model(db, payload.get("model_config_id"))
    if dept.kind == DEPARTMENT_KIND_PERSONAL:
        connections = await template_connections(db, frame_tools=_frame_tools(dept), names=names)
    else:
        # As `resolve_department_bindings` admits a login: installed and
        # enabled, and not switched off by the department's frame.
        frame = _frame_tools(dept)
        connections = [
            replace(
                c,
                available=c.available
                and not (c.tool_key in frame and not _tool_switched_on(frame, c.tool_key)),
            )
            for c in await template_connections(db, frame_tools=None, names=names)
        ]
    return HireCopyPreviewDTO(
        name=source.name,
        role_title=str(payload.get("role_title") or ""),
        mission=str(payload.get("mission") or ""),
        triggers=[_trigger_dto(t) for t in plan.triggers],
        trigger_token=trigger_token(plan),
        connections_optional=connection_dtos(connections),
        dropped=DroppedDTO(
            knowledge=plan.knowledge_total - plan.knowledge_kept,
            skills=plan.skills_total - plan.skills_kept,
            rules=await dropped_rules(db, source=source, payload=payload, dept=dept),
        ),
        model_config_id=str(model.id) if model is not None else None,
        model_name=(model.display_name or model.model) if model is not None else None,
    )


def _tool_switched_on(frame_tools: dict[str, Any], tool_key: str) -> bool:
    policy = frame_tools.get(tool_key)
    return isinstance(policy, dict) and policy.get("enabled") is True


@router.post(
    "/agents/{source_id}/hire-copy",
    response_model=HireCopyResponse,
    status_code=status.HTTP_201_CREATED,
)
async def hire_copy_of_agent(
    source_id: uuid.UUID,
    body: HireCopyRequest,
    db: DbSession,
    request: Request,
    actor: Annotated[HumanActor, Depends(require_agent_write())],
) -> HireCopyResponse:
    principal = actor.principal
    tenant_id = principal.tenant_id
    source, dept = await _source_and_department(request, db, actor, source_id, body.department_id)
    personal = dept.kind == DEPARTMENT_KIND_PERSONAL

    unprocessable = status.HTTP_422_UNPROCESSABLE_CONTENT
    if body.model_config_id is not None:
        reason = await unusable_model_reason(db, body.model_config_id)
        if reason is not None:
            raise HTTPException(unprocessable, reason)
    settings = trigger_settings_by_position(body.trigger_settings)
    plan = await copy_plan(db, source=source, hirer=actor.member, principal=principal)
    # The copy starts with the source's triggers, and settings name them by
    # position: a source with triggers is copied only with the token of the
    # trigger list the caller was shown (catalog or preview).
    if (plan.triggers or settings or body.trigger_token is not None) and not hmac.compare_digest(
        body.trigger_token or "", trigger_token(plan)
    ):
        raise HTTPException(status.HTTP_409_CONFLICT, {"error": "source_changed"})

    # The logins: each for a system the source uses or an event trigger of it
    # listens on (`offered_logins`), every one checked before anything is
    # written.
    spec = TemplateAgent(
        name=source.name,
        connections_optional=offered_logins(plan, await installed_integrations(db)),
    )
    chosen = [c.chosen() for c in body.optional_connections]
    try:
        if personal:
            bindings = await resolve_hire_bindings(
                db,
                member=actor.member,
                frame_tools=_frame_tools(dept),
                spec=spec,
                connection=None,
                optional=chosen,
                department_id=dept.id,
            )
        else:
            bindings = await resolve_department_bindings(
                db, department=dept, spec=spec, connection=None, optional=chosen
            )
    except HireBindingRefused as exc:
        raise HTTPException(unprocessable, {"error": exc.error}) from exc
    if personal and bindings and not body.confirm_share:
        raise HTTPException(unprocessable, {"error": "confirm_share_required"})

    report = HireReport()
    try:
        agent = await hire_copy(
            db,
            tenant_id=tenant_id,
            source=source,
            hirer=actor.member,
            department_id=dept.id,
            bindings=bindings,
            overrides=HireOverrides(
                role_title=body.role_title,
                mission=body.mission,
                model_config_id=body.model_config_id,
                avatar_color=body.avatar_color,
            ),
            trigger_settings=settings,
            # `authorize_agent_write` admitted a personal department only as
            # the caller's own; `hire_department` checks the owner again.
            owner_hire=personal,
            report=report,
            principal=principal,
            name=body.name,
        )
    except SourceNotCopyable as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, {"error": "source_not_copyable"}) from exc
    except PersonalDepartmentRefused as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, {"error": exc.error}) from exc
    except HireSettingsRefused as exc:
        raise HTTPException(unprocessable, _copy_wording(str(exc))) from exc
    except PluginError as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, _copy_wording(str(exc))) from exc

    # As every other hire is recorded (`POST /agents`, `instantiate`), naming
    # what the copy started from.
    await append_event(
        db,
        tenant_id=tenant_id,
        actor_type="operator",
        actor_id=None,
        category="admin",
        action="agent.hire_requested" if agent.status == "pending_approval" else "agent.created",
        resource={
            "agent_id": str(agent.id),
            "department_id": str(agent.department_id),
            "source": {"kind": "agent", "agent_id": str(source.id)},
            "by": principal.subject,
            **({"personal": True} if personal else {}),
        },
        principal=principal,
    )
    return HireCopyResponse(
        agent_id=str(agent.id),
        triggers_off=triggers_off_dtos(report),
        dropped=DroppedDTO(
            knowledge=report.dropped_knowledge,
            skills=report.dropped_skills,
            rules=report.dropped_rules,
        ),
    )

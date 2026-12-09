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
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from pydantic import ConfigDict, Field, StringConstraints

from oc8.agents.hire import unusable_model_reason
from oc8.agents.hire_copy import SourceNotCopyable, copy_plan, hire_copy, is_copyable, trigger_token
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
    TriggerOffDTO,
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
    #: list as the catalog showed it ...
    trigger_settings: HireTriggerSettingsList = Field(default_factory=list)
    #: ... which this pins: the catalog item's `triggerToken`. Required with
    #: any `trigger_settings`.
    trigger_token: Annotated[str, StringConstraints(max_length=128)] | None = None


class DroppedDTO(CamelModel):
    knowledge: int
    skills: int


class HireCopyResponse(CamelModel):
    agent_id: str
    triggers_off: list[TriggerOffDTO] = []
    dropped: DroppedDTO


_SOURCE_NOT_FOUND = "agent not found"


def _copy_wording(text: str) -> str:
    """A hire refusal written for template hires, said of the agent copied."""
    return text.replace("of the template", "of the agent").replace("the template", "the agent")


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
    authority = await authority_for_principal(request, db, principal)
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

    # The target, exactly as `POST /agents` refuses it.
    unknown = HTTPException(status.HTTP_400_BAD_REQUEST, "unknown department")
    dept = await live_department(db, tenant_id=tenant_id, department_id=body.department_id)
    if dept is None:
        raise unknown
    await authorize_agent_write(request, db, actor, dept.id, not_found=unknown)
    personal = dept.kind == DEPARTMENT_KIND_PERSONAL
    if personal and not (await personal_defaults(db, tenant_id=tenant_id)).enabled:
        raise HTTPException(status.HTTP_403_FORBIDDEN, {"error": "personal_departments_disabled"})

    unprocessable = status.HTTP_422_UNPROCESSABLE_CONTENT
    if body.model_config_id is not None:
        reason = await unusable_model_reason(db, body.model_config_id)
        if reason is not None:
            raise HTTPException(unprocessable, reason)
    settings = trigger_settings_by_position(body.trigger_settings)
    plan = await copy_plan(db, source=source, hirer=actor.member, principal=principal)
    # Settings name the source's triggers by position: they apply only to
    # the list the caller was shown.
    if (settings or body.trigger_token is not None) and not hmac.compare_digest(
        body.trigger_token or "", trigger_token(plan)
    ):
        raise HTTPException(status.HTTP_409_CONFLICT, {"error": "source_changed"})

    # The logins: each for a system the source uses (or an event trigger of it
    # listens on), every one checked before anything is written.
    systems = set(plan.systems)
    offered = {
        item.integration.name
        for item in await installed_integrations(db)
        if item.integration.name in systems or item.integration.tool_key in systems
    } | {str(t["source"]) for t in plan.triggers if t.get("kind") == "event" and t.get("source")}
    spec = TemplateAgent(name=source.name, connections_optional=sorted(offered))
    chosen = [c.chosen() for c in body.optional_connections]
    try:
        if personal:
            frame_tools = (dept.frame or {}).get("tools")
            bindings = await resolve_hire_bindings(
                db,
                member=actor.member,
                frame_tools=dict(frame_tools) if isinstance(frame_tools, dict) else {},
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
        dropped=DroppedDTO(knowledge=report.dropped_knowledge, skills=report.dropped_skills),
    )

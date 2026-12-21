"""The "System verbinden" window's catalogue (connect-system design).

`GET /systems` lists every system oc8 offers -- installed or not -- with the
login form it needs and, per scope, whether THIS caller may connect it there.
`POST /systems/check` tests the values of a system that need not be installed.
Both are open to everybody who may manage their own connections; the scopes are
what narrows. Nothing here writes, and a check never takes a stored login.
"""

from __future__ import annotations

import asyncio
import os
import uuid
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m
from oc8.api.deps import CurrentPrincipal, DbSession, require_permission
from oc8.api.v1.agent_tool_access import authorized_agent
from oc8.api.v1.capas import _ICON_CONTENT_TYPES, _read_plugin_icon
from oc8.api.v1.connections import check_result, credential_dtos
from oc8.api.v1.credentials import translate_field
from oc8.audit import append_event
from oc8.auth.principal import Principal
from oc8.authz.authority import authority_for_principal
from oc8.authz.permissions import CONNECTION_OWN
from oc8.authz.scope import HumanActor, scope_for_principal
from oc8.capas.discovery import discover_plugins
from oc8.capas.i18n import translations_for
from oc8.capas.manifest import CredentialTypeSpec, Manifest, ManifestError, parse_manifest
from oc8.connections.connect import (
    PreparedSystem,
    SystemTestFailed,
    bind_system_login,
    create_system_login,
    forget_if_enabled_now,
    prepare_system,
)
from oc8.connections.integrations import Integration, integration_from_manifest
from oc8.connections.systems import (
    allowed_scopes,
    connectable_system,
    connected_scope,
    shipped_plugin,
    window_connects,
)
from oc8.credentials.errors import CredentialCheckFailed
from oc8.credentials.registry import CredentialTypeI18n, CredentialTypeNotFound
from oc8.credentials.service import check_system_values
from oc8.departments.personal import owned_personal_department
from oc8.schemas.dto import CredentialCheckDTO, SystemConnectResultDTO, SystemDTO
from oc8.schemas.requests import SystemCheckRequest, SystemConnectRequest

router = APIRouter()

_OWN = [Depends(require_permission(CONNECTION_OWN))]


async def system_actor(db: AsyncSession, principal: Principal) -> HumanActor:
    """The caller as a person with a department scope, built like
    `require_agent_write`'s door (the member is minted on first sight)."""
    try:
        member, scope = await scope_for_principal(db, principal, upsert=True)
    except PermissionError as exc:
        raise HTTPException(status.HTTP_403_FORBIDDEN, str(exc)) from exc
    if member is None:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "no member record for this caller")
    return HumanActor(principal=principal, member=member, scope=scope)


async def _viewable_department(
    db: AsyncSession, actor: HumanActor, department_id: uuid.UUID
) -> m.Department:
    """A department the caller stands in or may see, or their own personal one;
    404 otherwise, so ids cannot be probed."""
    dept = await db.get(m.Department, department_id)
    if dept is None or dept.deleted_at is not None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "department not found")
    if actor.scope.may_view(department_id):
        return dept
    mine = await owned_personal_department(
        db, tenant_id=actor.principal.tenant_id, member_id=actor.member.id
    )
    if mine is not None and mine.id == department_id:
        return dept
    raise HTTPException(status.HTTP_404_NOT_FOUND, "department not found")


def _credential_type(
    manifest: Manifest, i18n: CredentialTypeI18n, integration: Integration
) -> tuple[CredentialTypeSpec, CredentialTypeI18n] | None:
    for spec in manifest.credential_types:
        if spec.name == integration.credential_type:
            return spec, i18n
    return None


async def system_entries(
    request: Request,
    db: AsyncSession,
    actor: HumanActor,
    *,
    agent: m.Agent | None,
    department: m.Department | None,
) -> list[SystemDTO]:
    """Every connectable system, for the agent's department (when `agent` is
    given), else the given department, else none: the Connections page."""
    authority = await authority_for_principal(request, db, actor.principal)
    if agent is not None and department is None and agent.department_id is not None:
        department = await db.get(m.Department, agent.department_id)
    capas = {c.name: c for c in (await db.execute(select(m.Capa))).scalars()}
    statuses = {
        row.capa_id: row.status for row in (await db.execute(select(m.CapaInstallation))).scalars()
    }

    out: list[SystemDTO] = []
    for found in discover_plugins():
        if not found.valid or found.manifest is None or found.type != "tool_pack":
            continue
        try:
            manifest = parse_manifest(found.manifest)
        except ManifestError:
            continue
        integration = integration_from_manifest(manifest)
        if integration is None:
            continue
        capa = capas.get(integration.name)
        installation_status = statuses.get(capa.id) if capa is not None else None
        via = (
            "oauth"
            if integration.kind == "oauth"
            else "window"
            if window_connects(
                integration,
                shipped=shipped_plugin(integration.name) is not None,
                installation_status=installation_status,
            )
            else "admin"
        )
        scopes: dict[str, str | None] = dict.fromkeys(("agent", "department", "org"), "not_allowed")
        if via == "window" and integration.credential_type is not None:
            scopes = {
                key: refusal
                for key, refusal in (
                    await allowed_scopes(
                        db,
                        authority=authority,
                        scope=actor.scope,
                        department=department,
                        credential_type=integration.credential_type,
                    )
                ).items()
            }
        fields: list[dict[str, Any]] = []
        spec = _credential_type(manifest, found.i18n, integration)
        if spec is not None:
            fields = [translate_field(f, spec[1]) for f in spec[0].fields]
        login_scope, login_id = await connected_scope(
            db, integration=integration, agent=agent, department=department
        )
        out.append(
            SystemDTO(
                name=integration.name,
                label=integration.label,
                summary=integration.summary,
                summary_translations=translations_for(found.i18n, integration.summary),
                category=manifest.category,
                kind=integration.kind,
                tool_key=integration.tool_key,
                credential_type=integration.credential_type,
                credential_fields=fields,
                installed=capa is not None,
                enabled=installation_status == "enabled",
                capa_id=str(capa.id) if capa is not None else None,
                connect_via=via,
                scopes=scopes,
                connected_scope=login_scope,
                connected_credential_id=str(login_id) if login_id is not None else None,
            )
        )
    return sorted(out, key=lambda s: s.label.lower())


@router.get("/systems", response_model=list[SystemDTO], dependencies=_OWN)
async def list_systems(
    request: Request,
    db: DbSession,
    principal: CurrentPrincipal,
    agent_id: Annotated[uuid.UUID | None, Query(alias="agentId")] = None,
    department_id: Annotated[uuid.UUID | None, Query(alias="departmentId")] = None,
) -> list[SystemDTO]:
    actor = await system_actor(db, principal)
    agent = await authorized_agent(request, db, actor, agent_id) if agent_id else None
    department = (
        await _viewable_department(db, actor, department_id)
        if department_id is not None and agent is None
        else None
    )
    return await system_entries(request, db, actor, agent=agent, department=department)


@router.get("/systems/{name}/icon", dependencies=_OWN)
async def system_icon(name: str) -> Response:
    """The system's manifest-declared icon, read from its folder on disk. 404
    for anything that is not a catalogue system or has no safe icon file."""
    found = next((p for p in discover_plugins() if p.valid and p.name == name), None)
    if found is None or found.manifest is None or found.type != "tool_pack":
        raise HTTPException(status.HTTP_404_NOT_FOUND, "system not found")
    try:
        manifest = parse_manifest(found.manifest)
    except ManifestError as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "system not found") from exc
    if integration_from_manifest(manifest) is None or not manifest.icon:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "system has no icon")
    media_type = _ICON_CONTENT_TYPES.get(os.path.splitext(manifest.icon)[1].lower())
    if media_type is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "icon file type not allowed")
    content = await asyncio.to_thread(_read_plugin_icon, found.path, manifest.icon)
    if content is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "icon file not found")
    # `private`: the route is gated, a shared cache must not serve it onwards.
    return Response(
        content=content, media_type=media_type, headers={"Cache-Control": "private, max-age=86400"}
    )


@router.post("/systems/check", response_model=CredentialCheckDTO, dependencies=_OWN)
async def check_system(
    body: SystemCheckRequest, db: DbSession, principal: CurrentPrincipal
) -> CredentialCheckDTO:
    """Test the values of a system the window can connect, installed or not.
    Stores and installs nothing; takes no stored login."""
    found = await connectable_system(db, body.capa)
    if found is None or found[1].credential_type is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "system not available")
    plugin, credential_type = found[0], found[1].credential_type
    try:
        label = await check_system_values(
            db,
            tenant_id=principal.tenant_id,
            credential_type=credential_type,
            field_values=body.field_values,
            owner=plugin,
        )
    except CredentialCheckFailed as exc:
        return check_result(exc)
    except CredentialTypeNotFound as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "system not available") from exc
    return check_result(None, label)


@router.post(
    "/systems/connect",
    response_model=SystemConnectResultDTO,
    status_code=status.HTTP_201_CREATED,
    dependencies=_OWN,
)
async def connect_system(
    body: SystemConnectRequest, request: Request, db: DbSession, principal: CurrentPrincipal
) -> SystemConnectResultDTO:
    """Connect a system in one transaction: install and enable it when oc8
    ships it and it is missing, set it up on its first connect, create the
    login at the chosen scope, test it on the server, share it, bind the
    agent and audit. A refusal or a failed test (422 `connection_test_failed`
    with the check) leaves nothing behind. Who may do it is decided by the
    scope alone (`allowed_scopes`), never by `plugin:manage`."""
    actor = await system_actor(db, principal)
    agent = await authorized_agent(request, db, actor, body.agent_id) if body.agent_id else None
    department: m.Department | None = None
    if agent is not None and agent.department_id is not None:
        department = await db.get(m.Department, agent.department_id)
    elif agent is None and body.department_id is not None:
        department = await _viewable_department(db, actor, body.department_id)
    unprocessable = status.HTTP_422_UNPROCESSABLE_CONTENT
    if body.scope == "department" and department is None:
        raise HTTPException(unprocessable, {"code": "department_required"})
    if body.scope == "agent" and agent is None:
        raise HTTPException(unprocessable, {"code": "agent_required"})

    prepared: PreparedSystem | None = None
    try:
        prepared = await prepare_system(
            request, db, actor, capa=body.capa, scope=body.scope, department=department
        )
        login = await create_system_login(db, actor, prepared, item=body, department=department)
        if agent is not None:
            await bind_system_login(
                request, db, actor, prepared, login, agent=agent, scope=body.scope
            )
        cred = login.credential
        await append_event(
            db,
            tenant_id=principal.tenant_id,
            actor_type="operator",
            actor_id=actor.member.id,
            category="connection",
            action="system.connected",
            resource={
                "kind": "capa",
                "capa": prepared.capa.name,
                "credential_id": str(cred.id),
                "scope": body.scope,
                "agent_id": str(agent.id) if agent is not None else None,
                "department_id": str(department.id) if department is not None else None,
                "installed_now": prepared.installed_now,
                "setup_ran": login.setup_ran,
            },
            principal=principal,
        )
        if prepared.installed_now:
            await append_event(
                db,
                tenant_id=principal.tenant_id,
                actor_type="operator",
                actor_id=actor.member.id,
                category="admin",
                action="capa.installed_on_connect",
                resource={
                    "kind": "capa",
                    "id": str(prepared.capa.id),
                    "name": prepared.capa.name,
                    "version": prepared.version.semver,
                    "granted_permissions": list(prepared.installation.granted_permissions),
                },
                principal=principal,
            )
        # Before the commit: the tenant binding is transaction-local.
        integration = prepared.integration
        assert integration.credential_type is not None
        (credential,) = await credential_dtos(
            db,
            principal.tenant_id,
            [cred],
            actor.member.id,
            {actor.member.id: actor.member.display_name},
            {integration.credential_type: integration.name},
        )
        out = SystemConnectResultDTO(
            tool_key=integration.tool_key,
            connection_id=str(login.connection_id) if login.connection_id else None,
            credential=credential,
            check=check_result(None, login.label),
            installed_now=prepared.installed_now,
            scope=body.scope,
        )
        await db.commit()
    except SystemTestFailed as exc:
        await forget_if_enabled_now(principal.tenant_id, prepared)
        raise HTTPException(
            unprocessable,
            {"code": "connection_test_failed", "check": exc.check.model_dump(by_alias=True)},
        ) from exc
    except BaseException:
        await forget_if_enabled_now(principal.tenant_id, prepared)
        raise
    return out

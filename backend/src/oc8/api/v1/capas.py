"""Unified plugin registry endpoints (§13)."""

from __future__ import annotations

import asyncio
import os
import uuid
from dataclasses import dataclass
from functools import partial
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from fastapi.responses import Response
from pydantic import BaseModel, Field, StringConstraints, ValidationError
from sqlalchemy import not_, select
from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m
from oc8.agent import mcp_pool
from oc8.agents.hire import unusable_model_reason
from oc8.api.deps import CurrentPrincipal, DbSession, require_permission, require_scope, unguarded
from oc8.api.v1._serializers import department_to_dto, oauth_connection_to_dto
from oc8.api.v1._template_preview import (
    HireConnection,
    HireTriggerSettingsList,
    TemplateAgentPreviewDTO,
    TemplateConnectionDTO,
    TriggerOffDTO,
    connection_dtos,
    template_preview_dto,
    trigger_settings_by_position,
    triggers_off_dtos,
)
from oc8.audit import append_event
from oc8.auth import Principal
from oc8.authz.permissions import MANAGE, PLUGIN, VIEW, perm
from oc8.authz.scope import HumanActor, scope_for_principal
from oc8.capas.discovery import discover_plugins, find_plugin
from oc8.capas.i18n import option_label_translations, translations_for
from oc8.capas.lifecycle import (
    ConsentError,
    NotDeferredError,
    NotEnabledError,
    QuarantinedError,
    consent_required,
    deferred_permissions,
    disable_plugin,
    enable_plugin,
    forget_plugin_runtime,
    grant_deferred_permission,
)
from oc8.capas.loader import TRUSTED, LoaderError, import_entry_point
from oc8.capas.manifest import (
    DEFERRABLE_PERMISSIONS,
    Manifest,
    ManifestError,
    PluginSetupSpec,
    SetupFieldSpec,
    SetupOAuthProvision,
    TemplateAgent,
    ToolPackConnection,
    parse_manifest,
    server_address_problem,
)
from oc8.capas.materialise import PYTHON_PATH, merged_python_path
from oc8.capas.service import (
    HireOverrides,
    HireReport,
    HireSettingsRefused,
    MissingDependencyError,
    PluginError,
    SetupValidationError,
    blank_hidden_setup_values,
    install_plugin,
    install_with_dependencies,
    instantiate_agent,
    instantiate_department,
    template_scope,
    validate_setup_values,
)
from oc8.connections.connect import (
    PreparedSystem,
    check_connect_allowed,
    create_system_login,
    hire_connects,
    prepare_system,
    refuse_duplicate_systems,
)
from oc8.connections.credential_env import credential_env_targets
from oc8.connections.tool_connection import not_retired, without_reserved
from oc8.copilot.privacy import others_oscar_task
from oc8.credentials.enablement import (
    choose_for_department,
    enable_for_department,
    grant_to_agent,
)
from oc8.credentials.registry import get_credential_type
from oc8.credentials.service import (
    CredentialFieldNotSet,
    CredentialNotFound,
    IncompleteCredential,
    get_credential,
    keep_origins,
    missing_required,
    resolve_credential_field,
)
from oc8.data_rights.areas import CUSTOM_CAPA_KEY
from oc8.data_rights.lost_names import after_rename, claim_set_up, system_named
from oc8.data_rights.results import tasks_hidden
from oc8.data_rights.systems import (
    claim_capa_names,
    known_targets,
    withdraw_if_new_target,
)
from oc8.departments.personal import PersonalDepartmentRefused
from oc8.departments.personal_hire import (
    HireBinding,
    HireBindingRefused,
    resolve_department_bindings,
    template_connections,
)
from oc8.departments.repo import live_department
from oc8.knowledge.access_report import carries_access
from oc8.knowledge.connectors.base import ConnectorError
from oc8.knowledge.sources import SourceRejected, validate_source_config
from oc8.models.core import DEPARTMENT_KIND_PERSONAL
from oc8.oauth.errors import OAuthError
from oc8.oauth.provisioning import provision_oauth_connection, provisioned_fields
from oc8.schemas.base import CamelModel
from oc8.schemas.dto import DepartmentDTO, OAuthConnectionDTO
from oc8.schemas.paging import Page
from oc8.schemas.requests import SystemConnectItem
from oc8.secrets.keyprovider import SecretStoreUnavailable
from oc8.secrets.service import store_secret
from oc8.world.sources import login_edited

router = APIRouter()


class InstallRequest(CamelModel):
    manifest: dict[str, Any]
    author: str = ""
    origin: str = "local"
    trust_level: str | None = None
    #: As on `CreateMcpConnectionRequest`.
    confirmed_names: list[str] = []


class InstantiateRequest(CamelModel):
    department_id: uuid.UUID
    name: str | None = None
    #: What the hire wizard changed on top of the template; None keeps the
    #: template's. None of them grants anything.
    role_title: Annotated[str, StringConstraints(strip_whitespace=True, max_length=200)] | None = (
        None
    )
    mission: Annotated[str, StringConstraints(max_length=20000)] | None = None
    model_config_id: uuid.UUID | None = None
    avatar_color: Annotated[str, StringConstraints(max_length=64)] | None = None
    #: For a template that connects to capas: the organisation login (one
    #: enabled for the department) for one of its `connections_any`, and for
    #: any further capa it offers. The agent's tools are fixed to them.
    connection: HireConnection | None = None
    optional_connections: list[HireConnection] = Field(default_factory=list, max_length=20)
    #: What the person hiring filled in for the template's event triggers; a
    #: trigger not named keeps the template's settings.
    trigger_settings: HireTriggerSettingsList = Field(default_factory=list)
    #: Systems to connect as part of the hire ("System verbinden"): each login
    #: is created and tested here, then bound like a named `connection` (the
    #: entry for its capa without a login, or a new one). A failed test hires
    #: nobody.
    connect: list[SystemConnectItem] = Field(default_factory=list, max_length=20)


class AgentTemplateDTO(CamelModel):
    """An enabled department agent template, as the hire wizard offers it."""

    capa_id: str
    name: str
    label: str
    summary: str
    agent: TemplateAgentPreviewDTO
    #: The capas it connects to: the person hiring chooses a login for one of
    #: `connections_any` (for several with `connections_several`) and may add
    #: one for each of `connections_optional`. Empty for a template that
    #: connects to nothing.
    connections_any: list[TemplateConnectionDTO] = []
    connections_several: bool = False
    connections_optional: list[TemplateConnectionDTO] = []


class InstantiateResponse(CamelModel):
    agent_id: str
    #: The template triggers created switched off for their settings.
    triggers_off: list[TriggerOffDTO] = []


class InstantiateDepartmentRequest(CamelModel):
    name: str


class CapaExportItem(BaseModel):
    kind: Literal["department", "agent", "skill", "tool_pack"]
    id: uuid.UUID
    name: str
    version: str = "1.0.0"
    summary: str = ""


class CapaExportRequest(BaseModel):
    items: list[CapaExportItem]
    dry_run: bool = False


class CapaExportPreviewItem(BaseModel):
    folder_name: str
    manifest_toml: str
    warnings: list[str]
    #: Sibling files the export produced alongside plugin.toml (e.g. a
    #: skill's `skills/<name>.toml` body) -- relative path -> content. Empty
    #: for agent/department exports, which have no sibling files of their own.
    extra_files: dict[str, str] = {}


class CapaExportPreviewResponse(BaseModel):
    items: list[CapaExportPreviewItem]
    errors: list[str]


class PluginVersionDTO(CamelModel):
    id: str
    plugin_id: str
    name: str
    type: str
    semver: str
    trust_level: str


class PluginDTO(CamelModel):
    id: str
    name: str
    type: str
    trust_level: str
    current_version_id: str | None = None


class DiscoveredPluginDTO(CamelModel):
    """A plugin folder found on disk, annotated with the calling tenant's
    installed state. Discovery is installation-wide; installation is per tenant."""

    plugin_id: str
    name: str
    # Human-readable display name (Manifest.label, e.g. "GitHub" instead of
    # "github_mcp") -- null when the manifest sets none, so the UI can fall
    # back to `name` itself rather than showing an empty string.
    label: str | None = None
    version: str
    type: str
    trust: str
    summary: str
    valid: bool
    error: str | None = None
    #: Every translation of `summary` this capa ships, keyed by locale
    #: (design: capa-i18n). Missing a locale means the browser falls back to
    #: `summary` itself.
    summary_translations: dict[str, str] = {}
    installed: bool = False
    installed_version: str | None = None
    database_id: str | None = None
    installation_status: str | None = None
    #: Why `installation_status == "disabled"`, in words -- null otherwise.
    #: "plugin update pending consent" (install_from_disk's own two-step
    #: consent flow) is a normal, expected, temporary state right after an
    #: Update click, unlike a deliberate operator disable or a quarantine --
    #: the UI reads this to NOT treat that one reason as archived.
    disabled_reason: str | None = None
    #: Who installed or enabled it while connecting a system ("Installiert von
    #: {name} beim Verbinden"), by display name -- null for a usual install.
    installed_on_connect_by: str | None = None
    permissions: list[str] = []
    #: The subset of `permissions` enabling does not grant: each waits for its
    #: own consent (`POST /capas/{id}/grant`), so an Enable must leave it out.
    deferred_permissions: list[str] = []
    capabilities: list[str] = []
    surfaces: list[str] = []
    setup: dict[str, Any] | None = None
    # A capa-contributed row for a PERSONAL setting (Manifest.personal_settings)
    # -- distinct from `setup` above, which is the admin's one-time config form.
    # Null for every capa that declares none, which is most of them.
    personal_settings: dict[str, Any] | None = None
    source_format: str = "oc8"
    warnings: list[str] = []


def _resolve_personal_settings_translations(
    personal_settings: dict[str, Any] | None, i18n: dict[str, dict[str, str]]
) -> dict[str, Any] | None:
    """Attach every locale's translation of `personal_settings.label` under a
    `translations` key, alongside the raw manifest dict `personal_settings`
    already is. `None` in, `None` out -- most capas declare no personal
    setting at all."""
    if personal_settings is None:
        return None
    label = personal_settings.get("label")
    if not isinstance(label, str) or not label:
        return personal_settings
    translations = translations_for(i18n, label)
    if not translations:
        return personal_settings
    return {**personal_settings, "translations": {"label": translations}}


def _resolve_setup_translations(
    setup: dict[str, Any] | None, i18n: dict[str, dict[str, str]]
) -> dict[str, Any] | None:
    """Attach every locale's translation of `setup`'s own translatable text
    (`title`, `description`, `submit_label`, each field's `label`, `help` and
    `option_labels`) under a `translations` key, alongside the raw manifest dict `setup`
    already is -- the setup form is rendered from this dict directly, never
    parsed through `PluginSetupSpec` here, so translations ride the same
    untyped shape rather than a second, structured representation."""
    if setup is None or not i18n:
        return setup
    top_level: dict[str, dict[str, str]] = {}
    for key in ("title", "description", "submit_label"):
        value = setup.get(key)
        if isinstance(value, str) and value:
            resolved = translations_for(i18n, value)
            if resolved:
                top_level[key] = resolved
    fields_by_key: dict[str, dict[str, dict[str, Any]]] = {}
    for f in setup.get("fields", []):
        if not isinstance(f, dict):
            continue
        field_key = f.get("key")
        if not isinstance(field_key, str) or not field_key:
            continue
        for prop in ("label", "help"):
            value = f.get(prop)
            if isinstance(value, str) and value:
                resolved = translations_for(i18n, value)
                if resolved:
                    fields_by_key.setdefault(field_key, {})[prop] = resolved
        options = option_label_translations(f.get("option_labels") or {}, i18n)
        if options:
            fields_by_key.setdefault(field_key, {})["option_labels"] = options
    if not top_level and not fields_by_key:
        return setup
    translations: dict[str, Any] = dict(top_level)
    if fields_by_key:
        translations["fields"] = fields_by_key
    return {**setup, "translations": translations}


class InstallFromDiskRequest(CamelModel):
    plugin_id: str
    #: Make it available in the same step (connections design: "installing
    #: makes it available"). An update that asks for more permissions than
    #: were granted still needs the explicit enable/consent step.
    enable: bool = True
    #: As on `CreateMcpConnectionRequest`.
    confirmed_names: list[str] = []


class EnableRequest(CamelModel):
    granted_permissions: list[str] = []
    #: As on `CreateMcpConnectionRequest`.
    confirmed_names: list[str] = []


class GrantRequest(CamelModel):
    permission: str


class DisableRequest(CamelModel):
    reason: str | None = None


class InstallationDTO(CamelModel):
    plugin_id: str
    status: str
    granted_permissions: list[str]
    failure_count: int


class PluginSetupRequest(CamelModel):
    values: dict[str, str]
    #: As on `CreateMcpConnectionRequest`.
    confirmed_names: list[str] = []


class PluginSetupResult(CamelModel):
    # None when the plugin's setup has no `mcp` block -- nothing was
    # materialised to point at, because there was nothing to materialise.
    connection_id: str | None = None
    # The login the setup chose, when the tool's bridge takes a login: the
    # row holds none of its values, so testing the row needs it named.
    credential_id: str | None = None
    # The app login a setup with `oauth_provision` made or updated. A login
    # that signs in with a certificate oc8 just generated is `needs_reauth`
    # and carries the PUBLIC certificate to register; submitting the form
    # again proves it. Never any secret or private key.
    app_login: OAuthConnectionDTO | None = None


_PLUGIN_SURFACES: dict[str, list[str]] = {
    "connector": ["knowledge"],
    "model_adapter": ["models"],
    "runtime_adapter": ["agents"],
    "skill": ["skills"],
    "flow_template": ["flows"],
    "tool_pack": ["integrations"],
    "agent_template": ["agents"],
    "department_template": ["departments"],
    # An approval channel changes where a HUMAN is asked, so it belongs on the
    # approvals surface -- not with integrations, which is where an operator
    # looks for systems an AGENT reaches.
    "approval_channel": ["approvals"],
    "core_extension": ["automation"],
}


class InternalTaskDTO(CamelModel):
    id: str
    title: str
    status: str
    content_hidden: bool = False


@router.post(
    "/capas",
    response_model=PluginVersionDTO,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(require_permission(perm(PLUGIN, MANAGE)))],
)
async def install(
    body: InstallRequest, db: DbSession, principal: CurrentPrincipal
) -> PluginVersionDTO:
    name = str(body.manifest.get("name", ""))
    shipped = find_plugin(name) is not None
    origin = body.origin
    if not shipped and origin != "custom":
        # Nothing vouches for a posted manifest that is not on disk, whatever
        # the caller says. One installed so before keeps the origin it has.
        known = select(m.Capa.origin).where(
            m.Capa.tenant_id == principal.tenant_id, m.Capa.name == name
        )
        origin = await db.scalar(known) or "custom"
    try:
        version = await install_plugin(
            db,
            tenant_id=principal.tenant_id,
            manifest_data=body.manifest,
            author=body.author,
            origin=origin,
            # What a shipped capa is trusted with is its manifest's to say.
            trust_level=None if shipped else body.trust_level,
            principal=principal,
            confirmed=body.confirmed_names,
        )
    except ManifestError as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, exc.reason()) from exc
    except PluginError as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(exc)) from exc
    plugin = await db.get(m.Capa, version.capa_id)
    assert plugin is not None
    return PluginVersionDTO(
        id=str(version.id),
        plugin_id=str(version.capa_id),
        name=plugin.name,
        type=plugin.type,
        semver=version.semver,
        trust_level=plugin.trust_level,
    )


@router.get(
    "/capas",
    response_model=list[PluginDTO],
    dependencies=[Depends(require_permission(perm(PLUGIN, VIEW)))],
)
async def list_plugins(db: DbSession, principal: CurrentPrincipal) -> list[PluginDTO]:
    rows = (await db.execute(select(m.Capa))).scalars().all()
    return [
        PluginDTO(
            id=str(p.id),
            name=p.name,
            type=p.type,
            trust_level=p.trust_level,
            current_version_id=str(p.current_version_id) if p.current_version_id else None,
        )
        for p in rows
    ]


# NOTE: the two /capas/available and /capas/install-from-disk routes must be
# declared BEFORE /capas/{capa_id}, or the path-parameter route matches first.
@router.get(
    "/capas/agent-templates",
    response_model=list[AgentTemplateDTO],
    dependencies=[Depends(require_permission(perm(PLUGIN, MANAGE)))],
)
async def list_agent_templates(
    db: DbSession, principal: CurrentPrincipal
) -> list[AgentTemplateDTO]:
    """The department agent templates enabled in this tenant, each with what
    it fills the hire wizard with -- the enabled version, like the hire
    (`POST /capas/{id}/instantiate`) uses. Personal templates are the
    member's own list (`GET /personal-department/templates`)."""
    rows = (
        await db.execute(
            select(m.Capa, m.CapaVersion)
            .join(
                m.CapaInstallation,
                (m.CapaInstallation.capa_id == m.Capa.id)
                & (m.CapaInstallation.tenant_id == m.Capa.tenant_id),
            )
            .join(m.CapaVersion, m.CapaVersion.id == m.Capa.current_version_id)
            .where(
                m.Capa.tenant_id == principal.tenant_id,
                m.CapaInstallation.status == "enabled",
            )
            .order_by(m.Capa.name)
        )
    ).all()
    out: list[AgentTemplateDTO] = []
    for capa, version in rows:
        mf = version.manifest or {}
        if mf.get("type") != "agent_template" or template_scope(mf) != "department":
            continue
        spec = mf.get("agent_template") or {}
        out.append(
            AgentTemplateDTO(
                capa_id=str(capa.id),
                name=capa.name,
                label=str(mf.get("label") or spec.get("name") or capa.name),
                summary=str(mf.get("summary", "")),
                agent=await template_preview_dto(db, version),
                # No frame to hold them to yet: the department is chosen at hire.
                connections_any=connection_dtos(
                    await template_connections(
                        db, frame_tools=None, names=list(spec.get("connections_any") or [])
                    )
                ),
                connections_several=bool(spec.get("connections_several")),
                connections_optional=connection_dtos(
                    await template_connections(
                        db, frame_tools=None, names=list(spec.get("connections_optional") or [])
                    )
                ),
            )
        )
    return out


@router.get(
    "/capas/available",
    response_model=Page[DiscoveredPluginDTO],
    dependencies=[Depends(require_permission(perm(PLUGIN, VIEW)))],
)
async def list_available(
    db: DbSession,
    principal: CurrentPrincipal,
    search: str | None = None,
    # `type` matches the wire field name; DiscoveredPluginDTO.type is the domain field.
    type: str | None = None,
    group_by: str | None = None,
    # `limit=0` is refused like on every sibling list route. The ceiling is
    # higher than theirs: the Capas page filters and counts the WHOLE catalog
    # in the browser (types, trust, tabs), the source is a bounded disk scan,
    # and a 200 cap hid a third of a 300-capa catalog with nothing saying so.
    limit: Annotated[int, Query(ge=1, le=1000)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> Page[DiscoveredPluginDTO]:
    """Plugin folders found on disk, each annotated with whether THIS tenant has
    installed it, plus any `origin="custom"` capa (the custom-MCP wizard) that
    has no disk folder at all -- those are synthesized straight from their
    installed `CapaVersion.manifest` in a second pass below. The Plugin query
    is tenant-scoped by RLS, exactly as in list_plugins -- another tenant's
    install must never show up as installed here.

    Unlike every other list-query endpoint in the Design System Consistency
    plan, this one cannot use `apply_search`/`apply_group_order`/`paginate`
    (backend/src/oc8/api/v1/_listquery.py) -- those operate on a SQLAlchemy
    `Select`, but `out` below comes from `discover_plugins()`, a disk scan,
    not a query. So search/group/pagination are applied to the already-built
    Python list instead, with the same semantics (case-insensitive substring
    search, group-then-default sort, slice for pagination) so the wire
    contract still matches every other endpoint: `Page[T]` with
    `{items, totalCount}`.
    """
    installed = {p.name: p for p in (await db.execute(select(m.Capa))).scalars().all()}
    # Who installed a capa while connecting a system, by display name.
    connected_by = {
        capa_id: name
        for capa_id, name in (
            await db.execute(
                select(m.CapaInstallation.capa_id, m.OrgMember.display_name).join(
                    m.OrgMember, m.OrgMember.id == m.CapaInstallation.installed_on_connect_by
                )
            )
        ).all()
    }
    discovered = list(discover_plugins())
    out: list[DiscoveredPluginDTO] = []
    for d in discovered:
        row = installed.get(d.plugin_id)
        installation = (
            (
                await db.execute(
                    select(m.CapaInstallation).where(m.CapaInstallation.capa_id == row.id)
                )
            ).scalar_one_or_none()
            if row is not None
            else None
        )
        version: str | None = None
        if row is not None and row.current_version_id is not None:
            pv = await db.get(m.CapaVersion, row.current_version_id)
            version = pv.semver if pv is not None else None
        out.append(
            DiscoveredPluginDTO(
                plugin_id=d.plugin_id,
                name=d.name,
                label=(d.manifest or {}).get("label"),
                version=d.version,
                type=d.type,
                trust=d.trust,
                summary=d.summary,
                summary_translations=translations_for(d.i18n, d.summary),
                valid=d.valid,
                error=d.error,
                installed=row is not None,
                installed_version=version,
                database_id=str(row.id) if row is not None else None,
                installation_status=installation.status if installation is not None else None,
                disabled_reason=installation.disabled_reason if installation is not None else None,
                installed_on_connect_by=connected_by.get(row.id) if row is not None else None,
                permissions=list((d.manifest or {}).get("permissions", [])),
                deferred_permissions=sorted(
                    set((d.manifest or {}).get("deferred_permissions") or [])
                    & DEFERRABLE_PERMISSIONS
                ),
                capabilities=list((d.manifest or {}).get("capabilities", [])),
                surfaces=_PLUGIN_SURFACES.get(d.type, []),
                setup=_resolve_setup_translations((d.manifest or {}).get("setup"), d.i18n),
                personal_settings=_resolve_personal_settings_translations(
                    (d.manifest or {}).get("personal_settings"), d.i18n
                ),
                source_format=str((d.manifest or {}).get("source_format", "oc8")),
                warnings=list(d.warnings),
            )
        )
    # A capa installed via the custom-MCP wizard (origin="custom") has no disk
    # folder at all -- `discover_plugins()` never finds it, so without this it
    # would install and enable successfully yet never appear in this listing.
    # Its `CapaVersion.manifest` is the only source of truth for the fields a
    # disk-discovered `DiscoveredPlugin` would otherwise supply.
    disk_plugin_ids = {d.plugin_id for d in discovered}
    for row in installed.values():
        # Scoped to origin="custom" specifically (not just "absent from
        # disk"): a local/store capa whose folder was later removed or
        # renamed should not resurface here as if it were still installed.
        if row.origin != "custom" or row.name in disk_plugin_ids or row.current_version_id is None:
            continue
        pv = await db.get(m.CapaVersion, row.current_version_id)
        if pv is None:
            continue
        installation = (
            await db.execute(select(m.CapaInstallation).where(m.CapaInstallation.capa_id == row.id))
        ).scalar_one_or_none()
        manifest = pv.manifest or {}
        out.append(
            DiscoveredPluginDTO(
                plugin_id=row.name,
                name=row.name,
                label=manifest.get("label"),
                version=pv.semver,
                type=row.type,
                trust=row.trust_level,
                summary=str(manifest.get("summary", "")),
                valid=True,
                installed=True,
                installed_version=pv.semver,
                database_id=str(row.id),
                installation_status=installation.status if installation is not None else None,
                disabled_reason=(
                    installation.disabled_reason if installation is not None else None
                ),
                installed_on_connect_by=connected_by.get(row.id),
                permissions=list(pv.permissions),
                deferred_permissions=sorted(deferred_permissions(pv)),
                capabilities=list(pv.capabilities),
                surfaces=_PLUGIN_SURFACES.get(row.type, []),
                setup=_resolve_setup_translations(manifest.get("setup"), {}),
                personal_settings=_resolve_personal_settings_translations(
                    manifest.get("personal_settings"), {}
                ),
                source_format=str(manifest.get("source_format", "oc8")),
            )
        )
    if search:
        needle = search.lower()
        out = [d for d in out if needle in d.name.lower() or needle in (d.summary or "").lower()]
    if type:
        out = [d for d in out if d.type == type]
    if group_by == "type":
        out = sorted(out, key=lambda d: (d.type, d.name))
    elif group_by is not None:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, f"{group_by!r} is not a groupable field")
    else:
        out = sorted(out, key=lambda d: d.name)
    total = len(out)
    page = out[offset : offset + limit]
    return Page(items=page, total_count=total)


@router.post(
    "/capas/{capa_id}/setup",
    response_model=PluginSetupResult,
    dependencies=[Depends(require_permission(perm(PLUGIN, MANAGE)))],
)
async def configure_plugin(
    capa_id: uuid.UUID,
    body: PluginSetupRequest,
    db: DbSession,
    principal: CurrentPrincipal,
) -> PluginSetupResult:
    """Apply a plugin-declared setup form without vendor logic in core.

    The browser submits field values. This generic interpreter validates them
    against the installed manifest, encrypts password fields, and maps the
    remaining values into the plugin's materialised MCP connection.
    """
    # The capa row is locked before its manifest is read: the setup of a
    # further department seeds its row from that manifest, and an edit of the
    # connection's tools (PATCH /mcp/connections/{id}/http-tools) rewrites it
    # under the same lock. Both take the capa first, then its rows.
    plugin = await _lock_capa(db, principal.tenant_id, capa_id)
    if plugin is None or plugin.current_version_id is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "plugin not found")
    installation = (
        await db.execute(select(m.CapaInstallation).where(m.CapaInstallation.capa_id == plugin.id))
    ).scalar_one_or_none()
    version = await db.get(m.CapaVersion, plugin.current_version_id)
    assert version is not None
    if installation is not None and installation.status != "installed":
        if installation.status != "enabled":
            raise HTTPException(status.HTTP_409_CONFLICT, "plugin must be enabled before setup")
        return await apply_plugin_setup(plugin, version, installation, body, db, principal)
    # Installed before "installing makes it available" and never enabled:
    # setting it up (plugin:manage, like enable) makes it available now. Any
    # failure below rolls the transaction back -- the enable included -- so
    # its in-process registration is dropped too (fail closed).
    installation = await enable_plugin(
        db,
        tenant_id=principal.tenant_id,
        capa_id=plugin.id,
        granted_permissions=consent_required(version),
        principal=principal,
        confirmed=body.confirmed_names,
    )
    try:
        return await apply_plugin_setup(plugin, version, installation, body, db, principal)
    except BaseException:
        await forget_plugin_runtime(principal.tenant_id, plugin.id)
        raise


async def _lock_capa(db: AsyncSession, tenant_id: uuid.UUID, capa_id: uuid.UUID) -> m.Capa | None:
    """The capa row, locked for this transaction and read afresh: the one mutex
    for a plugin's manifest and all of its connection rows (always taken before
    any of those rows)."""
    return (
        await db.execute(
            select(m.Capa)
            .where(m.Capa.tenant_id == tenant_id, m.Capa.id == capa_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()


async def apply_plugin_setup(
    plugin: m.Capa,
    version: m.CapaVersion,
    installation: m.CapaInstallation,
    body: PluginSetupRequest,
    db: AsyncSession,
    principal: Principal,
    *,
    commit: bool = True,
    share_login: bool = True,
) -> PluginSetupResult:
    """Validate and apply the setup form of an enabled plugin (configure_plugin).

    Runs with the capa row locked (`configure_plugin` takes the lock before it
    reads the version), so the manifest a new department's row is seeded from
    cannot be replaced by a concurrent tools edit halfway through.

    `commit=False`: only flush, the caller owns the transaction (a connect
    that may still roll back). `share_login=False`: the chosen login is not
    enabled for the form's department (or for all); the caller shares it at
    the scope it chose (`POST /systems/connect`).
    """
    manifest = parse_manifest(version.manifest)
    setup = manifest.setup
    if setup is None:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "plugin has no setup contract")
    if (problem := server_address_problem(manifest)) is not None:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, problem)

    fields = {field.key: field for field in setup.fields}
    try:
        validate_setup_values(setup, fields, body.values)
    except SetupValidationError as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc)) from exc

    values = {key: body.values.get(key, field.default).strip() for key, field in fields.items()}
    values = blank_hidden_setup_values(setup, values)
    # A tool whose bridge takes a login only CHOOSES one here: the login is
    # checked for completeness before anything is written, and none of its
    # values is copied onto the tool's row or into a secret of the plugin.
    chosen = await _chosen_login(db, principal, manifest, setup, values)
    # A later failure anywhere in this request -- the 409 below, an unresolved
    # env mapping, a setup_validate rejection -- rolls this whole transaction
    # back (tenant_session's except/rollback in db/session.py), so storing a
    # secret before its connection or hook is confirmed leaves nothing behind.
    secret_refs: dict[str, str] = {}
    # A password field a declared `oauth_provision` block consumes is stored by
    # the provisioner, under the OAuth connection's own `oauth/{id}/refresh` ref
    # -- which is the copy `_mint_client_credentials` actually reads. Writing a
    # second copy here under `plugin:{name}:{key}` gave a long-lived client
    # secret two homes, one of them with no reader at all.
    provisioned = (
        provisioned_fields(setup.oauth_provision.provider)
        if setup.oauth_provision is not None
        else frozenset()
    )
    # Every NON-secret field a kind="credential" setup field drags along from
    # its credential_type (teams_bot's app_id/tenant_id, whatsapp_api's
    # phone_number_id). They live only in `values`, never in the setup form's
    # own `fields` map, so `_configure_without_connection` -- which persists
    # by walking `fields` -- had no way to know they existed and dropped them,
    # leaving channels/registry.py with a config the plugin's build() rejects.
    credential_plain_keys: set[str] = set()
    for field in setup.fields:
        if field.kind not in ("password", "credential") or not values[field.key]:
            continue
        if chosen is not None and field.key == chosen.field_key:
            continue
        secret_ref = field.secret_ref or f"plugin:{manifest.name}:{field.key}"
        # Which raw key `provisioned_fields()` would name -- for kind="credential"
        # this is corrected below to the credential's OWN secret field key
        # (e.g. "client_secret"), not this setup field's wrapping key (e.g.
        # "app"), which differ once several fields are bundled behind one
        # credential (google_workspace/microsoft365).
        provisioned_key = field.key
        secret_unset = False
        if field.kind == "credential":
            try:
                credential_id = uuid.UUID(values[field.key])
            except ValueError as exc:
                raise HTTPException(
                    status.HTTP_422_UNPROCESSABLE_CONTENT,
                    f"setup field {field.key!r}: not a valid credential id",
                ) from exc
            cred_type = await get_credential_type(
                db, tenant_id=principal.tenant_id, name=field.credential_type
            )
            secret_fields = [f for f in cred_type.fields if f.kind == "password"]
            if len(secret_fields) != 1:
                raise HTTPException(
                    status.HTTP_500_INTERNAL_SERVER_ERROR,
                    f"credential_type {field.credential_type!r} has "
                    f"{len(secret_fields)} secret fields; a setup field of "
                    "kind='credential' requires exactly one",
                )
            try:
                resolved_value = await resolve_credential_field(
                    db,
                    tenant_id=principal.tenant_id,
                    credential_id=credential_id,
                    field_key=secret_fields[0].key,
                    owner="organisation",
                )
            except CredentialNotFound as exc:
                raise HTTPException(
                    status.HTTP_422_UNPROCESSABLE_CONTENT,
                    f"setup field {field.key!r}: no such credential",
                ) from exc
            except CredentialFieldNotSet as exc:
                if secret_fields[0].required:
                    raise HTTPException(
                        status.HTTP_422_UNPROCESSABLE_CONTENT,
                        f"setup field {field.key!r}: credential {exc.credential_name!r} has no "
                        f"value set for {exc.field_key!r}",
                    ) from exc
                # An optional secret left empty (an app that signs in with a
                # certificate has no client secret): its plain fields still
                # ride along below, and nothing is stored for the secret.
                resolved_value = ""
                secret_unset = True
            # Every field the credential_type declares rides along
            # automatically -- written into `values` under the credential
            # type's OWN field key, exactly as if each had been its own
            # plain setup field. This is what lets "the login" be one
            # reusable credential instead of a secret half in the credential
            # store and a plain half left sitting in the setup form -- and,
            # for the secret field itself, what lets a consumer reading
            # `values` synchronously later in THIS SAME request
            # (`oauth_provision`'s provider-specific minting call, e.g.
            # `_provision_microsoft` reading `values["client_secret"]`
            # verbatim) see the real resolved secret rather than the
            # credential id this field was submitted as. Every OTHER (async,
            # bridge-launch-time) consumer reads `secret_refs`/the stored ref
            # instead, so writing the plaintext here is safe.
            try:
                cred_row = await get_credential(
                    db,
                    tenant_id=principal.tenant_id,
                    credential_id=credential_id,
                    owner="organisation",
                )
            except CredentialNotFound as exc:
                raise HTTPException(
                    status.HTTP_422_UNPROCESSABLE_CONTENT,
                    f"setup field {field.key!r}: no such credential",
                ) from exc
            # A credential saved before its address was cut to the origin.
            stored = keep_origins(cred_type, cred_row.field_values or {})
            for other in cred_type.fields:
                values[other.key] = (
                    resolved_value
                    if other.key == secret_fields[0].key
                    else str(stored.get(other.key, ""))
                )
            credential_plain_keys.update(
                other.key for other in cred_type.fields if other.kind != "password"
            )
            provisioned_key = secret_fields[0].key
        else:
            resolved_value = values[field.key]
        if secret_unset:
            continue
        if provisioned_key in provisioned:
            # The OAuth provisioner stores its own copy under the OAuth
            # connection's own ref (see provisioned_fields' docstring) -- a
            # second copy here nothing reads is only blast radius.
            continue
        try:
            await store_secret(
                db,
                tenant_id=principal.tenant_id,
                name=secret_ref,
                value=resolved_value,
                kind="plugin_credential",
            )
        except SecretStoreUnavailable as exc:
            raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, str(exc)) from exc
        secret_refs[field.key] = secret_ref

    if setup.mcp is None:
        return await _configure_without_connection(
            db,
            manifest=manifest,
            setup=setup,
            installation=installation,
            fields=fields,
            values=values,
            credential_plain_keys=frozenset(credential_plain_keys),
            commit=commit,
        )

    connections = (
        (
            await db.execute(
                select(m.McpConnection)
                .where(m.McpConnection.credential_id.is_(None), not_retired())
                .order_by(m.McpConnection.created_at, m.McpConnection.id)
            )
        )
        .scalars()
        .all()
    )
    # A row pinned to one login (an older `/mcp/logins` row) is never the
    # tool's row, even though it carries the plugin's stamp.
    candidates = [
        item
        for item in connections
        if (item.config or {}).get("_plugin_name") == manifest.name
        and (item.config or {}).get("_connection_key") == setup.mcp.connection_key
    ]
    if not candidates:
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            "plugin connection was not materialised; enable the current plugin version again",
        )
    # A row renamed since gets the manifest's name back below, unless that
    # belongs to another system by now.
    names = {item.id: item.name for item in candidates}
    await claim_capa_names(
        db,
        tenant_id=principal.tenant_id,
        capa=manifest.name,
        manifest=version.manifest,
        principal=principal,
        confirmed=body.confirmed_names,
    )
    locked_rows = await db.scalars(
        select(m.McpConnection)
        .where(m.McpConnection.id.in_(names))
        .order_by(m.McpConnection.id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if {item.id: item.name for item in locked_rows} != names:
        raise HTTPException(
            status.HTTP_409_CONFLICT, "this connection changed meanwhile; load it again"
        )

    known = await known_targets(db, candidates[0], setup.mcp.name)
    env = dict(setup.mcp.env)
    for env_name, field_key in setup.mcp.env_fields.items():
        if chosen is not None and field_key not in fields:
            # One of the chosen login's own fields: read from the login when
            # the bridge starts, never copied here.
            continue
        if field_key not in values:
            raise HTTPException(
                status.HTTP_422_UNPROCESSABLE_CONTENT,
                f"environment mapping references unknown field {field_key!r}",
            )
        if values[field_key]:
            env[env_name] = values[field_key]
        else:
            env.pop(env_name, None)
    secret_env: dict[str, str] = {}
    for env_name, field_key in setup.mcp.secret_env_fields.items():
        # "credential" is accepted here for the same reason the secret_refs
        # loop above already treats it like "password": a kind="credential"
        # field resolves to a secret (the referenced credential_type's own
        # single password field) and gets stored under secret_refs[field.key]
        # exactly the same way -- this is what lets an MCP-connected capa's
        # password field migrate onto the shared credential store without
        # changing anything else about how its secret_env mapping works.
        if field_key not in fields or fields[field_key].kind not in ("password", "credential"):
            raise HTTPException(
                status.HTTP_422_UNPROCESSABLE_CONTENT,
                f"secret mapping references non-password/credential field {field_key!r}",
            )
        if field_key in secret_refs:
            secret_env[env_name] = secret_refs[field_key]

    target_department_id: uuid.UUID | None = None
    if setup.mcp.department_field:
        raw_department = values.get(setup.mcp.department_field, "")
        if raw_department:
            try:
                target_department_id = uuid.UUID(raw_department)
            except ValueError as exc:
                raise HTTPException(
                    status.HTTP_422_UNPROCESSABLE_CONTENT, "invalid department id"
                ) from exc
            # RLS hides another organisation's department; an archived one
            # runs no agent, so a connection placed there would reach nobody.
            target = await db.get(m.Department, target_department_id)
            if target is None or target.deleted_at is not None:
                raise HTTPException(status.HTTP_404_NOT_FOUND, "department not found")

    if chosen is not None:
        # One row per tool, in no department: who reaches it is the frame's
        # decision, which login it runs with the resolver's. A further
        # department's setup never adds a row or moves this one.
        conn = await _tool_row(db, principal, manifest, setup, candidates)
    else:
        # A setup that chooses no login keeps its department's own row: a
        # custom server's department is what makes it reachable at all
        # (connections.usable.needs_department), and an app-only OAuth setup
        # is its department's own (connections.access.department_setup).
        conn = await _department_setup_row(
            db, principal, manifest, setup, candidates, target_department_id
        )

    cfg = dict(conn.config or {})
    # Only the entries this form actually MANAGES are replaced. A manifest may
    # declare env/secret_env the form knows nothing about -- microsoft365's
    # PYTHONPATH for its bridge, and its OAuth-backed GRAPH_ACCESS_TOKEN -- and
    # materialise.py copied those onto the row at enable time. Overwriting the
    # whole map (as this used to) wiped them on every submit, leaving a bridge
    # that could not import itself and had no token.
    managed_env = set(setup.mcp.env) | set(setup.mcp.env_fields)
    managed_secret_env = set(setup.mcp.secret_env_fields)
    if chosen is not None:
        # Every name the login sets at launch: a value an earlier setup
        # copied here must not outlive the choice.
        managed_env |= chosen.env_targets
        managed_secret_env |= chosen.env_targets
    env = {k: v for k, v in dict(cfg.get("env", {})).items() if k not in managed_env} | env
    if PYTHON_PATH in setup.mcp.env:
        # Declared, but not the form's alone: an update keeps the operator's
        # own entries too.
        env[PYTHON_PATH] = merged_python_path(setup.mcp.env[PYTHON_PATH], cfg)
    secret_env = {
        k: v for k, v in dict(cfg.get("secret_env", {})).items() if k not in managed_secret_env
    } | secret_env
    cfg.update(
        {
            "command": setup.mcp.command,
            "args": list(setup.mcp.args),
            "env": env,
            "secret_env": secret_env,
        }
    )

    app_login: m.OAuthConnection | None = None
    if setup.oauth_provision is not None:
        app_login = await _provision_from_setup(
            db,
            manifest=manifest,
            provision=setup.oauth_provision,
            values=values,
            # The KEYS the browser actually sent, not the full set of
            # declared fields: only a field the admin submitted -- even
            # empty -- may be read as "clear this".
            submitted=set(body.values),
            tenant_id=principal.tenant_id,
        )
        await login_edited(db, app_login)
        cfg["oauth_connection_id"] = str(app_login.id)
        # Stale-value safety, same discipline as the env/secret_env merge above:
        # drop any PREVIOUSLY-written delegated entries before adding this
        # submission's set, so shrinking the identity list on a resubmit
        # actually removes the tokens for identities that were removed, rather
        # than leaving them to silently mint forever.
        if setup.oauth_provision.delegated_identities_field:
            stale_env_key = setup.oauth_provision.delegated_identities_env
            stale_prefix = f"{setup.oauth_provision.delegated_token_env_prefix}_"
            cfg["env"] = {k: v for k, v in cfg.get("env", {}).items() if k != stale_env_key}
            cfg["secret_env"] = {
                k: v for k, v in cfg.get("secret_env", {}).items() if not k.startswith(stale_prefix)
            }
            delegated_env, delegated_secret_env = _build_delegated_identity_config(
                setup.oauth_provision, values=values
            )
            cfg["env"].update(delegated_env)
            cfg["secret_env"].update(delegated_secret_env)
            # Plain, non-secret string: which scope `mint_delegated_token`
            # (via mcp_env.py's "oauth-delegated:" resolution) mints every
            # identity's token with. Manifest-declared, never a default baked
            # into core.
            cfg["delegated_scope"] = setup.oauth_provision.delegated_scope

    old_name = conn.name
    was = await system_named(db, conn)
    conn.name = setup.mcp.name
    if old_name != conn.name:
        await db.flush()
        await after_rename(db, conn, old_name=old_name, was=was, principal=principal)
    # Only when the form's own spec declares scopes. `SetupMcpSpec.scopes`
    # defaults to `[]` and no tool pack in this repo sets it, so this line used
    # to wipe the {"read": [...], "send": [...]} classification materialise.py
    # wrote from the manifest -- after which authz/pdp.py classifies every tool
    # as "write" (unclassified == write, fail-closed) and every preset that sets
    # `write = false` denies the entire pack. Same "preserve what the form does
    # not manage" rule as the env/secret_env merge above.
    if setup.mcp.scopes:
        conn.scopes = list(setup.mcp.scopes)
    # The bridge's configuration or the login a department runs it with
    # changes: its pooled sessions, of every identity, were started from the
    # old one (closed after the commit below).
    relaunch = chosen is not None or cfg != (conn.config or {})
    if chosen is None or cfg != (conn.config or {}):
        # The bridge itself changed: it is tested again. Choosing a login for
        # a department leaves the bridge -- shared by every department -- as
        # it is, so it stays connected for the others.
        conn.config = cfg
        conn.connected = False
        conn.health = {}
    await db.flush()
    await withdraw_if_new_target(db, principal=principal, conn=conn, known=known)
    await claim_set_up(db, conn, principal=principal, confirmed=body.confirmed_names)
    if chosen is not None and share_login:
        if target_department_id is not None:
            # The setup names THE department's login: it replaces any other
            # of the type there (never two, which would be ambiguous).
            await choose_for_department(db, chosen.credential, target_department_id)
        else:
            await enable_for_department(db, chosen.credential, None)
    # Built before the commit, which unbinds the tenant the row was read under.
    app_login_dto = oauth_connection_to_dto(app_login) if app_login is not None else None
    conn_id = conn.id
    if commit:
        await db.commit()
        if relaunch:
            # After the commit: a session reopened before it would be built
            # from the old configuration again.
            await mcp_pool.close(conn_id)
    else:
        await db.flush()
        if relaunch:
            # The caller owns the transaction: close once it commits, and
            # not at all if it rolls back.
            from oc8.realtime.emit import publish_after_commit

            publish_after_commit(db, partial(mcp_pool.close, conn_id))
    return PluginSetupResult(
        connection_id=str(conn.id),
        credential_id=str(chosen.credential.id) if chosen is not None else None,
        app_login=app_login_dto,
    )


@dataclass(frozen=True)
class _ChosenLogin:
    """The organisation login a setup chose for a tool whose bridge takes one."""

    field_key: str
    credential: m.Credential
    #: Every env name the login sets when the bridge starts.
    env_targets: frozenset[str]


def _login_connection(
    manifest: Manifest, setup: PluginSetupSpec
) -> tuple[SetupFieldSpec, ToolPackConnection] | None:
    """The setup field that chooses the tool's login, with the tool pack
    connection it is for: a `kind="credential"` field of the type the
    connection names, on a connection that maps that type's fields onto its
    bridge's environment (`credential_env_fields`) -- so the runtime can start
    the bridge from the login itself. Any other setup is applied as before."""
    if setup.mcp is None or setup.oauth_provision is not None or manifest.tool_pack is None:
        return None
    conn = next(
        (c for c in manifest.tool_pack.connections if c.key == setup.mcp.connection_key), None
    )
    if conn is None or not conn.credential_type or not conn.credential_env_fields:
        return None
    field = next(
        (
            f
            for f in setup.fields
            if f.kind == "credential" and f.credential_type == conn.credential_type
        ),
        None,
    )
    return (field, conn) if field is not None else None


async def _chosen_login(
    db: AsyncSession,
    principal: Principal,
    manifest: Manifest,
    setup: PluginSetupSpec,
    values: dict[str, str],
) -> _ChosenLogin | None:
    """The login the form chose, refused when missing or incomplete (422
    `credential_incomplete`, before anything is written). None for a setup
    that chooses no login."""
    found = _login_connection(manifest, setup)
    if found is None:
        return None
    field, conn = found
    raw = values.get(field.key, "")
    if not raw:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT, f"setup field {field.key!r}: choose a login"
        )
    try:
        credential_id = uuid.UUID(raw)
    except ValueError as exc:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            f"setup field {field.key!r}: not a valid credential id",
        ) from exc
    try:
        cred = await get_credential(
            db, tenant_id=principal.tenant_id, credential_id=credential_id, owner="organisation"
        )
    except CredentialNotFound as exc:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT, f"setup field {field.key!r}: no such credential"
        ) from exc
    if cred.credential_type != conn.credential_type:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            f"setup field {field.key!r}: credential {cred.name!r} is no {conn.credential_type!r}",
        )
    cred_type = await get_credential_type(
        db, tenant_id=principal.tenant_id, name=conn.credential_type
    )
    missing = missing_required(cred_type, cred.field_values or {}, cred.secret_refs or {})
    if missing:
        raise IncompleteCredential(missing)
    return _ChosenLogin(
        field_key=field.key,
        credential=cred,
        env_targets=frozenset(credential_env_targets(cred_type, conn.credential_env_fields)),
    )


async def _new_row(
    db: AsyncSession,
    principal: Principal,
    manifest: Manifest,
    setup: PluginSetupSpec,
    candidates: list[m.McpConnection],
) -> m.McpConnection:
    """A further row of the tool, seeded from the MANIFEST so it carries the
    same value/focus specs the first one got -- a copy of the sibling row
    would drift the moment the plugin ships a new version."""
    assert setup.mcp is not None
    template = dict(candidates[0].config or {})
    manifest_conn = next(
        (
            c
            for c in (manifest.tool_pack.connections if manifest.tool_pack else [])
            if c.key == setup.mcp.connection_key
        ),
        None,
    )
    # Never a consolidation marker of the row it is copied from.
    base_config = without_reserved(
        dict(manifest_conn.config) if manifest_conn is not None else dict(template)
    )
    base_config["_plugin_name"] = manifest.name
    base_config["_connection_key"] = setup.mcp.connection_key
    # The server's own mark on the sibling row (never one from the manifest).
    if template.get(CUSTOM_CAPA_KEY) is True:
        base_config[CUSTOM_CAPA_KEY] = True
    # Same source as base_config, for the same reason: a further row is never
    # materialised by materialise.py, so a bare `list(setup.mcp.scopes)` (empty
    # for every tool pack in this repo) would leave it with no read/send
    # classification at all -- and pdp.py reads "no classification" as
    # "write", which every preset here forbids. It would get a connection with
    # zero usable tools.
    base_scopes: list[str] | dict[str, Any] = list(setup.mcp.scopes)
    if not base_scopes:
        base_scopes = manifest_conn.scopes if manifest_conn is not None else candidates[0].scopes
    conn = m.McpConnection(
        tenant_id=principal.tenant_id,
        name=setup.mcp.name,
        transport=candidates[0].transport,
        server_url=candidates[0].server_url,
        scopes=base_scopes,
        config=base_config,
        connected=False,
        health={},
    )
    db.add(conn)
    await db.flush()
    return conn


async def _tool_row(
    db: AsyncSession,
    principal: Principal,
    manifest: Manifest,
    setup: PluginSetupSpec,
    candidates: list[m.McpConnection],
) -> m.McpConnection:
    """The tool's one row (in no department), created from the manifest only
    when every materialised row is still owned by a department (a tenant
    set up before rows were consolidated)."""
    shared = next((c for c in candidates if c.department_id is None), None)
    if shared is not None:
        return shared
    return await _new_row(db, principal, manifest, setup, candidates)


async def _department_setup_row(
    db: AsyncSession,
    principal: Principal,
    manifest: Manifest,
    setup: PluginSetupSpec,
    candidates: list[m.McpConnection],
    department_id: uuid.UUID | None,
) -> m.McpConnection:
    """The row of a setup that chooses no login: the department's own. An
    unbound row is the freshly materialised one and is adopted rather than
    left as an orphan; otherwise the department gets its own -- setting the
    tool up for a second department must not move the first one's row."""
    conn = next((c for c in candidates if c.department_id == department_id), None)
    if conn is None:
        conn = next((c for c in candidates if c.department_id is None), None)
    if conn is None:
        conn = await _new_row(db, principal, manifest, setup, candidates)
    conn.department_id = department_id
    return conn


def _build_delegated_identity_config(
    provision: SetupOAuthProvision, *, values: dict[str, str]
) -> tuple[dict[str, str], dict[str, str]]:
    """The plain `env` entry (comma-joined identities, in order) plus the
    indexed `secret_env` entries (one `oauth-delegated:<identity>` ref per
    identity) a manifest's `delegated_identities_*` fields describe -- or two
    empty dicts if the manifest declares none of this (every plugin before
    google_workspace)."""
    if not provision.delegated_identities_field:
        return {}, {}
    raw = values.get(provision.delegated_identities_field, "")
    identities = [part.strip() for part in raw.split(",") if part.strip()]
    if not identities:
        return {}, {}
    env = {provision.delegated_identities_env: ",".join(identities)}
    secret_env = {
        f"{provision.delegated_token_env_prefix}_{i}": f"oauth-delegated:{identity}"
        for i, identity in enumerate(identities)
    }
    return env, secret_env


def _parse_id_list(raw: str) -> list[str]:
    return [part for part in (piece.strip() for piece in raw.split(",")) if part]


async def _provision_from_setup(
    db: DbSession,
    *,
    manifest: Manifest,
    provision: SetupOAuthProvision,
    values: dict[str, str],
    submitted: set[str],
    tenant_id: uuid.UUID,
) -> m.OAuthConnection:
    """The `[plugin.setup.oauth_provision]` half of a setup submission.

    Still no vendor logic in core: the manifest names a provider core already
    has in `oauth/providers.py`, and `oauth/provisioning.py` -- the same code
    the `/oauth/{provider}/service-connection` endpoint calls -- does the
    minting. What this adds is the second row a combined tool-pack/connector
    plugin needs: a DataSource pointing at the same connection, so one form
    connects both the tools and the knowledge base.
    """
    try:
        oauth_conn = await provision_oauth_connection(
            db, tenant_id=tenant_id, provider=provision.provider, values=values
        )
    except OAuthError as exc:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT, f"could not authenticate: {exc}"
        ) from exc
    except ValueError as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc)) from exc

    if not (provision.connector_type and provision.site_ids_field):
        return oauth_conn
    if oauth_conn.status != "active":
        # Provisioned, but not yet able to sign in -- a certificate generated by
        # this very submission, which the far side cannot know until the admin
        # registers it. A source validated now could only fail; the next
        # submission, once the connection is proven, creates it.
        return oauth_conn

    config_key = provision.source_ids_config_key
    existing = (
        await db.execute(
            select(m.DataSource).where(
                m.DataSource.tenant_id == tenant_id,
                m.DataSource.connector_type == provision.connector_type,
                m.DataSource.oauth_connection_id == oauth_conn.id,
            )
        )
    ).scalar_one_or_none()

    # Re-submitting the form is how an admin adds or removes a site/drive, so
    # each id list is replaced, not merged -- but the rest of the config
    # (maxFiles, whatever else a connector defines) is the operator's and
    # stays. site_ids and drive_ids are independent: emptying one leaves the
    # other's ids, and this connector's config, untouched.
    config = dict(existing.config or {}) if existing else {}
    touched = False
    if provision.site_ids_field in submitted:
        config[config_key] = _parse_id_list(values.get(provision.site_ids_field, ""))
        touched = True
    if provision.drive_ids_field and provision.drive_ids_field in submitted:
        config["driveIds"] = _parse_id_list(values.get(provision.drive_ids_field, ""))
        touched = True

    if not (config.get(config_key) or config.get("driveIds")):
        # Emptying every id field is the only way an admin has to say "stop
        # indexing this" -- the form's own help text invites it ("leave empty
        # to skip the knowledge base for now"). Guarding the whole block on a
        # non-empty list made that a no-op: the source kept its old ids and
        # kept syncing. Disconnected, not deleted: `tombstone_source` owns
        # deletion, and a retired source's ingested documents are still
        # accounted for by the row.
        if existing is not None and touched:
            existing.config = config
            existing.connected = False
            await db.flush()
        return oauth_conn

    # The same two checks POST /knowledge/sources runs, for the same reason:
    # a connector_type no plugin contributes would otherwise become a dead row,
    # and validate() is what actually proves the credentials reach the far
    # system -- for Microsoft 365 it is the GET /organization call that
    # distinguishes "the secret is valid" from "the Graph permissions were
    # admin-consented", which minting a token cannot tell apart.
    try:
        connector = await validate_source_config(
            db,
            tenant_id=tenant_id,
            connector_type=provision.connector_type,
            config=config,
            oauth_connection_id=oauth_conn.id,
        )
    except (ConnectorError, SourceRejected) as exc:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT, f"knowledge source rejected: {exc}"
        ) from exc

    if existing is not None:
        existing.config = config
        existing.connected = True
    else:
        db.add(
            m.DataSource(
                tenant_id=tenant_id,
                connector_type=provision.connector_type,
                name=f"{manifest.name} knowledge source",
                config=config,
                classification="internal",
                oauth_connection_id=oauth_conn.id,
                connected=True,
                # A new source follows the source's permissions from the start
                # when its connector hands them over (`POST /knowledge/sources`).
                follow_source_access=carries_access(connector),
            )
        )
    await db.flush()
    return oauth_conn


async def _configure_without_connection(
    db: DbSession,
    *,
    manifest: Manifest,
    setup: PluginSetupSpec,
    installation: m.CapaInstallation,
    fields: dict[str, SetupFieldSpec],
    values: dict[str, str],
    credential_plain_keys: frozenset[str] = frozenset(),
    commit: bool = True,
) -> PluginSetupResult:
    """The other half of configure_plugin: a plugin with `setup` but no `mcp`
    block. There is no connection to adopt, so this only has two jobs -- keep
    the non-secret values somewhere channels/registry.py can read them back,
    and, if the plugin asked to be taken at its word, prove the credential it
    was just handed actually works before either of those become durable."""
    plain = {
        key: values[key]
        for key, field in fields.items()
        if field.kind not in ("password", "credential") and values[key]
    }
    # Plus the non-secret fields a kind="credential" field brought with it.
    # Walking `fields` alone misses them entirely -- they are credential_type
    # fields, not setup-form fields -- which is how teams_approvals' app_id and
    # whatsapp_approvals' phone_number_id were resolved, used for validate(),
    # and then silently dropped instead of being written to the installation
    # config the channel registry rebuilds the channel from. The credential's
    # own password field is never here: configure_plugin excludes it.
    plain.update({key: values[key] for key in credential_plain_keys if values.get(key)})
    if plain:
        installation.config = {**(installation.config or {}), **plain}

    validate_spec = setup.validate_entry_point
    if validate_spec:
        discovered = find_plugin(manifest.name)
        if discovered is None or discovered.trust not in TRUSTED:
            raise HTTPException(
                status.HTTP_503_SERVICE_UNAVAILABLE,
                "plugin's setup validator is not available (not found or not trusted)",
            )
        try:
            validate = import_entry_point(discovered.path, validate_spec)
        except LoaderError as exc:
            raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, str(exc)) from exc
        try:
            await validate(values)  # type: ignore[operator]
        except Exception as exc:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc)) from exc

    if commit:
        await db.commit()
    else:
        await db.flush()
    return PluginSetupResult(connection_id=None)


@router.post(
    "/capas/install-from-disk",
    response_model=PluginVersionDTO,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(require_permission(perm(PLUGIN, MANAGE)))],
)
async def install_from_disk(
    body: InstallFromDiskRequest,
    db: DbSession,
    principal: CurrentPrincipal,
) -> PluginVersionDTO:
    """Install a discovered plugin for the calling tenant. The request names a
    plugin ID, never a path -- the plugins path is operator configuration, so a
    caller can only ever install something the operator already placed on disk.
    Reading the manifest imports no plugin code."""
    found = find_plugin(body.plugin_id)
    if found is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "plugin not found on disk")
    if not found.valid or found.manifest is None:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, found.error or "invalid manifest")
    # Updating an enabled plugin disables the old version before switching
    # current_version_id; below it is re-enabled only when the new manifest
    # asks for no new permission, otherwise the UI requires an explicit Enable.
    existing_plugin = (
        await db.execute(select(m.Capa).where(m.Capa.name == found.name))
    ).scalar_one_or_none()
    existing_installation: m.CapaInstallation | None = None
    if existing_plugin is not None:
        existing_installation = (
            await db.execute(
                select(m.CapaInstallation).where(m.CapaInstallation.capa_id == existing_plugin.id)
            )
        ).scalar_one_or_none()
    # Captured before the update flow below disables the old version.
    granted_before = (
        set(existing_installation.granted_permissions)
        if existing_installation is not None
        else set()
    )
    was_status = existing_installation.status if existing_installation is not None else None
    if existing_installation is not None and existing_installation.status == "enabled":
        await disable_plugin(
            db,
            tenant_id=principal.tenant_id,
            capa_id=existing_installation.capa_id,
            reason="plugin update pending consent",
        )
    try:
        # origin stays "local": ck_plugin_origin allows only local|store, and a
        # plugin read off this installation's filesystem IS local (as opposed to
        # fetched from a store). Provenance is anyway derivable -- /capas/available
        # cross-references installed rows against what discovery finds on disk.
        version = await install_with_dependencies(
            db,
            tenant_id=principal.tenant_id,
            found=found,
            origin="local",
            principal=principal,
            confirmed=body.confirmed_names,
        )
    except MissingDependencyError as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, str(exc)) from exc
    except PluginError as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(exc)) from exc
    assert version is not None  # the requested plugin is never in `_seen` on entry
    # Installing makes it available: a fresh (or never-enabled) install is
    # enabled with what its manifest asks for -- the installer holds
    # plugin:manage, the same permission the explicit enable needs. An update
    # of an enabled plugin is re-enabled only when it asks for no permission
    # beyond those already granted; anything new keeps the explicit consent
    # step. A deliberately disabled or quarantined plugin stays as it is.
    # Deferred permissions are never asked for here: they are granted later
    # (POST /capas/{id}/grant), and one already granted is kept.
    deferred = deferred_permissions(version)
    required = set(version.permissions) - deferred
    fresh = was_status in (None, "installed")
    if body.enable and (fresh or (was_status == "enabled" and required <= granted_before)):
        await enable_plugin(
            db,
            tenant_id=principal.tenant_id,
            capa_id=version.capa_id,
            granted_permissions=sorted(required | (granted_before & deferred)),
            principal=principal,
            confirmed=body.confirmed_names,
        )
    plugin = await db.get(m.Capa, version.capa_id)
    assert plugin is not None
    return PluginVersionDTO(
        id=str(version.id),
        plugin_id=str(version.capa_id),
        name=plugin.name,
        type=plugin.type,
        semver=version.semver,
        trust_level=plugin.trust_level,
    )


@router.get(
    "/capas/{capa_id}",
    response_model=PluginDTO,
    dependencies=[Depends(require_permission(perm(PLUGIN, VIEW)))],
)
async def get_plugin(capa_id: uuid.UUID, db: DbSession, principal: CurrentPrincipal) -> PluginDTO:
    p = await db.get(m.Capa, capa_id)
    if p is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "plugin not found")
    return PluginDTO(
        id=str(p.id),
        name=p.name,
        type=p.type,
        trust_level=p.trust_level,
        current_version_id=str(p.current_version_id) if p.current_version_id else None,
    )


#: Extension -> Content-Type for `GET /capas/{capa_id}/icon`. Deliberately
#: closed: this is the only thing standing between a manifest's `icon` field
#: (author-controlled, not operator-controlled once a plugin is community
#: trust) and turning this endpoint into an arbitrary-file-read primitive.
_ICON_CONTENT_TYPES: dict[str, str] = {
    ".svg": "image/svg+xml",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
}


def _resolve_plugin_icon_path(folder: str, rel_path: str) -> str | None:
    """`folder`-relative `rel_path` resolved to a real path, or None if it
    contains a `..` segment or resolves outside `folder`. Same gate as
    `_resolve_workspace_path` in api/v1/run.py, adapted to a plugin's own
    on-disk directory instead of a run's workspace dir."""
    if ".." in rel_path.split("/"):
        return None
    root_real = os.path.realpath(folder)
    candidate_real = os.path.realpath(os.path.join(folder, rel_path))
    if candidate_real != root_real and not candidate_real.startswith(root_real + os.sep):
        return None
    return candidate_real


def _read_plugin_icon(folder: str, rel_path: str) -> bytes | None:
    """Resolve `rel_path` safely under `folder` and return its raw bytes, or
    None if it is outside the folder, doesn't exist, or isn't a regular file.
    A plain sync function so it can run inside `asyncio.to_thread`."""
    resolved = _resolve_plugin_icon_path(folder, rel_path)
    if resolved is None or not os.path.isfile(resolved):
        return None
    with open(resolved, "rb") as fh:
        return fh.read()


@router.get(
    "/capas/{capa_id}/icon",
    dependencies=[Depends(require_permission(perm(PLUGIN, VIEW)))],
)
async def plugin_icon(capa_id: uuid.UUID, db: DbSession) -> Response:
    """The plugin's manifest-declared icon file. An icon is exactly as
    sensitive as the plugin's own listing (`GET /capas/available`), so this
    is gated by the same `PLUGIN, VIEW` permission, no more and no less.

    404 whenever there is nothing safe to serve -- no such plugin, the plugin
    is no longer on disk, its manifest declares no `icon`, the declared name
    isn't an allowlisted image extension, or the resolved path doesn't exist
    inside the plugin's own folder -- rather than distinguishing those cases
    for the caller: the Capas UI's only reaction to any of them is the same
    generic per-type fallback icon.
    """
    plugin = await db.get(m.Capa, capa_id)
    if plugin is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "plugin not found")
    discovered = find_plugin(plugin.name)
    if discovered is None or not discovered.valid or discovered.manifest is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "plugin not found on disk")
    try:
        manifest = parse_manifest(discovered.manifest)
    except ManifestError as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "plugin manifest invalid") from exc
    if not manifest.icon:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "plugin declares no icon")
    media_type = _ICON_CONTENT_TYPES.get(os.path.splitext(manifest.icon)[1].lower())
    if media_type is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "icon file type not allowed")
    content = await asyncio.to_thread(_read_plugin_icon, discovered.path, manifest.icon)
    if content is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "icon file not found")
    # An icon is a static file on disk that only changes on redeploy -- with
    # ~200 Capas in the catalog, opening the Capas page without this fired
    # ~200 uncached GETs (each a DB lookup + a full discover_plugins() call +
    # a disk read) every single time. The frontend already caches the
    # decoded blob for the tab's lifetime (`useCapaIcon`'s `staleTime:
    # Infinity`); this is what makes a hard reload or a fresh tab cheap too.
    # `private`, not `public`: this route is gated by `PLUGIN, VIEW` and a
    # `public` directive lets any shared/intermediate cache (a proxy in
    # front of the API) serve a cached response to a DIFFERENT, unauthorized
    # caller without ever re-checking that permission -- `private` confines
    # the cache to the browser making the (already-authorized) request.
    return Response(
        content=content, media_type=media_type, headers={"Cache-Control": "private, max-age=86400"}
    )


@router.post(
    "/capas/{capa_id}/instantiate",
    response_model=InstantiateResponse,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(require_permission(perm(PLUGIN, MANAGE)))],
)
async def instantiate(
    capa_id: uuid.UUID,
    body: InstantiateRequest,
    request: Request,
    db: DbSession,
    principal: CurrentPrincipal,
) -> InstantiateResponse:
    plugin = await db.get(m.Capa, capa_id)
    if plugin is None or plugin.current_version_id is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "plugin or version not found")
    version = await db.get(m.CapaVersion, plugin.current_version_id)
    assert version is not None
    if body.model_config_id is not None:
        reason = await unusable_model_reason(db, body.model_config_id)
        if reason is not None:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, reason)
    trigger_settings = trigger_settings_by_position(body.trigger_settings)
    refuse_duplicate_systems(body.connect)
    async with hire_connects(principal.tenant_id) as prepared:
        body, fresh, granted = await _hire_connects(request, db, principal, version, body, prepared)
        bindings = await _department_hire_bindings(db, principal, version, body, fresh=fresh)
        report = HireReport()
        # Who hires: named on the login bindings and their audit events.
        try:
            member, _scope = await scope_for_principal(db, principal, upsert=True)
        except PermissionError:
            member = None
        try:
            agent = await instantiate_agent(
                db,
                tenant_id=principal.tenant_id,
                version=version,
                department_id=body.department_id,
                name=body.name,
                bindings=bindings,
                overrides=HireOverrides(
                    role_title=body.role_title,
                    mission=body.mission,
                    model_config_id=body.model_config_id,
                    avatar_color=body.avatar_color,
                ),
                trigger_settings=trigger_settings,
                report=report,
                actor_id=member.id if member is not None else None,
                principal=principal,
            )
        except PersonalDepartmentRefused as exc:
            raise HTTPException(status.HTTP_409_CONFLICT, {"error": exc.error}) from exc
        except HireSettingsRefused as exc:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc)) from exc
        except PluginError as exc:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, str(exc)) from exc
        # As every other hire is recorded (`POST /agents`, the personal hire).
        await append_event(
            db,
            tenant_id=principal.tenant_id,
            actor_type="operator",
            actor_id=None,
            category="admin",
            action="agent.hire_requested"
            if agent.status == "pending_approval"
            else "agent.created",
            resource={
                "agent_id": str(agent.id),
                "department_id": str(agent.department_id),
                "template": plugin.name,
                "by": principal.subject,
            },
            principal=principal,
        )
        # The logins made for this agent alone are granted to it (the runtime
        # accepts them there through the grant, `department_targets`).
        for cred in granted:
            await grant_to_agent(db, cred, agent)
        out = InstantiateResponse(agent_id=str(agent.id), triggers_off=triggers_off_dtos(report))
        if prepared:
            # Inside the guard: a failed commit must forget the enables too.
            # Nothing may query after it: the tenant binding was transaction-local.
            await db.commit()
    return out


async def _hire_connects(
    request: Request,
    db: AsyncSession,
    principal: Principal,
    version: m.CapaVersion,
    body: InstantiateRequest,
    prepared: list[PreparedSystem],
) -> tuple[InstantiateRequest, frozenset[uuid.UUID], list[m.Credential]]:
    """Connect the systems a template hire names in `connect`. First, before
    anything is written, each must be one the template offers (422
    `connection_not_offered`) and one the caller may connect at its scope
    (`check_connect_allowed`). Then each is made available (installed,
    enabled and set up on its first connect), its login created, tested and
    shared at its scope -- a login for the agent alone is shared with nobody
    yet. Each login is named for its capa: in the hire's entry for it without
    a login, else in a new entry -- `connection` for one of the template's
    `connections_any` when none is named, otherwise an optional one -- and
    bound like any chosen login. Returns the request with the logins
    named, the ids of the agent-scope logins (which count as enabled for the
    department, `resolve_department_bindings`) and those logins, to grant to
    the agent once it exists."""
    if not body.connect:
        return body, frozenset(), []
    try:
        member, scope = await scope_for_principal(db, principal, upsert=True)
    except PermissionError as exc:
        raise HTTPException(status.HTTP_403_FORBIDDEN, str(exc)) from exc
    if member is None:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "no member record for this caller")
    actor = HumanActor(principal=principal, member=member, scope=scope)
    dept = await live_department(
        db, tenant_id=principal.tenant_id, department_id=body.department_id
    )
    # As the hire itself answers for a department this route may not hire into.
    if dept is None or dept.kind == DEPARTMENT_KIND_PERSONAL:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "department not found")
    try:
        spec: TemplateAgent | None = TemplateAgent.model_validate(
            (version.manifest or {}).get("agent_template") or {}
        )
    except ValidationError:
        spec = None
    connections_any = set(spec.connections_any) if spec is not None else set()
    offered = connections_any | (set(spec.connections_optional) if spec is not None else set())
    for item in body.connect:
        if item.capa not in offered:
            raise HTTPException(
                status.HTTP_422_UNPROCESSABLE_CONTENT,
                {"code": "connection_not_offered", "capa": item.capa},
            )
        await check_connect_allowed(
            request, db, actor, capa=item.capa, scope=item.scope, department=dept
        )
    connection = body.connection
    optional = list(body.optional_connections)
    fresh: set[uuid.UUID] = set()
    granted: list[m.Credential] = []
    for item in body.connect:
        ready = await prepare_system(
            request, db, actor, capa=item.capa, scope=item.scope, department=dept
        )
        prepared.append(ready)
        login = await create_system_login(
            db, actor, ready, item=item, department=dept, share=item.scope != "agent"
        )
        cred_id = login.credential.id
        if item.scope == "agent":
            fresh.add(cred_id)
            granted.append(login.credential)
        named = {"credential_id": cred_id}
        if (
            connection is not None
            and connection.integration == item.capa
            and connection.credential_id is None
            and connection.oauth_connection_id is None
        ):
            connection = connection.model_copy(update=named)
            continue
        for i, entry in enumerate(optional):
            if (
                entry.integration == item.capa
                and entry.credential_id is None
                and entry.oauth_connection_id is None
            ):
                optional[i] = entry.model_copy(update=named)
                break
        else:
            entry = HireConnection(integration=item.capa, credential_id=cred_id)
            if connection is None and item.capa in connections_any:
                connection = entry
            else:
                optional.append(entry)
    body = body.model_copy(update={"connection": connection, "optional_connections": optional})
    return body, frozenset(fresh), granted


async def _department_hire_bindings(
    db: AsyncSession,
    principal: Principal,
    version: m.CapaVersion,
    body: InstantiateRequest,
    *,
    fresh: frozenset[uuid.UUID] = frozenset(),
) -> list[HireBinding]:
    """The logins the hire names, each checked before anything is written
    (`resolve_department_bindings`). A template that connects to nothing
    takes none, as before templates could; a template or a department the
    hire itself refuses is left to it."""
    try:
        spec = TemplateAgent.model_validate((version.manifest or {}).get("agent_template") or {})
    except ValidationError:
        return []
    named = body.connection is not None or bool(body.optional_connections)
    if not named and not spec.connections_any:
        return []
    dept = await live_department(
        db, tenant_id=principal.tenant_id, department_id=body.department_id
    )
    if dept is None or dept.kind == DEPARTMENT_KIND_PERSONAL:
        return []
    try:
        return await resolve_department_bindings(
            db,
            department=dept,
            spec=spec,
            connection=body.connection.chosen() if body.connection is not None else None,
            optional=[c.chosen() for c in body.optional_connections],
            fresh=fresh,
        )
    except HireBindingRefused as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, {"error": exc.error}) from exc


@router.post(
    "/capas/{capa_id}/instantiate-department",
    response_model=DepartmentDTO,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(require_permission(perm(PLUGIN, MANAGE)))],
)
async def instantiate_department_endpoint(
    capa_id: uuid.UUID,
    body: InstantiateDepartmentRequest,
    db: DbSession,
    principal: CurrentPrincipal,
) -> DepartmentDTO:
    plugin = await db.get(m.Capa, capa_id)
    if plugin is None or plugin.current_version_id is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "plugin or version not found")
    version = await db.get(m.CapaVersion, plugin.current_version_id)
    assert version is not None
    try:
        dept = await instantiate_department(
            db, tenant_id=principal.tenant_id, version=version, name=body.name
        )
    except PluginError as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(exc)) from exc
    await db.commit()
    return department_to_dto(dept)


@router.post(
    "/capas/export",
    # The two response shapes (a raw ZIP `Response` vs. the JSON preview DTO)
    # are a Union FastAPI cannot turn into one response_model on its own --
    # response_model=None disables that inference so each branch just returns
    # what it actually is.
    response_model=None,
    dependencies=[Depends(require_permission(perm(PLUGIN, MANAGE)))],
)
async def export_capas(
    body: CapaExportRequest, db: DbSession, principal: CurrentPrincipal
) -> Response | CapaExportPreviewResponse:
    """Render a department/agent/skill selection into capa manifests, either as
    a JSON preview (`dry_run`) for the export wizard's Preview step, or as a
    downloadable ZIP -- the same `Manifest`/`build_*_export` pair either way,
    so what the wizard previews is exactly what the ZIP contains."""
    from oc8.capas.export import (
        ExportedCapa,
        ExportValidationError,
        build_agent_export,
        build_department_export,
        build_skill_export,
        build_tool_pack_export,
    )
    from oc8.capas.export_package import build_zip

    results: list[ExportedCapa] = []
    errors: list[str] = []
    seen_folder_names: set[str] = set()
    for item in body.items:
        if item.name in seen_folder_names:
            errors.append(f"duplicate capa name in this export: {item.name!r}")
            continue
        seen_folder_names.add(item.name)
        try:
            if item.kind == "department":
                exported = await build_department_export(
                    db,
                    tenant_id=principal.tenant_id,
                    department_id=item.id,
                    capa_name=item.name,
                    version=item.version,
                    summary=item.summary,
                )
            elif item.kind == "agent":
                exported = await build_agent_export(
                    db,
                    tenant_id=principal.tenant_id,
                    agent_id=item.id,
                    capa_name=item.name,
                    version=item.version,
                    summary=item.summary,
                )
            elif item.kind == "tool_pack":
                exported = await build_tool_pack_export(
                    db, tenant_id=principal.tenant_id, capa_id=item.id
                )
            else:
                exported = await build_skill_export(
                    db,
                    tenant_id=principal.tenant_id,
                    skill_id=item.id,
                    capa_name=item.name,
                    version=item.version,
                    summary=item.summary,
                )
        except ExportValidationError as exc:
            errors.append(str(exc))
            continue
        results.append(exported)

    # A dry_run preview returns 200 with `errors` populated -- the wizard's
    # Preview step is the designed inline-error surface (export.py's own
    # docstring: "the wizard's Preview step must show inline -- never a
    # silently dropped item") and can only render that if the response
    # actually reaches the frontend as data. A real (non-dry_run) export
    # still 422s: there is no ZIP to hand back for a selection that failed
    # validation, so raising is the only option.
    if errors and not body.dry_run:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, {"errors": errors})

    if body.dry_run:
        return CapaExportPreviewResponse(
            items=[
                CapaExportPreviewItem(
                    folder_name=r.folder_name,
                    manifest_toml=r.manifest_toml,
                    warnings=r.warnings,
                    extra_files=r.extra_files,
                )
                for r in results
            ],
            errors=errors,
        )

    data = build_zip(results)
    filename = "capa-export.zip" if len(results) != 1 else f"{results[0].folder_name}.zip"
    return Response(
        content=data,
        media_type="application/zip",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@router.post(
    "/capas/{capa_id}/enable",
    response_model=InstallationDTO,
    dependencies=[Depends(require_permission(perm(PLUGIN, MANAGE)))],
)
async def enable(
    capa_id: uuid.UUID, body: EnableRequest, db: DbSession, principal: CurrentPrincipal
) -> InstallationDTO:
    # Enabling rewrites each connection row's scopes from the manifest: lock the
    # capa first, in the order an edit of its tools takes (capa, then rows), so
    # an enable and an edit run one after the other and the edit is not undone.
    await _lock_capa(db, principal.tenant_id, capa_id)
    try:
        inst = await enable_plugin(
            db,
            tenant_id=principal.tenant_id,
            capa_id=capa_id,
            granted_permissions=body.granted_permissions,
            principal=principal,
            confirmed=body.confirmed_names,
        )
    except ConsentError as exc:
        raise HTTPException(status.HTTP_403_FORBIDDEN, str(exc)) from exc
    except QuarantinedError as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, str(exc)) from exc
    except PluginError as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, str(exc)) from exc
    return InstallationDTO(
        plugin_id=str(inst.capa_id),
        status=inst.status,
        granted_permissions=list(inst.granted_permissions),
        failure_count=inst.failure_count,
    )


@router.post(
    "/capas/{capa_id}/grant",
    response_model=InstallationDTO,
    dependencies=[Depends(require_permission(perm(PLUGIN, MANAGE)))],
)
async def grant(
    capa_id: uuid.UUID, body: GrantRequest, db: DbSession, principal: CurrentPrincipal
) -> InstallationDTO:
    """Grant a permission the capa deferred at enable, e.g. `knowledge:write`
    the first time its knowledge connectors are used."""
    # Same lock order as enable: the grant re-enables with the widened consent.
    await _lock_capa(db, principal.tenant_id, capa_id)
    try:
        inst = await grant_deferred_permission(
            db,
            tenant_id=principal.tenant_id,
            capa_id=capa_id,
            permission=body.permission,
            principal=principal,
        )
    except NotDeferredError as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(exc)) from exc
    except NotEnabledError as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, str(exc)) from exc
    except PluginError as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, str(exc)) from exc
    return InstallationDTO(
        plugin_id=str(inst.capa_id),
        status=inst.status,
        granted_permissions=list(inst.granted_permissions),
        failure_count=inst.failure_count,
    )


@router.get(
    "/capas/internal/tasks/{task_id}",
    response_model=InternalTaskDTO,
    dependencies=[
        Depends(
            unguarded(
                "for a plugin principal, which carries scopes rather than an "
                "operator role; require_scope on this route is the gate"
            )
        )
    ],
)
async def internal_task(
    task_id: uuid.UUID,
    db: DbSession,
    principal: Principal = Depends(require_scope("api:tasks.read")),
) -> InternalTaskDTO:
    """Minimal tenant-scoped read demonstrating the plugin scope gate. A
    member's chat with Oscar is no plugin's to read: its task's title is the
    chat's first message (`copilot.privacy`)."""
    task = (
        await db.execute(select(m.Task).where(m.Task.id == task_id, not_(others_oscar_task(None))))
    ).scalar_one_or_none()
    if task is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "task not found")
    # A plugin is nobody a department releases data to.
    hidden = bool(await tasks_hidden(db, m.Task.id == task.id, member_id=None))
    return InternalTaskDTO(
        id=str(task.id),
        title="" if hidden else task.title,
        status=task.state,
        content_hidden=hidden,
    )


@router.post(
    "/capas/{capa_id}/disable",
    response_model=InstallationDTO,
    dependencies=[Depends(require_permission(perm(PLUGIN, MANAGE)))],
)
async def disable(
    capa_id: uuid.UUID, body: DisableRequest, db: DbSession, principal: CurrentPrincipal
) -> InstallationDTO:
    try:
        inst = await disable_plugin(
            db, tenant_id=principal.tenant_id, capa_id=capa_id, reason=body.reason
        )
    except PluginError as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, str(exc)) from exc
    return InstallationDTO(
        plugin_id=str(inst.capa_id),
        status=inst.status,
        granted_permissions=list(inst.granted_permissions),
        failure_count=inst.failure_count,
    )

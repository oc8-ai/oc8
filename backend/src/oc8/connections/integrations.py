"""Which installed plugins can be connected, and how (connections design).

Derived from the plugin's own manifest, never from a list of vendors: a tool
pack whose setup provisions a Microsoft or Google OAuth connection is an
"oauth" integration (a person signs in); one whose connection names a
credential_type is a "credential" integration (a short form). The tool key is
the tool pack connection's `name` -- the key agents' tool policies and the
runtime's McpConnection rows use.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from typing import Final

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m
from oc8.capas.discovery import find_plugin
from oc8.capas.manifest import (
    DEFERRABLE_PERMISSIONS,
    Manifest,
    ManifestError,
    OAuthScopeOption,
    ToolPackConnection,
    parse_manifest,
)

#: Providers a person can sign in with to connect their own account.
PERSONAL_OAUTH_PROVIDERS: Final = frozenset({"microsoft", "google"})


@dataclass(frozen=True)
class Integration:
    name: str
    label: str
    summary: str
    tool_key: str
    connection_key: str
    kind: str  # "oauth" | "credential"
    provider: str | None
    credential_type: str | None
    credential_env_fields: dict[str, str]
    #: Opt-in permissions for a person's own connect, by option key
    #: (`SetupOAuthProvision.optional_scopes`).
    scope_options: dict[str, OAuthScopeOption] = field(
        default_factory=dict, hash=False, compare=False
    )


@dataclass(frozen=True)
class InstalledIntegration:
    integration: Integration
    capa_id: uuid.UUID
    #: Enabled: its tools exist. A legacy never-enabled install is listed with
    #: False so an admin can make it available with one click.
    available: bool
    #: What the plugin's current version asks for, granted by that click --
    #: never a deferred permission, which only its own consent step grants.
    permissions: tuple[str, ...] = ()


def integration_from_manifest(manifest: Manifest) -> Integration | None:
    pack = manifest.tool_pack
    if pack is None or not pack.connections:
        return None
    conn = pack.connections[0]
    provision = manifest.setup.oauth_provision if manifest.setup is not None else None
    provider = provision.provider if provision is not None else None
    if provider in PERSONAL_OAUTH_PROVIDERS:
        kind, credential_type = "oauth", None
    elif conn.credential_type:
        kind, credential_type, provider = "credential", conn.credential_type, None
    else:
        return None
    return Integration(
        name=manifest.name,
        label=manifest.label or manifest.name,
        summary=manifest.summary,
        tool_key=conn.name,
        connection_key=conn.key,
        kind=kind,
        provider=provider,
        credential_type=credential_type,
        credential_env_fields=dict(conn.credential_env_fields),
        scope_options=dict(provision.optional_scopes) if provision is not None else {},
    )


async def installed_integrations(db: AsyncSession) -> list[InstalledIntegration]:
    """Every connectable plugin installed in this tenant (RLS-bound session)."""
    rows = (
        await db.execute(
            select(m.Capa, m.CapaInstallation, m.CapaVersion)
            # A never-enabled install may have no installation row yet.
            .outerjoin(m.CapaInstallation, m.CapaInstallation.capa_id == m.Capa.id)
            .join(m.CapaVersion, m.CapaVersion.id == m.Capa.current_version_id)
            .where(
                or_(
                    m.CapaInstallation.id.is_(None),
                    m.CapaInstallation.status.in_(("installed", "enabled")),
                )
            )
        )
    ).all()
    out: list[InstalledIntegration] = []
    for capa, installation, version in rows:
        try:
            manifest = parse_manifest(version.manifest)
        except ManifestError:
            continue
        integration = integration_from_manifest(manifest)
        if integration is not None:
            deferred = set(manifest.deferred_permissions) & DEFERRABLE_PERMISSIONS
            out.append(
                InstalledIntegration(
                    integration,
                    capa.id,
                    available=installation is not None and installation.status == "enabled",
                    permissions=tuple(p for p in version.permissions or [] if p not in deferred),
                )
            )
    return sorted(out, key=lambda item: item.integration.label.lower())


def integration_for_connection(conn: m.McpConnection) -> Integration | None:
    """The integration a materialised McpConnection belongs to, from the
    plugin on disk (the same source `resolve_tool_pack_connection` reads)."""
    integration = integration_of_row(conn)
    if integration is None or integration.tool_key != conn.name:
        return None
    return integration


def integration_of_row(conn: m.McpConnection) -> Integration | None:
    """`integration_for_connection`, also for a row that was renamed: a run
    finds its login by the tool's name, a caller that names the login need not."""
    cfg = conn.config if isinstance(conn.config, dict) else {}
    plugin = str(cfg.get("_plugin_name", ""))
    if not plugin:
        return None
    found = find_plugin(plugin)
    if found is None or not found.valid or found.manifest is None:
        return None
    try:
        manifest = parse_manifest(found.manifest)
    except ManifestError:
        return None
    return integration_from_manifest(manifest)


def named_after_row(conn: m.McpConnection) -> Integration:
    """A server added by hand, which is no integration, as one to tell people
    about: it is known by its connection's name alone."""
    return Integration(
        name=conn.name,
        label=conn.name,
        summary="",
        tool_key=conn.name,
        connection_key="",
        kind="credential",
        provider=None,
        credential_type=None,
        credential_env_fields={},
    )


async def integration_enabled(db: AsyncSession, integration: Integration) -> bool:
    """Whether the integration's plugin is enabled in this tenant (RLS-bound
    session). A disabled or never-enabled plugin's tools act through nobody."""
    status = await db.scalar(
        select(m.CapaInstallation.status)
        .join(m.Capa, m.Capa.id == m.CapaInstallation.capa_id)
        .where(m.Capa.name == integration.name)
        .limit(1)
    )
    return status == "enabled"


async def enabled_tool_pack_connection(
    db: AsyncSession, tool_key: str
) -> tuple[Manifest, ToolPackConnection, Integration] | None:
    """The enabled plugin whose tool pack provides `tool_key`, with the
    manifest connection it describes and the integration it is."""
    rows = (
        await db.execute(
            select(m.CapaVersion)
            .join(m.Capa, m.Capa.current_version_id == m.CapaVersion.id)
            .join(m.CapaInstallation, m.CapaInstallation.capa_id == m.Capa.id)
            .where(m.CapaInstallation.status == "enabled")
        )
    ).scalars()
    for version in rows:
        try:
            manifest = parse_manifest(version.manifest)
        except ManifestError:
            continue
        integration = integration_from_manifest(manifest)
        if integration is None or integration.tool_key != tool_key or manifest.tool_pack is None:
            continue
        conn = next(
            (c for c in manifest.tool_pack.connections if c.key == integration.connection_key),
            None,
        )
        if conn is not None:
            return manifest, conn, integration
    return None

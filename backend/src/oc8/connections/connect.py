"""Connect a system in one transaction ("System verbinden", connect-system
design): make it available, create and test the login, share it at the
chosen scope and bind the agent.

Used by `POST /systems/connect` and by a hire that connects systems. The
steps write their own audit events, so every path records the same ones:
`capa.installed_on_connect` or `capa.enabled_on_connect` when a connect made
the system available, and `system.connected` for every login. Every
step flushes and never commits: the caller commits once, and any refusal or a
failed final test rolls everything back -- the install included. Only an
enable's in-process registration outlives a rollback, so a caller that fails
after `prepare_system` calls `forget_if_enabled_now`.

What it reuses from the routers (`api/v1/capas.py`'s setup, the tool-access
writer, the login naming) is imported where it is used: the routers import
this module, and importing it first must not import them.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass

from fastapi import HTTPException, Request, status
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m
from oc8.audit import append_event
from oc8.authz.authority import authority_for_principal
from oc8.authz.scope import HumanActor
from oc8.capas.discovery import DiscoveredPlugin
from oc8.capas.lifecycle import consent_required, enable_plugin, forget_plugin_runtime
from oc8.capas.manifest import parse_manifest
from oc8.capas.service import (
    DuplicateVersionError,
    MissingDependencyError,
    PluginError,
    install_with_dependencies,
)
from oc8.connections.integrations import Integration
from oc8.connections.systems import SystemScope, allowed_scopes, connectable_system
from oc8.connections.tool_connection import tool_connection
from oc8.credentials.enablement import choose_for_department, enable_for_department, grant_to_agent
from oc8.credentials.errors import CredentialCheckFailed
from oc8.credentials.service import CredentialFieldNotSet, create_credential, test_credential
from oc8.models.core import DEPARTMENT_KIND_PERSONAL
from oc8.schemas.dto import CredentialCheckDTO
from oc8.schemas.requests import SetAgentToolAccessRequest, SystemConnectItem


@dataclass(frozen=True)
class PreparedSystem:
    """A system made available for a connect: installed and enabled."""

    integration: Integration
    capa: m.Capa
    version: m.CapaVersion
    installation: m.CapaInstallation
    #: Installed or enabled by this request: its setup runs now, and a
    #: rollback must drop the enable's in-process registration.
    first_connect: bool
    installed_now: bool


@dataclass(frozen=True)
class CreatedLogin:
    """The login a connect created and tested."""

    credential: m.Credential
    connection_id: uuid.UUID | None
    #: The validator's label from the final test ("signed in as ...").
    label: str | None
    #: The caller's own login (an agent in their personal department).
    personal: bool
    #: Whether the capa's setup ran (the first connect of an organisation login).
    setup_ran: bool = False


class SystemTestFailed(Exception):
    """The server's final test of the new login failed: nothing may stay."""

    def __init__(self, check: CredentialCheckDTO, capa: str = "") -> None:
        super().__init__(check.reason or "connection test failed")
        self.check = check
        #: The system whose login failed (a hire may connect several).
        self.capa = capa


def personal_scope(scope: SystemScope, department: m.Department | None) -> bool:
    """`agent` in a personal department: the caller's own login, not a grant."""
    return (
        scope == "agent" and department is not None and department.kind == DEPARTMENT_KIND_PERSONAL
    )


async def _refuse_unless_allowed(
    request: Request,
    db: AsyncSession,
    actor: HumanActor,
    *,
    credential_type: str,
    scope: SystemScope,
    department: m.Department | None,
) -> None:
    """403 `scope_not_allowed` with the refusal when the caller may not connect
    a system of `credential_type` at `scope` in `department`."""
    authority = await authority_for_principal(request, db, actor.principal)
    refusal = (
        await allowed_scopes(
            db,
            authority=authority,
            scope=actor.scope,
            department=department,
            credential_type=credential_type,
        )
    )[scope]
    if refusal is not None:
        raise HTTPException(
            status.HTTP_403_FORBIDDEN, {"code": "scope_not_allowed", "reason": refusal}
        )


async def check_connect_allowed(
    request: Request,
    db: AsyncSession,
    actor: HumanActor,
    *,
    capa: str,
    scope: SystemScope,
    department: m.Department | None,
) -> tuple[DiscoveredPlugin | None, Integration]:
    """The system `capa` stands for, once the caller may connect it at `scope`
    in `department`: 404 for a system the window does not connect, 403
    `scope_not_allowed` with the refusal otherwise. Reads only -- a hire runs
    it for every system before it writes anything; `prepare_system` runs it
    again (and once more under the capa lock)."""
    found = await connectable_system(db, capa)
    credential_type = found[1].credential_type if found is not None else None
    if found is None or credential_type is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "system not available")
    await _refuse_unless_allowed(
        request, db, actor, credential_type=credential_type, scope=scope, department=department
    )
    return found


async def prepare_system(
    request: Request,
    db: AsyncSession,
    actor: HumanActor,
    *,
    capa: str,
    scope: SystemScope,
    department: m.Department | None,
) -> PreparedSystem:
    """The system `capa`, installed and enabled, once the caller may connect it
    at `scope` in `department` (403 `scope_not_allowed` with the refusal
    otherwise, before anything is written; 404 for a system the window does
    not connect). A capa oc8 ships is installed from disk when missing and
    enabled when installed only; one it does not ship must already be
    enabled. An installed capa is never updated.

    The scopes are checked again once the capa row is held (locked, or
    inserted by this request): a concurrent connect of the same system that
    committed a login meanwhile must not leave two logins of the type for
    one department or for all of them -- every unbound agent there would be
    ambiguous. A concurrent first install of the same capa answers 409
    `connect_in_progress`; nothing is written and a retry connects."""
    from oc8.api.v1.capas import _lock_capa

    plugin, integration = await check_connect_allowed(
        request, db, actor, capa=capa, scope=scope, department=department
    )

    tenant_id = actor.principal.tenant_id
    row = await db.scalar(select(m.Capa).where(m.Capa.name == integration.name))
    installed_now = False
    if row is not None:
        row = await _lock_capa(db, tenant_id, row.id)
    elif plugin is not None:
        try:
            # A savepoint: a concurrent first install of the same capa ends
            # in the unique name (or, once it committed, a duplicate
            # version), which answers 409 instead of failing the request.
            async with db.begin_nested():
                installed = await install_with_dependencies(
                    db,
                    tenant_id=tenant_id,
                    found=plugin,
                    origin="local",
                    principal=actor.principal,
                )
        except (IntegrityError, DuplicateVersionError) as exc:
            raise HTTPException(status.HTTP_409_CONFLICT, {"code": "connect_in_progress"}) from exc
        except MissingDependencyError as exc:
            raise HTTPException(status.HTTP_404_NOT_FOUND, str(exc)) from exc
        except PluginError as exc:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, str(exc)) from exc
        assert installed is not None  # the requested plugin is never in `_seen` on entry
        row = await db.get(m.Capa, installed.capa_id)
        installed_now = True
    if row is None or row.current_version_id is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "system not available")
    # Held now: a connect of this system that ran meanwhile has committed.
    assert integration.credential_type is not None
    await _refuse_unless_allowed(
        request,
        db,
        actor,
        credential_type=integration.credential_type,
        scope=scope,
        department=department,
    )
    version = await db.get(m.CapaVersion, row.current_version_id)
    assert version is not None
    installation = await db.scalar(
        select(m.CapaInstallation).where(m.CapaInstallation.capa_id == row.id)
    )
    first_connect = installed_now
    if installation is None or installation.status == "installed":
        # Enabled with what its manifest asks for, as installing from disk
        # does; a deferred permission still waits for its own consent.
        installation = await enable_plugin(
            db,
            tenant_id=tenant_id,
            capa_id=row.id,
            granted_permissions=consent_required(version),
            principal=actor.principal,
        )
        first_connect = True
    if first_connect:
        installation.installed_on_connect_by = actor.member.id
        await db.flush()
        # Installing or enabling grants the manifest's permissions
        # tenant-wide: an admin sees who did it, whichever path connected.
        await append_event(
            db,
            tenant_id=tenant_id,
            actor_type="operator",
            actor_id=actor.member.id,
            category="admin",
            action="capa.installed_on_connect" if installed_now else "capa.enabled_on_connect",
            resource={
                "kind": "capa",
                "id": str(row.id),
                "name": row.name,
                "version": version.semver,
                "installed_now": installed_now,
                "enabled_now": True,
                "granted_permissions": list(installation.granted_permissions),
            },
            principal=actor.principal,
        )
    return PreparedSystem(
        integration=integration,
        capa=row,
        version=version,
        installation=installation,
        first_connect=first_connect,
        installed_now=installed_now,
    )


async def create_system_login(
    db: AsyncSession,
    actor: HumanActor,
    prepared: PreparedSystem,
    *,
    item: SystemConnectItem,
    department: m.Department | None,
    share: bool = True,
    agent: m.Agent | None = None,
) -> CreatedLogin:
    """Create the login, test it on the server (`SystemTestFailed` when the
    test fails), run the capa's setup on its first connect, and -- with
    `share` -- share the login at the item's scope: for the department, for
    every department, or (scope `agent`) for nobody yet: `bind_system_login`
    grants it to the agent. Records `system.connected`, naming `agent` when
    the login is made for one that exists already."""
    from oc8.api.v1.capas import PluginSetupRequest, _login_connection, apply_plugin_setup
    from oc8.api.v1.connections import check_result, free_credential_name

    integration = prepared.integration
    assert integration.credential_type is not None
    tenant_id = actor.principal.tenant_id
    personal = personal_scope(item.scope, department)
    owner = actor.member.id if personal else None
    base = item.name or integration.label
    cred: m.Credential | None = None
    for _attempt in range(5):
        name = await free_credential_name(db, tenant_id, owner, base)
        try:
            # A savepoint: a name taken by a concurrent request since the
            # lookup retries with the next suffix.
            async with db.begin_nested():
                cred = await create_credential(
                    db,
                    tenant_id=tenant_id,
                    name=name,
                    credential_type=integration.credential_type,
                    field_values=item.field_values,
                    owner_member_id=owner,
                )
        except IntegrityError:
            continue
        break
    if cred is None:
        raise HTTPException(status.HTTP_409_CONFLICT, "name already in use")
    try:
        label = await test_credential(db, tenant_id=tenant_id, credential_id=cred.id)
    except (CredentialCheckFailed, CredentialFieldNotSet) as exc:
        raise SystemTestFailed(check_result(exc), capa=item.capa) from exc

    connection_id: uuid.UUID | None = None
    setup_ran = False
    if prepared.first_connect and not personal:
        manifest = parse_manifest(prepared.version.manifest)
        found = _login_connection(manifest, manifest.setup) if manifest.setup else None
        if found is not None and manifest.setup is not None and manifest.setup.mcp is not None:
            values = {found[0].key: str(cred.id)}
            if manifest.setup.mcp.department_field:
                values[manifest.setup.mcp.department_field] = ""
            result = await apply_plugin_setup(
                prepared.capa,
                prepared.version,
                prepared.installation,
                PluginSetupRequest(values=values),
                db,
                actor.principal,
                commit=False,
                share_login=False,
            )
            setup_ran = True
            if result.connection_id is not None:
                connection_id = uuid.UUID(result.connection_id)

    if share:
        if item.scope == "department":
            assert department is not None
            await choose_for_department(db, cred, department.id)
        elif item.scope == "org":
            await enable_for_department(db, cred, None)

    if connection_id is None:
        conn = await tool_connection(
            db, name=integration.tool_key, department_id=None, connected_only=False
        )
        connection_id = conn.id if conn is not None else None
    await append_event(
        db,
        tenant_id=tenant_id,
        actor_type="operator",
        actor_id=actor.member.id,
        category="connection",
        action="system.connected",
        resource={
            "kind": "capa",
            "capa": prepared.capa.name,
            "credential_id": str(cred.id),
            "scope": item.scope,
            "agent_id": str(agent.id) if agent is not None else None,
            "department_id": str(department.id) if department is not None else None,
            "installed_now": prepared.installed_now,
            "setup_ran": setup_ran,
        },
        principal=actor.principal,
    )
    return CreatedLogin(
        credential=cred,
        connection_id=connection_id,
        label=label,
        personal=personal,
        setup_ran=setup_ran,
    )


async def bind_system_login(
    request: Request,
    db: AsyncSession,
    actor: HumanActor,
    prepared: PreparedSystem,
    login: CreatedLogin,
    *,
    agent: m.Agent,
    scope: SystemScope,
) -> None:
    """Bind `agent` to the new login: an organisation login for scope `agent`
    is granted to it alone first, then the agent's access is fixed to the
    login (`PUT /agents/{id}/tool-access/{key}` semantics -- the run's default
    resolver does not read the grant). The caller authorized the agent."""
    from oc8.api.v1.agent_tool_access import save_tool_access

    cred = login.credential
    if scope == "agent" and not login.personal:
        try:
            await grant_to_agent(db, cred, agent)
        except ValueError as exc:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "agent not found") from exc
    await save_tool_access(
        request,
        db,
        actor,
        agent,
        prepared.integration,
        SetAgentToolAccessRequest(
            mode="fixed", credential_id=cred.id, confirm_share=login.personal
        ),
    )


async def forget_if_enabled_now(tenant_id: uuid.UUID, prepared: PreparedSystem | None) -> None:
    """Undo the in-process registration of an enable this request made, for a
    connect whose transaction rolls back. Nothing for a system that was
    enabled before."""
    if prepared is not None and prepared.first_connect:
        await forget_plugin_runtime(tenant_id, prepared.capa.id)


def refuse_duplicate_systems(items: Sequence[SystemConnectItem]) -> None:
    """422 `duplicate_system` for a hire that names one system twice: an
    agent has one login per system. Checked before anything is written."""
    names = [item.capa for item in items]
    if len(names) != len(set(names)):
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, {"code": "duplicate_system"})


@asynccontextmanager
async def hire_connects(tenant_id: uuid.UUID) -> AsyncIterator[list[PreparedSystem]]:
    """The part of a hire that connects systems and everything after it: the
    caller appends each `PreparedSystem` as soon as `prepare_system` returns
    it. A failed test answers 422 `connection_test_failed` naming the system;
    on any failure the enables this hire made are forgotten in process, as
    the transaction that made them rolls back."""
    prepared: list[PreparedSystem] = []
    try:
        yield prepared
    except SystemTestFailed as exc:
        for ready in prepared:
            await forget_if_enabled_now(tenant_id, ready)
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            {
                "code": "connection_test_failed",
                "capa": exc.capa,
                "check": exc.check.model_dump(by_alias=True),
            },
        ) from exc
    except BaseException:
        # BaseException on purpose: a cancelled request rolls back too, and
        # its enables must not stay registered.
        for ready in prepared:
            await forget_if_enabled_now(tenant_id, ready)
        raise

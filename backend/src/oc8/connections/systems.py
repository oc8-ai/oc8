"""The systems the "System verbinden" window offers: where a caller may connect
one (scope rules), which shipped plugin a name stands for, and which login a
context already uses.

Nothing here writes. The rules are decided up front, from the caller's
authority, so the window never offers a scope that would be refused.
"""

from __future__ import annotations

import uuid
from typing import Literal

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m
from oc8.api.deps import agent_write_allowed
from oc8.authz.authority import Authority
from oc8.authz.permissions import DEPARTMENT, INTEGRATION, MANAGE, SECRET, perm
from oc8.authz.scope import DepartmentScope
from oc8.capas.discovery import DiscoveredPlugin, find_plugin
from oc8.capas.loader import TRUSTED
from oc8.capas.manifest import ManifestError, parse_manifest
from oc8.connections.access import department_targets
from oc8.connections.integrations import (
    Integration,
    installed_integrations,
    integration_from_manifest,
)
from oc8.credentials.enablement import enabled_credentials
from oc8.models.core import DEPARTMENT_KIND_PERSONAL

#: Who may use the login: one agent, one department, the whole organisation.
SystemScope = Literal["agent", "department", "org"]

#: Why a scope is not offered. `no_department`: there is no department in
#: the asked-for context (the Connections page) or the agent has none.
ScopeRefusal = Literal[
    "not_allowed",
    "department_has_login",
    "org_has_login",
    "personal_department",
    "no_department",
]

SCOPES: tuple[SystemScope, ...] = ("agent", "department", "org")


def shipped_plugin(name: str) -> DiscoveredPlugin | None:
    """The plugin oc8 ships under `name`: a valid tool pack on disk from a
    trusted source. Only these may be installed as a side effect of a connect;
    an uploaded or store capa never is."""
    found = find_plugin(name)
    if (
        found is None
        or not found.valid
        or found.manifest is None
        or found.type != "tool_pack"
        or found.trust not in TRUSTED
    ):
        return None
    return found


def window_connects(
    integration: Integration, *, shipped: bool, installation_status: str | None
) -> bool:
    """Whether the window connects this system: a login-form system that is
    enabled, or that oc8 ships and that is not installed yet or installed but
    not enabled. A disabled or quarantined install needs an administrator."""
    if integration.kind != "credential":
        return False
    if installation_status == "enabled":
        return True
    return shipped and installation_status in (None, "installed")


async def connectable_system(
    db: AsyncSession, name: str
) -> tuple[DiscoveredPlugin | None, Integration] | None:
    """The system a name stands for, when the window connects it: a login form,
    and not disabled or quarantined in this tenant. A shipped system comes with
    its plugin on disk (it need not be installed); an enabled one an
    administrator installed that oc8 does not ship comes with `None`, and is
    checked through the tenant's own registry."""
    plugin = shipped_plugin(name)
    if plugin is not None and plugin.manifest is not None:
        try:
            integration = integration_from_manifest(parse_manifest(plugin.manifest))
        except ManifestError:
            return None
        if integration is None:
            return None
        installation_status = await db.scalar(
            select(m.CapaInstallation.status)
            .join(m.Capa, m.Capa.id == m.CapaInstallation.capa_id)
            .where(m.Capa.name == name)
            .limit(1)
        )
        if not window_connects(integration, shipped=True, installation_status=installation_status):
            return None
        return plugin, integration
    for item in await installed_integrations(db):
        if item.integration.name == name and item.available:
            if window_connects(item.integration, shipped=False, installation_status="enabled"):
                return None, item.integration
    return None


async def allowed_scopes(
    db: AsyncSession,
    *,
    authority: Authority,
    scope: DepartmentScope,
    department: m.Department | None,
    credential_type: str,
) -> dict[SystemScope, ScopeRefusal | None]:
    """Per scope, `None` when this caller may connect a system of
    `credential_type` there, else why not.

    - `org` needs `secret:manage` and `integration:manage` tenant-wide (what an
      organisation login and its enablement for every department need), and
      no organisation-wide login of the type yet.
    - `department` needs `department:manage` tenant-wide, a department that is
      not personal, and no login of the type enabled directly for it yet.
      Without a department in the context it is offered: the window asks.
    - `agent` needs the right to write agents of the department.

    A second login of a type in a department, or organisation-wide, would make
    every unbound agent there "ambiguous", so it is refused up front."""
    wide = authority.tenant_wide
    out: dict[SystemScope, ScopeRefusal | None] = {}

    if perm(SECRET, MANAGE) not in wide or perm(INTEGRATION, MANAGE) not in wide:
        out["org"] = "not_allowed"
    elif await _has_login(db, credential_type, all_departments=True):
        out["org"] = "org_has_login"
    else:
        out["org"] = None

    personal = department is not None and department.kind == DEPARTMENT_KIND_PERSONAL
    if personal:
        out["department"] = "personal_department"
    elif perm(DEPARTMENT, MANAGE) not in wide:
        out["department"] = "not_allowed"
    elif department is not None and await _has_login(
        db, credential_type, department_id=department.id
    ):
        out["department"] = "department_has_login"
    else:
        out["department"] = None

    if department is None:
        out["agent"] = "no_department"
    elif agent_write_allowed(
        kind=department.kind, department_id=department.id, scope=scope, authority=authority
    ):
        out["agent"] = None
    else:
        out["agent"] = "not_allowed"
    return {key: out[key] for key in SCOPES}


async def _has_login(
    db: AsyncSession,
    credential_type: str,
    *,
    all_departments: bool = False,
    department_id: uuid.UUID | None = None,
) -> bool:
    """An organisation login of the type that is enabled for every department
    (`all_departments`) or directly for `department_id`."""
    stmt = select(m.Credential.id).where(
        m.Credential.credential_type == credential_type, m.Credential.owner_member_id.is_(None)
    )
    if all_departments:
        stmt = stmt.where(m.Credential.all_departments.is_(True))
    else:
        stmt = stmt.where(
            m.Credential.id.in_(
                select(m.CredentialDepartment.credential_id).where(
                    m.CredentialDepartment.department_id == department_id
                )
            )
        )
    return (await db.execute(stmt.limit(1))).first() is not None


def _scope_of(cred: m.Credential, granted: frozenset[uuid.UUID] = frozenset()) -> SystemScope:
    """Who uses a login: a personal one is its owner's agent's, an
    organisation one granted to the agent alone (`granted`, its
    `credential_agent` links) is that agent's, one enabled for every
    department is the organisation's, else a department's."""
    if cred.owner_member_id is not None or cred.id in granted:
        return "agent"
    return "org" if cred.all_departments else "department"


async def connected_scope(
    db: AsyncSession,
    *,
    integration: Integration,
    agent: m.Agent | None,
    department: m.Department | None,
) -> tuple[SystemScope | None, uuid.UUID | None]:
    """The login this context would use for the system, and its scope.

    With an agent: its own fixed access first, then the logins granted to it
    alone, then those its department set up. With a department only: the
    logins enabled for it. With neither: the logins enabled for every
    department. `(None, None)` when there is none
    (and for a system that signs in by OAuth, which has no login form)."""
    credential_type = integration.credential_type
    if credential_type is None:
        return None, None

    if agent is not None:
        granted = frozenset(
            (
                await db.execute(
                    select(m.CredentialAgent.credential_id).where(
                        m.CredentialAgent.agent_id == agent.id
                    )
                )
            )
            .scalars()
            .all()
        )
        fixed = await db.scalar(
            select(m.Credential)
            .join(m.AgentToolAccess, m.AgentToolAccess.credential_id == m.Credential.id)
            .where(
                m.AgentToolAccess.agent_id == agent.id,
                m.AgentToolAccess.tool_key == integration.tool_key,
                m.AgentToolAccess.mode == "fixed",
                m.Credential.credential_type == credential_type,
            )
        )
        if fixed is not None:
            return _scope_of(fixed, granted), fixed.id
        targets = await department_targets(db, agent, integration.tool_key)
        if targets:
            rows = {
                c.id: c
                for c in (
                    await db.execute(
                        select(m.Credential).where(
                            m.Credential.id.in_(targets),
                            m.Credential.credential_type == credential_type,
                        )
                    )
                )
                .scalars()
                .all()
            }
            for target in targets:
                if target in rows:
                    return _scope_of(rows[target], granted), target
        return None, None

    if department is not None:
        logins = await enabled_credentials(
            db, credential_type=credential_type, department_id=department.id
        )
    else:
        logins = list(
            (
                await db.execute(
                    select(m.Credential)
                    .where(
                        m.Credential.credential_type == credential_type,
                        m.Credential.owner_member_id.is_(None),
                        m.Credential.all_departments.is_(True),
                    )
                    .order_by(m.Credential.created_at, m.Credential.name, m.Credential.id)
                )
            )
            .scalars()
            .all()
        )
    if not logins:
        return None, None
    return _scope_of(logins[0]), logins[0].id

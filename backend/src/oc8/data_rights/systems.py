"""Whose the releases under a system's name are.

A release names its system by `McpConnection.name`, which is not unique and
can be given away. So a name with releases passes to no other system, and
releases go when nothing of that name is left. Everything that names, renames
or removes a connection goes through here first and thereby waits for a
release being saved for the same name (`releases.lock_systems`).
"""

from __future__ import annotations

import uuid
from collections.abc import Collection, Mapping
from typing import TYPE_CHECKING, Any

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m
from oc8.connections.tool_connection import not_retired
from oc8.data_rights.releases import agent_set, audit_change, lock_systems

if TYPE_CHECKING:
    from oc8.auth import Principal


class SystemNameTaken(Exception):
    """The name belongs to a system with releases."""

    def __init__(self, name: str) -> None:
        super().__init__(f"the name {name!r} is taken by a system with data releases")


async def claim_name(db: AsyncSession, *, tenant_id: uuid.UUID, name: str) -> None:
    """Before a person gives a connection `name`: refused (`SystemNameTaken`)
    when anything is released under it, also beside a connection that has it."""
    await lock_systems(db, tenant_id, {name})
    if await _released(db, tenant_id, {name}):
        raise SystemNameTaken(name)


async def claim_capa_names(
    db: AsyncSession, *, tenant_id: uuid.UUID, capa: str, manifest: Mapping[str, Any]
) -> None:
    """Before the capa is installed, enabled or set up with `manifest`, which
    names its connections: refused (`SystemNameTaken`) for a released name
    that is not the capa's already. It is the capa's when a connection it made
    has it; without one, when an installed version of it declares the name and
    no other connection or capa lays claim to it."""
    names = _declared(manifest)
    if not names:
        return
    await lock_systems(db, tenant_id, names)
    for name in sorted(await _released(db, tenant_id, names)):
        makers = {_maker(conn)[0] for conn in await _connections(db, tenant_id, name)}
        if capa in makers:
            continue
        if makers or await _declaring(db, tenant_id, name) != {capa}:
            raise SystemNameTaken(name)


async def withdraw_unless_named(
    db: AsyncSession, *, principal: Principal, name: str, deleted: m.McpConnection | None = None
) -> None:
    """After a connection lost `name`: withdraw everything released under it
    when no connection has it any more. A `deleted` one is missed only when
    its capa would not make it again on the next use. The caller holds the
    name (`lock_systems`) and has flushed its change."""
    tenant_id = principal.tenant_id
    if await _connections(db, tenant_id, name):
        return
    if deleted is not None and await _made_again(db, tenant_id, deleted):
        return
    released = (
        await db.execute(
            delete(m.DataAreaRelease)
            .where(m.DataAreaRelease.tenant_id == tenant_id, m.DataAreaRelease.tool_key == name)
            .returning(m.DataAreaRelease.department_id, m.DataAreaRelease.area)
        )
    ).tuples()
    departments: dict[uuid.UUID, set[str]] = {}
    for department_id, area in released:
        departments.setdefault(department_id, set()).add(area)
    through = (
        await db.execute(
            delete(m.AgentDataRelease)
            .where(m.AgentDataRelease.tenant_id == tenant_id, m.AgentDataRelease.tool_key == name)
            .returning(
                m.AgentDataRelease.agent_id,
                m.AgentDataRelease.area,
                m.AgentDataRelease.department_id,
            )
        )
    ).tuples()
    agents: dict[uuid.UUID, set[tuple[str, uuid.UUID | None]]] = {}
    for agent_id, area, audience in through:
        agents.setdefault(agent_id, set()).add((area, audience))
    if not departments and not agents:
        return
    member_id = await _member_id(db, principal)
    for department_id, areas in departments.items():
        await audit_change(
            db,
            principal,
            member_id,
            "data_rights.department_changed",
            {
                "department_id": str(department_id),
                "tool_key": name,
                "before": sorted(areas),
                "after": [],
            },
        )
    for agent_id, rows in agents.items():
        await audit_change(
            db,
            principal,
            member_id,
            "data_rights.agent_changed",
            {
                "agent_id": str(agent_id),
                "tool_key": name,
                "before": agent_set(rows),
                "after": agent_set(set()),
            },
        )


async def _released(db: AsyncSession, tenant_id: uuid.UUID, names: Collection[str]) -> set[str]:
    return {
        *await db.scalars(
            select(m.DataAreaRelease.tool_key).where(
                m.DataAreaRelease.tenant_id == tenant_id, m.DataAreaRelease.tool_key.in_(names)
            )
        ),
        *await db.scalars(
            select(m.AgentDataRelease.tool_key).where(
                m.AgentDataRelease.tenant_id == tenant_id, m.AgentDataRelease.tool_key.in_(names)
            )
        ),
    }


async def _connections(db: AsyncSession, tenant_id: uuid.UUID, name: str) -> list[m.McpConnection]:
    return list(
        await db.scalars(
            select(m.McpConnection).where(
                m.McpConnection.tenant_id == tenant_id,
                m.McpConnection.name == name,
                not_retired(),
            )
        )
    )


def _maker(conn: m.McpConnection) -> tuple[str, str]:
    """The capa and its connection key a row was made from; empty for a server
    added by hand."""
    config = conn.config if isinstance(conn.config, dict) else {}
    return str(config.get("_plugin_name") or ""), str(config.get("_connection_key") or "")


def _declared(manifest: Mapping[str, Any]) -> set[str]:
    """Every name the manifest gives a connection: the tool pack's on
    enabling, the setup form's when it is submitted."""
    pack = manifest.get("tool_pack") or {}
    setup = (manifest.get("setup") or {}).get("mcp") or {}
    found = [*(conn.get("name") for conn in pack.get("connections") or []), setup.get("name")]
    return {name for name in found if name}


async def _declaring(
    db: AsyncSession, tenant_id: uuid.UUID, name: str, *, enabled: bool = False
) -> set[str]:
    """The capas with an installed version, or with `enabled` whose version in
    use, names a connection so."""
    query = select(m.Capa.name, m.CapaVersion.manifest).where(m.Capa.tenant_id == tenant_id)
    if enabled:
        query = (
            query.join(m.CapaVersion, m.CapaVersion.id == m.Capa.current_version_id)
            .join(m.CapaInstallation, m.CapaInstallation.capa_id == m.Capa.id)
            .where(m.CapaInstallation.status == "enabled")
        )
    else:
        query = query.join(m.CapaVersion, m.CapaVersion.capa_id == m.Capa.id)
    rows = (await db.execute(query)).tuples()
    return {capa for capa, manifest in rows if name in _declared(manifest)}


async def _made_again(db: AsyncSession, tenant_id: uuid.UUID, conn: m.McpConnection) -> bool:
    """Whether the next use of the name makes this very system's row again,
    from its enabled capa's manifest."""
    from oc8.connections.integrations import enabled_tool_pack_connection

    template = await enabled_tool_pack_connection(db, conn.name)
    if template is None or (template[0].name, template[1].key) != _maker(conn):
        return False
    # Two enabled capas with the name: either could make it.
    return await _declaring(db, tenant_id, conn.name, enabled=True) == {template[0].name}


async def _member_id(db: AsyncSession, principal: Principal) -> uuid.UUID | None:
    """Attribution only: a token that is nobody's still withdraws."""
    from oc8.authz.scope import scope_for_principal

    try:
        member, _scope = await scope_for_principal(db, principal, upsert=True)
    except PermissionError:
        return None
    return member.id if member is not None else None

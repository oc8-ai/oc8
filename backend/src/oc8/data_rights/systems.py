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
from oc8.data_rights.releases import (
    agent_set,
    audit_change,
    live_connections,
    lock_systems,
    system_of,
)

if TYPE_CHECKING:
    from oc8.auth import Principal


class SystemNameTaken(Exception):
    """The name belongs to a system with releases."""

    def __init__(self, name: str) -> None:
        super().__init__(
            f"the name {name!r} is taken by a system with data releases; "
            "withdraw the releases or rename the other server first"
        )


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
    # In one go with the names its connections have: a setup may take one of
    # them back, and two that took theirs one by one could deadlock.
    held = await db.scalars(
        select(m.McpConnection.name).where(
            m.McpConnection.tenant_id == tenant_id,
            m.McpConnection.config["_plugin_name"].astext == capa,
        )
    )
    await lock_systems(db, tenant_id, {*names, *held})
    for name in sorted(await _released(db, tenant_id, names)):
        makers = {system_of(conn)[0] for conn in await live_connections(db, tenant_id, name)}
        if capa in makers:
            continue
        if makers or await _declaring(db, tenant_id, name) != {capa}:
            raise SystemNameTaken(name)


async def withdraw_unless_kept(
    db: AsyncSession,
    *,
    principal: Principal,
    name: str,
    conn: m.McpConnection,
    deleted: bool = False,
) -> None:
    """After `conn` lost `name`: withdraw everything released under it unless
    its system still has the name. Another system left with the name does not
    inherit what may have been the first one's. A `deleted` row is not missed
    when its capa makes it again on the next use. The caller holds the name
    (`lock_systems`) and has flushed its change."""
    left = await live_connections(db, principal.tenant_id, name)
    if system_of(conn) in {system_of(row) for row in left}:
        return
    if deleted and not left and await _made_again(db, principal.tenant_id, conn):
        return
    await withdraw(db, tenant_id=principal.tenant_id, name=name, principal=principal)


def same_target(conn: m.McpConnection, before: Mapping[str, Any], after: Mapping[str, Any]) -> bool:
    """Whether a changed config still reaches the same server. What a server
    added by hand is told in plain settings may be its address; a capa's
    settings are its login, and secrets are never a target."""
    keys = ["command", "args"] if system_of(conn)[0] else ["command", "args", "env"]
    return all((before.get(key) or None) == (after.get(key) or None) for key in keys)


async def withdraw(
    db: AsyncSession, *, tenant_id: uuid.UUID, name: str, principal: Principal | None
) -> None:
    """Withdraw everything released under the name, with the events a
    withdrawal by hand leaves. `principal` None: the system's own upkeep."""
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
    member_id = await _member_id(db, principal) if principal is not None else None
    for department_id, areas in departments.items():
        await audit_change(
            db,
            tenant_id,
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
            tenant_id,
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
    if template is None or (template[0].name, template[1].key) != system_of(conn):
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

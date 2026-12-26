"""Whose the releases under a system's name are.

A release names its system by `McpConnection.name`, which is not unique and
can be given away. So a name with releases passes to no other system, and
releases go when nothing of that name is left. Everything that names, renames
or removes a connection goes through here first and thereby waits for a
release being saved for the same name (`releases.lock_systems`).

Nor do they pass to another server under the same name. A shipped capa is
trusted to stay the system it is while it starts what is on disk; any other
connection is where it points (`target_of`), and a new target withdraws.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Collection, Mapping
from typing import TYPE_CHECKING, Any

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m
from oc8.data_rights.areas import CUSTOM_CAPA_KEY
from oc8.data_rights.releases import (
    agent_set,
    audit_change,
    live_connections,
    lock_systems,
    system_of,
)
from oc8.net.outbound import join_tool_url, tool_origin

if TYPE_CHECKING:
    from oc8.auth import Principal


class SystemNameTaken(Exception):
    """The name belongs to a system with releases."""

    #: How the app knows the refusal, to say it in the person's language.
    code = "system_name_taken"

    def __init__(self, name: str) -> None:
        super().__init__(
            f"data of another system is released under the name {name!r}; "
            "give your own server another name, or withdraw those releases first"
        )
        self.name = name

    def body(self) -> dict[str, Any]:
        """The answer of every route that names a connection."""
        return {"detail": str(self), "code": self.code, "name": self.name}


async def claim_name(db: AsyncSession, *, tenant_id: uuid.UUID, name: str) -> None:
    """Before a person gives a connection `name`: refused (`SystemNameTaken`)
    when anything is released under it, also beside a connection that has it."""
    await lock_systems(db, tenant_id, {name})
    if await _released(db, tenant_id, {name}):
        raise SystemNameTaken(name)


async def claim_capa_names(
    db: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    capa: str,
    manifest: Mapping[str, Any],
    principal: Principal | None = None,
    confirmed: Collection[str] = (),
) -> None:
    """Before the capa is installed, enabled or set up with `manifest`, which
    names its connections: refused (`SystemNameTaken`) for a released name
    that is not the capa's already. It is the capa's when a connection it made
    has it; without one, when an installed version of it declares the name and
    no other connection or capa lays claim to it. Refused as well for a name
    another system lost and rules still use (`lost_names.claim_for_capa`), as
    far as `principal` may be told, unless it is `confirmed`."""
    from oc8.data_rights.lost_names import claim_for_capa, lost_now

    names = _declared(manifest)
    if not names:
        return
    before = await lost_now(db, tenant_id, names)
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
    await claim_for_capa(
        db,
        tenant_id=tenant_id,
        capa=capa,
        manifest=manifest,
        principal=principal,
        confirmed=confirmed,
        before=before,
    )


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
    if not deleted:
        from oc8.world.sources import follow

        # Whoever keeps the releases: they are not of this connection's records.
        await follow(db, conn, principal=principal, renamed=True)
    if not await _kept_without(db, conn, name, deleted=deleted):
        await withdraw(db, tenant_id=principal.tenant_id, name=name, principal=principal)


async def lost_on_delete(db: AsyncSession, conn: m.McpConnection) -> bool:
    """Whether deleting `conn` would withdraw what is released under its name:
    what `withdraw_unless_kept` then does, to warn before."""
    return not await _kept_without(db, conn, conn.name, deleted=True)


async def _kept_without(
    db: AsyncSession, conn: m.McpConnection, name: str, *, deleted: bool
) -> bool:
    """Whether the system of `conn` still has `name` once `conn` has not."""
    left = [row for row in await live_connections(db, conn.tenant_id, name) if row.id != conn.id]
    if system_of(conn) in {system_of(row) for row in left}:
        return True
    return deleted and not left and await _made_again(db, conn.tenant_id, conn)


def is_shipped(conn: m.McpConnection) -> bool:
    """Whether a capa on disk made the connection. Whatever its row says of
    itself, one that is not on disk is only what somebody typed in."""
    from oc8.capas.discovery import find_plugin

    config = conn.config if isinstance(conn.config, dict) else {}
    capa = str(config.get("_plugin_name") or "")
    return bool(capa) and config.get(CUSTOM_CAPA_KEY) is not True and find_plugin(capa) is not None


def target_of(conn: m.McpConnection) -> frozenset[str]:
    """Which server the connection reaches, to compare. Its plain settings
    may be the address, and so may a secret one: the names of those count,
    their values are never read. A shipped capa's settings are its login."""
    return _target(conn.config or {}, conn.server_url, conn.transport, whole=not is_shipped(conn))


def same_tool(a: m.McpConnection, b: m.McpConnection) -> bool:
    """Whether the rows are one tool of the organisation, as each department
    may have its own of it: one name, and one system. That is the shipped capa
    and its key, whose settings are only a login, or else where it points. The
    name counts because one capa may be connected twice, side by side."""
    if a.name != b.name or is_shipped(a) != is_shipped(b):
        return False
    return system_of(a) == system_of(b) if is_shipped(a) else target_of(a) == target_of(b)


def _target(
    config: Mapping[str, Any], server_url: Any = None, transport: Any = None, *, whole: bool = True
) -> frozenset[str]:
    """`whole`: one part, which differs when anything does. Otherwise what a
    shipped capa declares of itself, each to be found on disk on its own: an
    update does not carry all of it onto a row."""
    launch = [config.get("command") or None, config.get("args") or None]
    requirements = config.get("requirements") or None
    if not whole:
        parts = {"launch": launch, "requirements": requirements, "server_url": server_url or None}
        return frozenset(_dump([key, part]) for key, part in parts.items())
    env, secret_env = config.get("env") or None, config.get("secret_env")
    secret_names = sorted(map(str, secret_env)) if isinstance(secret_env, dict) else []
    elsewhere = _other_servers(config, server_url) if transport == "manual_http" else []
    parts_of_one = [server_url or None, transport or None, *launch, requirements, env]
    return frozenset({_dump([*parts_of_one, secret_names, elsewhere])})


def _dump(value: Any) -> str:
    return json.dumps(value, sort_keys=True, default=str)


def _other_servers(config: Mapping[str, Any], server_url: Any) -> list[str]:
    """Where an HTTP API's tools go that leave its base URL's origin. Refused
    today (`server_address_problem`), but one may be stored."""
    base, tools = str(server_url or ""), config.get("http_tools")
    found = set()
    for tool in tools if isinstance(tools, list) else []:
        template = str(tool.get("url_template") or "") if isinstance(tool, dict) else ""
        origin = tool_origin(base, template)
        if origin is None:
            found.add(join_tool_url(base, template))
        elif origin != tool_origin(base):
            found.add(_dump(origin))
    return sorted(found)


def on_disk(conn: m.McpConnection) -> frozenset[str]:
    """What the shipped capa on disk declares for its connection."""
    from oc8.capas.discovery import find_plugin

    capa, key = system_of(conn)
    found = find_plugin(capa)
    manifest = (found.manifest if found is not None else None) or {}
    parts: set[str] = set()
    for declared in (manifest.get("tool_pack") or {}).get("connections") or []:
        if declared.get("key", "default") == key:
            config = declared.get("config") or {}
            parts |= _target(config, declared.get("server_url"), whole=False)
    setup = (manifest.get("setup") or {}).get("mcp") or {}
    if setup.get("connection_key", "default") == key:
        parts |= _target(setup, whole=False)
    return frozenset(parts)


def same_target(conn: m.McpConnection, before: Mapping[str, Any], after: Mapping[str, Any]) -> bool:
    """Whether a config changed by hand still reaches the same server."""
    whole = not is_shipped(conn)
    was, now = (
        _target(config, conn.server_url, conn.transport, whole=whole) for config in (before, after)
    )
    return was == now


async def known_targets(db: AsyncSession, conn: m.McpConnection, name: str) -> set[str]:
    """The targets the connection's system has under `name` now."""
    rows = await live_connections(db, conn.tenant_id, name)
    return {part for row in rows if system_of(row) == system_of(conn) for part in target_of(row)}


async def withdraw_if_new_target(
    db: AsyncSession, *, principal: Principal | None, conn: m.McpConnection, known: set[str]
) -> None:
    """After a capa's connection was made or changed: withdraw what is released
    under its name unless its target is one the system had (`known`), or for a
    shipped capa the one on disk: a version that only used its name could be
    installed once. The map is emptied when the records are at another place now,
    whether or not the releases stay (`world.sources.place_of`)."""
    from oc8.world.sources import follow

    # Before the map. Mostly held already.
    await lock_systems(db, conn.tenant_id, {conn.name})
    await follow(db, conn, principal=principal)
    if _is_new_target(conn, known):
        await withdraw(db, tenant_id=conn.tenant_id, name=conn.name, principal=principal)


def _is_new_target(conn: m.McpConnection, known: set[str]) -> bool:
    new = target_of(conn) - known
    return bool(new) and not (is_shipped(conn) and new <= on_disk(conn))


async def add_made_by_a_call(db: AsyncSession, conn: m.McpConnection) -> None:
    """Store a row a call or run made from its capa's manifest. Without
    another row, what is released was released for that manifest. Whoever makes
    it asks `lost_names.may_be_made` first."""
    from oc8.data_rights.lost_names import came_back

    known = await known_targets(db, conn, conn.name)
    db.add(conn)
    await db.flush()
    # Nothing of it is in the map yet. The name is held only for a withdrawal: a run may
    # keep its transaction to its end.
    if known and _is_new_target(conn, known):
        await lock_systems(db, conn.tenant_id, {conn.name})
        await withdraw(db, tenant_id=conn.tenant_id, name=conn.name, principal=None)
    await came_back(db, conn)


async def withdraw_for_new_version(
    db: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    principal: Principal | None,
    before: Mapping[str, Any],
    after: Mapping[str, Any],
) -> None:
    """When a capa that is not shipped gets another version: withdraw what is
    released under the names whose target it changes, before any connection has
    the new one. The caller holds the names (`claim_capa_names`)."""
    old, new = declared_targets(before), declared_targets(after)
    for name in sorted(new):
        if old.get(name) != new[name]:
            await withdraw(db, tenant_id=tenant_id, name=name, principal=principal)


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
    member_id = await member_of(db, principal) if principal is not None else None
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


def declared_targets(manifest: Mapping[str, Any]) -> dict[str, set[str]]:
    """Per name (`_declared`), the targets the manifest gives it."""
    pack = manifest.get("tool_pack") or {}
    setup = (manifest.get("setup") or {}).get("mcp") or {}
    found: dict[str, set[str]] = {}
    for conn in pack.get("connections") or []:
        target = _target(conn.get("config") or {}, conn.get("server_url"), conn.get("transport"))
        # A login's fields may hold the address, as a setup's below.
        asks = [conn.get("credential_type") or None, conn.get("credential_env_fields") or None]
        found.setdefault(conn.get("name"), set()).update(target, {_dump(asks)})
    if setup.get("name"):
        asks = [setup.get("env_fields") or None, setup.get("secret_env_fields") or None]
        found.setdefault(setup["name"], set()).update(_target(setup), {_dump(asks)})
    return found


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
    made = template[1]
    whole = not is_shipped(conn)
    if _target(made.config, made.server_url, made.transport, whole=whole) != target_of(conn):
        # An update leaves a shipped capa's own row behind what is on disk.
        if whole or not _target(made.config, made.server_url, whole=False) <= on_disk(conn):
            return False
    # Two enabled capas with the name: either could make it.
    return await _declaring(db, tenant_id, conn.name, enabled=True) == {template[0].name}


async def member_of(db: AsyncSession, principal: Principal) -> uuid.UUID | None:
    """Attribution only: a token that is nobody's still withdraws."""
    from oc8.authz.scope import scope_for_principal

    try:
        member, _scope = await scope_for_principal(db, principal, upsert=True)
    except PermissionError:
        return None
    return member.id if member is not None else None

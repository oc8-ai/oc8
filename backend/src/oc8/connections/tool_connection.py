"""The one connection row of a tool (unified connections design, "Storage").

A tool has one `McpConnection` per tenant: the bridge definition, in no
department and pinned to no login. Which login it runs with is decided by
`connections.login.resolve_login`, and whether an agent or a person reaches
the tool at all by the frame policy (`authz.pdp.reachable_connections`) --
never by the department a row happens to carry.

Until a tenant's per-department setups are consolidated, a department still
owns its own row of the tool (with the login values copied into it): that
row keeps serving the department, so nothing stops working before the
consolidation ran. A department-less row that is no integration (a custom
server registered before it was given a department) is returned too -- the
Copilot reaches it through a department policy -- but an agent's run does not
until it is bound to a department (`usable.needs_department`); callers on an
agent's path check that.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterable, Mapping, Sequence
from typing import Any

from sqlalchemy import ColumnElement, select
from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m
from oc8.data_rights.areas import CUSTOM_CAPA_KEY
from oc8.ids import uuid_or_none
from oc8.runtime.run_context import merge_context

#: Config key of a row consolidation took out of use while a run still named
#: it: the id of the tool row that replaced it. Such a row is never a tool
#: row; it is deleted once no unfinished run names it.
RETIRED_KEY = "_retired_into"
#: Config key on a tool row: the ids of the rows folded into it.
FOLDED_KEY = "_consolidated_from"
#: Run-context key: the ids of the connections the run had connected, in any of
#: its legs (`note_connected`).
CONNECTED_KEY = "connected_systems"


def not_retired() -> ColumnElement[bool]:
    retired: ColumnElement[bool] = m.McpConnection.config.has_key(RETIRED_KEY)
    return ~retired


def _department_list(
    department_id: uuid.UUID | Sequence[uuid.UUID] | None,
) -> list[uuid.UUID]:
    if department_id is None:
        return []
    if isinstance(department_id, uuid.UUID):
        return [department_id]
    return list(department_id)


async def _pick(
    db: AsyncSession,
    *,
    names: Sequence[str],
    department_ids: Sequence[uuid.UUID],
    connected_only: bool,
) -> dict[str, m.McpConnection]:
    if not names:
        return {}
    where = [
        m.McpConnection.name.in_(list(names)),
        m.McpConnection.credential_id.is_(None),
        not_retired(),
    ]
    if connected_only:
        where.append(m.McpConnection.connected.is_(True))
    placed: ColumnElement[bool] = m.McpConnection.department_id.is_(None)
    if department_ids:
        placed = placed | m.McpConnection.department_id.in_(list(department_ids))
    rows = (
        (
            await db.execute(
                select(m.McpConnection)
                .execution_options(populate_existing=True)
                .where(*where, placed)
                .order_by(m.McpConnection.created_at, m.McpConnection.id)
            )
        )
        .scalars()
        .all()
    )
    own: dict[str, m.McpConnection] = {}
    shared: dict[str, m.McpConnection] = {}
    for row in rows:
        if row.department_id is not None:
            # Unconsolidated: the department's own row, oldest first.
            own.setdefault(row.name, row)
        else:
            shared.setdefault(row.name, row)
    return {name: own.get(name) or shared[name] for name in names if name in own or name in shared}


async def tool_connection(
    db: AsyncSession,
    *,
    name: str,
    department_id: uuid.UUID | Sequence[uuid.UUID] | None,
    connected_only: bool = True,
) -> m.McpConnection | None:
    """The tool's connection row: the tenant's department-less row of `name`;
    while the tenant is unconsolidated, the row `department_id` (or the oldest
    of several departments') still owns. Rows pinned to one login are never
    the tool row. `connected_only=False` also returns a row nobody tested yet
    (an integration's materialised row starts unconnected)."""
    found = await _pick(
        db,
        names=[name],
        department_ids=_department_list(department_id),
        connected_only=connected_only,
    )
    return found.get(name)


async def tool_connections(
    db: AsyncSession,
    *,
    names: Iterable[str],
    department_id: uuid.UUID | Sequence[uuid.UUID] | None,
    connected_only: bool = True,
) -> list[m.McpConnection]:
    """`tool_connection` for each of `names` that has one, in `names` order
    (duplicates once)."""
    wanted = list(dict.fromkeys(names))
    found = await _pick(
        db,
        names=wanted,
        department_ids=_department_list(department_id),
        connected_only=connected_only,
    )
    return [found[name] for name in wanted if name in found]


async def tool_names(db: AsyncSession, *, department_id: uuid.UUID | None) -> list[str]:
    """Every tool name a row exists for that `tool_connection` could return
    for `department_id` (the department's own rows and the shared ones),
    sorted."""
    placed: ColumnElement[bool] = m.McpConnection.department_id.is_(None)
    if department_id is not None:
        placed = placed | (m.McpConnection.department_id == department_id)
    names = (
        await db.execute(
            select(m.McpConnection.name)
            .where(placed, m.McpConnection.credential_id.is_(None), not_retired())
            .distinct()
        )
    ).scalars()
    return sorted(set(names))


async def unconsolidated_connection(
    db: AsyncSession, *, department_id: uuid.UUID | None, fresh: bool = False
) -> m.McpConnection | None:
    """The oldest connected row a department still owns (no login pin): the
    run's primary connection for a department set up before consolidation,
    or a custom server bound to it. None once its tools are shared rows --
    those reach a run through the policy (`runtime_env.integration_connections`).

    `fresh`: the row as stored now, even when the session loaded it before."""
    if department_id is None:
        return None
    row: m.McpConnection | None = await db.scalar(
        select(m.McpConnection)
        .where(
            m.McpConnection.department_id == department_id,
            m.McpConnection.connected.is_(True),
            m.McpConnection.credential_id.is_(None),
        )
        .order_by(m.McpConnection.created_at, m.McpConnection.id)
        .limit(1)
        .execution_options(populate_existing=fresh)
    )
    return row


def without_reserved(config: dict[str, Any]) -> dict[str, Any]:
    """`config` without the keys only the server writes (`RETIRED_KEY`,
    `FOLDED_KEY`, `CUSTOM_CAPA_KEY`): a manifest, a setup or a copy of another
    row never carries them onto a row."""
    reserved = (RETIRED_KEY, FOLDED_KEY, CUSTOM_CAPA_KEY)
    return {k: v for k, v in config.items() if k not in reserved}


def _is_tool_row(row: m.McpConnection, *, tenant_id: uuid.UUID, name: str | None) -> bool:
    """A successor a run may be redirected to: a shared tool row of the same
    tenant (no department, no login, not retired) and, when known, of the
    same tool name."""
    cfg = row.config if isinstance(row.config, dict) else {}
    return (
        row.tenant_id == tenant_id
        and row.department_id is None
        and row.credential_id is None
        and RETIRED_KEY not in cfg
        and (name is None or row.name == name)
    )


async def replacement_of(db: AsyncSession, conn_id: uuid.UUID) -> m.McpConnection | None:
    """The row in the place of `conn_id` now, as stored: itself, or what it was
    retired into, however often. None when that is gone, or nowhere.

    To compare rows, not to work on one: that is `connection_for_context`,
    which redirects a run only to a tool row. It is a copy with only what
    `data_rights.systems.same_tool` compares and whether it is connected, in
    no session: read into the session, it would change under whoever holds the
    row, between the check of a call and the call."""
    row = m.McpConnection
    read = (
        row.id,
        row.tenant_id,
        row.name,
        row.config,
        row.server_url,
        row.transport,
        row.connected,
    )
    seen: set[uuid.UUID] = set()
    following: uuid.UUID | None = conn_id
    while following is not None and following not in seen:
        seen.add(following)
        stored = (await db.execute(select(*read).where(row.id == following))).one_or_none()
        if stored is None:
            return None
        cfg = stored.config if isinstance(stored.config, dict) else {}
        if RETIRED_KEY not in cfg:
            return m.McpConnection(**stored._mapping)
        following = uuid_or_none(cfg[RETIRED_KEY])
    return None


async def connection_for_context(
    db: AsyncSession, raw_id: object, *, fresh: bool = False
) -> m.McpConnection | None:
    """The row a run's `context` names (`mcp_connection_id`, an entry of
    `mcp_connection_ids`), following consolidation: a retired row leads to the
    tool row that replaced it (same tenant, same tool name), and a row already
    removed to the tool row it was folded into -- only when that is the tool's
    one row (the oldest shared row of its name), so a marker on any other row
    redirects nothing. None when the id names nothing (or is unreadable).

    `fresh`: the rows as stored now, even when the session loaded them
    before (`db.get` otherwise answers from the identity map)."""
    try:
        conn_id = raw_id if isinstance(raw_id, uuid.UUID) else uuid.UUID(str(raw_id))
    except ValueError:
        return None
    row = await db.get(m.McpConnection, conn_id, populate_existing=fresh)
    if row is not None:
        cfg = row.config if isinstance(row.config, dict) else {}
        successor_id = cfg.get(RETIRED_KEY)
        if not successor_id:
            return row
        try:
            successor = await db.get(
                m.McpConnection, uuid.UUID(str(successor_id)), populate_existing=fresh
            )
        except ValueError:
            return None
        if successor is None or not _is_tool_row(successor, tenant_id=row.tenant_id, name=row.name):
            return None
        return successor
    found = list(
        (
            await db.execute(
                select(m.McpConnection)
                .where(m.McpConnection.config.contains({FOLDED_KEY: [str(conn_id)]}))
                .limit(2)
                .execution_options(populate_existing=fresh)
            )
        ).scalars()
    )
    if len(found) != 1:
        return None
    candidate = found[0]
    if not _is_tool_row(candidate, tenant_id=candidate.tenant_id, name=None):
        return None
    # Fresh whatever `fresh` says: `_pick` always reads past the identity map.
    tool_row = await tool_connection(
        db, name=candidate.name, department_id=None, connected_only=False
    )
    return candidate if tool_row is not None and tool_row.id == candidate.id else None


async def connections_of_context(
    db: AsyncSession, context: Mapping[str, Any]
) -> list[m.McpConnection]:
    """The rows a run's context binds it to by id (`connection_for_context`),
    each once: its `mcp_connection_ids`, else its `mcp_connection_id`."""
    ids = context.get("mcp_connection_ids")
    if not (isinstance(ids, list) and ids):
        single = context.get("mcp_connection_id")
        ids = [single] if single else []
    found: dict[uuid.UUID, m.McpConnection] = {}
    for raw in ids:
        row = await connection_for_context(db, raw)
        if row is not None:
            found.setdefault(row.id, row)
    return list(found.values())


async def note_connected(
    db: AsyncSession, run: m.AgentRun, conns: Iterable[m.McpConnection] | None = None
) -> None:
    """At the start of a leg: note which of `conns`, or of the connections the
    run is bound to, are connected. What an earlier leg noted stays: disconnected
    while the run waited is disconnected too. A gateway request loads the run's
    connections again, and an id finds a disconnected one as well, so nothing
    but this note tells it from one the run never had connected."""
    if conns is None:
        conns = await connections_of_context(db, run.context)
    now = with_listed(run.context, conns)
    if set(now) != _noted(run.context):
        await merge_context(db, run, {CONNECTED_KEY: now})


def _noted(context: Mapping[str, Any]) -> set[str]:
    noted = context.get(CONNECTED_KEY)
    return {str(each) for each in noted} if isinstance(noted, list) else set()


def with_listed(context: Mapping[str, Any], listed: Iterable[m.McpConnection]) -> list[str]:
    """What `CONNECTED_KEY` holds once the run has `listed`."""
    return sorted({*_noted(context), *(str(c.id) for c in listed if c.connected)})


def disconnected_since(context: Mapping[str, Any], conn: m.McpConnection) -> bool:
    """Whether the run had `conn` connected, itself or as a row folded into it
    since, and it is so no more: then it is not called. One the run never had
    connected (a shipped tool's may not be) is called all the same."""
    if conn.connected:
        return False
    folded = conn.config.get(FOLDED_KEY) if isinstance(conn.config, dict) else None
    ids = {str(conn.id), *map(str, folded if isinstance(folded, list) else [])}
    return not ids.isdisjoint(_noted(context))


async def handed_on(
    db: AsyncSession, conn: m.McpConnection, *, by: uuid.UUID | None
) -> dict[str, Any]:
    """What binds a new run to `conn`: its id and, when it is connected or run
    `by`, which hands it on, had it so, that it was. The id finds a disconnected
    system too, and the new run never saw it connected itself. Of `conn` only:
    another one `by` lost is not the new run's to miss (`lost_a_connection`)."""
    bound: dict[str, Any] = {"mcp_connection_id": str(conn.id)}
    # As stored now: a request of another process may have noted it.
    stored = await db.scalar(select(m.AgentRun.context).where(m.AgentRun.id == by)) if by else None
    if conn.connected or disconnected_since(stored or {}, conn):
        bound[CONNECTED_KEY] = [str(conn.id)]
    return bound


async def lost_a_connection(db: AsyncSession, context: Mapping[str, Any]) -> bool:
    """Whether a connection the run had connected was disconnected or deleted
    since. Then nobody can say which system a tool that no route names was
    meant for. Reads the rows as stored, into no session (`replacement_of`)."""
    for raw in sorted(_noted(context)):
        conn_id = uuid_or_none(raw)
        row = await replacement_of(db, conn_id) if conn_id is not None else None
        connected = row is not None and row.connected
        if row is None:
            connected = bool(
                await db.scalar(
                    select(m.McpConnection.id)
                    .where(
                        m.McpConnection.config.contains({FOLDED_KEY: [raw]}),
                        m.McpConnection.connected.is_(True),
                    )
                    .limit(1)
                )
            )
        if not connected:
            return True
    return False

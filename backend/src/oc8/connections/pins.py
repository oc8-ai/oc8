"""Which connection an agent or a department may be set to use for a system.

An agent's narrowing (`connection_id`) and a department's frame
(`default_connection_id`) name a connection by its id. Every door that
writes one asks `check_connections`: what a department has -- its own rows,
the shared rows without a login, the logins set up for it -- may be chosen by
whoever may change the agent or the department; another department's only by
who manages the organisation's integrations; a person's own login by nobody.
Only a new id is checked: what is stored saves again, and keeps working.

An id stored before the check may name another department's connection. It may
be meant (two departments sharing a server), so nothing is changed: it is
listed for the administrator (`foreign_connections`, `oc8
foreign-connections`; a worker logs the count when it starts), and so is a
login that is gone or a person's own, which no run uses: one a connection
names, and one chosen for an agent (`AgentToolAccess`) and deleted since.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import asdict, dataclass
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m
from oc8.agents.versioning import resolved_payload
from oc8.connections.tool_connection import connection_for_context
from oc8.credentials.enablement import department_ids_by_credential, for_another_agent
from oc8.guardrails.assignment import LOGIN_KEYS
from oc8.ids import uuid_or_none

logger = logging.getLogger(__name__)


class ConnectionNotAvailable(Exception):
    """The connection chosen for `tool` is refused. The one answer for every
    reason, so an id tells nobody that it exists."""

    def __init__(self, tool: str) -> None:
        self.tool = tool
        #: What the routes answer with, as a 422.
        self.detail = {"error": "connection_not_available", "tool": tool}
        super().__init__(f"the connection chosen for {tool!r} is not available")


async def login_unusable(db: AsyncSession, conn: m.McpConnection) -> bool:
    """Whether `conn` is pinned to a login that is gone or a person's own. A
    row that names no login (a server added by hand) never is."""
    if conn.credential_id is None:
        return False
    cred = await db.get(m.Credential, conn.credential_id)
    return cred is None or cred.owner_member_id is not None


async def _signed_in_by_a_person(db: AsyncSession, conn: m.McpConnection) -> bool:
    cfg = conn.config if isinstance(conn.config, dict) else {}
    account_id = uuid_or_none(cfg.get("oauth_connection_id"))
    account = await db.get(m.OAuthConnection, account_id) if account_id is not None else None
    return account is not None and account.owner_member_id is not None


async def _has(
    db: AsyncSession,
    conn: m.McpConnection,
    *,
    department_id: uuid.UUID | None,
    agent: m.Agent | None,
) -> bool:
    """Whether the department has `conn` without anybody's say: its own row, a
    shared one without a login, or one whose login is set up for it (or for
    `agent`)."""
    if conn.department_id is not None and conn.department_id == department_id:
        return True
    if conn.credential_id is None:
        return conn.department_id is None
    cred = await db.get(m.Credential, conn.credential_id)
    if cred is None:
        return False
    if cred.all_departments:
        return True
    if agent is not None:
        granted = await db.scalar(
            select(m.CredentialAgent.id).where(
                m.CredentialAgent.credential_id == cred.id, m.CredentialAgent.agent_id == agent.id
            )
        )
        if granted is not None:
            return True
    return department_id in (await department_ids_by_credential(db, [cred.id]))[cred.id]


async def _may_choose(
    db: AsyncSession,
    raw: object,
    *,
    tool: str,
    department_id: uuid.UUID | None,
    agent: m.Agent | None,
    is_default: bool,
    may_manage: bool,
) -> bool:
    conn = await connection_for_context(db, raw)
    if conn is None or conn.name != tool:
        return False
    if await login_unusable(db, conn) or await _signed_in_by_a_person(db, conn):
        return False
    if conn.credential_id is not None:
        cred = await db.get_one(m.Credential, conn.credential_id)
        # "Only this agent": another agent gets it from nobody.
        if await for_another_agent(db, cred, agent):
            return False
    return (
        may_manage or is_default or await _has(db, conn, department_id=department_id, agent=agent)
    )


def _named(tools: Any) -> Iterable[tuple[str, str, object]]:
    """(system, field, id) of every connection a tools mapping names, a
    switched-off entry's too: switched on again, it is stored already. The id
    as a UUID where it is one, so its spelling makes no difference."""
    if not isinstance(tools, Mapping):
        return
    for tool, entry in tools.items():
        if isinstance(entry, Mapping):
            for key in LOGIN_KEYS:
                if entry.get(key):
                    yield str(tool), key, uuid_or_none(entry[key]) or entry[key]


async def check_connections(
    db: AsyncSession,
    tools: Any,
    *,
    stored: Sequence[Any],
    department_id: uuid.UUID | None,
    may_manage: bool,
    agent: m.Agent | None = None,
    defaults: Any = None,
) -> None:
    """Refuse (`ConnectionNotAvailable`) a connection `tools` newly names that
    may not be chosen (module docstring). `stored`: the tools as they are now;
    what they name in the same place is not new. `department_id`: whose it
    must be, None for every personal department's. `defaults`: for an agent,
    its department's frame tools, whose default the agent has already."""
    known = {(tool, key, str(raw)) for each in stored for tool, key, raw in _named(each)}
    default = {(tool, str(raw)) for tool, key, raw in _named(defaults) if key == LOGIN_KEYS[1]}
    for tool, key, raw in _named(tools):
        is_default = (tool, str(raw)) in default
        if (tool, key, str(raw)) in known or (is_default and key == LOGIN_KEYS[1]):
            continue
        if not await _may_choose(
            db,
            raw,
            tool=tool,
            department_id=department_id,
            agent=agent,
            is_default=is_default,
            may_manage=may_manage,
        ):
            raise ConnectionNotAvailable(tool)


def _tools(narrowing: Any) -> Any:
    return narrowing.get("tools") if isinstance(narrowing, Mapping) else None


async def agent_tools_now(db: AsyncSession, agent: m.Agent) -> list[Any]:
    """The agent's tools as they are now: its working copy's and, when it has
    one, its published version's."""
    published = await resolved_payload(db, agent, agent.current_version_id)
    return [_tools(agent.narrowing), _tools((published or {}).get("narrowing"))]


@dataclass(frozen=True)
class ForeignConnection:
    """A department (`agent` None: its default) or one of its agents set to a
    connection for `system` that the department does not have, or whose login
    is gone or a person's own."""

    department: str | None
    agent: str | None
    system: str
    #: The department the connection belongs to, None for a shared login that
    #: is not set up for `department`.
    belongs_to: str | None
    #: False: the login is gone or a person's own, and runs refuse it.
    keeps_working: bool

    @property
    def what(self) -> str:
        if not self.keeps_working:
            return "login gone or a person's own: no longer used, choose another"
        if self.belongs_to is None:
            return "not set up for this department, keeps working"
        return "belongs to another department, keeps working"

    def as_dict(self) -> dict[str, str | bool | None]:
        return {**asdict(self), "what": self.what}


async def foreign_connections(db: AsyncSession, tenant_id: uuid.UUID) -> list[ForeignConnection]:
    """Every live department and agent of the tenant set to a connection its
    department does not have, or to a login that is gone or a person's own.
    Names only. Reads, changes nothing."""
    departments = {
        d.id: d
        for d in await db.scalars(select(m.Department).where(m.Department.tenant_id == tenant_id))
    }
    live = [d for d in departments.values() if d.deleted_at is None]
    agents = await db.scalars(
        select(m.Agent)
        .where(m.Agent.tenant_id == tenant_id, m.Agent.deleted_at.is_(None))
        .order_by(m.Agent.name, m.Agent.id)
    )
    places: list[tuple[uuid.UUID | None, m.Agent | None, list[Any]]] = [
        (d.id, None, [_tools(d.frame)]) for d in sorted(live, key=lambda d: (d.name, str(d.id)))
    ]
    places += [(a.department_id, a, await agent_tools_now(db, a)) for a in agents]
    found: dict[ForeignConnection, None] = {}
    for department_id, agent, all_tools in places:
        for tools in all_tools:
            for tool, key, raw in _named(tools):
                # An entry's own copy of the department's default is not used.
                if agent is not None and key != LOGIN_KEYS[0]:
                    continue
                conn = await connection_for_context(db, raw)
                if conn is None or conn.name != tool:
                    continue  # refused when used
                refused = await login_unusable(db, conn)
                if not refused and await _has(db, conn, department_id=department_id, agent=agent):
                    continue
                own = departments.get(department_id) if department_id is not None else None
                theirs = departments.get(conn.department_id) if conn.department_id else None
                found[
                    ForeignConnection(
                        department=own.name if own is not None else None,
                        agent=agent.name if agent is not None else None,
                        system=tool,
                        belongs_to=theirs.name if theirs is not None else None,
                        keeps_working=not refused,
                    )
                ] = None
    # A fixed choice is only ever saved with its login, so one that names none
    # had it deleted. "The person's own" (mode `user`) never named one.
    deleted = await db.execute(
        select(m.Agent, m.AgentToolAccess.tool_key)
        .join(m.AgentToolAccess, m.AgentToolAccess.agent_id == m.Agent.id)
        .where(
            m.Agent.tenant_id == tenant_id,
            m.Agent.deleted_at.is_(None),
            m.AgentToolAccess.mode == "fixed",
            m.AgentToolAccess.credential_id.is_(None),
            m.AgentToolAccess.oauth_connection_id.is_(None),
        )
        .order_by(m.Agent.name, m.Agent.id, m.AgentToolAccess.tool_key)
    )
    for agent, tool in deleted.tuples():
        own = departments.get(agent.department_id) if agent.department_id is not None else None
        found[
            ForeignConnection(
                department=own.name if own is not None else None,
                agent=agent.name,
                system=tool,
                belongs_to=None,
                keeps_working=False,
            )
        ] = None
    return list(found)


async def foreign_connections_of(
    tenant_id: uuid.UUID | None = None,
) -> list[tuple[uuid.UUID, list[ForeignConnection]]]:
    """`foreign_connections` of one tenant, or of every one, each in its own
    tenant session. A tenant that fails is logged (its id only) and skipped."""
    from oc8.db.session import tenant_session
    from oc8.triggers.scheduler import list_active_tenant_ids

    found = []
    for each in [tenant_id] if tenant_id is not None else await list_active_tenant_ids():
        try:
            async with tenant_session(each) as db:
                found.append((each, await foreign_connections(db, each)))
        except Exception as exc:
            logger.error("foreign connections: tenant %s failed (%s)", each, type(exc).__name__)
    return found


async def log_foreign_connections() -> None:
    """One line per organisation with a find, at a worker's start: the
    administrator decides."""
    for tenant_id, found in await foreign_connections_of():
        if found:
            working = sum(each.keeps_working for each in found)
            logger.warning(
                "tenant %s: %d connections the department does not have (keep working), "
                "%d of a login that is gone or a person's own (no longer used); "
                "oc8 foreign-connections lists them",
                tenant_id,
                working,
                len(found) - working,
            )

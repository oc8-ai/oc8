"""Names that systems lost and rules still use.

What a department or an agent may do on a system is written under the system's
name (`McpConnection.name`). Once its last connection is renamed or deleted,
another system given that name would take over those rules, the allowing ones
too. So the name is kept with what tells the system it belonged to: another one
is refused it for as long as something uses it, unless somebody says that the
rules are meant for the new one. The system itself is let in again.

A name no system lost is nobody's: a template or a capa may name a system
before there is one. So is one lost before there were these records.

Whoever calls holds the name (`releases.lock_systems`); a loss is stored in the
transaction that makes it.
"""

from __future__ import annotations

import hashlib
import uuid
from collections.abc import Collection, Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m
from oc8.data_rights.releases import audit_change, live_connections, lock_systems, system_of
from oc8.data_rights.systems import (
    SystemNameTaken,
    declared_targets,
    is_shipped,
    member_of,
    on_disk,
    target_of,
)

if TYPE_CHECKING:
    from oc8.auth import Principal
    from oc8.authz.scope import DepartmentScope


class SystemNameInUse(SystemNameTaken):
    """Rules still use the name of a system that no longer has it."""

    code = "system_name_in_use"

    def __init__(
        self, name: str, *, departments: list[str], agents: list[str], others: bool
    ) -> None:
        Exception.__init__(self, _told(name, departments, agents, others))
        self.name = name
        #: The names of those the person may see, and whether there are more.
        self.departments, self.agents, self.others = departments, agents, others

    def body(self) -> dict[str, Any]:
        return {
            **super().body(),
            "departments": self.departments,
            "agents": self.agents,
            "others": self.others,
        }


class SystemNameGiven(SystemNameTaken):
    """Another system got the name while this one was asked about."""

    code = "system_name_given"

    def __init__(self, name: str) -> None:
        Exception.__init__(
            self, f"another connection has got the name {name!r} meanwhile; load the list again"
        )
        self.name = name


def _told(name: str, departments: list[str], agents: list[str], others: bool) -> str:
    users = [
        *(f"department {each!r}" for each in departments),
        *(f"agent {each!r}" for each in agents),
    ]
    if others:
        users.append("others you may not see" if users else "departments or agents you may not see")
    return (
        f"rules made for another system still use the name {name!r}: {', '.join(users)}. "
        "Choose another name, or switch the system off there and remove its rules first. "
        f"If the rules are meant for this system, send {name!r} in confirmedNames"
    )


# ------------------------------------------------------------ whose the name was


@dataclass(frozen=True)
class System:
    """What tells a system once its connection is gone. Of where it points
    (`systems.target_of`) only digests, so that no address stays behind."""

    capa: str
    connection_key: str
    shipped: bool
    target: frozenset[str]
    #: What the capa's manifest said of the name, for one that is not shipped.
    declared: frozenset[str] = frozenset()


def _digests(parts: Collection[str]) -> frozenset[str]:
    return frozenset(hashlib.sha256(part.encode()).hexdigest() for part in parts)


async def system_named(db: AsyncSession, conn: m.McpConnection) -> System:
    """The system `conn` is of. To be asked before the connection changes."""
    capa, key = system_of(conn)
    shipped = is_shipped(conn)
    declared: Collection[str] = ()
    if capa and not shipped:
        manifest = await db.scalar(
            select(m.CapaVersion.manifest)
            .join(m.Capa, m.Capa.current_version_id == m.CapaVersion.id)
            .where(m.Capa.tenant_id == conn.tenant_id, m.Capa.name == capa)
        )
        declared = declared_targets(manifest or {}).get(conn.name, ())
    return System(
        capa=capa,
        connection_key=key if capa else "",
        shipped=shipped,
        target=_digests(target_of(conn)),
        declared=_digests(declared),
    )


def _is(system: System, conn: m.McpConnection) -> bool:
    """Whether `conn` reaches this very system. A shipped capa's is the one it
    starts from disk, whatever its login (`systems.same_tool`); any other is
    where it points."""
    if system.shipped != is_shipped(conn):
        return False
    target = target_of(conn)
    if not system.shipped:
        return _digests(target) == system.target
    if (system.capa, system.connection_key) != system_of(conn):
        return False
    return target <= on_disk(conn) or _digests(target) <= system.target


def _of(row: m.LostSystemName) -> System:
    return System(
        capa=row.capa,
        connection_key=row.connection_key,
        shipped=row.shipped,
        target=frozenset(row.target),
        declared=frozenset(row.declared),
    )


async def _records(db: AsyncSession, tenant_id: uuid.UUID, name: str) -> list[System]:
    rows = await db.scalars(
        select(m.LostSystemName).where(
            m.LostSystemName.tenant_id == tenant_id, m.LostSystemName.name == name
        )
    )
    return [_of(row) for row in rows]


async def _forget(db: AsyncSession, tenant_id: uuid.UUID, name: str) -> None:
    await db.execute(
        delete(m.LostSystemName).where(
            m.LostSystemName.tenant_id == tenant_id, m.LostSystemName.name == name
        )
    )


async def lost_now(
    db: AsyncSession, tenant_id: uuid.UUID, names: Collection[str]
) -> frozenset[str]:
    """Which of the names are kept, to be asked before waiting for them: one
    that is not any more afterwards went to somebody else meanwhile."""
    return frozenset(
        await db.scalars(
            select(m.LostSystemName.name).where(
                m.LostSystemName.tenant_id == tenant_id, m.LostSystemName.name.in_(names)
            )
        )
    )


async def remember(
    db: AsyncSession, *, tenant_id: uuid.UUID, conn_id: uuid.UUID, name: str, system: System
) -> None:
    """After the connection `conn_id` of `system` (`system_named`) lost `name`:
    keep it while something uses it, unless the system has another connection
    of that name. Also when its enabled capa would make the connection again:
    until then another one could take the name."""
    for row in await live_connections(db, tenant_id, name):
        same_capa = system.capa and system_of(row) == (system.capa, system.connection_key)
        if row.id != conn_id and (same_capa or _is(system, row)):
            return
    if not await _users(db, tenant_id, name):
        return
    if system in await _records(db, tenant_id, name):
        return
    db.add(
        m.LostSystemName(
            tenant_id=tenant_id,
            name=name,
            capa=system.capa,
            connection_key=system.connection_key,
            shipped=system.shipped,
            target=sorted(system.target),
            declared=sorted(system.declared),
        )
    )
    await db.flush()


# ----------------------------------------------------------- who asks for the name


async def claim_for_connection(
    db: AsyncSession,
    conn: m.McpConnection,
    *,
    principal: Principal,
    confirmed: Collection[str],
    before: Collection[str],
) -> None:
    """Before `conn`, as it is going to be, gets its name: refused
    (`SystemNameInUse`) when that belonged to another system and rules still
    use it. `confirmed`: the names whose rules the person says are meant for
    this system. `before`: `lost_now`, read before the name was held."""
    others = [
        row for row in await live_connections(db, conn.tenant_id, conn.name) if row.id != conn.id
    ]
    records = await _records(db, conn.tenant_id, conn.name)
    has_it = any(_same(conn, row) for row in others)
    if not records:
        if others and not has_it and conn.name in {*confirmed, *before}:
            raise SystemNameGiven(conn.name)
        return
    if any(_is(system, conn) for system in records):
        await _forget(db, conn.tenant_id, conn.name)
    elif not has_it:
        await _refuse_or_confirm(
            db, conn.tenant_id, conn.name, principal, confirmed, {"connection_id": str(conn.id)}
        )


def _same(a: m.McpConnection, b: m.McpConnection) -> bool:
    if is_shipped(a) != is_shipped(b):
        return False
    return system_of(a) == system_of(b) if is_shipped(a) else target_of(a) == target_of(b)


async def claim_for_capa(
    db: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    capa: str,
    manifest: Mapping[str, Any],
    principal: Principal | None,
    confirmed: Collection[str],
    before: Collection[str],
) -> None:
    """The same for every name a capa's manifest gives a connection. The
    capa's own again: one of its connections has the name, or it is the capa
    that lost it, unchanged. Where a capa that is not shipped points may only
    be said in its setup: the record stays until then (`claim_set_up`)."""
    from oc8.capas.discovery import find_plugin

    shipped = find_plugin(capa) is not None
    for name, target in sorted(declared_targets(manifest).items()):
        makers = {system_of(row)[0] for row in await live_connections(db, tenant_id, name)}
        records = await _records(db, tenant_id, name)
        if capa in makers:
            continue
        if not records:
            if makers and name in {*confirmed, *before}:
                raise SystemNameGiven(name)
            continue
        if any(_made_by(system, capa, shipped, _digests(target)) for system in records):
            continue
        await _refuse_or_confirm(db, tenant_id, name, principal, confirmed, {"capa": capa})


def _made_by(system: System, capa: str, shipped: bool, declared: frozenset[str]) -> bool:
    if system.capa != capa or system.shipped != shipped:
        return False
    return shipped or system.declared == declared


async def claim_set_up(
    db: AsyncSession,
    conn: m.McpConnection,
    *,
    principal: Principal | None,
    confirmed: Collection[str] = (),
) -> None:
    """After a connection's settings were stored under a name it has: the
    record goes when they lead to the system that lost it. A capa that is not
    shipped, let in as the one that did (`claim_for_capa`), is refused when
    they lead elsewhere."""
    records = await _records(db, conn.tenant_id, conn.name)
    if any(_is(system, conn) for system in records):
        await _forget(db, conn.tenant_id, conn.name)
        return
    capa = system_of(conn)[0]
    if capa and any(system.capa == capa and not system.shipped for system in records):
        await _refuse_or_confirm(
            db, conn.tenant_id, conn.name, principal, confirmed, {"connection_id": str(conn.id)}
        )


async def came_back(db: AsyncSession, conn: m.McpConnection) -> None:
    """After a capa made `conn`: the record goes when it is the system's."""
    if any(_is(system, conn) for system in await _records(db, conn.tenant_id, conn.name)):
        await _forget(db, conn.tenant_id, conn.name)


async def may_be_made(db: AsyncSession, conn: m.McpConnection, manifest: Mapping[str, Any]) -> bool:
    """Whether a call may make `conn` from its capa's manifest: nobody is
    there to be asked, so not when the name was another system's."""
    if not await _records(db, conn.tenant_id, conn.name):
        return True
    await lock_systems(db, conn.tenant_id, {conn.name})
    records = await _records(db, conn.tenant_id, conn.name)
    if not records or not await _users(db, conn.tenant_id, conn.name):
        return True
    declared = _digests(declared_targets(manifest).get(conn.name, ()))
    capa, shipped = system_of(conn)[0], is_shipped(conn)
    return any(_is(each, conn) or _made_by(each, capa, shipped, declared) for each in records)


async def _refuse_or_confirm(
    db: AsyncSession,
    tenant_id: uuid.UUID,
    name: str,
    principal: Principal | None,
    confirmed: Collection[str],
    given_to: dict[str, str],
) -> None:
    users = await _users(db, tenant_id, name)
    if users and name not in confirmed:
        raise await _refusal(db, name, users, principal)
    await _forget(db, tenant_id, name)
    if users:
        member_id = await member_of(db, principal) if principal is not None else None
        await audit_change(
            db,
            tenant_id,
            principal,
            member_id,
            "data_rights.system_name_confirmed",
            {"tool_key": name, **given_to},
        )


# ------------------------------------------------------------- what uses the name


@dataclass(frozen=True)
class _User:
    """A department, or an agent of one, with rules for the name."""

    name: str
    department_id: uuid.UUID | None
    kind: str | None
    is_agent: bool


async def _users(db: AsyncSession, tenant_id: uuid.UUID, name: str) -> list[_User]:
    """The live departments whose frame switches the name on, and the live
    agents that have it switched on, a rule for it or a login chosen for it,
    as edited or as published. Switched off, it lets nobody do anything."""
    departments = await db.execute(
        select(
            m.Department.id,
            m.Department.name,
            m.Department.kind,
            m.Department.frame["tools"],
            m.Department.pending_frame_tools,
        )
        .where(m.Department.tenant_id == tenant_id, m.Department.deleted_at.is_(None))
        .order_by(m.Department.name)
    )
    found = [
        _User(title, dept_id, kind, is_agent=False)
        for dept_id, title, kind, tools, pending in departments.tuples()
        if _switched_on(tools, name) or _switched_on(pending, name)
    ]
    logins = set(
        await db.scalars(
            select(m.AgentToolAccess.agent_id).where(
                m.AgentToolAccess.tenant_id == tenant_id, m.AgentToolAccess.tool_key == name
            )
        )
    )
    published = m.AgentVersion.payload
    agents = await db.execute(
        select(
            m.Agent.id,
            m.Agent.name,
            m.Agent.department_id,
            m.Department.kind,
            m.Agent.narrowing["tools"],
            m.Agent.guardrails,
            published["narrowing"]["tools"],
            published["guardrails"],
        )
        .outerjoin(m.Department, m.Department.id == m.Agent.department_id)
        .outerjoin(m.AgentVersion, m.AgentVersion.id == m.Agent.current_version_id)
        .where(m.Agent.tenant_id == tenant_id, m.Agent.deleted_at.is_(None))
        .order_by(m.Agent.name)
    )
    for agent_id, title, dept_id, kind, tools, rules, live_tools, live_rules in agents.tuples():
        if (
            agent_id in logins
            or any(_switched_on(each, name) for each in (tools, live_tools))
            or any(_ruled(each, name) for each in (rules, live_rules))
        ):
            found.append(_User(title, dept_id, kind, is_agent=True))
    return found


def _switched_on(tools: Any, name: str) -> bool:
    entry = tools.get(name) if isinstance(tools, dict) else None
    return bool(entry.get("enabled")) if isinstance(entry, dict) else entry is not None


def _ruled(rules: Any, name: str) -> bool:
    """Whether a rule set (`guardrails.model`) names the connection anywhere."""
    if isinstance(rules, dict):
        return rules.get("connection") == name or any(_ruled(v, name) for v in rules.values())
    return isinstance(rules, list) and any(_ruled(each, name) for each in rules)


async def _refusal(
    db: AsyncSession, name: str, users: list[_User], principal: Principal | None
) -> SystemNameInUse:
    from oc8.authz.scope import scope_for_principal

    scope = None
    if principal is not None:
        try:
            _member, scope = await scope_for_principal(db, principal)
        except PermissionError:
            pass
    seen = [user for user in users if scope is not None and _may_see(scope, user)]
    return SystemNameInUse(
        name,
        departments=[user.name for user in seen if not user.is_agent],
        agents=[user.name for user in seen if user.is_agent],
        others=len(seen) < len(users),
    )


def _may_see(scope: DepartmentScope, user: _User) -> bool:
    """As the lists do (`departments.repo`): neither Oscar's department nor
    another person's own."""
    from oc8.departments.repo import is_private_to
    from oc8.models.core import DEPARTMENT_KIND_ASSISTANT

    return (
        user.kind != DEPARTMENT_KIND_ASSISTANT
        and not is_private_to(scope, kind=user.kind, department_id=user.department_id)
        and scope.may_view(user.department_id)
    )

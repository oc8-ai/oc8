"""Names that systems lost and rules still use.

What a department or an agent may do on a system is written under the system's
name (`McpConnection.name`). Once its last connection is renamed or deleted,
another system given that name would take over those rules, the allowing ones
too. So the name is kept with what tells the system it belonged to: another one
is refused it for as long as something uses it (`name_uses`), unless somebody
says that the rules are meant for the new one. The system itself is let in again.

Every loss is kept, also of a name nothing uses: a frame saved at that moment is
not seen here. Without a use the record stops nobody, and it goes when somebody
asks for the name or, before that, uses it anew (`name_uses`).

A name no system lost is nobody's: a template or a capa may name a system
before there is one. So is one lost before there were these records.

Whoever calls holds the name (`releases.lock_systems`); a loss is stored in the
transaction that makes it.
"""

from __future__ import annotations

import hashlib
import uuid
from collections.abc import Collection, Mapping
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m
from oc8.data_rights.name_uses import NameUser, forget, users_of
from oc8.data_rights.releases import audit_change, live_connections, lock_systems, system_of
from oc8.data_rights.systems import (
    SystemNameTaken,
    declared_targets,
    is_shipped,
    member_of,
    on_disk,
    same_tool,
    target_of,
)

if TYPE_CHECKING:
    from oc8.auth import Principal
    from oc8.authz.scope import DepartmentScope


class SystemNameInUse(SystemNameTaken):
    """Rules still use the name of a system that no longer has it."""

    code = "system_name_in_use"

    def __init__(self, name: str, *, seen: Collection[NameUser], others: bool) -> None:
        """`seen`: the users the person may see; `others`: there are more."""
        Exception.__init__(self, _told(name, seen, others))
        self.name, self.seen, self.others = name, seen, others

    def body(self) -> dict[str, Any]:
        def names(*, agents: bool, archived: bool) -> list[str]:
            return [u.name for u in self.seen if (u.is_agent, u.archived) == (agents, archived)]

        return {
            **super().body(),
            "departments": names(agents=False, archived=False),
            "agents": names(agents=True, archived=False),
            "archivedDepartments": names(agents=False, archived=True),
            "archivedAgents": names(agents=True, archived=True),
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


def _told(name: str, seen: Collection[NameUser], others: bool) -> str:
    users = [
        f"{'archived ' * user.archived}{'agent' if user.is_agent else 'department'} {user.name!r}"
        for user in seen
    ]
    if others:
        users.append("others you may not see" if users else "departments or agents you may not see")
    return (
        f"rules made for another system still use the name {name!r}: {', '.join(users)}. "
        "Choose another name, or switch the system off there and remove its rules first "
        "(an archived one has to be restored for that). "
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
    #: The capa somebody said the rules are meant for (`_confirmation`), until
    #: it has made its connection.
    confirmed_for: str | None = field(default=None, compare=False)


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
        confirmed_for=row.confirmed_for,
    )


async def _records(db: AsyncSession, tenant_id: uuid.UUID, name: str) -> list[System]:
    rows = await db.scalars(
        select(m.LostSystemName).where(
            m.LostSystemName.tenant_id == tenant_id, m.LostSystemName.name == name
        )
    )
    return [_of(row) for row in rows]


async def _forget(db: AsyncSession, tenant_id: uuid.UUID, name: str) -> None:
    await db.run_sync(forget, tenant_id, [name])


async def lost_now(
    db: AsyncSession, tenant_id: uuid.UUID, names: Collection[str]
) -> frozenset[str]:
    """Which of the names are kept and used, to be asked before waiting for
    them: one that is not any more afterwards went to somebody else meanwhile."""
    kept = await db.scalars(
        select(m.LostSystemName.name)
        .where(m.LostSystemName.tenant_id == tenant_id, m.LostSystemName.name.in_(names))
        .distinct()
    )
    return frozenset([name for name in kept.all() if await _users(db, tenant_id, name)])


async def after_rename(
    db: AsyncSession,
    conn: m.McpConnection,
    *,
    old_name: str,
    was: System,
    principal: Principal,
) -> None:
    """All that follows when `conn` got another name than `old_name`, by whichever way:
    releases under the old one, who may have it next, and a block. `was`: `system_named`
    before the change. The caller holds the old name (`lock_systems`) and has flushed."""
    from oc8.connections.blocked import carry_block
    from oc8.data_rights.systems import withdraw_unless_kept

    await withdraw_unless_kept(db, principal=principal, name=old_name, conn=conn)
    # Before the loss is stored: this one did not go, it only has another name.
    led_to = () if was.capa else was.target
    await carry_block(db, conn, old_name=old_name, led_to=led_to, principal=principal)
    await remember(db, tenant_id=conn.tenant_id, conn_id=conn.id, name=old_name, system=was)


async def remember(
    db: AsyncSession, *, tenant_id: uuid.UUID, conn_id: uuid.UUID, name: str, system: System
) -> None:
    """After the connection `conn_id` of `system` (`system_named`) lost `name`:
    keep it, unless the system has another connection of that name. Also when
    its enabled capa would make the connection again: until then another one
    could take the name."""
    for row in await live_connections(db, tenant_id, name):
        same_capa = system.capa and system_of(row) == (system.capa, system.connection_key)
        if row.id != conn_id and (same_capa or _is(system, row)):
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
    has_it = any(same_tool(conn, row) for row in others)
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
        makers = await _makers(db, tenant_id, name)
        records = await _records(db, tenant_id, name)
        if capa in makers:
            continue
        if not records:
            if makers and name in {*confirmed, *before}:
                raise SystemNameGiven(name)
            continue
        declared = _digests(target)
        if any(_made_by(system, capa, shipped, declared) for system in records):
            continue
        meant = _confirmation(capa, declared)
        if all(system.confirmed_for == meant for system in records):
            continue
        await _refuse_or_confirm(
            db, tenant_id, name, principal, confirmed, {"capa": capa}, confirmed_for=meant
        )


async def _makers(db: AsyncSession, tenant_id: uuid.UUID, name: str) -> set[str]:
    """The capas a connection of the name is from; "" for one added by hand."""
    return {system_of(row)[0] for row in await live_connections(db, tenant_id, name)}


def _confirmation(capa: str, declared: Collection[str]) -> str:
    """The capa with what its manifest says of the name: another version that
    leads elsewhere is asked about again."""
    return f"{capa}:{hashlib.sha256(','.join(sorted(declared)).encode()).hexdigest()}"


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
    record goes when they lead to the system that lost it, or when the rules
    were said to be meant for its capa. A capa that is not shipped, let in as
    the one that did (`claim_for_capa`), is refused when they lead elsewhere."""
    if await came_back(db, conn):
        return
    records = await _records(db, conn.tenant_id, conn.name)
    capa = system_of(conn)[0]
    if capa and any(system.capa == capa and not system.shipped for system in records):
        await _refuse_or_confirm(
            db, conn.tenant_id, conn.name, principal, confirmed, {"connection_id": str(conn.id)}
        )


async def came_back(db: AsyncSession, conn: m.McpConnection) -> bool:
    """After a capa made `conn`: the record goes when it is the system's, or
    when the rules were said to be meant for this capa. Whether it went."""
    records = await _records(db, conn.tenant_id, conn.name)
    meant = f"{system_of(conn)[0]}:"
    if any(_is(system, conn) for system in records) or (
        records and all((system.confirmed_for or "").startswith(meant) for system in records)
    ):
        await _forget(db, conn.tenant_id, conn.name)
        return True
    return False


async def may_be_made(db: AsyncSession, conn: m.McpConnection, manifest: Mapping[str, Any]) -> bool:
    """Whether a call may make `conn` from its capa's manifest: nobody is
    there to be asked, so not when the name was another system's. Its own
    as long as one of its connections has it, another department's say."""
    if not await _records(db, conn.tenant_id, conn.name):
        return True
    await lock_systems(db, conn.tenant_id, {conn.name})
    records = await _records(db, conn.tenant_id, conn.name)
    if not records or not await _users(db, conn.tenant_id, conn.name):
        return True
    capa, shipped = system_of(conn)[0], is_shipped(conn)
    if capa in await _makers(db, conn.tenant_id, conn.name):
        return True
    declared = _digests(declared_targets(manifest).get(conn.name, ()))
    if all(each.confirmed_for == _confirmation(capa, declared) for each in records):
        return True
    return any(_is(each, conn) or _made_by(each, capa, shipped, declared) for each in records)


async def _refuse_or_confirm(
    db: AsyncSession,
    tenant_id: uuid.UUID,
    name: str,
    principal: Principal | None,
    confirmed: Collection[str],
    given_to: dict[str, str],
    *,
    confirmed_for: str | None = None,
) -> None:
    """`confirmed_for`: who gets the name only later. Until then the record
    stays, and refuses it to everybody else."""
    users = await _users(db, tenant_id, name)
    if users and name not in confirmed:
        raise await _refusal(db, name, users, principal)
    if users and confirmed_for is not None:
        await db.execute(
            update(m.LostSystemName)
            .where(m.LostSystemName.tenant_id == tenant_id, m.LostSystemName.name == name)
            .values(confirmed_for=confirmed_for)
        )
    else:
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


async def _users(db: AsyncSession, tenant_id: uuid.UUID, name: str) -> list[NameUser]:
    return await db.run_sync(users_of, tenant_id, name)


async def _refusal(
    db: AsyncSession, name: str, users: list[NameUser], principal: Principal | None
) -> SystemNameInUse:
    from oc8.authz.scope import scope_for_principal

    scope = None
    if principal is not None:
        try:
            _member, scope = await scope_for_principal(db, principal)
        except PermissionError:
            pass
    seen = [user for user in users if scope is not None and _may_see(scope, user)]
    return SystemNameInUse(name, seen=seen, others=len(seen) < len(users))


def _may_see(scope: DepartmentScope, user: NameUser) -> bool:
    """As the lists do (`departments.repo`): neither Oscar's department nor
    another person's own."""
    from oc8.departments.repo import is_private_to
    from oc8.models.core import DEPARTMENT_KIND_ASSISTANT

    return (
        user.kind != DEPARTMENT_KIND_ASSISTANT
        and not is_private_to(scope, kind=user.kind, department_id=user.department_id)
        and scope.may_view(user.department_id)
    )

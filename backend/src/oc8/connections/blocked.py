"""The systems an administrator blocked for people's own logins.

A blocked system is used through no person's own login: not by Oscar, not by an agent, and
nothing of theirs is read from it. Oscar gets no login of the organisation for it either. An
agent goes on with a login of the organisation. What was read before stays stored and is not
shown while the block lasts, also once the system is gone: a block ends when an administrator
ends it, and with nothing else.

A system is named by its tool key, as everywhere in `connections`. Read as stored now, before
every use: a block bites on the next call."""

from __future__ import annotations

import hashlib
import uuid
from collections import Counter
from collections.abc import Collection, Mapping
from dataclasses import dataclass
from typing import Any, Final

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m
from oc8.auth import Principal
from oc8.db.lists import one_of
from oc8.tenants.settings import change_settings, locked_organization

#: In `organization.settings`: a list of tool keys.
BLOCKED_SYSTEMS_SETTING: Final = "blocked_systems"
#: By name, which systems went by it when their connection was deleted (`releases.system_of`,
#: joined by "/"). It counts only while the name is blocked.
GONE_SETTING: Final = "blocked_systems_gone"
#: How much of the digest of its target the key of a server added by hand ends with
#: (`touched.system_key`).
_DIGEST: Final = 16


async def blocked_systems(db: AsyncSession, tenant_id: uuid.UUID) -> frozenset[str]:
    """The tool keys of the blocked systems."""
    settings = await db.scalar(
        select(m.Organization.settings).where(m.Organization.id == tenant_id)
    )
    return _named(settings)


async def blocked_for_member(db: AsyncSession, member_id: uuid.UUID) -> frozenset[str]:
    """`blocked_systems` of the member's organisation."""
    settings = await db.scalar(
        select(m.Organization.settings)
        .join(m.OrgMember, m.OrgMember.tenant_id == m.Organization.id)
        .where(m.OrgMember.id == member_id)
    )
    return _named(settings)


def _named(settings: Any) -> frozenset[str]:
    listed = settings.get(BLOCKED_SYSTEMS_SETTING) if isinstance(settings, dict) else None
    return frozenset(filter(None, map(str, listed))) if isinstance(listed, list) else frozenset()


def _gone_by_name(settings: Any) -> dict[str, frozenset[str]]:
    listed = settings.get(GONE_SETTING) if isinstance(settings, dict) else None
    if not isinstance(listed, dict):
        return {}
    return {
        str(name): frozenset(map(str, places))
        for name, places in listed.items()
        if isinstance(places, list)
    }


async def is_blocked(db: AsyncSession, conn: m.McpConnection) -> bool:
    """Whether the connection leads to a blocked system: by its own name, or by the one its
    capa gave it, as a connection may have been renamed."""
    return not (await _goes_by(db, conn)).isdisjoint(await blocked_systems(db, conn.tenant_id))


def _made_by(conn: m.McpConnection) -> tuple[str, str]:
    """The capa and its connection key; both empty for a server added by hand."""
    config = conn.config if isinstance(conn.config, dict) else {}
    return str(config.get("_plugin_name") or ""), str(config.get("_connection_key") or "")


async def _goes_by(db: AsyncSession, conn: m.McpConnection) -> set[str]:
    capa, key = _made_by(conn)
    return {conn.name, *(await _names_by_capa(db, {capa: {key}} if capa else {})).values()}


async def blocked_among(
    db: AsyncSession, tenant_id: uuid.UUID, systems: Collection[str]
) -> frozenset[str]:
    """Those of `systems`, by the key that marks what was read there
    (`data_rights.touched.system_key`), that are blocked. The one place that says which tool
    key such a key belongs to. Also of a system whose connection or capa is gone by now:
    its name was kept when it went (`keep_names`), or is told by what else is stored."""
    from oc8.data_rights.releases import system_of

    # Without the part that changes with the address of a server added by hand.
    places = {
        system: system.partition("#")[0] for system in systems if not system.startswith("oc8/")
    }
    if not places:
        return frozenset()
    settings = await db.scalar(
        select(m.Organization.settings).where(m.Organization.id == tenant_id)
    )
    if not (blocked := _named(settings)):
        return frozenset()
    row = m.McpConnection
    named = list(
        await db.scalars(select(row).where(row.tenant_id == tenant_id, one_of(row.name, blocked)))
    )
    closed = {"/".join(system_of(conn)) for conn in named}
    kept = _gone_by_name(settings)
    for name, gone in kept.items():
        if name in blocked:
            closed |= gone
    keys: dict[str, set[str]] = {}
    for place in {*places.values()} - closed:
        capa, _, key = place.partition("/")
        if capa:
            keys.setdefault(capa, set()).add(key)
    for (capa, key), name in (await _names_by_capa(db, keys)).items():
        if name in blocked:
            closed.add(f"{capa}/{key}")
    known = closed.union(*kept.values())
    unknown = {system: place for system, place in places.items() if place not in known}
    return frozenset(
        system for system, place in places.items() if place in closed
    ) | await _told_by_a_lost_name(db, tenant_id, unknown, blocked=blocked, named=named)


async def _told_by_a_lost_name(
    db: AsyncSession,
    tenant_id: uuid.UUID,
    places: Mapping[str, str],
    *,
    blocked: Collection[str],
    named: Collection[m.McpConnection],
) -> frozenset[str]:
    """Those of `places` whose connection was deleted before `keep_names` was there. A capa's
    by the blocked name it lost. A server added by hand by where it led, which its key ends
    with: as the one that lost the name, or one that has it now. Of two that led to one place
    both are closed."""
    from oc8.data_rights.releases import system_place

    if not places:
        return frozenset()
    row = m.McpConnection
    capa, key = row.config["_plugin_name"].astext, row.config["_connection_key"].astext
    # Of one that is still there the name says it.
    here = await db.execute(select(row.id, capa, key).where(row.tenant_id == tenant_id))
    there = {"/".join(system_place(*one)) for one in here.tuples()}
    gone = {system: place for system, place in places.items() if place not in there}
    if not gone:
        return frozenset()
    last = await _last_names(db, tenant_id)
    # One that has the name now and leads there has it from the one that is gone, whose loss
    # is forgotten with that (`lost_names.claim_for_connection`).
    closed = {where for conn in named for where in _where(conn)}
    closed |= {where for where, name in last.items() if name in blocked}
    return frozenset(system for system, place in gone.items() if _told_by(system, place) in closed)


def _told_by(system: str, place: str) -> str:
    """What `_last_names` has it by."""
    return system.partition("#")[2] if place.startswith("/") else place


def _where(conn: m.McpConnection) -> frozenset[str]:
    """As `_last_names` has the system of the connection."""
    from oc8.data_rights.releases import system_of
    from oc8.data_rights.systems import target_of

    if _made_by(conn)[0]:
        return frozenset({"/".join(system_of(conn))})
    digests = (hashlib.sha256(part.encode()).hexdigest() for part in target_of(conn))
    return frozenset(digest[:_DIGEST] for digest in digests)


async def _last_names(db: AsyncSession, tenant_id: uuid.UUID) -> dict[str, str]:
    """The name a system lost last, which one that is gone had to its end: by its capa and
    connection key, or for a server added by hand by the digest of where it led."""
    lost = m.LostSystemName
    rows = await db.scalars(
        select(lost).where(lost.tenant_id == tenant_id).order_by(lost.lost_at, lost.id)
    )
    found: dict[str, str] = {}
    for row in rows:
        if row.capa:
            found[f"{row.capa}/{row.connection_key}"] = row.name
        else:
            found |= {digest[:_DIGEST]: row.name for digest in row.target}
    return found


async def keep_names(
    db: AsyncSession, tenant_id: uuid.UUID, deleted: Collection[m.McpConnection]
) -> None:
    """After connections were deleted: keep which systems they were, by each name they went by.
    Nothing else says it of a server added by hand. Also of a name that is not blocked: a new
    system of that name may be blocked later. Late, as it holds the organisation."""
    from oc8.data_rights.releases import system_of

    organization = await locked_organization(db, tenant_id)
    if organization is None:
        return
    known = _gone_by_name(organization.settings)
    gone = dict(known)
    for conn in deleted:
        for name in await _goes_by(db, conn):
            gone[name] = gone.get(name, frozenset()) | {"/".join(system_of(conn))}
    if gone != known:
        stored = {name: sorted(places) for name, places in gone.items()}
        await change_settings(db, tenant_id, {GONE_SETTING: stored})


async def _names_by_capa(
    db: AsyncSession, keys: Mapping[str, Collection[str]]
) -> dict[tuple[str, str], str]:
    """By capa and connection key the tool key the capa declares."""
    return {place: name for place, (name, _label) in (await _declared_by(db, keys)).items()}


async def _declared_by(
    db: AsyncSession, keys: Mapping[str, Collection[str]]
) -> dict[tuple[str, str], tuple[str, str]]:
    """By capa and connection key the tool key and the label the capa declares: from the
    disk, else from what the organisation installed."""
    from oc8.capas.discovery import find_plugin

    manifests: dict[str, Any] = {}
    for capa in keys:
        found = find_plugin(capa)
        if found is not None and found.manifest is not None:
            manifests[capa] = found.manifest
    if lost := keys.keys() - manifests.keys():
        installed = await db.execute(
            select(m.Capa.name, m.CapaVersion.manifest)
            .join(m.CapaVersion, m.Capa.current_version_id == m.CapaVersion.id)
            .where(one_of(m.Capa.name, lost))
        )
        manifests |= dict(installed.tuples().all())
    return {
        (capa, key): (name, label)
        for capa, manifest in manifests.items()
        for key, name, label in _connections_in(manifest)
        if key in keys[capa]
    }


def _connections_in(manifest: Any) -> list[tuple[str, str, str]]:
    """Key, tool key and label of every connection the capa declares."""
    from oc8.capas.manifest import ManifestError, parse_manifest

    try:
        parsed = parse_manifest(manifest)
    except ManifestError:
        return []
    pack = parsed.tool_pack
    label = parsed.label or parsed.name
    return [(conn.key, conn.name, label) for conn in pack.connections] if pack else []


async def _of_installed_capas(db: AsyncSession, tenant_id: uuid.UUID) -> dict[str, str]:
    """Label by tool key of what the capas of the organisation declare, switched on or not."""
    manifests = await db.scalars(
        select(m.CapaVersion.manifest)
        .join(m.Capa, m.Capa.current_version_id == m.CapaVersion.id)
        .where(m.Capa.tenant_id == tenant_id)
    )
    return {
        name: label for manifest in manifests for _key, name, label in _connections_in(manifest)
    }


async def unknown_systems(
    db: AsyncSession, tenant_id: uuid.UUID, tool_keys: Collection[str]
) -> list[str]:
    """Those that name no system of the organisation and are not blocked already: nothing
    would be blocked by them, and whoever wrote one would think it was."""
    from oc8.connections.integrations import installed_integrations

    row = m.McpConnection
    known = {one.integration.tool_key for one in await installed_integrations(db)}
    known |= set(await db.scalars(select(row.name).where(row.tenant_id == tenant_id)))
    # Also what the page lists: a system whose only connection was renamed.
    known |= {one.tool_key for one in await blockable_systems(db, tenant_id)}
    return sorted({key.strip() for key in tool_keys} - known - {""})


@dataclass(frozen=True)
class BlockableSystem:
    tool_key: str
    label: str
    blocked: bool


async def blockable_systems(db: AsyncSession, tenant_id: uuid.UUID) -> list[BlockableSystem]:
    """Every system of the organisation once, by its label: what is switched on, what has a
    connection, servers added by hand included, and what is blocked though it is gone."""
    from oc8.connections.integrations import installed_integrations, integration_of_row
    from oc8.connections.tool_connection import not_retired

    blocked = await blocked_systems(db, tenant_id)
    installed = await installed_integrations(db)
    labels = {one.integration.tool_key: one.integration.label for one in installed}
    switched_on = {one.integration.tool_key for one in installed if one.available}
    row = m.McpConnection
    rows = await db.scalars(select(row).where(row.tenant_id == tenant_id, not_retired()))
    of_capas: dict[str, set[str]] = {}
    found: list[tuple[str, tuple[str, str]]] = []
    for conn in rows:
        # A capa that is switched off is not among the installed ones.
        if (integration := integration_of_row(conn)) is not None:
            labels.setdefault(integration.tool_key, integration.label)
        place = _made_by(conn)
        found.append((conn.name, place))
        if place[0]:
            of_capas.setdefault(place[0], set()).add(place[1])
    # A renamed connection is the system its capa says it is (`is_blocked`).
    declared = await _declared_by(db, of_capas)
    for name, label in declared.values():
        labels.setdefault(name, label)
    keys = {declared.get(place, (name, ""))[0] for name, place in found} | switched_on | blocked
    if blocked - labels.keys():
        labels = await _of_installed_capas(db, tenant_id) | labels
    twice = Counter(labels.get(key, key) for key in keys)

    def shown(key: str) -> str:
        label = labels.get(key, key)
        return f"{label} ({key})" if twice[label] > 1 and label != key else label

    return sorted(
        (BlockableSystem(key, shown(key), key in blocked) for key in keys),
        key=lambda one: (one.label.lower(), one.tool_key),
    )


async def set_blocked_systems(
    db: AsyncSession, *, tenant_id: uuid.UUID, tool_keys: Collection[str]
) -> None:
    """These and no others. The caller records who did it."""
    kept = sorted({key.strip() for key in tool_keys} - {""})
    if await change_settings(db, tenant_id, {BLOCKED_SYSTEMS_SETTING: kept}) is None:
        raise LookupError("organization not found")


async def change_blocked_systems(
    db: AsyncSession, *, principal: Principal, before: Collection[str], after: Collection[str]
) -> None:
    """`set_blocked_systems` with its audit entry. The caller holds the organisation
    (`locked_organization`) since it read `before`."""
    from oc8.audit import append_event

    await set_blocked_systems(db, tenant_id=principal.tenant_id, tool_keys=after)
    await append_event(
        db,
        tenant_id=principal.tenant_id,
        actor_type="operator",
        actor_id=None,
        category="admin",
        action="organization.settings.updated",
        resource={
            "organization_id": str(principal.tenant_id),
            "by": principal.subject,
            "before": {BLOCKED_SYSTEMS_SETTING: sorted(before)},
            "after": {BLOCKED_SYSTEMS_SETTING: sorted(after)},
        },
        principal=principal,
    )


async def carry_block(
    db: AsyncSession, conn: m.McpConnection, *, old_name: str, principal: Principal
) -> None:
    """After `conn` got another name: blocked before, it is blocked now. A block that named it
    by the old one names it by the new one. The old name stays blocked as well while another
    system goes by it, or one did that is gone: what was read there stays hidden."""
    # Also when it is not blocked: whoever blocks it now must find the new name.
    await locked_organization(db, conn.tenant_id)
    before = await blocked_systems(db, conn.tenant_id)
    if old_name not in before:
        # Blocked by what its capa calls it, it still is.
        return
    needed = await _another_goes_by(db, conn, old_name) or await _another_went_by(
        db, conn, old_name
    )
    after = before if needed else before - {old_name}
    # Last, and against what is going to be stored.
    if (await _goes_by(db, conn)).isdisjoint(after):
        after = after | {conn.name}
    if after != before:
        await change_blocked_systems(db, principal=principal, before=before, after=after)


async def _another_goes_by(db: AsyncSession, conn: m.McpConnection, name: str) -> bool:
    """Whether another connection has `name` or a block of it closes one, or a capa of the
    organisation declares it: on the disk or as installed, as either may make a connection
    of it."""
    if name in await _of_installed_capas(db, conn.tenant_id):
        return True
    keys: dict[str, set[str]] = {}
    for row in await db.scalars(
        select(m.McpConnection).where(m.McpConnection.tenant_id == conn.tenant_id)
    ):
        if row.id != conn.id and row.name == name:
            return True
        capa, key = _made_by(row)
        if capa:
            keys.setdefault(capa, set()).add(key)
    return name in (await _names_by_capa(db, keys)).values()


async def _another_went_by(db: AsyncSession, conn: m.McpConnection, name: str) -> bool:
    """Whether a system that is gone was blocked by `name`, as `blocked_among` tells it."""
    from oc8.data_rights.releases import system_of

    settings = await db.scalar(
        select(m.Organization.settings).where(m.Organization.id == conn.tenant_id)
    )
    here = list(
        await db.scalars(select(m.McpConnection).where(m.McpConnection.tenant_id == conn.tenant_id))
    )
    places = {"/".join(system_of(row)) for row in here}
    if _gone_by_name(settings).get(name, frozenset()) - places:
        return True
    still = {where for row in here for where in _where(row)}
    last = await _last_names(db, conn.tenant_id)
    return any(lost == name and where not in still for where, lost in last.items())


__all__ = [
    "BLOCKED_SYSTEMS_SETTING",
    "GONE_SETTING",
    "BlockableSystem",
    "blockable_systems",
    "blocked_among",
    "blocked_for_member",
    "blocked_systems",
    "carry_block",
    "change_blocked_systems",
    "is_blocked",
    "keep_names",
    "set_blocked_systems",
    "unknown_systems",
]

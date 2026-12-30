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
from typing import TYPE_CHECKING, Any, Final

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m
from oc8.auth import Principal
from oc8.db.lists import one_of
from oc8.tenants.settings import change_settings, locked_organization

if TYPE_CHECKING:
    from oc8.connections.integrations import Integration

#: In `organization.settings`: a list of tool keys.
BLOCKED_SYSTEMS_SETTING: Final = "blocked_systems"
#: By name, which systems a block of it closes though no connection says so: those that went
#: by it when their connection was deleted (`releases.system_of`, joined by "/"), and what
#: `_told_by_now` finds when it is blocked. Of a server added by hand that was deleted before
#: this was kept only "#" and the digest of where it led. It counts only while the name is
#: blocked, and nothing is taken away: else a system would open that nobody opened.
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
    """Whether the connection leads to a blocked system, by the same rule as what was read
    there is hidden: a new name or a new connection opens neither."""
    return bool(await blocked_by(db, conn))


async def blocked_by(db: AsyncSession, conn: m.McpConnection) -> frozenset[str]:
    """The names in the list that block the connection; none: it is open."""
    from oc8.data_rights.touched import system_key

    system = system_key(conn)
    found = (await _blocking(db, conn.tenant_id, [system])).get(system, frozenset())
    # One made for this call only is not stored.
    return found | ({conn.name} & await blocked_systems(db, conn.tenant_id))


async def integration_blocked_by(
    db: AsyncSession, tenant_id: uuid.UUID, integration: Integration
) -> frozenset[str]:
    """`blocked_by` for the system a capa connects to, whether it has a connection or not."""
    system = f"{integration.name}/{integration.connection_key}"
    found = (await _blocking(db, tenant_id, [system])).get(system, frozenset())
    return found | ({integration.tool_key} & await blocked_systems(db, tenant_id))


async def blocked_keys(
    db: AsyncSession, tenant_id: uuid.UUID, tool_keys: Collection[str]
) -> dict[str, frozenset[str]]:
    """Those of `tool_keys` that lead to blocked systems only, and the names in the list that
    block them. Where another one goes by the key too, each connection says it (`blocked_by`)."""
    if not tool_keys or not (names := await blocked_systems(db, tenant_id)):
        return {}
    found = {key: frozenset({key}) for key in tool_keys if key in names}
    places: dict[str, set[str]] = {}
    for conn in await _connections(db, tenant_id):
        if conn.name in tool_keys:
            places.setdefault(conn.name, set()).add(_place(conn))
    if missing := set(tool_keys) - places.keys() - found.keys():
        # Its connection has another name, or there is none yet.
        for capa, manifest in (await _manifests(db, await _capas(db, tenant_id))).items():
            for key, name, _label in _connections_in(manifest):
                if name in missing:
                    places.setdefault(name, set()).add(f"{capa}/{key}")
    by = await _blocking(db, tenant_id, {place for here in places.values() for place in here})
    for name, here in places.items():
        if here <= by.keys():
            found[name] = found.get(name, frozenset()).union(*(by[place] for place in here))
    return found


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
    key such a key belongs to. Also of a system whose connection or capa is gone by now."""
    return frozenset(await _blocking(db, tenant_id, systems))


async def _blocking(
    db: AsyncSession, tenant_id: uuid.UUID, systems: Collection[str]
) -> dict[str, frozenset[str]]:
    """`blocked_among`, with the names in the list that close each: the one rule for what is
    shown and for what may be used."""
    # Without the part that changes with the address of a server added by hand.
    places = {
        system: system.partition("#")[0] for system in systems if not system.startswith("oc8/")
    }
    if not places:
        return {}
    settings = await _settings(db, tenant_id)
    if not (blocked := _named(settings)):
        return {}
    kept = _gone_by_name(settings)
    capas = {capa for place in places.values() if (capa := place.partition("/")[0])}
    closed = await _closed_by(db, tenant_id, blocked, kept=kept, capas=capas)
    found = {
        system: names for system, place in places.items() if (names := _names_of(place, closed))
    }
    # A server added by hand of which nothing is known but where it led. Of two that led to
    # one place both are closed.
    known = {place for gone in kept.values() for place in gone}
    by_target = {
        system: names
        for system, place in places.items()
        if system not in found and place.startswith("/") and place not in known
        if (names := _names_of("#" + system.partition("#")[2], closed))
    }
    if by_target:
        # Of one that is still there its name says it.
        here = {_place(conn) for conn in await _connections(db, tenant_id)}
        found |= {one: names for one, names in by_target.items() if places[one] not in here}
    return found


def _names_of(place: str, closed: Mapping[str, Collection[str]]) -> frozenset[str]:
    return frozenset(name for name, places in closed.items() if place in places)


async def _closed_by(
    db: AsyncSession,
    tenant_id: uuid.UUID,
    names: Collection[str],
    *,
    kept: Mapping[str, Collection[str]],
    capas: Collection[str],
) -> dict[str, set[str]]:
    """What a block of each of `names` closes, in the terms of `GONE_SETTING`: the connections
    of the name, what is kept by it, and what `capas` declare by it."""
    row = m.McpConnection
    named = await db.scalars(select(row).where(row.tenant_id == tenant_id, one_of(row.name, names)))
    closed = {name: set(kept.get(name, ())) for name in names}
    for conn in named:
        closed[conn.name].add(_place(conn))
    for capa, manifest in (await _manifests(db, capas)).items():
        for key, name, _label in _connections_in(manifest):
            if name in closed:
                closed[name].add(f"{capa}/{key}")
    return closed


async def _settings(db: AsyncSession, tenant_id: uuid.UUID) -> Any:
    return await db.scalar(select(m.Organization.settings).where(m.Organization.id == tenant_id))


async def _connections(db: AsyncSession, tenant_id: uuid.UUID) -> list[m.McpConnection]:
    row = m.McpConnection
    return list(await db.scalars(select(row).where(row.tenant_id == tenant_id)))


async def _capas(db: AsyncSession, tenant_id: uuid.UUID) -> set[str]:
    """Those the organisation has, and those a connection or a lost name is from."""
    lost = m.LostSystemName
    found = set(await db.scalars(select(m.Capa.name).where(m.Capa.tenant_id == tenant_id)))
    found |= set(await db.scalars(select(lost.capa).where(lost.tenant_id == tenant_id)))
    found |= {_made_by(conn)[0] for conn in await _connections(db, tenant_id)}
    return found - {""}


def _place(conn: m.McpConnection) -> str:
    from oc8.data_rights.releases import system_of

    return "/".join(system_of(conn))


def _by_target(digests: Collection[str]) -> frozenset[str]:
    """As `GONE_SETTING` has a server of which only the digest of where it led is known."""
    return frozenset(f"#{digest[:_DIGEST]}" for digest in digests)


def _led_to(conn: m.McpConnection) -> frozenset[str]:
    from oc8.data_rights.systems import target_of

    return _by_target([hashlib.sha256(part.encode()).hexdigest() for part in target_of(conn)])


async def _told_by_now(
    db: AsyncSession, tenant_id: uuid.UUID, names: Collection[str]
) -> dict[str, frozenset[str]]:
    """What `GONE_SETTING` is to have once `names` are blocked: what it has, and what a block of
    them closes by something that may change or go while it lasts. That is what the capas
    declare, and which system lost a name, for one deleted before `keep_names` was there. Its
    loss is forgotten when a connection of the name leads where it did
    (`lost_names.claim_for_connection`), so that one tells of it as well."""
    found = _gone_by_name(await _settings(db, tenant_id))
    if not names:
        return found
    here = await _connections(db, tenant_id)
    live = {_place(conn) for conn in here}
    more: list[tuple[str, Collection[str]]] = [
        (name, {where})
        for where, name in (await _last_names(db, tenant_id)).items()
        if where not in live
    ]
    for conn in here:
        if not _made_by(conn)[0]:
            more.append((conn.name, _led_to(conn)))
    capas = await _capas(db, tenant_id)
    # After an update the disk says the new name already, and what is installed the earlier one.
    declared = [*(await _manifests(db, capas)).items(), *(await _installed(db, capas)).items()]
    for capa, manifest in declared:
        more += [(name, {f"{capa}/{key}"}) for key, name, _ in _connections_in(manifest)]
    for name, places in more:
        if name in names and places:
            found[name] = found.get(name, frozenset()).union(places)
    return found


def _stored(gone: Mapping[str, Collection[str]]) -> dict[str, Any]:
    return {GONE_SETTING: {name: sorted(places) for name, places in gone.items()}}


async def keep_blocked(db: AsyncSession, tenant_id: uuid.UUID) -> None:
    """Where a capa may declare another name than before: what is closed by the one it declares
    now stays closed when it declares yet another. Holds the organisation only if there is
    something new to keep."""
    names = await blocked_systems(db, tenant_id)
    if await _told_by_now(db, tenant_id, names) == _gone_by_name(await _settings(db, tenant_id)):
        return
    await locked_organization(db, tenant_id)
    names = await blocked_systems(db, tenant_id)
    await change_settings(db, tenant_id, _stored(await _told_by_now(db, tenant_id, names)))


async def _last_names(db: AsyncSession, tenant_id: uuid.UUID) -> dict[str, str]:
    """The name a system lost last, which one that is gone had to its end, by the system as in
    `GONE_SETTING`."""
    lost = m.LostSystemName
    rows = await db.scalars(
        select(lost).where(lost.tenant_id == tenant_id).order_by(lost.lost_at, lost.id)
    )
    found: dict[str, str] = {}
    for row in rows:
        if row.capa:
            found[f"{row.capa}/{row.connection_key}"] = row.name
        else:
            found |= dict.fromkeys(_by_target(row.target), row.name)
    return found


async def keep_names(
    db: AsyncSession, tenant_id: uuid.UUID, deleted: Collection[m.McpConnection]
) -> None:
    """After connections were deleted: keep which systems they were, by each name they went by.
    Nothing else says it of a server added by hand. Also of a name that is not blocked: a new
    system of that name may be blocked later. Late, as it holds the organisation."""
    organization = await locked_organization(db, tenant_id)
    if organization is None:
        return
    known = _gone_by_name(organization.settings)
    gone = dict(known)
    for conn in deleted:
        for name in await _goes_by(db, conn):
            gone[name] = gone.get(name, frozenset()) | {_place(conn)}
    # Of a blocked server added by hand also where it led: the same one may be added again
    # under a free name (`keep_out`).
    blocked = _named(organization.settings)
    for name, places in (await _closed_by(db, tenant_id, blocked, kept=gone, capas=())).items():
        for conn in deleted:
            if not _made_by(conn)[0] and _place(conn) in places:
                gone[name] = gone.get(name, frozenset()) | _led_to(conn)
    if gone != known:
        await change_settings(db, tenant_id, _stored(gone))


async def keep_out(db: AsyncSession, conn: m.McpConnection) -> None:
    """After a server was added by hand or its settings changed: if it is the very server of a
    blocked one, there or deleted, that block closes it too, whatever its name is. Otherwise a
    block would end by adding the server once more. One that leads elsewhere is another."""
    tenant_id = conn.tenant_id
    if _made_by(conn)[0] or not await blocked_systems(db, tenant_id):
        return
    organization = await locked_organization(db, tenant_id)
    if organization is None:
        return
    kept, place = _gone_by_name(organization.settings), _place(conn)
    closed = await _closed_by(db, tenant_id, _named(organization.settings), kept=kept, capas=())
    same = _led_to(conn)
    twins = {
        _place(one)
        for one in await _connections(db, tenant_id)
        if one.id != conn.id and not _made_by(one)[0] and _led_to(one) == same
    }
    more = {
        name: kept.get(name, frozenset()) | {place}
        for name, places in closed.items()
        if place not in places and places & (same | twins)
    }
    if more:
        await change_settings(db, tenant_id, _stored(kept | more))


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
    return {
        (capa, key): (name, label)
        for capa, manifest in (await _manifests(db, keys)).items()
        for key, name, label in _connections_in(manifest)
        if key in keys[capa]
    }


async def _manifests(db: AsyncSession, capas: Collection[str]) -> dict[str, Any]:
    from oc8.capas.discovery import find_plugin

    manifests: dict[str, Any] = {}
    for capa in capas:
        found = find_plugin(capa)
        if found is not None and found.manifest is not None:
            manifests[capa] = found.manifest
    if lost := set(capas) - manifests.keys():
        manifests |= await _installed(db, lost)
    return manifests


async def _installed(db: AsyncSession, capas: Collection[str]) -> dict[str, Any]:
    rows = await db.execute(
        select(m.Capa.name, m.CapaVersion.manifest)
        .join(m.CapaVersion, m.Capa.current_version_id == m.CapaVersion.id)
        .where(one_of(m.Capa.name, capas))
    )
    return dict(rows.tuples().all())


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
    #: Not in the list itself, but closed by these names in it: there the block ends.
    blocked_by: tuple[str, ...] = ()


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

    closed = await blocked_keys(db, tenant_id, keys - blocked)
    return sorted(
        (
            BlockableSystem(key, shown(key), key in blocked, tuple(sorted(closed.get(key, ()))))
            for key in keys
        ),
        key=lambda one: (one.label.lower(), one.tool_key),
    )


async def set_blocked_systems(
    db: AsyncSession, *, tenant_id: uuid.UUID, tool_keys: Collection[str]
) -> None:
    """These and no others. The caller records who did it."""
    names = {key.strip() for key in tool_keys} - {""}
    if await locked_organization(db, tenant_id) is None:
        raise LookupError("organization not found")
    changed: dict[str, Any] = {BLOCKED_SYSTEMS_SETTING: sorted(names)}
    gone = await _told_by_now(db, tenant_id, names)
    if gone != _gone_by_name(await _settings(db, tenant_id)):
        changed |= _stored(gone)
    await change_settings(db, tenant_id, changed)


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
    db: AsyncSession,
    conn: m.McpConnection,
    *,
    old_name: str,
    led_to: Collection[str],
    principal: Principal,
) -> None:
    """After `conn` got another name: blocked before, it is blocked now. A block that named it
    by the old one names it by the new one. The old name stays blocked as well while another
    system goes by it, or anything would open without it: a rename ends no block.
    `led_to`: for a server added by hand the digests of where it led under the old name."""
    # Also when it is not blocked: whoever blocks it now must find the new name.
    tenant_id = conn.tenant_id
    await locked_organization(db, tenant_id)
    before = await blocked_systems(db, tenant_id)
    if old_name not in before:
        # Blocked by what its capa calls it, it still is.
        return
    goes_by = await _goes_by(db, conn)

    def closing(names: frozenset[str]) -> frozenset[str]:
        # Last, and against what is going to be stored.
        return names | {conn.name} if goes_by.isdisjoint(names) else names

    kept = _gone_by_name(await _settings(db, tenant_id))
    if told_by_it := kept.get(old_name, frozenset()) & _by_target(led_to):
        # What is closed because this one led there goes with it.
        kept[conn.name] = kept.get(conn.name, frozenset()) | told_by_it
        await change_settings(db, tenant_id, _stored(kept))
    after = closing(before - {old_name})
    capas = await _capas(db, tenant_id)
    closed, still = [
        {
            place
            for places in (await _closed_by(db, tenant_id, names, kept=kept, capas=capas)).values()
            for place in places
        }
        for names in (before, after)
    ]
    if closed - still or await _another_goes_by(db, conn, old_name):
        after = closing(before)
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


__all__ = [
    "BLOCKED_SYSTEMS_SETTING",
    "GONE_SETTING",
    "BlockableSystem",
    "blockable_systems",
    "blocked_among",
    "blocked_by",
    "blocked_keys",
    "blocked_systems",
    "carry_block",
    "change_blocked_systems",
    "integration_blocked_by",
    "is_blocked",
    "keep_blocked",
    "keep_names",
    "keep_out",
    "set_blocked_systems",
    "unknown_systems",
]

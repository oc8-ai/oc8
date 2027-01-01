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
from collections.abc import Collection, Iterable, Mapping
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Any, Final

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m
from oc8.auth import Principal
from oc8.connections.names import plain_name
from oc8.tenants.settings import change_settings, locked_organization

if TYPE_CHECKING:
    from oc8.connections.integrations import Integration

#: In `organization.settings`: a list of tool keys.
BLOCKED_SYSTEMS_SETTING: Final = "blocked_systems"
#: By name, which systems a block of it closes though no connection says so: those that went
#: by it when their connection was deleted (`releases.system_of`, joined by "/"), and what
#: `Blocks.told_by_now` finds when it is blocked. Of a server added by hand that was deleted before
#: this was kept only "#" and the digest of where it led (`_led_to`). It counts only while the
#: name is blocked, and nothing is taken away, not even when an administrator ends the block:
#: blocked again, the name closes the same. It goes with the organisation.
GONE_SETTING: Final = "blocked_systems_gone"
#: How much of the digest of its target the key of a server added by hand ends with
#: (`touched.system_key`).
_DIGEST: Final = 16


async def blocked_systems(db: AsyncSession, tenant_id: uuid.UUID) -> frozenset[str]:
    """The tool keys of the blocked systems."""
    return _named(await _settings(db, tenant_id))


async def _settings(db: AsyncSession, tenant_id: uuid.UUID) -> Any:
    return await db.scalar(select(m.Organization.settings).where(m.Organization.id == tenant_id))


def _named(settings: Any) -> frozenset[str]:
    listed = settings.get(BLOCKED_SYSTEMS_SETTING) if isinstance(settings, dict) else None
    if not isinstance(listed, list):
        return frozenset()
    return frozenset(plain_name(str(name)) for name in listed if name) - {""}


def _gone_by_name(settings: Any) -> dict[str, frozenset[str]]:
    listed = settings.get(GONE_SETTING) if isinstance(settings, dict) else None
    if not isinstance(listed, dict):
        return {}
    return _merged(
        (str(name), map(str, places)) for name, places in listed.items() if isinstance(places, list)
    )


def blocks_for_backup(settings: Any) -> dict[str, Any]:
    """What a backup carries of the settings, under their own keys in its manifest."""
    gone = {name: sorted(places) for name, places in _gone_by_name(settings).items()}
    return {BLOCKED_SYSTEMS_SETTING: sorted(_named(settings)), GONE_SETTING: gone}


def damaged_in_backup(manifest: Mapping[str, Any]) -> list[str]:
    """The keys of `blocks_for_backup` that are there and cannot be read. A backup from before
    has none of them."""

    def names(value: Any) -> bool:
        return isinstance(value, list) and all(isinstance(one, str) for one in value)

    names_, gone = manifest.get(BLOCKED_SYSTEMS_SETTING, []), manifest.get(GONE_SETTING, {})
    sound = isinstance(gone, dict) and all(map(names, gone.values()))
    return [
        key
        for key, fine in ((BLOCKED_SYSTEMS_SETTING, names(names_)), (GONE_SETTING, sound))
        if not fine
    ]


def _merged(*several: Iterable[tuple[str, Iterable[str]]]) -> dict[str, frozenset[str]]:
    found: dict[str, frozenset[str]] = {}
    for pairs in several:
        for name, places in pairs:
            if more := frozenset(places):
                found[plain_name(name)] = found.get(plain_name(name), frozenset()) | more
    return found


# ------------------------------------------------------------- what the list closes


@dataclass(frozen=True)
class Blocks:
    """The list and what tells whom it closes, read at once: one answer for what is shown and
    for what may be used. For one check, never for a run: a block bites on the next call."""

    names: frozenset[str]
    #: `GONE_SETTING`.
    kept: Mapping[str, frozenset[str]]
    #: The connections of the organisation, and by capa the manifest it installed. Both empty
    #: when nothing is blocked, unless `_load` was asked for them.
    connections: tuple[m.McpConnection, ...] = ()
    installed: Mapping[str, Any] = field(default_factory=dict)
    _said: dict[str, dict[str, tuple[str, str]]] = field(default_factory=dict)

    def declared(self, capa: str) -> dict[str, tuple[str, str]]:
        """By connection key the tool key and the label the capa declares: from the disk, else
        from what the organisation installed."""
        from oc8.capas.discovery import find_plugin

        if capa not in self._said:
            found = find_plugin(capa) if capa else None
            on_disk = found.manifest if found is not None else None
            manifest = on_disk if on_disk is not None else self.installed.get(capa)
            self._said[capa] = _connections_in(manifest)
        return self._said[capa]

    def goes_by(self, conn: m.McpConnection) -> set[str]:
        """Its own name, and the one its capa gave it, as it may have been renamed."""
        capa, key = _made_by(conn)
        declared = self.declared(capa).get(key)
        return {plain_name(conn.name)} | ({declared[0]} if declared else set())

    def closing(self, system: str) -> frozenset[str]:
        """The names in the list that close what was read in `system`, a key as
        `data_rights.touched.system_key` gives it."""
        # Without the part that changes with the address of a server added by hand.
        place, _, digest = system.partition("#")
        if not self.names or place.startswith("oc8/"):
            return frozenset()
        capa, _, key = place.partition("/")
        by = {plain_name(one.name) for one in self.connections if _place(one) == place}
        by |= {name for name, places in self.kept.items() if place in places}
        if declared := self.declared(capa).get(key):
            by.add(declared[0])
        if found := self.names & by:
            return found
        # A server added by hand of which nothing is known but where it led. Of two that led to
        # one place both are closed. Of one that is still there its name says it.
        known = any(place in places for places in self.kept.values())
        if capa or known or any(_place(one) == place for one in self.connections):
            return frozenset()
        return self.names & {name for name, places in self.kept.items() if f"#{digest}" in places}

    def of(self, conn: m.McpConnection) -> frozenset[str]:
        """The names in the list that block the connection; none: it is open."""
        from oc8.data_rights.touched import system_key

        if not self.names:
            return frozenset()
        # One made for this call only is not among the stored.
        return self.closing(system_key(conn)) | (self.names & {plain_name(conn.name)})

    def of_integration(self, integration: Integration) -> frozenset[str]:
        """`of` for the system a capa connects to, whether it has a connection or not."""
        there = self.closing(f"{integration.name}/{integration.connection_key}")
        return there | (self.names & {plain_name(integration.tool_key)})

    def of_keys(
        self, tool_keys: Collection[str], *, some: bool = False
    ) -> dict[str, frozenset[str]]:
        """Those of `tool_keys` that lead to blocked systems only, and the names that block them.
        Where an open one goes by the key too, the connection a call takes says it (`of`).
        `some`: also those of which only one is blocked."""
        found: dict[str, frozenset[str]] = {}
        for key in tool_keys if self.names else ():
            name = plain_name(key)
            places = {_place(one) for one in self.connections if plain_name(one.name) == name}
            if not places and name not in self.names:
                # Its connection has another name, or there is none yet.
                places = {
                    f"{capa}/{at}"
                    for capa in self.capas()
                    for at, (declared, _label) in self.declared(capa).items()
                    if declared == name
                }
            by = [self.closing(place) for place in places]
            closed = any(by) if some else bool(by) and all(by)
            if names := (self.names & {name}).union(*(by if closed else [])):
                found[key] = names
        return found

    def capas(self) -> set[str]:
        """Those the organisation has, and those a connection is from."""
        return ({*self.installed} | {_made_by(one)[0] for one in self.connections}) - {""}

    def places_of(self, names: Collection[str]) -> frozenset[str]:
        """What a block of `names` closes, in the terms of `GONE_SETTING`."""
        found = {_place(one) for one in self.connections if plain_name(one.name) in names}
        for name in names:
            found |= self.kept.get(name, frozenset())
        for capa in self.capas():
            found |= {
                f"{capa}/{key}" for key, (name, _) in self.declared(capa).items() if name in names
            }
        return frozenset(found)

    def told_by_now(self, lost: Collection[m.LostSystemName]) -> list[tuple[str, frozenset[str]]]:
        """By name, what it closes by something that may change or go while a block of it lasts:
        what the capas declare, and which system lost it, for one deleted before `keep_names`
        was there. Its loss is forgotten when a connection of the name leads where it did
        (`lost_names.claim_for_connection`), so that one tells of it as well."""
        live = {_place(one) for one in self.connections}
        found = [(name, _one(at)) for at, name in _last_names(lost).items() if at not in live]
        found += [(one.name, _led_to(one)) for one in self.connections if not _made_by(one)[0]]
        for capa in self.capas() | {one.capa for one in lost if one.capa}:
            # After an update the disk says the new name already, and what is installed the
            # earlier one.
            for says in (self.declared(capa), _connections_in(self.installed.get(capa))):
                found += [(name, _one(f"{capa}/{key}")) for key, (name, _) in says.items()]
        return found


def _one(place: str) -> frozenset[str]:
    return frozenset({place})


async def load_blocks(db: AsyncSession, tenant_id: uuid.UUID) -> Blocks:
    """One query while nothing is blocked, and three otherwise, however much is asked of it."""
    return await _load(db, tenant_id)


async def _load(db: AsyncSession, tenant_id: uuid.UUID, *, whole: bool = False) -> Blocks:
    settings = await _settings(db, tenant_id)
    names = _named(settings)
    if not names and not whole:
        return Blocks(names, {})
    row = m.McpConnection
    connections = await db.scalars(select(row).where(row.tenant_id == tenant_id))
    installed = await db.execute(
        select(m.Capa.name, m.CapaVersion.manifest)
        .outerjoin(m.CapaVersion, m.Capa.current_version_id == m.CapaVersion.id)
        .where(m.Capa.tenant_id == tenant_id)
    )
    return Blocks(
        names, _gone_by_name(settings), tuple(connections), dict(installed.tuples().all())
    )


async def is_blocked(db: AsyncSession, conn: m.McpConnection) -> bool:
    """Whether the connection leads to a blocked system, by the same rule as what was read
    there is hidden: a new name or a new connection opens neither."""
    return bool(await blocked_by(db, conn))


async def blocked_by(
    db: AsyncSession, conn: m.McpConnection, *, blocks: Blocks | None = None
) -> frozenset[str]:
    """`Blocks.of`. `blocks`: read already for this very check."""
    return (blocks or await load_blocks(db, conn.tenant_id)).of(conn)


async def integration_blocked_by(
    db: AsyncSession, tenant_id: uuid.UUID, integration: Integration
) -> frozenset[str]:
    """`Blocks.of_integration`."""
    return (await load_blocks(db, tenant_id)).of_integration(integration)


async def blocked_keys(
    db: AsyncSession, tenant_id: uuid.UUID, tool_keys: Collection[str]
) -> dict[str, frozenset[str]]:
    """`Blocks.of_keys`."""
    return (await load_blocks(db, tenant_id)).of_keys(tool_keys)


async def blocked_among(
    db: AsyncSession, tenant_id: uuid.UUID, systems: Collection[str]
) -> frozenset[str]:
    """Those of `systems`, by the key that marks what was read there
    (`data_rights.touched.system_key`), that are blocked. The one place that says which tool
    key such a key belongs to. Also of a system whose connection or capa is gone by now."""
    if all(system.startswith("oc8/") for system in systems):
        return frozenset()
    blocks = await load_blocks(db, tenant_id)
    return frozenset(system for system in systems if blocks.closing(system))


# ------------------------------------------------------------------ what tells a system


def _made_by(conn: m.McpConnection) -> tuple[str, str]:
    """The capa and its connection key; both empty for a server added by hand."""
    config = conn.config if isinstance(conn.config, dict) else {}
    return str(config.get("_plugin_name") or ""), str(config.get("_connection_key") or "")


def _place(conn: m.McpConnection) -> str:
    from oc8.data_rights.releases import system_of

    return "/".join(system_of(conn))


def _by_target(digests: Collection[str]) -> frozenset[str]:
    """As `GONE_SETTING` has a server of which only the digest of where it led is known."""
    return frozenset(f"#{digest[:_DIGEST]}" for digest in digests)


def _led_to(conn: m.McpConnection) -> frozenset[str]:
    """Which server one added by hand is, as `GONE_SETTING` has it. One reached over the web is
    told by its address too, after "@": what else is set there makes no other server of it. Of
    a command the settings tell, as they may lead the same one to another system."""
    from oc8.data_rights.systems import target_of
    from oc8.net.outbound import server_address

    found = _by_target([hashlib.sha256(part.encode()).hexdigest() for part in target_of(conn)])
    address = server_address(conn.server_url or "") if conn.transport != "stdio" else None
    if address is None:
        return found
    return found | {f"@{hashlib.sha256(address.encode()).hexdigest()[:_DIGEST]}"}


def where_to(conn: m.McpConnection) -> frozenset[str]:
    """Where a server added by hand leads and nothing else of it: the address of one reached
    over the web, the command and its settings of another."""
    return _only_where(_led_to(conn))


def _only_where(led_to: frozenset[str]) -> frozenset[str]:
    return frozenset(one for one in led_to if one.startswith("@")) or led_to


def _last_names(lost: Collection[m.LostSystemName]) -> dict[str, str]:
    """The name a system lost last, which one that is gone had to its end, by the system as in
    `GONE_SETTING`."""
    found: dict[str, str] = {}
    for row in sorted(lost, key=lambda one: (one.lost_at, one.id)):
        if row.capa:
            found[f"{row.capa}/{row.connection_key}"] = row.name
        else:
            found |= dict.fromkeys(_by_target(row.target), row.name)
    return found


def _connections_in(manifest: Any) -> dict[str, tuple[str, str]]:
    """By key the tool key and the label of every connection the capa declares."""
    from oc8.capas.manifest import ManifestError, parse_manifest

    if not isinstance(manifest, dict):
        return {}
    try:
        parsed = parse_manifest(manifest)
    except ManifestError:
        return {}
    pack = parsed.tool_pack
    label = parsed.label or parsed.name
    return {conn.key: (plain_name(conn.name), label) for conn in pack.connections} if pack else {}


# ------------------------------------------------------ what is kept while a block lasts


async def _lost(db: AsyncSession, tenant_id: uuid.UUID) -> list[m.LostSystemName]:
    lost = m.LostSystemName
    return list(await db.scalars(select(lost).where(lost.tenant_id == tenant_id)))


async def _keep(
    db: AsyncSession,
    tenant_id: uuid.UUID,
    gone: Mapping[str, Collection[str]],
    changed: Mapping[str, Any] | None = None,
) -> None:
    kept = {name: sorted(places) for name, places in gone.items()}
    await change_settings(db, tenant_id, {**(changed or {}), GONE_SETTING: kept})


async def keep_blocked(db: AsyncSession, tenant_id: uuid.UUID) -> None:
    """Where a capa may declare another name than before: what is closed by the one it declares
    now stays closed when it declares yet another. Holds the organisation only if there is
    something new to keep."""
    if not await blocked_systems(db, tenant_id):
        return
    lost = await _lost(db, tenant_id)
    for locked in (False, True):
        if locked:
            await locked_organization(db, tenant_id)
        blocks = await _load(db, tenant_id)
        gone = _merged(blocks.kept.items(), _of(blocks.names, blocks.told_by_now(lost)))
        if gone == blocks.kept:
            return
    await _keep(db, tenant_id, gone)


def _of(
    names: Collection[str], told: Iterable[tuple[str, Iterable[str]]]
) -> list[tuple[str, Iterable[str]]]:
    return [(name, places) for name, places in told if plain_name(name) in names]


@dataclass(frozen=True)
class _Gone:
    names: frozenset[str]
    place: str
    #: Empty for one a capa made.
    led_to: frozenset[str]


def _as_gone(blocks: Blocks, connections: Iterable[m.McpConnection]) -> list[_Gone]:
    return [
        _Gone(
            frozenset(blocks.goes_by(conn)),
            _place(conn),
            frozenset() if _made_by(conn)[0] else _led_to(conn),
        )
        for conn in connections
    ]


def _with_gone(
    blocks: Blocks, kept: Mapping[str, frozenset[str]], gone: Iterable[_Gone]
) -> dict[str, frozenset[str]]:
    """Which systems they were, by each name they went by. Of a blocked server added by hand
    also where it led: the same one may be added again under a free name (`keep_out`)."""
    gone = list(gone)
    found = _merged(kept.items(), ((name, _one(one.place)) for one in gone for name in one.names))
    led_to = [
        (name, one.led_to)
        for one in gone
        for name, places in found.items()
        if name in blocks.names and one.place in places
    ]
    return _merged(found.items(), led_to)


async def keep_names(
    db: AsyncSession, tenant_id: uuid.UUID, deleted: Collection[m.McpConnection]
) -> None:
    """After connections were deleted: keep which systems they were, by each name they went by.
    Nothing else says it of a server added by hand. Also of a name that is not blocked: a new
    system of that name may be blocked later. Late, as it holds the organisation."""
    if await locked_organization(db, tenant_id) is None:
        return
    blocks = await _load(db, tenant_id, whole=True)
    gone = _with_gone(blocks, blocks.kept, _as_gone(blocks, deleted))
    if gone != blocks.kept:
        await _keep(db, tenant_id, gone)


async def keep_out(db: AsyncSession, conn: m.McpConnection) -> None:
    """After a server was added by hand or leads elsewhere than before (`where_to`): if it is
    the very server of a blocked one, there or deleted, that block closes it too, whatever its
    name is. Otherwise a block would end by adding the server once more. One that leads
    elsewhere is another."""
    if _made_by(conn)[0] or not await blocked_systems(db, conn.tenant_id):
        return
    if await locked_organization(db, conn.tenant_id) is None:
        return
    blocks = await _load(db, conn.tenant_id)
    if more := _same_as_a_blocked_one(blocks, conn):
        await _keep(db, conn.tenant_id, _merged(blocks.kept.items(), more))


def _same_as_a_blocked_one(
    blocks: Blocks, conn: m.McpConnection
) -> list[tuple[str, frozenset[str]]]:
    same, place = _led_to(conn), _place(conn)
    twins = {
        _place(one)
        for one in blocks.connections
        if one.id != conn.id and not _made_by(one)[0] and _led_to(one) & same
    }
    closed = {name: blocks.places_of([name]) for name in blocks.names}
    return [
        (name, _one(place))
        for name, places in closed.items()
        if place not in places and places & (same | twins)
    ]


@dataclass(frozen=True)
class BeforeRestore:
    """What told of the systems before every connection was replaced."""

    told: list[tuple[str, frozenset[str]]]
    gone: list[_Gone]


async def before_restore(db: AsyncSession, tenant_id: uuid.UUID) -> BeforeRestore:
    blocks = await _load(db, tenant_id, whole=True)
    told = blocks.told_by_now(await _lost(db, tenant_id))
    return BeforeRestore(told, _as_gone(blocks, blocks.connections))


async def after_restore(
    db: AsyncSession, tenant_id: uuid.UUID, before: BeforeRestore, manifest: Mapping[str, Any]
) -> frozenset[str]:
    """The list of the backup is joined with the one of today: a restore can close and never
    opens. What today's closed before stays closed, whatever the connections of the backup are
    called. The names the backup added. Late, as it holds the organisation."""
    if await locked_organization(db, tenant_id) is None:
        return frozenset()
    for one in list(db.identity_map.values()):
        if isinstance(one, m.McpConnection | m.LostSystemName):
            db.expire(one)  # as it was before
    blocks = await _load(db, tenant_id, whole=True)
    today = blocks.names
    blocks = replace(
        blocks,
        names=today | _named(manifest),
        kept=_merged(blocks.kept.items(), _gone_by_name(manifest).items()),
    )
    told = _of(blocks.names, [*before.told, *blocks.told_by_now(await _lost(db, tenant_id))])
    gone = _with_gone(blocks, _merged(blocks.kept.items(), told), before.gone)
    # What the list of the backup closes among its own connections it says itself.
    of_today = replace(blocks, names=today, kept=gone)
    # One that is as it was stays as it was: also one that stood open beside a blocked one.
    were = {(one.place, _only_where(one.led_to)) for one in before.gone}
    more: list[tuple[str, frozenset[str]]] = []
    for conn in blocks.connections:
        if not _made_by(conn)[0] and (_place(conn), where_to(conn)) not in were:
            more += _same_as_a_blocked_one(of_today, conn)
    names = {BLOCKED_SYSTEMS_SETTING: sorted(blocks.names)}
    await _keep(db, tenant_id, _merged(gone.items(), more), names)
    return blocks.names - today


# -------------------------------------------------------------------- the settings page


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
    # And one that is gone: what was read there is still stored.
    known |= _gone_by_name(await _settings(db, tenant_id)).keys()
    return sorted({*map(plain_name, tool_keys)} - {*map(plain_name, known)} - {""})


@dataclass(frozen=True)
class BlockableSystem:
    tool_key: str
    label: str
    blocked: bool
    #: Not in the list itself, but it or one of its name is closed by these names in it: there
    #: the block ends.
    blocked_by: tuple[str, ...] = ()


async def blockable_systems(db: AsyncSession, tenant_id: uuid.UUID) -> list[BlockableSystem]:
    """Every system of the organisation once, by its label: what is switched on, what has a
    connection, servers added by hand included, and what is blocked though it is gone."""
    from oc8.connections.integrations import installed_integrations, integration_of_row
    from oc8.connections.tool_connection import RETIRED_KEY

    blocks = await _load(db, tenant_id, whole=True)
    blocked = blocks.names
    installed = await installed_integrations(db)
    labels = {plain_name(one.integration.tool_key): one.integration.label for one in installed}
    keys = {plain_name(one.integration.tool_key) for one in installed if one.available} | blocked
    for conn in blocks.connections:
        if RETIRED_KEY in (conn.config or {}):
            continue
        # A capa that is switched off is not among the installed ones.
        if (integration := integration_of_row(conn)) is not None:
            labels.setdefault(plain_name(integration.tool_key), integration.label)
        # A renamed connection is the system its capa says it is (`is_blocked`).
        capa, at = _made_by(conn)
        name, label = blocks.declared(capa).get(at, (plain_name(conn.name), ""))
        if label:
            labels.setdefault(name, label)
        keys.add(name)
    if blocked - labels.keys():
        for manifest in blocks.installed.values():
            for name, label in _connections_in(manifest).values():
                labels.setdefault(name, label)
    twice = Counter(labels.get(key, key) for key in keys)

    def shown(key: str) -> str:
        label = labels.get(key, key)
        return f"{label} ({key})" if twice[label] > 1 and label != key else label

    closed = blocks.of_keys(keys - blocked, some=True)
    return sorted(
        (
            BlockableSystem(key, shown(key), key in blocked, tuple(sorted(closed.get(key, ()))))
            for key in keys
        ),
        key=lambda one: (one.label.lower(), one.tool_key),
    )


async def set_blocked_systems(
    db: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    tool_keys: Collection[str],
) -> None:
    """These and no others. The caller records who did it."""
    names = {*map(plain_name, tool_keys)} - {""}
    if await locked_organization(db, tenant_id) is None:
        raise LookupError("organization not found")
    changed: dict[str, Any] = {BLOCKED_SYSTEMS_SETTING: sorted(names)}
    blocks = await _load(db, tenant_id, whole=True)
    told = _of(names, blocks.told_by_now(await _lost(db, tenant_id)))
    gone = _merged(blocks.kept.items(), told)
    if gone != blocks.kept:
        changed[GONE_SETTING] = {name: sorted(places) for name, places in gone.items()}
    await change_settings(db, tenant_id, changed)


async def change_blocked_systems(
    db: AsyncSession,
    *,
    principal: Principal,
    before: Collection[str],
    after: Collection[str],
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
    tenant_id, old, new = conn.tenant_id, plain_name(old_name), plain_name(conn.name)
    await locked_organization(db, tenant_id)
    before = await blocked_systems(db, tenant_id)
    if old not in before or old == new:
        # Blocked by what its capa calls it, it still is.
        return
    blocks = await _load(db, tenant_id, whole=True)
    goes_by = blocks.goes_by(conn)

    def closing(names: frozenset[str]) -> frozenset[str]:
        # Last, and against what is going to be stored.
        return names | {new} if goes_by.isdisjoint(names) else names

    where = _by_target(led_to) | (_led_to(conn) if led_to else frozenset())
    if told_by_it := blocks.kept.get(old, frozenset()) & where:
        # What is closed because this one led there goes with it.
        blocks = replace(blocks, kept=_merged(blocks.kept.items(), [(new, told_by_it)]))
        await _keep(db, tenant_id, blocks.kept)
    after = closing(before - {old})
    if blocks.places_of(before) - blocks.places_of(after) or _another_goes_by(blocks, conn, old):
        after = closing(before)
    if after != before:
        await change_blocked_systems(db, principal=principal, before=before, after=after)


def _another_goes_by(blocks: Blocks, conn: m.McpConnection, name: str) -> bool:
    """Whether another connection has `name`, or a capa of the organisation declares it: on the
    disk or as installed, as either may make a connection of it."""
    if any(one.id != conn.id and plain_name(one.name) == name for one in blocks.connections):
        return True
    says = [*map(blocks.declared, blocks.capas()), *map(_connections_in, blocks.installed.values())]
    return any(name == declared for one in says for declared, _label in one.values())


__all__ = [
    "BLOCKED_SYSTEMS_SETTING",
    "GONE_SETTING",
    "BlockableSystem",
    "Blocks",
    "after_restore",
    "before_restore",
    "blockable_systems",
    "blocked_among",
    "blocked_by",
    "blocked_keys",
    "blocked_systems",
    "blocks_for_backup",
    "carry_block",
    "change_blocked_systems",
    "damaged_in_backup",
    "integration_blocked_by",
    "is_blocked",
    "keep_blocked",
    "keep_names",
    "keep_out",
    "load_blocks",
    "set_blocked_systems",
    "unknown_systems",
    "where_to",
]

"""Which feeds the logins of members have, and whether they are read."""

from __future__ import annotations

import datetime as dt
import logging
import uuid
from collections.abc import Collection
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any

from sqlalchemy import ColumnElement, and_, false, func, not_, or_, select, true
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m
from oc8.connections.blocked import blocked_systems, integration_blocked_by
from oc8.db.base import uuid7
from oc8.db.lists import one_of
from oc8.db.session import bind_member
from oc8.world.own import gone
from oc8.world.own.contract import RegisteredFeed
from oc8.world.own.daily import Daily, asked_for
from oc8.world.own.gone import Login
from oc8.world.own.store import account_of

if TYPE_CHECKING:
    from oc8.connections.integrations import Integration

logger = logging.getLogger(__name__)


def _integration(manifest: Any) -> Integration | None:
    from oc8.capas.manifest import ManifestError, parse_manifest
    from oc8.connections.integrations import integration_from_manifest

    try:
        return integration_from_manifest(parse_manifest(manifest))
    except ManifestError:
        return None


async def _registered(db: AsyncSession, tenant_id: uuid.UUID) -> list[tuple[str, RegisteredFeed]]:
    """The feeds of the capas switched on in this organisation, without those of a system an
    administrator blocked: nothing is read there. A capa is handed no login but of the kind
    its own tools sign in with."""
    from oc8.capas.contributions import own_feeds_for
    from oc8.capas.discovery import find_plugin
    from oc8.capas.loader import load_plugin

    names = await db.scalars(
        select(m.Capa.name)
        .join(m.CapaInstallation, m.CapaInstallation.capa_id == m.Capa.id)
        .where(m.CapaInstallation.status == "enabled")
        .order_by(m.Capa.name)
    )
    found: list[tuple[str, RegisteredFeed]] = []
    for name in names.all():
        plugin = find_plugin(name)
        if plugin is None or plugin.manifest is None or not load_plugin(plugin):
            continue
        feeds = own_feeds_for(name)
        if not feeds:
            continue
        integration = _integration(plugin.manifest)
        if integration is None or await integration_blocked_by(db, tenant_id, integration):
            continue
        signs_in = (integration.provider, integration.credential_type)
        found += [
            (key, feed)
            for key, feed in feeds.items()
            if (feed.provider, feed.credential_type) == signs_in
        ]
    return found


async def not_blocked(db: AsyncSession, tenant_id: uuid.UUID) -> ColumnElement[bool]:
    """Which sources are shown while an administrator blocks systems: what was read there
    before stays, and is there again once they are open. Of a login that several capas read,
    the feeds of the open ones stay. Whether a capa is switched on makes no difference."""
    from oc8.capas.discovery import find_plugin

    if not await blocked_systems(db, tenant_id):
        return true()
    installed = await db.execute(
        select(m.Capa.name, m.CapaVersion.manifest).outerjoin(
            m.CapaVersion, m.Capa.current_version_id == m.CapaVersion.id
        )
    )
    providers, types = set(), set()
    for name, stored in installed.all():
        plugin = find_plugin(name)
        integration = _integration(plugin.manifest if plugin and plugin.manifest else stored)
        if integration is None:
            continue
        if await integration_blocked_by(db, tenant_id, integration):
            providers.add(integration.provider)
            types.add(integration.credential_type)
    source, oauth, credential = m.WorldOwnSource, m.OAuthConnection, m.Credential

    def signed_in_with(
        some_providers: Collection[str | None], some_types: Collection[str | None]
    ) -> ColumnElement[bool]:
        by_oauth = select(oauth.id).where(one_of(oauth.provider, {*some_providers} - {None}))
        by_type = select(credential.id).where(
            one_of(credential.credential_type, {*some_types} - {None})
        )
        return or_(
            func.coalesce(source.oauth_connection_id.in_(by_oauth), false()),
            func.coalesce(source.credential_id.in_(by_type), false()),
        )

    still_open = [
        and_(source.feed == key, signed_in_with({feed.provider}, {feed.credential_type}))
        for key, feed in await _registered(db, tenant_id)
    ]
    return or_(not_(signed_in_with(providers, types)), *still_open)


def _matching(
    registered: list[tuple[str, RegisteredFeed]], login: Login
) -> dict[str, RegisteredFeed]:
    """By key. Of two capas with the same one the first by name reads it, not both."""
    found: dict[str, RegisteredFeed] = {}
    for key, feed in registered:
        if isinstance(login, m.OAuthConnection):
            fits = feed.provider == login.provider and login.grant_type == "authorization_code"
        else:
            fits = feed.credential_type == login.credential_type and _reads(key, feed, login)
        if fits:
            found.setdefault(key, feed)
    return found


def _reads(key: str, feed: RegisteredFeed, login: m.Credential) -> bool:
    """A capa that fails over a login has no feed for it. The member still has the login."""
    try:
        return feed.reads is None or feed.reads(dict(login.field_values or {}))
    except Exception as exc:
        logger.warning("own: feed %s cannot say what it reads: %s", key, type(exc).__name__)
        return False


async def feeds_of(db: AsyncSession, login: Login) -> dict[str, RegisteredFeed]:
    return _matching(await _registered(db, login.tenant_id), login)


def opens(login: Login, feed: RegisteredFeed) -> bool:
    return isinstance(login, m.Credential) or feed.opened_by(list(login.scopes or []))


async def connected(db: AsyncSession, login: Login) -> None:
    """After a member connected a login: its feeds are read from now on."""
    if login.owner_member_id is None:
        return
    for key, feed in (await feeds_of(db, login)).items():
        if opens(login, feed):
            await _add(db, login, key, state="filling")
        elif feed.optional:
            await _add(db, login, key, state="offered", problem="scope_missing")
        else:
            await _add(db, login, key, state="paused", problem="scope_missing")


async def offer(db: AsyncSession, tenant_id: uuid.UUID) -> None:
    """The feeds of logins that were there before their feed was: their member decides."""
    registered = await _registered(db, tenant_id)
    if not registered:
        return
    oauth, credential = m.OAuthConnection, m.Credential
    here = select(m.OrgMember.id).where(
        m.OrgMember.tenant_id == tenant_id, m.OrgMember.deleted_at.is_(None)
    )
    logins: list[Login] = [
        *await db.scalars(select(oauth).where(oauth.owner_member_id.in_(here))),
        *await db.scalars(select(credential).where(credential.owner_member_id.in_(here))),
    ]
    for login in logins:
        for key, feed in _matching(registered, login).items():
            if feed.optional and not opens(login, feed):
                await _add(db, login, key, state="offered", problem="scope_missing")
            else:
                await _add(db, login, key, state="offered")


async def _add(db: AsyncSession, login: Login, key: str, **fields: str) -> None:
    """If it is not there yet: what the member chose before stays."""
    await db.flush()
    await bind_member(db, login.owner_member_id)
    which = "credential_id" if isinstance(login, m.Credential) else "oauth_connection_id"
    await db.execute(
        insert(m.WorldOwnSource)
        .values(
            id=uuid7(),
            tenant_id=login.tenant_id,
            member_id=login.owner_member_id,
            feed=key,
            account=account_of(login),
            **{which: login.id},
            **fields,
        )
        .on_conflict_do_nothing()
    )
    await bind_member(db, None)


async def login_of(db: AsyncSession, source: m.WorldOwnSource) -> Login | None:
    """The login of a source, if it is still its member's."""
    login: Login | None
    if source.credential_id is not None:
        login = await db.get(m.Credential, source.credential_id)
    else:
        login = await db.get(m.OAuthConnection, source.oauth_connection_id)
    return login if login is not None and login.owner_member_id == source.member_id else None


@dataclass(frozen=True)
class OwnSource:
    """A source as its member is told of it."""

    id: uuid.UUID
    feed: str
    account: str
    state: str
    problem: str | None
    read_at: dt.datetime | None
    login: Login | None
    #: It is read now, or as soon as the runner gets to it. Said only by `switch`.
    is_due: bool = False


async def _shown(db: AsyncSession, row: m.WorldOwnSource) -> OwnSource:
    login = await login_of(db, row)
    return OwnSource(row.id, row.feed, row.account, row.state, row.problem, row.read_at, login)


async def listed(
    db: AsyncSession, *, tenant_id: uuid.UUID, member_id: uuid.UUID
) -> list[OwnSource]:
    """The member's, whatever their state."""
    row = m.WorldOwnSource
    await bind_member(db, member_id)
    rows = await db.scalars(
        select(row)
        .where(row.tenant_id == tenant_id, row.member_id == member_id)
        .order_by(row.account, row.feed, row.id)
    )
    found = rows.all()
    await bind_member(db, None)
    return [await _shown(db, one) for one in found]


async def switch(
    db: AsyncSession,
    source_id: uuid.UUID,
    *,
    tenant_id: uuid.UUID,
    member_id: uuid.UUID,
    on: bool,
    now: dt.datetime,
) -> OwnSource | None:
    """For the member themselves. None: there is none, or it is somebody else's."""
    source = await _held(db, source_id, tenant_id=tenant_id, member_id=member_id)
    if source is None:
        return None
    if on and source.state not in ("filling", "live") and await _is_closed(db, source):
        return replace(await _shown(db, source), problem="scope_missing")
    if on:
        await switch_on(db, source, now=now)
    else:
        await switch_off(db, source)
    return replace(await _shown(db, source), is_due=_is_due(source, now))


def _is_due(source: m.WorldOwnSource, now: dt.datetime) -> bool:
    """Whether it is its turn now, or a pass is at it."""
    if source.state not in ("filling", "live"):
        return False
    if source.claimed_until is not None and source.claimed_until > now:
        return True
    return Daily.of(source.token).is_due(now, source.next_at)


async def _is_closed(db: AsyncSession, source: m.WorldOwnSource) -> bool:
    """Whether it is one that a login need not open, and this one does not."""
    login = await login_of(db, source)
    feed = (await feeds_of(db, login)).get(source.feed) if login is not None else None
    return login is not None and feed is not None and feed.optional and not opens(login, feed)


async def look(
    db: AsyncSession, *, tenant_id: uuid.UUID, member_id: uuid.UUID, now: dt.datetime
) -> bool:
    """The member looks at what is theirs: of the feeds that wait for this
    (`when_looked_at`) those are due that were not just read, and that no pass is at.
    Whether one of them is due now, or being read."""
    whose = {"tenant_id": tenant_id, "member_id": member_id}
    registered = await _registered(db, tenant_id)
    if not any(feed.when_looked_at for _, feed in registered):
        return False
    is_reading = False
    for one in await listed(db, **whose):
        if one.login is None:
            continue
        feed = _matching(registered, one.login).get(one.feed)
        if feed is None or not feed.when_looked_at:
            continue
        source = await _held(db, one.id, **whose)
        if source is None or source.state not in ("filling", "live"):
            continue
        is_claimed = source.claimed_until is not None and source.claimed_until > now
        daily = Daily.of(source.token)
        if not is_claimed and not daily.was_just_read(now, source.read_at):
            daily = replace(daily, asked=True)
            await bind_member(db, member_id)
            source.token, source.next_at = daily.in_(source.token), None
            await db.flush()
            await bind_member(db, None)
        is_reading = is_reading or _is_due(source, now)
    return is_reading


async def _held(
    db: AsyncSession, source_id: uuid.UUID, *, tenant_id: uuid.UUID, member_id: uuid.UUID
) -> m.WorldOwnSource | None:
    """As it is now, and nobody else changes it until the transaction ends."""
    row = m.WorldOwnSource
    await bind_member(db, member_id)
    found = await db.scalar(
        select(row)
        .where(row.id == source_id, row.tenant_id == tenant_id, row.member_id == member_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    await bind_member(db, None)
    return found


async def has_any(db: AsyncSession, *, tenant_id: uuid.UUID, member_id: uuid.UUID) -> bool:
    """Whether something of the member's own is read, or was and is kept."""
    row, shown = m.WorldOwnSource, await not_blocked(db, tenant_id)
    await bind_member(db, member_id)
    found = await db.scalar(
        select(row.id)
        .where(row.tenant_id == tenant_id, row.member_id == member_id, shown)
        .where(row.state.in_(("filling", "live", "paused")))
        .limit(1)
    )
    await bind_member(db, None)
    return found is not None


async def not_all_here(db: AsyncSession, *, tenant_id: uuid.UUID, member_id: uuid.UUID) -> set[str]:
    """Which of "filling" and "paused" an account of the member's is. One without the
    service misses nothing."""
    row, shown = m.WorldOwnSource, await not_blocked(db, tenant_id)
    await bind_member(db, member_id)
    states = await db.scalars(
        select(row.state)
        .where(row.tenant_id == tenant_id, row.member_id == member_id, shown)
        .where(row.state.in_(("filling", "paused")))
        .where(row.problem.is_distinct_from("no_service"))
    )
    found = set(states)
    await bind_member(db, None)
    return found


async def chats_read_at(
    db: AsyncSession, *, tenant_id: uuid.UUID, member_id: uuid.UUID
) -> dt.datetime | None:
    """From when the member's chats are, of several lists the oldest. None: there are none."""
    row, entry = m.WorldOwnSource, m.WorldOwnEntry
    shown = await not_blocked(db, tenant_id)
    await bind_member(db, member_id)
    has_chats = (
        select(entry.id)
        .where(entry.source_id == row.id, entry.member_id == member_id, entry.kind == "chat")
        .exists()
    )
    found: dt.datetime | None = await db.scalar(
        select(func.min(row.read_at)).where(
            row.tenant_id == tenant_id,
            row.member_id == member_id,
            row.state != "off",
            has_chats,
            shown,
        )
    )
    await bind_member(db, None)
    return found


async def _as_it_is(db: AsyncSession, source: m.WorldOwnSource) -> bool:
    """A pass may have stored a page since the row was read. What seems empty already
    would not be emptied."""
    whose = {"tenant_id": source.tenant_id, "member_id": source.member_id}
    return await _held(db, source.id, **whose) is not None


async def switch_on(db: AsyncSession, source: m.WorldOwnSource, *, now: dt.datetime) -> None:
    """The member wants it read. `source`: as read with its member bound."""
    if not await _as_it_is(db, source) or source.state in ("filling", "live"):
        return
    await bind_member(db, source.member_id)
    source.state, source.token = "filling", asked_for(source.token)
    source.problem = source.next_at = source.claimed_until = None
    # Off and on again is no way round the wait of a look: it is read once that is over.
    again_at = Daily.of(source.token).asked_again_at()
    if again_at is not None and again_at > now:
        source.next_at = again_at
    await db.flush()
    await bind_member(db, None)


async def switch_off(db: AsyncSession, source: m.WorldOwnSource) -> None:
    """The member does not want it read: what was, goes."""
    if not await _as_it_is(db, source):
        return
    source.state = "off"
    await gone.empty(db, source)


__all__ = [
    "OwnSource",
    "chats_read_at",
    "connected",
    "feeds_of",
    "has_any",
    "listed",
    "login_of",
    "look",
    "not_blocked",
    "offer",
    "opens",
    "switch",
    "switch_off",
    "switch_on",
]

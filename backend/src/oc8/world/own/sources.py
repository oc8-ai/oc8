"""Which feeds the logins of members have, and whether they are read."""

from __future__ import annotations

import datetime as dt
import logging
import uuid
from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m
from oc8.db.base import uuid7
from oc8.db.session import bind_member
from oc8.world.own import gone
from oc8.world.own.contract import RegisteredFeed
from oc8.world.own.gone import Login
from oc8.world.own.store import account_of

logger = logging.getLogger(__name__)


async def _registered(db: AsyncSession) -> list[tuple[str, RegisteredFeed]]:
    """The feeds of the capas switched on in this organisation. A capa is handed no login
    but of the kind its own tools sign in with."""
    from oc8.capas.contributions import own_feeds_for
    from oc8.capas.discovery import find_plugin
    from oc8.capas.loader import load_plugin
    from oc8.capas.manifest import ManifestError, parse_manifest
    from oc8.connections.integrations import integration_from_manifest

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
        try:
            integration = integration_from_manifest(parse_manifest(plugin.manifest))
        except ManifestError:
            continue
        if integration is None:
            continue
        signs_in = (integration.provider, integration.credential_type)
        found += [
            (key, feed)
            for key, feed in feeds.items()
            if (feed.provider, feed.credential_type) == signs_in
        ]
    return found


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
    return _matching(await _registered(db), login)


def opens(login: Login, feed: RegisteredFeed) -> bool:
    return isinstance(login, m.Credential) or feed.opened_by(list(login.scopes or []))


async def connected(db: AsyncSession, login: Login) -> None:
    """After a member connected a login: its feeds are read from now on."""
    if login.owner_member_id is None:
        return
    for key, feed in (await feeds_of(db, login)).items():
        if opens(login, feed):
            await _add(db, login, key, state="filling")
        else:
            await _add(db, login, key, state="paused", problem="scope_missing")


async def offer(db: AsyncSession, tenant_id: uuid.UUID) -> None:
    """The feeds of logins that were there before their feed was: their member decides."""
    registered = await _registered(db)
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
        for key in _matching(registered, login):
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
) -> OwnSource | None:
    """For the member themselves. None: there is none, or it is somebody else's."""
    source = await _held(db, source_id, tenant_id=tenant_id, member_id=member_id)
    if source is None:
        return None
    await (switch_on if on else switch_off)(db, source)
    return await _shown(db, source)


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
    row = m.WorldOwnSource
    await bind_member(db, member_id)
    found = await db.scalar(
        select(row.id)
        .where(row.tenant_id == tenant_id, row.member_id == member_id)
        .where(row.state.in_(("filling", "live", "paused")))
        .limit(1)
    )
    await bind_member(db, None)
    return found is not None


async def not_all_here(db: AsyncSession, *, tenant_id: uuid.UUID, member_id: uuid.UUID) -> set[str]:
    """Which of "filling" and "paused" an account of the member's is."""
    row = m.WorldOwnSource
    await bind_member(db, member_id)
    states = await db.scalars(
        select(row.state)
        .where(row.tenant_id == tenant_id, row.member_id == member_id)
        .where(row.state.in_(("filling", "paused")))
    )
    found = set(states)
    await bind_member(db, None)
    return found


async def _as_it_is(db: AsyncSession, source: m.WorldOwnSource) -> bool:
    """A pass may have stored a page since the row was read. What seems empty already
    would not be emptied."""
    whose = {"tenant_id": source.tenant_id, "member_id": source.member_id}
    return await _held(db, source.id, **whose) is not None


async def switch_on(db: AsyncSession, source: m.WorldOwnSource) -> None:
    """The member wants it read. `source`: as read with its member bound."""
    if not await _as_it_is(db, source) or source.state in ("filling", "live"):
        return
    await bind_member(db, source.member_id)
    source.state = "filling"
    source.problem = source.next_at = source.claimed_until = None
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
    "connected",
    "feeds_of",
    "has_any",
    "listed",
    "login_of",
    "offer",
    "opens",
    "switch",
    "switch_off",
    "switch_on",
]

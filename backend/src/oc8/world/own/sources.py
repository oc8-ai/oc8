"""Which feeds the logins of members have, and whether they are read."""

from __future__ import annotations

import uuid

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
            fits = feed.credential_type == login.credential_type and (
                feed.reads is None or feed.reads(dict(login.field_values or {}))
            )
        if fits:
            found.setdefault(key, feed)
    return found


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


async def switch_on(db: AsyncSession, source: m.WorldOwnSource) -> None:
    """The member wants it read. `source`: as read with its member bound."""
    if source.state in ("filling", "live"):
        return
    await bind_member(db, source.member_id)
    source.state = "filling"
    source.problem = source.next_at = source.claimed_until = None
    await db.flush()
    await bind_member(db, None)


async def switch_off(db: AsyncSession, source: m.WorldOwnSource) -> None:
    """The member does not want it read: what was, goes."""
    source.state = "off"
    await gone.empty(db, source)


__all__ = [
    "connected",
    "feeds_of",
    "login_of",
    "offer",
    "opens",
    "switch_off",
    "switch_on",
]

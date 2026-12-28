"""Everything that deletes a member's own appointments, mails and chats.

Nobody is bound to all members at once: they are bound one after another, and none
afterwards. It ends with the caller's transaction, like what brought it about.

A login without an owner is the organisation's. It has no personal feed, as only a
member's own login gets one (`sources`), so there is nothing to delete for it."""

from __future__ import annotations

import datetime as dt
import uuid

from sqlalchemy import ColumnElement, Delete, delete, not_, select
from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m
from oc8.db.session import bind_member
from oc8.world.own.daily import asked_for, left_of
from oc8.world.own.store import account_of, in_window

Login = m.OAuthConnection | m.Credential


async def forget_login(db: AsyncSession, login: Login) -> None:
    """Before a login is deleted: its feeds go, with all that was read by them."""
    if login.owner_member_id is None:
        return
    source = m.WorldOwnSource
    await _delete(db, login.owner_member_id, delete(source).where(_of(login)))


async def login_edited(db: AsyncSession, login: Login) -> None:
    """After a login's values changed: if it has another account now, nothing of the old
    one stays. A feed that stopped goes on, and a pass that is at it with the old values
    says nothing more of the login. Whoever asks with it while its member is away tries it
    again (`own.refused`)."""
    if isinstance(login, m.Credential):
        login.refused_at = None
        # A new password alone changes nothing else of the row.
        login.updated_at = dt.datetime.now(dt.UTC)
        await db.flush()
    await _begin_anew(db, login, m.WorldOwnSource.account != account_of(login))
    if login.owner_member_id is None:
        return
    await _by_scope(db, login)
    source = m.WorldOwnSource
    await bind_member(db, login.owner_member_id)
    held = await db.scalars(
        select(source)
        .where(_of(login), source.state.in_(("filling", "live", "paused")))
        .order_by(source.id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    for row in held.all():
        if row.state != "live":
            row.state, row.token = "filling", asked_for(row.token)
        row.problem = row.next_at = row.claimed_until = None
    await db.flush()
    await bind_member(db, None)


async def account_changed(db: AsyncSession, login: Login) -> None:
    """After a change that may lead to another account, though its name may be the same."""
    await _begin_anew(db, login)


async def _begin_anew(db: AsyncSession, login: Login, *which: ColumnElement[bool]) -> None:
    if login.owner_member_id is None:
        return
    source = m.WorldOwnSource
    await bind_member(db, login.owner_member_id)
    held = await db.scalars(
        select(source)
        .where(_of(login), *which)
        .order_by(source.id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    for row in held.all():
        row.account = account_of(login)
        is_read = row.state in ("filling", "live", "paused")
        if is_read:
            row.state = "filling"
        await empty(db, row)
        if is_read:
            row.token = asked_for(row.token)
    await bind_member(db, login.owner_member_id)
    await db.flush()
    await bind_member(db, None)


async def _by_scope(db: AsyncSession, login: Login) -> None:
    """Of the feeds a login need not open: what it opens now is read if that alone was
    missing, and what it does not is only offered. One that is off stays off."""
    # Deferred: it needs this module.
    from oc8.world.own.sources import feeds_of, opens

    optional = {key: feed for key, feed in (await feeds_of(db, login)).items() if feed.optional}
    if not optional or login.owner_member_id is None:
        return
    source = m.WorldOwnSource
    await bind_member(db, login.owner_member_id)
    held = await db.scalars(
        select(source)
        .where(_of(login), source.state != "off", source.feed.in_(optional))
        .order_by(source.id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    for row in held.all():
        if not opens(login, optional[row.feed]):
            await back_to_offer(db, row)
        elif row.problem == "scope_missing":
            row.state, row.problem, row.token = "filling", None, asked_for(row.token)
    await bind_member(db, login.owner_member_id)
    await db.flush()
    await bind_member(db, None)


async def back_to_offer(db: AsyncSession, source: m.WorldOwnSource) -> None:
    """Its login does not open it (any more). What was read by it goes: nobody would
    bring it up to date."""
    source.state, source.problem = "offered", "scope_missing"
    await empty(db, source)


async def empty(db: AsyncSession, source: m.WorldOwnSource) -> None:
    """Delete what was read by this feed, and where reading it left off. A pass that is
    at it stores nothing more (`store.put`). How often it was read stays known
    (`own.daily`), and of an offer why it is no more than that."""
    await bind_member(db, source.member_id)
    source.token = left_of(source.token)
    source.next_at = source.claimed_until = None
    if source.state != "offered":
        source.problem = None
    source.read_at = None
    await db.flush()
    entry = m.WorldOwnEntry
    await _delete(db, source.member_id, delete(entry).where(entry.source_id == source.id))


async def forget_member(db: AsyncSession, *, tenant_id: uuid.UUID, member_id: uuid.UUID) -> None:
    """A member leaves: their row stays (a soft delete), so no foreign key does this."""
    source = m.WorldOwnSource
    theirs = delete(source).where(source.tenant_id == tenant_id, source.member_id == member_id)
    await _delete(db, member_id, theirs)


async def prune(db: AsyncSession, *, tenant_id: uuid.UUID, now: dt.datetime) -> int:
    """Delete what the window has left behind. Returns how many entries."""
    member, entry = m.OrgMember, m.WorldOwnEntry
    # Also those who left.
    members = await db.scalars(select(member.id).where(member.tenant_id == tenant_id))
    removed = 0
    for member_id in members.all():
        old = delete(entry).where(entry.tenant_id == tenant_id, entry.member_id == member_id)
        removed += await _delete(db, member_id, old.where(not_(in_window(now))))
    return removed


def _of(login: Login) -> ColumnElement[bool]:
    if isinstance(login, m.Credential):
        return m.WorldOwnSource.credential_id == login.id
    return m.WorldOwnSource.oauth_connection_id == login.id


async def _delete(db: AsyncSession, member_id: uuid.UUID, rows: Delete) -> int:
    await bind_member(db, member_id)
    result = await db.execute(rows.execution_options(synchronize_session=False))
    await bind_member(db, None)
    return int(getattr(result, "rowcount", 0) or 0)


__all__ = [
    "account_changed",
    "back_to_offer",
    "empty",
    "forget_login",
    "forget_member",
    "login_edited",
    "prune",
]

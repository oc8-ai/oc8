"""RLS-bound sessions.

Every request runs inside a single transaction whose first statement pins the
tenant via a transaction-local GUC (`set_config(..., is_local=true)`). RLS
policies read `current_setting('app.tenant_id', true)` and fail closed (see no
rows) when it is unset, so a code path that forgets to bind a tenant leaks
nothing -- with one deliberate exception: `organization` (migration 0013)
grants an unbound session read access to every row, specifically so
tenant_session(None) can enumerate all tenants (used by the Trigger Service's
cron scheduler and webhook handler to discover which tenants have due/
matching triggers). Mutations on `organization` still strictly require a
bound tenant_id, so an unbound session can read broadly but never write.
Every other tenant-scoped table remains fully fail-closed when unbound.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from sqlalchemy import Connection, event, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import Session, SessionTransaction

from oc8.config import get_settings
from oc8.db.engine import get_sessionmaker


@asynccontextmanager
async def tenant_session(
    tenant_id: uuid.UUID | None, *, sessions: async_sessionmaker[AsyncSession] | None = None
) -> AsyncIterator[AsyncSession]:
    """Open a transaction bound to ``tenant_id`` (or unbound, fail-closed), on a
    connection of the pool unless ``sessions`` has others."""
    sm = sessions or get_sessionmaker()
    async with sm() as session:
        if tenant_id is not None:
            await session.execute(
                text("SELECT set_config('app.tenant_id', :tid, true)"),
                {"tid": str(tenant_id)},
            )
        try:
            yield session
            await session.commit()
        except Exception:
            await session.rollback()
            raise


async def bind_member(db: AsyncSession, member_id: uuid.UUID | None) -> None:
    """Open the rows that are `member_id`'s alone (`models.world_own`) to this transaction;
    None closes them again. To be called right before each statement about them: many
    places end a transaction and bind only the organisation again (`lent` for one), and
    without a member there is nothing to see, never everybody's. Pending changes are not
    sent first: they would go under the binding before."""
    await db.execute(
        text("SELECT set_config('app.member_id', :mid, true)"),
        {"mid": str(member_id) if member_id is not None else ""},
        execution_options={"autoflush": False},
    )


async def bind_watch_matcher(db: AsyncSession) -> None:
    """Let this transaction read what all members of the organisation watch, and what
    happened at it, and add to the latter (`models.world_watch`). Only for the matcher in
    `world.watch`, in a transaction that does nothing else: it holds until the end of it.
    To change or delete such a row the member has to be bound."""
    await db.execute(
        text("SELECT set_config('app.world_watching', 'on', true)"),
        execution_options={"autoflush": False},
    )


class NotLendable(RuntimeError):
    """The session cannot give its connection back now: something would be lost."""


async def lendable(session: AsyncSession) -> str:
    """The organisation `session` is bound to, for `lent`. Raises unless its transaction
    only ever read: ending it would store half of a caller's work. Not noticed: what else
    hangs on the transaction, an advisory lock or a setting."""
    if not session.in_transaction() or session.in_nested_transaction():
        raise NotLendable("not in a transaction of its own")
    if session.sync_session.expire_on_commit:
        raise NotLendable("every loaded object would be read again")
    if session.new or session.dirty or session.deleted:
        raise NotLendable("unsaved changes")
    row = await session.execute(
        text(
            "SELECT current_setting('app.tenant_id', true), pg_current_xact_id_if_assigned()::text"
        )
    )
    bound, writes = row.one()
    if writes is not None:
        raise NotLendable("the transaction has written, or locked a row")
    if not bound:
        raise NotLendable("bound to no organisation")
    return str(bound)


@asynccontextmanager
async def lent(session: AsyncSession, bound: str) -> AsyncIterator[None]:
    """Give the connection of `session` back to the pool while something slow is asked.
    `bound`: from `lendable`, asked before anything of one's own was written, which is
    stored here. Loaded objects stay as they are.

    Afterwards the session is bound to the same organisation again; after an error it is
    not, and sees nothing."""
    await session.commit()
    yield
    await session.execute(text("SELECT set_config('app.tenant_id', :tid, true)"), {"tid": bound})


def bind_when_next_used(session: AsyncSession, tenant_id: uuid.UUID | str) -> None:
    """Have the next transaction of `session` bound to the organisation as it begins, for
    a session that has just ended one. Unlike a statement now it needs no connection yet:
    if there is none then, that is an error, and never a session that sees nothing."""
    bound = False

    def bind(_: Session, __: SessionTransaction, connection: Connection) -> None:
        nonlocal bound
        if not bound:
            connection.execute(
                text("SELECT set_config('app.tenant_id', :tid, true)"), {"tid": str(tenant_id)}
            )
            bound = True

    event.listen(session.sync_session, "after_begin", bind)


@asynccontextmanager
async def owner_session() -> AsyncIterator[AsyncSession]:
    """Schema-owner session: bypasst RLS, für Cross-Tenant-Operationen wie
    Tenant-Erstellung, die die RLS-Policies der App-Rolle verbieten (Migrationen
    0013/0015 beschränken `organization` INSERT auf `id =
    current_setting('app.tenant_id')`, was kein owner-session-Aufrufer setzt)."""
    engine = create_async_engine(get_settings().migration_async_url, hide_parameters=True)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with sessions() as session:
            try:
                yield session
                await session.commit()
            except Exception:
                await session.rollback()
                raise
    finally:
        await engine.dispose()

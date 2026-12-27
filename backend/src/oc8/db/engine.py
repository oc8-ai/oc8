"""Async engine and session factory.

Beside the pool there are a few connections for renewing sign-ins (`renewal_sessions`):
that is done for callers who each hold one of the pool already, and would have no end if
it waited for another."""

from __future__ import annotations

import asyncio
from typing import Any, Final

from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.pool import NullPool

from oc8.config import get_settings

#: The most connections of this process that renew sign-ins, beside those of the pool.
RENEWAL_CONNECTIONS: Final = 2

_engine: AsyncEngine | None = None
_sessionmaker: async_sessionmaker[AsyncSession] | None = None
_renewals: tuple[AsyncEngine, async_sessionmaker[AsyncSession], asyncio.Semaphore] | None = None


def _create(**pool: Any) -> AsyncEngine:
    settings = get_settings()
    # An error of the database's has the parameters in its text otherwise, and with it the
    # log and the traces: what somebody searched for, or what was to be stored.
    engine = create_async_engine(
        settings.database_url, echo=settings.log_sql, hide_parameters=True, **pool
    )
    if settings.otel_enabled:
        from opentelemetry.instrumentation.sqlalchemy import SQLAlchemyInstrumentor

        SQLAlchemyInstrumentor().instrument(engine=engine.sync_engine)
    return engine


def get_engine() -> AsyncEngine:
    global _engine
    if _engine is None:
        _engine = _create(pool_pre_ping=True)
    return _engine


def get_sessionmaker() -> async_sessionmaker[AsyncSession]:
    global _sessionmaker
    if _sessionmaker is None:
        _sessionmaker = async_sessionmaker(get_engine(), expire_on_commit=False, autoflush=False)
    return _sessionmaker


def renewal_sessions() -> tuple[async_sessionmaker[AsyncSession], asyncio.Semaphore]:
    """Sessions for renewing sign-ins, and what to hold while one is open. A connection is
    opened for each and closed after it: a sign-in is renewed about once an hour."""
    global _renewals
    if _renewals is None:
        engine = _create(poolclass=NullPool)
        makes = async_sessionmaker(engine, expire_on_commit=False, autoflush=False)
        _renewals = engine, makes, asyncio.Semaphore(RENEWAL_CONNECTIONS)
    return _renewals[1], _renewals[2]


async def dispose_engine() -> None:
    global _engine, _sessionmaker, _renewals
    if _engine is not None:
        await _engine.dispose()
    if _renewals is not None:
        await _renewals[0].dispose()
    _engine = None
    _sessionmaker = None
    _renewals = None

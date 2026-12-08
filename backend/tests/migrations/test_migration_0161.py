"""0161: remember sessions -- the table, its RLS, one row per token hash, and
no place in a backup."""

from __future__ import annotations

import datetime as dt
import uuid

import pytest
import sqlalchemy as sa
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import create_async_engine

from oc8 import models as m
from oc8.backup.tables import EXCLUDED_TABLES
from oc8.config import get_settings
from tests.conftest import AppSessionFactory

pytestmark = pytest.mark.asyncio


def _row(tenant: uuid.UUID, token_hash: str) -> m.MemberSession:
    return m.MemberSession(
        tenant_id=tenant,
        member_id=uuid.uuid4(),
        family_id=uuid.uuid4(),
        token_hash=token_hash,
        expires_at=dt.datetime.now(tz=dt.UTC) + dt.timedelta(days=30),
    )


async def test_the_table_exists() -> None:
    engine = create_async_engine(get_settings().migration_async_url)
    try:
        async with engine.connect() as conn:
            rows = await conn.execute(
                sa.text("SELECT column_name FROM information_schema.columns WHERE table_name = :t"),
                {"t": "member_session"},
            )
            columns = {row[0] for row in rows}
    finally:
        await engine.dispose()
    assert {
        "tenant_id",
        "member_id",
        "family_id",
        "token_hash",
        "password_fp",
        "second_factor_at",
        "user_agent",
        "expires_at",
        "last_used_at",
        "rotated_at",
        "replaced_by",
        "revoked_at",
    } <= columns


async def test_the_member_carries_a_revocation_epoch() -> None:
    engine = create_async_engine(get_settings().migration_async_url)
    try:
        async with engine.connect() as conn:
            rows = await conn.execute(
                sa.text(
                    "SELECT data_type, is_nullable FROM information_schema.columns "
                    "WHERE table_name = 'org_member' AND column_name = 'sessions_revoked_at'"
                )
            )
            found = rows.one()
    finally:
        await engine.dispose()
    assert tuple(found) == ("timestamp with time zone", "YES")


async def test_sessions_are_not_backed_up() -> None:
    assert "member_session" in EXCLUDED_TABLES


async def test_rls_isolates_sessions(app_session: AppSessionFactory) -> None:
    tenant_a, tenant_b = uuid.uuid4(), uuid.uuid4()
    async with app_session(tenant_a) as db:
        db.add(_row(tenant_a, uuid.uuid4().hex))
    async with app_session(tenant_a) as db:
        assert len((await db.execute(select(m.MemberSession))).scalars().all()) >= 1
    async with app_session(tenant_b) as db:
        assert (await db.execute(select(m.MemberSession))).scalars().all() == []


async def test_a_token_hash_is_stored_once(app_session: AppSessionFactory) -> None:
    tenant = uuid.uuid4()
    token_hash = uuid.uuid4().hex
    async with app_session(tenant) as db:
        db.add(_row(tenant, token_hash))
    with pytest.raises(IntegrityError):
        async with app_session(tenant) as db:
            db.add(_row(tenant, token_hash))

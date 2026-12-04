"""The per-document access list and the per-source opt-in (migration 0153)."""

from __future__ import annotations

import uuid
from pathlib import Path

import psycopg
import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import select

from oc8 import models as m
from tests.conftest import AppSessionFactory


@pytest.mark.asyncio
async def test_document_access_row_round_trips(app_session: AppSessionFactory) -> None:
    tenant = uuid.uuid4()
    kb_id, source_id = uuid.uuid4(), uuid.uuid4()
    async with app_session(tenant) as db:
        db.add(
            m.KbDocumentAccess(
                tenant_id=tenant,
                kb_id=kb_id,
                data_source_id=source_id,
                source_uri="doc://1",
                principals=["p:a", "p:b"],
                complete=True,
            )
        )
    async with app_session(tenant) as db:
        row = (await db.execute(select(m.KbDocumentAccess))).scalar_one()
        assert row.principals == ["p:a", "p:b"]
        assert row.complete is True
        assert row.updated_at is not None


@pytest.mark.asyncio
async def test_document_access_is_tenant_isolated(app_session: AppSessionFactory) -> None:
    tenant, other = uuid.uuid4(), uuid.uuid4()
    async with app_session(tenant) as db:
        db.add(
            m.KbDocumentAccess(
                tenant_id=tenant,
                kb_id=uuid.uuid4(),
                data_source_id=uuid.uuid4(),
                source_uri="doc://iso",
                principals=["p:a"],
                complete=True,
            )
        )
    async with app_session(other) as db:
        rows = (await db.execute(select(m.KbDocumentAccess))).scalars().all()
        assert rows == []


def test_existing_sources_do_not_follow_access_after_upgrade(pg_url: str) -> None:
    dsn = pg_url.replace("+psycopg", "")
    cfg = Config(str(Path(__file__).resolve().parents[2] / "alembic.ini"))
    source_id, tenant = uuid.uuid4(), uuid.uuid4()
    command.downgrade(cfg, "0152")
    try:
        with psycopg.connect(dsn, autocommit=True) as conn:
            left = conn.execute(
                "SELECT column_name FROM information_schema.columns "
                "WHERE table_name = 'data_source' AND column_name = ANY(%s)",
                (
                    [
                        "follow_source_access",
                        "access_schedule_cron",
                        "last_scheduled_sync_at",
                        "last_access_sweep_at",
                    ],
                ),
            ).fetchall()
            assert left == []
            conn.execute(
                "INSERT INTO data_source (id, tenant_id, connector_type, name, config, cursor, "
                "classification, connected, doc_count, reconcile_state) "
                "VALUES (%s, %s, 'local', 'old', '{}', '{}', 'internal', false, 0, 'ok')",
                (source_id, tenant),
            )
    finally:
        command.upgrade(cfg, "head")
    with psycopg.connect(dsn) as conn:
        row = conn.execute(
            "SELECT follow_source_access, access_schedule_cron, last_scheduled_sync_at, "
            "last_access_sweep_at FROM data_source WHERE id = %s",
            (source_id,),
        ).fetchone()
        conn.execute("DELETE FROM data_source WHERE id = %s", (source_id,))
        conn.commit()
    assert row == (False, None, None, None)

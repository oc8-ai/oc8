"""0156: `data_source.org_wide_without_sign_in` -- existing sources come out of
the upgrade with it off; downgrading drops the column."""

from __future__ import annotations

import uuid
from pathlib import Path

import psycopg
from alembic import command
from alembic.config import Config


def _cfg() -> Config:
    return Config(str(Path(__file__).resolve().parents[2] / "alembic.ini"))


def _has_column(dsn: str) -> bool:
    with psycopg.connect(dsn) as conn:
        row = conn.execute(
            "SELECT 1 FROM information_schema.columns "
            "WHERE table_name = 'data_source' AND column_name = 'org_wide_without_sign_in'"
        ).fetchone()
    return row is not None


def test_upgrade_adds_the_switch_off_and_downgrade_drops_it(pg_url: str) -> None:
    dsn = pg_url.replace("+psycopg", "")
    cfg = _cfg()
    source_id, tenant = uuid.uuid4(), uuid.uuid4()
    command.downgrade(cfg, "0155")
    try:
        assert not _has_column(dsn)
        with psycopg.connect(dsn, autocommit=True) as conn:
            conn.execute(
                "INSERT INTO data_source (id, tenant_id, connector_type, name, config, cursor, "
                "classification, connected, doc_count, reconcile_state, follow_source_access) "
                "VALUES (%s, %s, 'local', 'old', '{}', '{}', 'internal', false, 0, 'ok', true)",
                (source_id, tenant),
            )
    finally:
        command.upgrade(cfg, "head")
    assert _has_column(dsn)
    with psycopg.connect(dsn) as conn:
        row = conn.execute(
            "SELECT follow_source_access, org_wide_without_sign_in FROM data_source WHERE id = %s",
            (source_id,),
        ).fetchone()
        conn.execute("DELETE FROM data_source WHERE id = %s", (source_id,))
        conn.commit()
    assert row == (True, False)

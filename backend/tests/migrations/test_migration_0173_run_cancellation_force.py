"""0173: a forced stop, `run_cancellation.force`."""

from __future__ import annotations

from pathlib import Path

import psycopg
from alembic import command
from alembic.config import Config


def _cfg() -> Config:
    return Config(str(Path(__file__).resolve().parents[2] / "alembic.ini"))


def _force(dsn: str) -> tuple[str, str, str] | None:
    with psycopg.connect(dsn) as conn:
        row = conn.execute(
            "SELECT data_type, is_nullable, column_default FROM information_schema.columns "
            "WHERE table_name = 'run_cancellation' AND column_name = 'force'"
        ).fetchone()
    return None if row is None else (row[0], row[1], row[2])


def test_0173_upgrade_downgrade(pg_url: str) -> None:
    dsn = pg_url.replace("+psycopg", "")
    cfg = _cfg()
    command.downgrade(cfg, "0172")
    try:
        assert _force(dsn) is None
    finally:
        command.upgrade(cfg, "head")
    assert _force(dsn) == ("boolean", "NO", "false")

"""0170: `token_usage_record.purpose` labels a call oc8 made beside a run."""

from __future__ import annotations

from pathlib import Path

import psycopg
from alembic import command
from alembic.config import Config


def _cfg() -> Config:
    return Config(str(Path(__file__).resolve().parents[2] / "alembic.ini"))


def _purpose_column(dsn: str) -> tuple[str, str] | None:
    with psycopg.connect(dsn) as conn:
        row = conn.execute(
            "SELECT data_type, is_nullable FROM information_schema.columns "
            "WHERE table_name = 'token_usage_record' AND column_name = 'purpose'"
        ).fetchone()
    return (row[0], row[1]) if row else None


def test_0170_upgrade_downgrade(pg_url: str) -> None:
    dsn = pg_url.replace("+psycopg", "")
    cfg = _cfg()
    command.downgrade(cfg, "0169")
    try:
        assert _purpose_column(dsn) is None
    finally:
        command.upgrade(cfg, "head")
    assert _purpose_column(dsn) == ("text", "YES")

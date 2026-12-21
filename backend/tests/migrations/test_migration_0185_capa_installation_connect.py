"""0185: `capa_installation.installed_on_connect_by`, who installed a capa while
connecting a system -- added, re-run safely, and dropped on downgrade."""

from __future__ import annotations

from pathlib import Path

import psycopg
from alembic import command
from alembic.config import Config


def _cfg() -> Config:
    return Config(str(Path(__file__).resolve().parents[2] / "alembic.ini"))


def _column(pg_url: str) -> str | None:
    with psycopg.connect(pg_url.replace("+psycopg", "")) as conn:
        row = conn.execute(
            "SELECT data_type FROM information_schema.columns "
            "WHERE table_name = 'capa_installation' AND column_name = 'installed_on_connect_by'"
        ).fetchone()
    return str(row[0]) if row else None


def test_0185_upgrade_downgrade(pg_url: str) -> None:
    cfg = _cfg()
    command.downgrade(cfg, "0184")
    try:
        assert _column(pg_url) is None
    finally:
        command.upgrade(cfg, "head")
    assert _column(pg_url) == "uuid"


def test_0185_rerun_converges(pg_url: str) -> None:
    cfg = _cfg()
    command.stamp(cfg, "0184")
    command.upgrade(cfg, "head")
    assert _column(pg_url) == "uuid"

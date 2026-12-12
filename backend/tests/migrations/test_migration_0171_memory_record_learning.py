"""0171: `memory_record` tells learned lessons apart and tracks their use."""

from __future__ import annotations

from pathlib import Path

import psycopg
from alembic import command
from alembic.config import Config

_COLUMNS = ("origin", "source_run_id", "reason", "last_used_at", "use_count", "archived_at")


def _cfg() -> Config:
    return Config(str(Path(__file__).resolve().parents[2] / "alembic.ini"))


def _columns(dsn: str) -> dict[str, tuple[str, str]]:
    with psycopg.connect(dsn) as conn:
        rows = conn.execute(
            "SELECT column_name, data_type, is_nullable FROM information_schema.columns "
            "WHERE table_name = 'memory_record' AND column_name = ANY(%s)",
            (list(_COLUMNS),),
        ).fetchall()
    return {name: (kind, nullable) for name, kind, nullable in rows}


def _has_origin_check(dsn: str) -> bool:
    with psycopg.connect(dsn) as conn:
        row = conn.execute(
            "SELECT 1 FROM pg_constraint WHERE conname = 'ck_memory_record_origin'"
        ).fetchone()
    return row is not None


def test_0171_upgrade_downgrade(pg_url: str) -> None:
    dsn = pg_url.replace("+psycopg", "")
    cfg = _cfg()
    command.downgrade(cfg, "0170")
    try:
        assert _columns(dsn) == {}
        assert not _has_origin_check(dsn)
    finally:
        command.upgrade(cfg, "head")
    assert _columns(dsn) == {
        "origin": ("text", "NO"),
        "source_run_id": ("uuid", "YES"),
        "reason": ("text", "YES"),
        "last_used_at": ("timestamp with time zone", "YES"),
        "use_count": ("integer", "NO"),
        "archived_at": ("timestamp with time zone", "YES"),
    }
    assert _has_origin_check(dsn)

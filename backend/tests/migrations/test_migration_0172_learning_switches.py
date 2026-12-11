"""0172: the agent's learning switch and the index of live learned lessons."""

from __future__ import annotations

from pathlib import Path

import psycopg
from alembic import command
from alembic.config import Config


def _cfg() -> Config:
    return Config(str(Path(__file__).resolve().parents[2] / "alembic.ini"))


def _switch(dsn: str) -> tuple[str, str, str] | None:
    with psycopg.connect(dsn) as conn:
        row = conn.execute(
            "SELECT data_type, is_nullable, column_default FROM information_schema.columns "
            "WHERE table_name = 'agent' AND column_name = 'learn_from_outcomes'"
        ).fetchone()
    return None if row is None else (row[0], row[1], row[2])


def _index(dsn: str) -> str | None:
    with psycopg.connect(dsn) as conn:
        row = conn.execute(
            "SELECT indexdef FROM pg_indexes WHERE indexname = 'ix_memory_record_learned_unused'"
        ).fetchone()
    return None if row is None else str(row[0])


def test_0172_upgrade_downgrade(pg_url: str) -> None:
    dsn = pg_url.replace("+psycopg", "")
    cfg = _cfg()
    command.downgrade(cfg, "0171")
    try:
        assert _switch(dsn) is None
        assert _index(dsn) is None
    finally:
        command.upgrade(cfg, "head")
    assert _switch(dsn) == ("boolean", "NO", "true")
    index = _index(dsn)
    assert index is not None
    assert "(store_id, last_used_at)" in index
    assert "origin = 'learned'" in index and "archived_at IS NULL" in index

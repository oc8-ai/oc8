"""0198: the index by which a task's runs are found."""

from __future__ import annotations

from pathlib import Path

import psycopg
from alembic import command
from alembic.config import Config

_ROOT = Path(__file__).resolve().parents[2]
_NAME = "ix_agent_run_task"


def _cfg() -> Config:
    return Config(str(_ROOT / "alembic.ini"))


def _valid(dsn: str) -> bool | None:
    """Whether it can be used; None without it."""
    with psycopg.connect(dsn) as conn:
        row = conn.execute(
            "SELECT i.indisvalid FROM pg_index i JOIN pg_class c ON c.oid = i.indexrelid "
            "WHERE c.relname = %s",
            (_NAME,),
        ).fetchone()
    return None if row is None else bool(row[0])


def test_0198_goes_down_and_up_also_past_the_one_before(pg_url: str) -> None:
    dsn, cfg = pg_url.replace("+psycopg", ""), _cfg()
    command.upgrade(cfg, "head")
    assert _valid(dsn) is True
    for revision in ("0197", "0196"):
        command.downgrade(cfg, revision)
        try:
            assert _valid(dsn) is None
        finally:
            command.upgrade(cfg, "head")
        assert _valid(dsn) is True


def test_0198_blocks_no_writes() -> None:
    source = (_ROOT / "migrations/versions/0198_agent_run_task_index.py").read_text()
    assert "SET LOCAL lock_timeout" in source and "autocommit_block()" in source
    assert "CREATE INDEX CONCURRENTLY IF NOT EXISTS" in source


def test_0198_replaces_what_a_failed_build_left(pg_url: str) -> None:
    dsn, cfg = pg_url.replace("+psycopg", ""), _cfg()
    command.upgrade(cfg, "head")
    with psycopg.connect(dsn, autocommit=True) as conn:
        conn.execute(
            "UPDATE pg_index SET indisvalid = false WHERE indexrelid = %s::regclass", (_NAME,)
        )
    assert _valid(dsn) is False
    command.stamp(cfg, "0197")
    command.upgrade(cfg, "head")
    assert _valid(dsn) is True

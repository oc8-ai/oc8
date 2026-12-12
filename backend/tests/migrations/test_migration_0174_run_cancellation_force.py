"""0174: a forced stop, `run_cancellation.force`."""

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


def _forced_index(dsn: str) -> str | None:
    with psycopg.connect(dsn) as conn:
        row = conn.execute(
            "SELECT indexdef FROM pg_indexes "
            "WHERE tablename = 'run_cancellation' AND indexname = 'ix_run_cancellation_forced'"
        ).fetchone()
    return None if row is None else str(row[0])


def test_0174_upgrade_downgrade(pg_url: str) -> None:
    dsn = pg_url.replace("+psycopg", "")
    cfg = _cfg()
    command.downgrade(cfg, "0173")
    try:
        assert _force(dsn) is None
        assert _forced_index(dsn) is None
    finally:
        command.upgrade(cfg, "head")
    assert _force(dsn) == ("boolean", "NO", "false")
    # The force sweep reads forced rows only: a partial index keeps that a
    # look-up however many plain stops pile up.
    index = _forced_index(dsn)
    assert index is not None and "(run_id)" in index and "WHERE force" in index


def test_0174_downgrade_bounds_its_lock_wait() -> None:
    import importlib.util
    import inspect

    versions = Path(__file__).resolve().parents[2] / "migrations" / "versions"
    path = versions / "0174_run_cancellation_force.py"
    spec = importlib.util.spec_from_file_location("m0174", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    assert "SET LOCAL lock_timeout" in inspect.getsource(module.downgrade)

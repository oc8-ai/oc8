"""0149: `token_usage_record.raw_tokens_in` / `raw_tokens_out`."""

from __future__ import annotations

from pathlib import Path

import psycopg
from alembic import command
from alembic.config import Config

_VERSION = Path(__file__).resolve().parents[2] / "migrations" / "versions"


def _cfg() -> Config:
    return Config(str(Path(__file__).resolve().parents[2] / "alembic.ini"))


def _raw_columns(dsn: str) -> dict[str, tuple[str, str, str | None]]:
    with psycopg.connect(dsn) as conn:
        rows = conn.execute(
            "SELECT column_name, data_type, is_nullable, column_default "
            "FROM information_schema.columns WHERE table_name = 'token_usage_record' "
            "AND column_name IN ('raw_tokens_in', 'raw_tokens_out')"
        ).fetchall()
    return {name: (data_type, nullable, default) for name, data_type, nullable, default in rows}


def test_0149_upgrade_downgrade(pg_url: str) -> None:
    dsn = pg_url.replace("+psycopg", "")
    cfg = _cfg()
    command.downgrade(cfg, "0148")
    try:
        assert _raw_columns(dsn) == {}
    finally:
        command.upgrade(cfg, "head")
    assert _raw_columns(dsn) == {
        "raw_tokens_in": ("bigint", "YES", None),
        "raw_tokens_out": ("bigint", "YES", None),
    }


def test_0149_rewrites_nothing() -> None:
    """Nullable columns without a default or a backfill: a catalogue-only
    change on a table with one row per model call."""
    source = (_VERSION / "0149_token_usage_raw_tokens.py").read_text()
    code = source.split('"""', 2)[2]
    assert "UPDATE" not in code
    assert "DEFAULT" not in code
    assert "NOT NULL" not in code

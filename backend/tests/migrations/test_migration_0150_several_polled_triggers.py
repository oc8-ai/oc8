"""0150: an agent may hold several triggers on one polled event, each with a
name; the unique index of 0129 becomes a plain one."""

from __future__ import annotations

from pathlib import Path

import psycopg
from alembic import command
from alembic.config import Config


def _cfg() -> Config:
    return Config(str(Path(__file__).resolve().parents[2] / "alembic.ini"))


def _state(dsn: str) -> tuple[bool, dict[str, str]]:
    with psycopg.connect(dsn) as conn:
        named = conn.execute(
            "SELECT 1 FROM information_schema.columns "
            "WHERE table_name = 'trigger' AND column_name = 'name'"
        ).fetchone()
        indexes = dict(
            conn.execute(
                "SELECT indexname, indexdef FROM pg_indexes WHERE indexname IN "
                "('uq_trigger_polled_event', 'ix_trigger_polled_event')"
            ).fetchall()
        )
    return named is not None, indexes


def test_upgrade_drops_the_unique_index_and_downgrade_restores_it(pg_url: str) -> None:
    dsn = pg_url.replace("+psycopg", "")
    cfg = _cfg()
    command.downgrade(cfg, "0149")
    try:
        named, indexes = _state(dsn)
        assert not named
        assert set(indexes) == {"uq_trigger_polled_event"}
        assert "UNIQUE" in indexes["uq_trigger_polled_event"]
    finally:
        command.upgrade(cfg, "head")
    named, indexes = _state(dsn)
    assert named
    assert set(indexes) == {"ix_trigger_polled_event"}
    assert "UNIQUE" not in indexes["ix_trigger_polled_event"]
    assert "event_target_credential_id IS NOT NULL" in indexes["ix_trigger_polled_event"]

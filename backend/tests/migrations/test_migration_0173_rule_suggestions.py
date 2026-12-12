"""0173: the rule-signal and rule-suggestion tables, tenant-isolated by RLS;
the open suggestion per action and tier is a unique partial index.
Downgrading drops both."""

from __future__ import annotations

from pathlib import Path

import psycopg
from alembic import command
from alembic.config import Config

_TABLES = ("agent_rule_signal", "agent_rule_suggestion")


def _cfg() -> Config:
    return Config(str(Path(__file__).resolve().parents[2] / "alembic.ini"))


def _rls(dsn: str, table: str) -> bool | None:
    """relrowsecurity of the table, None when it doesn't exist."""
    with psycopg.connect(dsn) as conn:
        row = conn.execute(
            "SELECT relrowsecurity FROM pg_class WHERE relname = %s AND relkind = 'r'", (table,)
        ).fetchone()
    return None if row is None else bool(row[0])


def _policies(dsn: str, table: str) -> list[str]:
    with psycopg.connect(dsn) as conn:
        rows = conn.execute(
            "SELECT policyname FROM pg_policies WHERE tablename = %s", (table,)
        ).fetchall()
    return sorted(str(r[0]) for r in rows)


def _open_index(dsn: str) -> tuple[bool, str] | None:
    with psycopg.connect(dsn) as conn:
        row = conn.execute(
            "SELECT i.indisunique, pg_get_indexdef(i.indexrelid) FROM pg_index i "
            "JOIN pg_class c ON c.oid = i.indexrelid "
            "WHERE c.relname = 'ux_agent_rule_suggestion_open'"
        ).fetchone()
    return None if row is None else (bool(row[0]), str(row[1]))


def test_0173_upgrade_downgrade(pg_url: str) -> None:
    dsn = pg_url.replace("+psycopg", "")
    cfg = _cfg()
    command.downgrade(cfg, "0172")
    try:
        for table in _TABLES:
            assert _rls(dsn, table) is None
        assert _open_index(dsn) is None
    finally:
        command.upgrade(cfg, "head")
    for table in _TABLES:
        assert _rls(dsn, table) is True
        assert _policies(dsn, table) == ["tenant_isolation"]
    index = _open_index(dsn)
    assert index is not None
    unique, definition = index
    assert unique
    assert "(agent_id, connection, tool, own_action, tier)" in definition
    assert "WHERE (state = 'open'::text)" in definition

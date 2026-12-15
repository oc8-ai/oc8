"""0176: `agent_rule_signal.recipient_domains` and the `domains` suggestion pattern."""

from __future__ import annotations

import importlib.util
import inspect
import uuid
from pathlib import Path

import psycopg
import pytest
from alembic import command
from alembic.config import Config
from psycopg import errors


def _cfg() -> Config:
    return Config(str(Path(__file__).resolve().parents[2] / "alembic.ini"))


def _column(dsn: str) -> tuple[str, str] | None:
    with psycopg.connect(dsn) as conn:
        row = conn.execute(
            "SELECT data_type, is_nullable FROM information_schema.columns "
            "WHERE table_name = 'agent_rule_signal' AND column_name = 'recipient_domains'"
        ).fetchone()
    return None if row is None else (row[0], row[1])


def _insert_domains_suggestion(dsn: str) -> None:
    with psycopg.connect(dsn) as conn:
        conn.execute(
            "INSERT INTO agent_rule_suggestion (id, tenant_id, agent_id, connection, tool, "
            "tier, pattern, proposal, evidence, marker) "
            "VALUES (%s, %s, %s, 'mail', 'send', 'outward', 'domains', '{}', '{}', 'm1')",
            (uuid.uuid4(), uuid.uuid4(), uuid.uuid4()),
        )


def _count_domains(dsn: str) -> int:
    with psycopg.connect(dsn) as conn:
        row = conn.execute(
            "SELECT count(*) FROM agent_rule_suggestion WHERE pattern = 'domains'"
        ).fetchone()
    assert row is not None
    return int(row[0])


def test_0176_upgrade_downgrade(pg_url: str) -> None:
    dsn = pg_url.replace("+psycopg", "")
    cfg = _cfg()
    command.upgrade(cfg, "head")
    try:
        assert _column(dsn) == ("jsonb", "YES")
        # Other tests may have left "domains" rows behind.
        before = _count_domains(dsn)
        _insert_domains_suggestion(dsn)
        assert _count_domains(dsn) == before + 1
        command.downgrade(cfg, "0175")
        assert _column(dsn) is None
        assert _count_domains(dsn) == 0
        with pytest.raises(errors.CheckViolation):
            _insert_domains_suggestion(dsn)
    finally:
        command.upgrade(cfg, "head")
    assert _column(dsn) == ("jsonb", "YES")


def test_0176_bounds_its_lock_wait_both_ways() -> None:
    versions = Path(__file__).resolve().parents[2] / "migrations" / "versions"
    spec = importlib.util.spec_from_file_location(
        "m0176", versions / "0176_rule_signal_recipients.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    assert module.down_revision == "0175"
    for fn in (module.upgrade, module.downgrade):
        assert "SET LOCAL lock_timeout" in inspect.getsource(fn)

"""0184: `credential_agent`, an organisation login granted to one agent --
the table, its indexes, row-level security, and a clean downgrade."""

from __future__ import annotations

from pathlib import Path

import psycopg
from alembic import command
from alembic.config import Config


def _cfg() -> Config:
    return Config(str(Path(__file__).resolve().parents[2] / "alembic.ini"))


def _dsn(pg_url: str) -> str:
    return pg_url.replace("+psycopg", "")


def _table(dsn: str) -> tuple[bool, set[str], bool, set[str]]:
    """Whether the table exists, its indexes, whether RLS is on, its policies."""
    with psycopg.connect(dsn) as conn:
        exists = conn.execute("SELECT to_regclass('credential_agent') IS NOT NULL").fetchone()
        indexes = conn.execute(
            "SELECT indexname FROM pg_indexes WHERE tablename = 'credential_agent'"
        ).fetchall()
        rls = conn.execute(
            "SELECT relrowsecurity FROM pg_class WHERE relname = 'credential_agent'"
        ).fetchone()
        policies = conn.execute(
            "SELECT policyname FROM pg_policies WHERE tablename = 'credential_agent'"
        ).fetchall()
    return (
        bool(exists and exists[0]),
        {str(r[0]) for r in indexes},
        bool(rls and rls[0]),
        {str(r[0]) for r in policies},
    )


def test_0184_upgrade_downgrade(pg_url: str) -> None:
    dsn = _dsn(pg_url)
    cfg = _cfg()
    command.downgrade(cfg, "0183")
    try:
        assert _table(dsn)[0] is False
    finally:
        command.upgrade(cfg, "head")
    exists, indexes, rls, policies = _table(dsn)
    assert exists and rls
    assert {
        "ix_credential_agent_tenant_id",
        "ix_credential_agent_agent_id",
        "uq_credential_agent",
    } <= indexes
    assert policies == {"tenant_isolation"}
    with psycopg.connect(dsn) as conn:
        deletes = conn.execute(
            "SELECT confrelid::regclass::text, confdeltype FROM pg_constraint "
            "WHERE conrelid = 'credential_agent'::regclass AND contype = 'f'"
        ).fetchall()
    assert sorted(deletes) == [("agent", "c"), ("credential", "c")]


def test_0184_rerun_converges(pg_url: str) -> None:
    cfg = _cfg()
    command.stamp(cfg, "0183")
    command.upgrade(cfg, "head")
    assert _table(_dsn(pg_url))[0] is True


def test_0184_bounds_its_lock_wait() -> None:
    import importlib.util
    import inspect

    versions = Path(__file__).resolve().parents[2] / "migrations" / "versions"
    spec = importlib.util.spec_from_file_location("m0184", versions / "0184_credential_agent.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    assert "SET LOCAL lock_timeout" in inspect.getsource(module.upgrade)
    assert "SET LOCAL lock_timeout" in inspect.getsource(module.downgrade)

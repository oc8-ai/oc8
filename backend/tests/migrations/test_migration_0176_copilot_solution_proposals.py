"""0176: `copilot_proposal.kind` admits 'solution'."""

from __future__ import annotations

from pathlib import Path

import psycopg
from alembic import command
from alembic.config import Config


def _cfg() -> Config:
    return Config(str(Path(__file__).resolve().parents[2] / "alembic.ini"))


def _kind_check(dsn: str) -> str | None:
    with psycopg.connect(dsn) as conn:
        row = conn.execute(
            "SELECT pg_get_constraintdef(oid) FROM pg_constraint "
            "WHERE conname = 'ck_copilot_proposal_kind'"
        ).fetchone()
    return None if row is None else str(row[0])


def test_0176_upgrade_downgrade(pg_url: str) -> None:
    dsn = pg_url.replace("+psycopg", "")
    cfg = _cfg()
    command.downgrade(cfg, "0175")
    try:
        check = _kind_check(dsn)
        assert check is not None and "solution" not in check
    finally:
        command.upgrade(cfg, "head")
    check = _kind_check(dsn)
    assert check is not None and "'solution'" in check and "'agent_builder'" in check


def test_0176_bounds_its_lock_wait() -> None:
    import importlib.util
    import inspect

    versions = Path(__file__).resolve().parents[2] / "migrations" / "versions"
    path = versions / "0176_copilot_solution_proposals.py"
    spec = importlib.util.spec_from_file_location("m0176", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    assert "SET LOCAL lock_timeout" in inspect.getsource(module.upgrade)
    assert "SET LOCAL lock_timeout" in inspect.getsource(module.downgrade)

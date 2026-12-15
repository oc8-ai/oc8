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


def test_0176_downgrade_removes_solution_rows(pg_url: str) -> None:
    """A solution row (and its step) cannot survive the old CHECK: downgrade
    deletes them and leaves every other proposal alone."""
    import uuid

    dsn = pg_url.replace("+psycopg", "")
    tenant, solution, builder, step = (uuid.uuid4() for _ in range(4))
    with psycopg.connect(dsn) as conn:
        conn.execute(
            "INSERT INTO organization (id, slug, name, tier, region, settings) "
            "VALUES (%s, %s, 'T', 'standard', 'eu', '{}'::jsonb)",
            (tenant, f"t{tenant.hex[:8]}"),
        )
        for pid, kind in ((solution, "solution"), (builder, "agent_builder")):
            conn.execute(
                "INSERT INTO copilot_proposal "
                "(id, tenant_id, status, created_by, kind, idempotency_key) "
                "VALUES (%s, %s, 'draft', 'admin', %s, %s)",
                (pid, tenant, kind, uuid.uuid4()),
            )
        conn.execute(
            "INSERT INTO copilot_operation "
            "(id, tenant_id, proposal_id, ordinal, operation_type, configuration) "
            "VALUES (%s, %s, %s, 0, 'department.create', '{}'::jsonb)",
            (step, tenant, solution),
        )
    cfg = _cfg()
    command.downgrade(cfg, "0175")
    try:
        with psycopg.connect(dsn) as conn:
            kinds = {
                row[0]
                for row in conn.execute(
                    "SELECT kind FROM copilot_proposal WHERE tenant_id = %s", (tenant,)
                ).fetchall()
            }
            steps = conn.execute(
                "SELECT count(*) FROM copilot_operation WHERE proposal_id = %s", (solution,)
            ).fetchone()
        assert kinds == {"agent_builder"}
        assert steps is not None and steps[0] == 0
    finally:
        command.upgrade(cfg, "head")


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
    assert "LOSES DATA" in (module.__doc__ or "")

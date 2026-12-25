"""Migration 0191: what a source learnt of its login. Downgrading drops it."""

from __future__ import annotations

import importlib.util
from pathlib import Path
from typing import Any

import sqlalchemy as sa
from alembic.operations import Operations
from alembic.runtime.migration import MigrationContext

_PATH = (
    Path(__file__).resolve().parents[2] / "migrations" / "versions" / "0191_world_source_fields.py"
)


def _module() -> Any:
    spec = importlib.util.spec_from_file_location("oc8_migration_0191", _PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _column(conn: sa.Connection, name: str) -> tuple[str, str] | None:
    row = conn.execute(
        sa.text(
            "SELECT udt_name, is_nullable FROM information_schema.columns "
            "WHERE table_schema = current_schema() AND table_name = 'world_source' "
            "AND column_name = :name"
        ),
        {"name": name},
    ).first()
    return (row[0], row[1]) if row else None


def test_the_columns_come_and_go(pg_url: str) -> None:
    engine = sa.create_engine(pg_url)
    module = _module()
    with engine.connect() as conn:
        with Operations.context(MigrationContext.configure(conn)):
            module.downgrade()
            assert _column(conn, "without_optional") is _column(conn, "stopped_from") is None
            module.upgrade()
            module.upgrade()  # may run twice
            assert _column(conn, "without_optional") == ("jsonb", "NO")
            assert _column(conn, "stopped_from") == ("text", "YES")
        conn.rollback()
    engine.dispose()

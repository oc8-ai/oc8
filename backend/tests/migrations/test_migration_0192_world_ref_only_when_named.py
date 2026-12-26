"""Migration 0192: which records are there only while another names them, and the index
the nightly list compares by. Downgrading drops both."""

from __future__ import annotations

import importlib.util
from pathlib import Path
from typing import Any

import sqlalchemy as sa
from alembic.operations import Operations
from alembic.runtime.migration import MigrationContext

_PATH = (
    Path(__file__).resolve().parents[2]
    / "migrations"
    / "versions"
    / "0192_world_ref_only_when_named.py"
)


def _module() -> Any:
    spec = importlib.util.spec_from_file_location("oc8_migration_0192", _PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _column(conn: sa.Connection, name: str) -> tuple[str, str] | None:
    row = conn.execute(
        sa.text(
            "SELECT udt_name, is_nullable FROM information_schema.columns "
            "WHERE table_schema = current_schema() AND table_name = 'world_ref' "
            "AND column_name = :name"
        ),
        {"name": name},
    ).first()
    return (row[0], row[1]) if row else None


def _index(conn: sa.Connection) -> str | None:
    return conn.execute(
        sa.text("SELECT indexdef FROM pg_indexes WHERE indexname = 'ix_world_ref_number'")
    ).scalar()


def test_the_columns_and_the_index_come_and_go(pg_url: str) -> None:
    engine = sa.create_engine(pg_url)
    module = _module()
    with engine.connect() as conn:
        with Operations.context(MigrationContext.configure(conn)):
            module.downgrade()
            assert _column(conn, "only_when_named") is None and _index(conn) is None
            module.upgrade()
            module.upgrade()  # may run twice
            assert _column(conn, "only_when_named") == ("bool", "NO")
            assert _column(conn, "record_number") == ("int8", "YES")
            assert "(source_id, entity, record_number)" in (_index(conn) or "")
        conn.rollback()
    engine.dispose()

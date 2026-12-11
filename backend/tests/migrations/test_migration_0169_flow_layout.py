"""Migration 0169: `flow.layout` (JSONB, nullable). Downgrading drops it."""

from __future__ import annotations

import importlib.util
from pathlib import Path
from typing import Any

import sqlalchemy as sa
from alembic.operations import Operations
from alembic.runtime.migration import MigrationContext

_PATH = Path(__file__).resolve().parents[2] / "migrations" / "versions" / "0169_flow_layout.py"


def _module() -> Any:
    spec = importlib.util.spec_from_file_location("oc8_migration_0169", _PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _column(conn: sa.Connection) -> tuple[str, str] | None:
    row = conn.execute(
        sa.text(
            "SELECT data_type, is_nullable FROM information_schema.columns "
            "WHERE table_schema = current_schema() AND table_name = 'flow' "
            "AND column_name = 'layout'"
        )
    ).first()
    return (row[0], row[1]) if row else None


def test_upgrade_adds_a_nullable_jsonb_layout_and_downgrade_drops_it(pg_url: str) -> None:
    engine = sa.create_engine(pg_url)
    module = _module()
    with engine.connect() as conn:
        with Operations.context(MigrationContext.configure(conn)):
            module.downgrade()
            assert _column(conn) is None
            module.upgrade()
            assert _column(conn) == ("jsonb", "YES")
            module.upgrade()  # idempotent
            module.downgrade()
            assert _column(conn) is None
        conn.rollback()
    engine.dispose()

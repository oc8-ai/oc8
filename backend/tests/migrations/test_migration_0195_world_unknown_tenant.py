"""Migration 0195: no statistics on the tenants of the map, and the index on the target
of a link. Downgrading takes both back."""

from __future__ import annotations

import importlib.util
from pathlib import Path
from typing import Any

import sqlalchemy as sa
from alembic.operations import Operations
from alembic.runtime.migration import MigrationContext

_PATH = (
    Path(__file__).resolve().parents[2] / "migrations" / "versions" / "0195_world_unknown_tenant.py"
)


def _module() -> Any:
    spec = importlib.util.spec_from_file_location("oc8_migration_0195", _PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _without_statistics(conn: sa.Connection) -> set[tuple[str, str]]:
    # NULL from PostgreSQL 17 on, -1 before: as many as usual.
    rows = conn.execute(
        sa.text(
            "SELECT attrelid::regclass::text, attname FROM pg_attribute "
            "WHERE attstattarget = 0 AND attnum > 0 AND attrelid::regclass::text LIKE 'world_%'"
        )
    )
    # These came later (0196, 0197, 0201).
    later = ("world_note", "world_own_", "world_watch")
    return {(table, column) for table, column in rows if not table.startswith(later)}


def _indexes(conn: sa.Connection) -> list[str]:
    asked = "SELECT indexdef FROM pg_indexes WHERE indexname LIKE 'ix_world_link_to_ref%'"
    return [row.partition(" USING btree ")[2] for row in conn.scalars(sa.text(asked))]


def test_it_comes_and_goes(pg_url: str) -> None:
    engine = sa.create_engine(pg_url)
    module = _module()
    with engine.connect() as conn:
        with Operations.context(MigrationContext.configure(conn)):
            module.downgrade()
            assert (_without_statistics(conn), _indexes(conn)) == (set(), ["(to_ref_id)"])
            module.upgrade()
            module.upgrade()  # may run twice
            assert _without_statistics(conn) == set(module._COLUMNS)
            assert _indexes(conn) == ["(to_ref_id, tenant_id)"]
        conn.rollback()
    engine.dispose()

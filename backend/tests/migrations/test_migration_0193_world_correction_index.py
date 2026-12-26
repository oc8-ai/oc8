"""Migration 0193: the index on the second side of a correction. Downgrading drops it."""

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
    / "0193_world_correction_index.py"
)


def _module() -> Any:
    spec = importlib.util.spec_from_file_location("oc8_migration_0193", _PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _index(conn: sa.Connection) -> str | None:
    return conn.execute(
        sa.text("SELECT indexdef FROM pg_indexes WHERE indexname = 'ix_world_correction_b'")
    ).scalar()


def test_the_index_comes_and_goes(pg_url: str) -> None:
    engine = sa.create_engine(pg_url)
    module = _module()
    with engine.connect() as conn:
        with Operations.context(MigrationContext.configure(conn)):
            module.downgrade()
            assert _index(conn) is None
            module.upgrade()
            module.upgrade()  # may run twice
            sides = "(tenant_id, b_system_key, b_target, b_entity, b_record_id)"
            assert sides in (_index(conn) or "")
        conn.rollback()
    engine.dispose()

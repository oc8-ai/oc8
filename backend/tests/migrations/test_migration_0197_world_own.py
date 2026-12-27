"""Migration 0197: the personal tables, closed to all but their member. Downgrading
drops them."""

from __future__ import annotations

import importlib.util
from pathlib import Path
from typing import Any

import sqlalchemy as sa
from alembic.operations import Operations
from alembic.runtime.migration import MigrationContext

from oc8.db.base import Base

_PATH = Path(__file__).resolve().parents[2] / "migrations" / "versions" / "0197_world_own.py"
_TABLES = ("world_own_source", "world_own_entry", "world_own_person")


def _module() -> Any:
    spec = importlib.util.spec_from_file_location("oc8_migration_0197", _PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _one(conn: sa.Connection, query: str) -> Any:
    return conn.execute(sa.text(query)).scalar()


def test_the_tables_come_and_go(pg_url: str) -> None:
    engine = sa.create_engine(pg_url)
    module = _module()
    with engine.connect() as conn:
        with Operations.context(MigrationContext.configure(conn)):
            module.downgrade()
            for name in _TABLES:
                assert _one(conn, f"SELECT to_regclass('{name}')") is None
            module.upgrade()
            module.upgrade()  # may run twice
        for name in _TABLES:
            assert _one(conn, f"SELECT relrowsecurity FROM pg_class WHERE relname = '{name}'")
            [policy] = conn.execute(
                sa.text(f"SELECT qual, with_check FROM pg_policies WHERE tablename = '{name}'")
            ).all()
            for rule in policy:
                assert "app.tenant_id" in rule and "app.member_id" in rule and " OR " not in rule
            for right in ("SELECT", "INSERT", "UPDATE", "DELETE"):
                assert _one(conn, f"SELECT has_table_privilege('oc8_app', '{name}', '{right}')")
            made, table = sa.inspect(conn), Base.metadata.tables[name]
            assert {column["name"]: column["nullable"] for column in made.get_columns(name)} == {
                column.name: column.nullable for column in table.columns
            }
            unique = {one["name"] for one in made.get_unique_constraints(name)}
            there = {one["name"] for one in made.get_indexes(name)} - unique
            assert there == {str(index.name) for index in table.indexes}
            for key in made.get_foreign_keys(name):
                assert key["options"].get("ondelete") == "CASCADE"
        conn.rollback()
    engine.dispose()

"""Migration 0200: the company directory. Downgrading drops it."""

from __future__ import annotations

import importlib.util
from pathlib import Path
from typing import Any

import sqlalchemy as sa
from alembic.operations import Operations
from alembic.runtime.migration import MigrationContext

from oc8 import models as m

_PATH = Path(__file__).resolve().parents[2] / "migrations" / "versions" / "0200_directory.py"


def _module() -> Any:
    spec = importlib.util.spec_from_file_location("oc8_migration_0200", _PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _one(conn: sa.Connection, query: str) -> Any:
    return conn.execute(sa.text(query)).scalar()


TABLES = {
    "directory_person": m.DirectoryPerson,
    "directory_hidden": m.DirectoryHidden,
    "directory_source": m.DirectorySource,
}
ON = "SELECT count(*) FROM organization WHERE settings ? 'directory'"


def test_the_tables_come_and_go(pg_url: str) -> None:
    engine = sa.create_engine(pg_url)
    module = _module()
    with engine.connect() as conn:
        settings = {"directory": True, "kept": 1}
        conn.execute(sa.insert(m.Organization).values(slug="x0200", name="X", settings=settings))
        with Operations.context(MigrationContext.configure(conn)):
            module.downgrade()
            # Who was hidden is known no more, so nobody is shown before it is on again.
            assert _one(conn, ON) == 0
            assert _one(conn, "SELECT settings FROM organization WHERE slug = 'x0200'") == {
                "kept": 1
            }
            for table in TABLES:
                assert _one(conn, f"SELECT to_regclass('{table}')") is None
            module.upgrade()
            module.upgrade()  # may run twice
        for table, model in TABLES.items():
            of = f"FROM pg_class WHERE relname = '{table}'"
            assert _one(conn, f"SELECT relrowsecurity {of}") is True
            policies = f"SELECT count(*) FROM pg_policies WHERE tablename = '{table}'"
            assert _one(conn, f"{policies} AND with_check LIKE '%app.tenant_id%'") == 1
            for right in ("SELECT", "INSERT", "UPDATE", "DELETE"):
                assert _one(conn, f"SELECT has_table_privilege('oc8_app', '{table}', '{right}')")
            target = "SELECT attstattarget FROM pg_attribute WHERE attname = 'tenant_id'"
            assert _one(conn, f"{target} AND attrelid = '{table}'::regclass") == 0
            there = {one["name"] for one in sa.inspect(conn).get_indexes(table)}
            of_model: Any = model.__table__
            known = {str(index.name) for index in of_model.indexes}
            unique = {one["name"] for one in sa.inspect(conn).get_unique_constraints(table)}
            assert there == known | unique
        conn.rollback()
    engine.dispose()

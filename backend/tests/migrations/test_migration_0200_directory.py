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


def test_the_table_comes_and_goes(pg_url: str) -> None:
    engine = sa.create_engine(pg_url)
    module = _module()
    with engine.connect() as conn:
        with Operations.context(MigrationContext.configure(conn)):
            module.downgrade()
            assert _one(conn, "SELECT to_regclass('directory_person')") is None
            module.upgrade()
            module.upgrade()  # may run twice
        of = "FROM pg_class WHERE relname = 'directory_person'"
        assert _one(conn, f"SELECT relrowsecurity {of}") is True
        policies = "SELECT count(*) FROM pg_policies WHERE tablename = 'directory_person'"
        assert _one(conn, f"{policies} AND with_check LIKE '%app.tenant_id%'") == 1
        for right in ("SELECT", "INSERT", "UPDATE", "DELETE"):
            assert _one(
                conn, f"SELECT has_table_privilege('oc8_app', 'directory_person', '{right}')"
            )
        assert (
            _one(
                conn,
                "SELECT attstattarget FROM pg_attribute WHERE attname = 'tenant_id' "
                "AND attrelid = 'directory_person'::regclass",
            )
            == 0
        )
        there = {one["name"] for one in sa.inspect(conn).get_indexes("directory_person")}
        known = {str(index.name) for index in m.DirectoryPerson.__table__.indexes}  # type: ignore[attr-defined]
        assert there == {*known, "uq_directory_person_there"}
        conn.rollback()
    engine.dispose()

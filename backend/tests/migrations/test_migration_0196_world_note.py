"""Migration 0196: the notes at records of the map. Downgrading drops them."""

from __future__ import annotations

import importlib.util
from pathlib import Path
from typing import Any

import sqlalchemy as sa
from alembic.operations import Operations
from alembic.runtime.migration import MigrationContext

from oc8 import models as m

_PATH = Path(__file__).resolve().parents[2] / "migrations" / "versions" / "0196_world_note.py"


def _module() -> Any:
    spec = importlib.util.spec_from_file_location("oc8_migration_0196", _PATH)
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
            assert _one(conn, "SELECT to_regclass('world_note')") is None
            module.upgrade()
            module.upgrade()  # may run twice
        of = "FROM pg_class WHERE relname = 'world_note'"
        assert _one(conn, f"SELECT relrowsecurity {of}") is True
        policies = "SELECT count(*) FROM pg_policies WHERE tablename = 'world_note'"
        assert _one(conn, f"{policies} AND with_check LIKE '%app.tenant_id%'") == 1
        for right in ("SELECT", "INSERT", "UPDATE", "DELETE"):
            assert _one(conn, f"SELECT has_table_privilege('oc8_app', 'world_note', '{right}')")
        assert (
            _one(
                conn,
                "SELECT attstattarget FROM pg_attribute WHERE attname = 'tenant_id' "
                "AND attrelid = 'world_note'::regclass",
            )
            == 0
        )
        there = {one["name"] for one in sa.inspect(conn).get_indexes("world_note")}
        assert there == {str(index.name) for index in m.WorldNote.__table__.indexes}  # type: ignore[attr-defined]
        conn.rollback()
    engine.dispose()

"""Migration 0153 on a database that ran an earlier draft of it: the case
table then has `content_by` and neither `input_by` nor `expectation_by`.
Upgrading fills both from `created_by`, requires them and drops `content_by`;
downgrading removes the tables. Runs inside a transaction and rolls back."""

from __future__ import annotations

import importlib.util
import uuid
from pathlib import Path
from typing import Any

import sqlalchemy as sa
from alembic.operations import Operations
from alembic.runtime.migration import MigrationContext

_PATH = Path(__file__).resolve().parents[2] / "migrations" / "versions" / "0153_agent_tests.py"


def _module() -> Any:
    spec = importlib.util.spec_from_file_location("oc8_migration_0153", _PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _columns(conn: sa.Connection) -> dict[str, str]:
    rows = conn.execute(
        sa.text(
            "SELECT column_name, is_nullable FROM information_schema.columns "
            "WHERE table_name = 'agent_test_case'"
        )
    )
    return {name: nullable for name, nullable in rows}


def test_an_earlier_draft_of_the_table_is_brought_in_line(pg_url: str) -> None:
    engine = sa.create_engine(pg_url)
    module = _module()
    creator = uuid.uuid4()
    with engine.connect() as conn:
        conn.execute(sa.text("ALTER TABLE agent_test_case DROP COLUMN input_by"))
        conn.execute(sa.text("ALTER TABLE agent_test_case DROP COLUMN expectation_by"))
        conn.execute(sa.text("ALTER TABLE agent_test_case ADD COLUMN content_by uuid"))
        conn.execute(
            sa.text(
                "INSERT INTO agent_test_case (id, tenant_id, agent_id, title, input, "
                "expectation, created_by, content_by) "
                "VALUES (:id, :t, :a, 't', 'q', 'e', :c, :other)"
            ),
            {
                "id": uuid.uuid4(),
                "t": uuid.uuid4(),
                "a": uuid.uuid4(),
                "c": creator,
                "other": uuid.uuid4(),
            },
        )
        with Operations.context(MigrationContext.configure(conn)):
            module.upgrade()
            upgraded = _columns(conn)
            writers = conn.execute(
                sa.text("SELECT input_by, expectation_by FROM agent_test_case")
            ).one()
            module.downgrade()
            downgraded = _columns(conn)
        conn.rollback()
    engine.dispose()
    assert upgraded["input_by"] == upgraded["expectation_by"] == "NO"
    assert "content_by" not in upgraded
    assert tuple(writers) == (creator, creator)
    assert downgraded == {}

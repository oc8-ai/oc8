"""Migration 0158: upgrading adds `agent_batch_row.runs_started`, filled with
the runs each row was given so far (its `attempts`); downgrading drops it.
Runs inside a transaction and rolls back."""

from __future__ import annotations

import importlib.util
import uuid
from pathlib import Path
from typing import Any

import sqlalchemy as sa
from alembic.operations import Operations
from alembic.runtime.migration import MigrationContext

_PATH = (
    Path(__file__).resolve().parents[2]
    / "migrations"
    / "versions"
    / "0158_agent_batch_row_runs_started.py"
)


def _module() -> Any:
    spec = importlib.util.spec_from_file_location("oc8_migration_0158", _PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _has_column(conn: sa.Connection) -> bool:
    return bool(
        conn.execute(
            sa.text(
                "SELECT EXISTS (SELECT 1 FROM information_schema.columns "
                "WHERE table_schema = current_schema() AND table_name = 'agent_batch_row' "
                "AND column_name = 'runs_started')"
            )
        ).scalar()
    )


def test_upgrade_counts_the_runs_and_downgrade_keeps_keys_fresh(pg_url: str) -> None:
    engine = sa.create_engine(pg_url)
    module = _module()
    row_id = uuid.uuid4()
    with engine.connect() as conn:
        with Operations.context(MigrationContext.configure(conn)):
            module.downgrade()
            gone = not _has_column(conn)
            conn.execute(
                sa.text(
                    "INSERT INTO agent_batch_row (id, tenant_id, batch_id, row_index, input, "
                    "attempts) VALUES (:i, :t, :b, 0, '{}', 2)"
                ),
                {"i": row_id, "t": uuid.uuid4(), "b": uuid.uuid4()},
            )
            module.upgrade()
            module.upgrade()  # idempotent
            runs = conn.execute(
                sa.text("SELECT runs_started FROM agent_batch_row WHERE id = :i"), {"i": row_id}
            ).scalar()
            # A row the budget gave an attempt back: fewer attempts than runs.
            conn.execute(
                sa.text("UPDATE agent_batch_row SET attempts = 1, runs_started = 3 WHERE id = :i"),
                {"i": row_id},
            )
            module.downgrade()
            attempts_after = conn.execute(
                sa.text("SELECT attempts FROM agent_batch_row WHERE id = :i"), {"i": row_id}
            ).scalar()
            dropped = not _has_column(conn)
        conn.rollback()
    engine.dispose()
    assert gone
    assert runs == 2
    # Downgraded, the key counts attempts again: it must not fall back onto
    # a run already started.
    assert attempts_after == 3
    assert dropped

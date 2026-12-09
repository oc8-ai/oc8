"""Migration 0163: a batch can belong to a flow run's for-each stage
(`flow_run_id`, `flow_stage_id`) and needs no uploaded file (the source
columns become nullable). Downgrading deletes the flow batches and their rows
first, then makes the source columns required again. Runs inside a
transaction and rolls back."""

from __future__ import annotations

import importlib.util
import uuid
from pathlib import Path
from typing import Any

import sqlalchemy as sa
from alembic.operations import Operations
from alembic.runtime.migration import MigrationContext

_PATH = Path(__file__).resolve().parents[2] / "migrations" / "versions" / "0163_flow_batches.py"
_SOURCE = ("source_key", "source_filename", "source_content_type")


def _module() -> Any:
    spec = importlib.util.spec_from_file_location("oc8_migration_0163", _PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _columns(conn: sa.Connection) -> dict[str, str]:
    """agent_batch's columns -> is_nullable."""
    rows = conn.execute(
        sa.text(
            "SELECT column_name, is_nullable FROM information_schema.columns "
            "WHERE table_schema = current_schema() AND table_name = 'agent_batch'"
        )
    ).all()
    return {name: nullable for name, nullable in rows}


def _has_index(conn: sa.Connection) -> bool:
    return bool(
        conn.execute(
            sa.text(
                "SELECT EXISTS (SELECT 1 FROM pg_indexes WHERE schemaname = current_schema() "
                "AND indexname = 'ix_agent_batch_flow_run_id')"
            )
        ).scalar()
    )


def _batch(conn: sa.Connection, *, flow: bool) -> uuid.UUID:
    batch_id = uuid.uuid4()
    tenant = uuid.uuid4()
    if flow:
        conn.execute(
            sa.text(
                "INSERT INTO agent_batch (id, tenant_id, agent_id, created_by, name, columns, "
                "token_cap, flow_run_id, flow_stage_id) VALUES (:i, :t, :a, :c, 'f', "
                "'[\"task\"]', 1000, :r, 'check')"
            ),
            {"i": batch_id, "t": tenant, "a": uuid.uuid4(), "c": uuid.uuid4(), "r": uuid.uuid4()},
        )
    else:
        conn.execute(
            sa.text(
                "INSERT INTO agent_batch (id, tenant_id, agent_id, created_by, name, columns, "
                "token_cap, source_key, source_filename, source_content_type) VALUES "
                "(:i, :t, :a, :c, 'u', '[\"A\"]', 1000, 'k', 'f.csv', 'text/csv')"
            ),
            {"i": batch_id, "t": tenant, "a": uuid.uuid4(), "c": uuid.uuid4()},
        )
    conn.execute(
        sa.text(
            "INSERT INTO agent_batch_row (id, tenant_id, batch_id, row_index, input) "
            "VALUES (:i, :t, :b, 0, '{}')"
        ),
        {"i": uuid.uuid4(), "t": tenant, "b": batch_id},
    )
    return batch_id


def _count(conn: sa.Connection, table: str, column: str, value: uuid.UUID) -> int:
    return int(
        conn.execute(
            sa.text(f"SELECT count(*) FROM {table} WHERE {column} = :v"), {"v": value}
        ).scalar()
        or 0
    )


def test_upgrade_adds_flow_columns_and_downgrade_removes_flow_batches(pg_url: str) -> None:
    engine = sa.create_engine(pg_url)
    module = _module()
    with engine.connect() as conn:
        with Operations.context(MigrationContext.configure(conn)):
            module.downgrade()
            before = _columns(conn)
            index_before = _has_index(conn)
            module.upgrade()
            module.upgrade()  # idempotent
            after = _columns(conn)
            index_after = _has_index(conn)
            uploaded = _batch(conn, flow=False)
            flow = _batch(conn, flow=True)
            module.downgrade()
            module.downgrade()  # idempotent
            down = _columns(conn)
            kept = (
                _count(conn, "agent_batch", "id", uploaded),
                _count(conn, "agent_batch_row", "batch_id", uploaded),
            )
            gone = (
                _count(conn, "agent_batch", "id", flow),
                _count(conn, "agent_batch_row", "batch_id", flow),
            )
            module.upgrade()
        conn.rollback()
    engine.dispose()
    assert "flow_run_id" not in before and "flow_stage_id" not in before
    assert all(before[c] == "NO" for c in _SOURCE)
    assert not index_before
    assert after["flow_run_id"] == "YES" and after["flow_stage_id"] == "YES"
    assert all(after[c] == "YES" for c in _SOURCE)
    assert index_after
    assert "flow_run_id" not in down and "flow_stage_id" not in down
    assert all(down[c] == "NO" for c in _SOURCE)
    assert kept == (1, 1)
    assert gone == (0, 0)

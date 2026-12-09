"""Migration 0160: flow runs record who started them and may end `rejected`;
agent runs may have source `flow`; a `flow_approval` approval may have no
agent. Downgrading removes what the old checks forbid. Runs inside a
transaction and rolls back."""

from __future__ import annotations

import importlib.util
import uuid
from pathlib import Path
from typing import Any

import pytest
import sqlalchemy as sa
from alembic.operations import Operations
from alembic.runtime.migration import MigrationContext
from sqlalchemy.exc import IntegrityError

_PATH = (
    Path(__file__).resolve().parents[2] / "migrations" / "versions" / "0160_flow_agent_stages.py"
)

_TENANT = uuid.uuid4()


def _module() -> Any:
    spec = importlib.util.spec_from_file_location("oc8_migration_0160", _PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _agent_run(conn: sa.Connection, source: str) -> None:
    conn.execute(
        sa.text(
            "INSERT INTO agent_run (id, tenant_id, agent_id, source, state, cursor, messages, "
            "context) VALUES (:i, :t, :a, :s, 'queued', '{}', '[]', '{}')"
        ),
        {"i": uuid.uuid4(), "t": _TENANT, "a": uuid.uuid4(), "s": source},
    )


def _flow_run(conn: sa.Connection, status: str, started_by: uuid.UUID | None = None) -> uuid.UUID:
    run_id = uuid.uuid4()
    cols = "id, tenant_id, flow_version_id, status"
    vals = ":i, :t, :v, :s"
    params: dict[str, Any] = {"i": run_id, "t": _TENANT, "v": uuid.uuid4(), "s": status}
    if started_by is not None:
        cols += ", started_by"
        vals += ", :b"
        params["b"] = started_by
    conn.execute(sa.text(f"INSERT INTO flow_run ({cols}) VALUES ({vals})"), params)
    return run_id


def _approval(conn: sa.Connection, action_type: str, agent_id: uuid.UUID | None) -> None:
    conn.execute(
        sa.text(
            "INSERT INTO approval_request (id, tenant_id, agent_id, action_type, payload, status, "
            "title, detail) "
            "VALUES (:i, :t, :a, :x, '{}', 'pending', '', '')"
        ),
        {"i": uuid.uuid4(), "t": _TENANT, "a": agent_id, "x": action_type},
    )


def _count(conn: sa.Connection, sql: str) -> int:
    # Only this test's tenant: other suites commit rows into the shared database.
    return int(conn.execute(sa.text(sql), {"t": _TENANT}).scalar() or 0)


def test_upgrade_allows_flow_rows_and_downgrade_removes_them(pg_url: str) -> None:
    engine = sa.create_engine(pg_url)
    module = _module()
    with engine.connect() as conn:
        with Operations.context(MigrationContext.configure(conn)):
            module.downgrade()
            with pytest.raises(IntegrityError):
                with conn.begin_nested():
                    _agent_run(conn, "flow")
            with pytest.raises(IntegrityError):
                with conn.begin_nested():
                    _flow_run(conn, "rejected")
            with pytest.raises(IntegrityError):
                with conn.begin_nested():
                    _approval(conn, "flow_approval", None)

            module.upgrade()
            module.upgrade()  # idempotent
            _agent_run(conn, "flow")
            _agent_run(conn, "manual")
            starter = uuid.uuid4()
            rejected = _flow_run(conn, "rejected", starter)
            stored = conn.execute(
                sa.text("SELECT started_by FROM flow_run WHERE id = :i"), {"i": rejected}
            ).scalar()
            _approval(conn, "flow_approval", None)
            _approval(conn, "tool_send", uuid.uuid4())
            with pytest.raises(IntegrityError):
                with conn.begin_nested():
                    _approval(conn, "tool_send", None)

            module.downgrade()
            runs_left = _count(
                conn, "SELECT count(*) FROM agent_run WHERE source = 'flow' AND tenant_id = :t"
            )
            manual_left = _count(
                conn, "SELECT count(*) FROM agent_run WHERE source = 'manual' AND tenant_id = :t"
            )
            status = conn.execute(
                sa.text("SELECT status FROM flow_run WHERE id = :i"), {"i": rejected}
            ).scalar()
            null_agent = _count(
                conn,
                "SELECT count(*) FROM approval_request WHERE agent_id IS NULL AND tenant_id = :t",
            )
            kept = _count(
                conn,
                "SELECT count(*) FROM approval_request WHERE action_type = 'tool_send' "
                "AND tenant_id = :t",
            )
            has_col = _count(
                conn,
                "SELECT count(*) FROM information_schema.columns WHERE table_schema = "
                "current_schema() AND table_name = 'flow_run' AND column_name = 'started_by'",
            )
        conn.rollback()
    engine.dispose()
    assert stored == starter
    assert runs_left == 0
    assert manual_left == 1
    assert status == "completed"
    assert null_agent == 0
    assert kept == 1
    assert has_col == 0

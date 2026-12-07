"""Migration 0157: upgrading creates the batch tables and lets `agent_run`
take the `batch` source; downgrading removes both and refuses the source
again. Runs inside a transaction and rolls back."""

from __future__ import annotations

import importlib.util
import uuid
from pathlib import Path
from typing import Any

import sqlalchemy as sa
from alembic.operations import Operations
from alembic.runtime.migration import MigrationContext

_PATH = Path(__file__).resolve().parents[2] / "migrations" / "versions" / "0157_agent_batches.py"
_TABLES = {"agent_batch", "agent_batch_row"}


def _module() -> Any:
    spec = importlib.util.spec_from_file_location("oc8_migration_0157", _PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _tables(conn: sa.Connection) -> set[str]:
    rows = conn.execute(
        sa.text(
            "SELECT table_name FROM information_schema.tables "
            "WHERE table_schema = current_schema() AND table_name LIKE 'agent_batch%'"
        )
    )
    return {name for (name,) in rows}


def _accepts_batch(conn: sa.Connection) -> bool:
    conn.execute(sa.text("SAVEPOINT s"))
    try:
        conn.execute(
            sa.text(
                "INSERT INTO agent_run "
                "(id, tenant_id, agent_id, state, source, cursor, messages, context) "
                "VALUES (:i, :t, :a, 'queued', 'batch', '{}', '[]', '{}')"
            ),
            {"i": uuid.uuid4(), "t": uuid.uuid4(), "a": uuid.uuid4()},
        )
        return True
    except sa.exc.IntegrityError as err:
        assert "ck_agent_run_source" in str(err)
        return False
    finally:
        conn.execute(sa.text("ROLLBACK TO SAVEPOINT s"))


def _accepts_pause_reason(conn: sa.Connection, reason: str) -> bool:
    conn.execute(sa.text("SAVEPOINT p"))
    try:
        conn.execute(
            sa.text(
                "INSERT INTO agent_batch (id, tenant_id, agent_id, created_by, name, status, "
                "pause_reason, columns, token_cap, source_key, source_filename, "
                "source_content_type) VALUES (:i, :t, :a, :c, 'b', 'paused', :r, '[]', 1, "
                "'k', 'f', 'text/csv')"
            ),
            {
                "i": uuid.uuid4(),
                "t": uuid.uuid4(),
                "a": uuid.uuid4(),
                "c": uuid.uuid4(),
                "r": reason,
            },
        )
        return True
    except sa.exc.IntegrityError as err:
        assert "ck_agent_batch_pause_reason" in str(err)
        return False
    finally:
        conn.execute(sa.text("ROLLBACK TO SAVEPOINT p"))


def test_upgrade_creates_the_tables_and_downgrade_removes_them(pg_url: str) -> None:
    engine = sa.create_engine(pg_url)
    module = _module()
    with engine.connect() as conn:
        with Operations.context(MigrationContext.configure(conn)):
            module.downgrade()
            gone = _tables(conn)
            refused = not _accepts_batch(conn)
            module.upgrade()
            made = _tables(conn)
            accepted = _accepts_batch(conn)
            reasons = {
                r: _accepts_pause_reason(conn, r)
                for r in ("manual", "token_cap", "tenant_inactive", "agent_paused", "tired")
            }
            module.upgrade()  # idempotent
        conn.rollback()
    engine.dispose()
    assert gone == set()
    assert refused
    assert made == _TABLES
    assert accepted
    assert reasons == {
        "manual": True,
        "token_cap": True,
        "tenant_inactive": True,
        "agent_paused": True,
        "tired": False,
    }

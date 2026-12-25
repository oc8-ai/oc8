"""0187: stored tool results say which connection they ran on -- added, run
again, and dropped, on a table that holds rows of both versions."""

from __future__ import annotations

import uuid
from pathlib import Path

import psycopg
from alembic import command
from alembic.config import Config


def _cfg() -> Config:
    return Config(str(Path(__file__).resolve().parents[2] / "alembic.ini"))


def _add(conn: psycopg.Connection, task: uuid.UUID, args_hash: str, **more: uuid.UUID) -> None:
    columns = "".join(f", {name}" for name in more)
    conn.execute(
        "INSERT INTO tool_invocation (id, tenant_id, task_id, tool, args_hash, result, "
        f"created_at, updated_at{columns}) "
        f"VALUES (%s, %s, %s, 't', %s, 'r', now(), now(){', %s' * len(more)})",
        (uuid.uuid4(), _TENANT, task, args_hash, *more.values()),
    )


def _rows(conn: psycopg.Connection, task: uuid.UUID, columns: str) -> list[tuple[object, ...]]:
    return conn.execute(
        f"SELECT {columns} FROM tool_invocation WHERE task_id = %s ORDER BY args_hash",
        (task,),
    ).fetchall()


_TENANT = uuid.uuid4()


def test_0187_down_and_up_on_a_filled_table(pg_url: str) -> None:
    dsn, cfg, task = pg_url.replace("+psycopg", ""), _cfg(), uuid.uuid4()
    a, b = uuid.uuid4(), uuid.uuid4()
    with psycopg.connect(dsn, autocommit=True) as conn:
        _add(conn, task, "h1", connection_id=a)
        _add(conn, task, f"h1:{b}", connection_id=b)
    command.downgrade(cfg, "0186")
    try:
        with psycopg.connect(dsn, autocommit=True) as conn:
            # The version before still finds that the call ran.
            assert _rows(conn, task, "args_hash") == [("h1",), (f"h1:{b}",)]
            _add(conn, task, "h2")
    finally:
        command.upgrade(cfg, "head")
    with psycopg.connect(dsn, autocommit=True) as conn:
        kept = [("h1", None), (f"h1:{b}", None), ("h2", None)]
        assert _rows(conn, task, "args_hash, connection_id") == kept
        conn.execute("DELETE FROM tool_invocation WHERE task_id = %s", (task,))


def test_0187_rerun_converges(pg_url: str) -> None:
    cfg = _cfg()
    command.stamp(cfg, "0186")
    command.upgrade(cfg, "head")

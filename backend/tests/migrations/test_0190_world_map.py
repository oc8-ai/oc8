"""0190: the tables of the map -- made, dropped and made again beside rows that
are there, and each organisation's own."""

from __future__ import annotations

import uuid
from pathlib import Path
from typing import Any

import psycopg
from alembic import command
from alembic.config import Config

_TABLES = (
    "world_source",
    "world_cursor",
    "world_ref",
    "world_key",
    "world_link",
    "world_join",
    "world_correction",
    "world_event",
    "world_touch",
)
_THERE = (
    "SELECT array_agg(tablename ORDER BY tablename) FROM pg_tables WHERE tablename LIKE 'world\\_%'"
)


def _cfg() -> Config:
    return Config(str(Path(__file__).resolve().parents[2] / "alembic.ini"))


def _one(conn: psycopg.Connection, query: str, *params: object) -> Any:
    row = conn.execute(query, params or None).fetchone()
    assert row is not None
    return row[0]


def _fill(conn: psycopg.Connection, tenant: uuid.UUID, connection: uuid.UUID) -> None:
    source, ref = uuid.uuid4(), uuid.uuid4()
    conn.execute(
        "INSERT INTO world_source (id, tenant_id, connection_id, system_key, target) "
        "VALUES (%s, %s, %s, 'x', 't')",
        (source, tenant, connection),
    )
    conn.execute(
        "INSERT INTO world_ref (id, tenant_id, source_id, entity, record_id, kind, entry, name, "
        "changed_there) VALUES (%s, %s, %s, 'partner', '7', 'company', 'x:contacts', 'S', now())",
        (ref, tenant, source),
    )
    conn.execute(
        "INSERT INTO world_event (id, tenant_id, ref_id, what, happened_at, origin) "
        "VALUES (%s, %s, %s, 'created', now(), 'o')",
        (uuid.uuid4(), tenant, ref),
    )


def test_0190_goes_up_down_and_up_on_a_filled_database(pg_url: str) -> None:
    dsn, cfg = pg_url.replace("+psycopg", ""), _cfg()
    tenant, connection, run = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    kept = "SELECT count(*) FROM mcp_connection WHERE id = %s"
    command.upgrade(cfg, "head")
    try:
        with psycopg.connect(dsn, autocommit=True) as conn:
            conn.execute(
                "INSERT INTO mcp_connection (id, tenant_id, server_url, transport, name, scopes, "
                "config, health, connected, created_at, updated_at) "
                "VALUES (%s, %s, '', 'http', 'x', '[]', '{}', '{}', false, now(), now())",
                (connection, tenant),
            )
            conn.execute(
                "INSERT INTO agent_run (id, tenant_id, agent_id, state, cursor, messages, context, "
                "source, created_at, updated_at) "
                "VALUES (%s, %s, %s, 'done', '{}', '[]', '{}', 'manual', now(), now())",
                (run, tenant, uuid.uuid4()),
            )
            _fill(conn, tenant, connection)
        command.downgrade(cfg, "0189")
        with psycopg.connect(dsn, autocommit=True) as conn:
            assert _one(conn, _THERE) is None
            assert _one(conn, kept, connection) == 1
            # No foreign key of the map holds on to what it named.
            conn.execute("DELETE FROM agent_run WHERE id = %s", (run,))
        command.upgrade(cfg, "0190")
        with psycopg.connect(dsn, autocommit=True) as conn:
            assert _one(conn, _THERE) == sorted(_TABLES)
            _fill(conn, tenant, connection)
        # Run again over tables that are there: nothing is lost, nothing fails.
        command.stamp(cfg, "0189")
        command.upgrade(cfg, "head")
        with psycopg.connect(dsn, autocommit=True) as conn:
            count = "SELECT count(*) FROM world_event WHERE tenant_id = %s"
            assert _one(conn, count, tenant) == 1
            conn.execute("DELETE FROM mcp_connection WHERE id = %s", (connection,))
            assert _one(conn, count, tenant) == 0
    finally:
        command.upgrade(cfg, "head")


def test_0190_tables_are_held_to_their_organisation(pg_url: str) -> None:
    command.upgrade(_cfg(), "head")
    with psycopg.connect(pg_url.replace("+psycopg", "")) as conn:
        for table in _TABLES:
            assert _one(conn, "SELECT relrowsecurity FROM pg_class WHERE relname = %s", table)
            policies = conn.execute(
                "SELECT policyname, qual, with_check FROM pg_policies WHERE tablename = %s",
                (table,),
            ).fetchall()
            assert [p[0] for p in policies] == ["tenant_isolation"]
            assert all("app.tenant_id" in str(part) for part in policies[0][1:])
            for right in ("SELECT", "INSERT", "UPDATE", "DELETE"):
                assert _one(conn, "SELECT has_table_privilege('oc8_app', %s, %s)", table, right)

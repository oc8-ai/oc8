"""0188: the names systems lost -- made, made again, dropped, and each
organisation's own."""

from __future__ import annotations

import uuid
from pathlib import Path

import psycopg
from alembic import command
from alembic.config import Config

_COUNT = "SELECT count(*) FROM lost_system_name"


def _cfg() -> Config:
    return Config(str(Path(__file__).resolve().parents[2] / "alembic.ini"))


def test_0188_down_and_up(pg_url: str) -> None:
    dsn, cfg = pg_url.replace("+psycopg", ""), _cfg()
    command.downgrade(cfg, "0187")
    try:
        with psycopg.connect(dsn, autocommit=True) as conn:
            there = conn.execute("SELECT to_regclass('lost_system_name')").fetchone()
            assert there == (None,)
    finally:
        command.upgrade(cfg, "head")
    command.stamp(cfg, "0187")
    command.upgrade(cfg, "head")
    tenant = uuid.uuid4()
    with psycopg.connect(dsn) as conn:
        conn.execute(
            "INSERT INTO lost_system_name "
            "(id, tenant_id, name, capa, connection_key, shipped, target, declared) "
            "VALUES (%s, %s, 'billing', '', '', false, '[]', '[]')",
            (uuid.uuid4(), tenant),
        )
        conn.execute("SET LOCAL ROLE oc8_app")
        for who, count in ((tenant, 1), (uuid.uuid4(), 0)):
            conn.execute("SELECT set_config('app.tenant_id', %s, true)", (str(who),))
            assert conn.execute(_COUNT).fetchone() == (count,)
        conn.rollback()

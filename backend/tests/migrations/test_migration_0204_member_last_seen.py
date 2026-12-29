"""Migration 0204: when a member was last here. Of nobody who is there already is it
known, and the version before goes on writing members beside it."""

from __future__ import annotations

import uuid
from pathlib import Path

import psycopg
from alembic import command
from alembic.config import Config

_INI = Path(__file__).resolve().parents[2] / "alembic.ini"
_COLUMN = (
    "SELECT is_nullable, column_default FROM information_schema.columns "
    "WHERE table_name = 'org_member' AND column_name = 'last_seen_at'"
)
_BY_PHONE = (
    "SELECT is_nullable, column_default FROM information_schema.columns "
    "WHERE table_name = 'run_input' AND column_name = 'from_messenger'"
)
_INDEX = "SELECT indexdef FROM pg_indexes WHERE indexname = 'ix_audit_event_all_departments'"


def test_nobody_counts_as_seen_and_the_way_back_is_clean(pg_url: str) -> None:
    cfg = Config(str(_INI))
    tenant = uuid.uuid4()
    insert = (
        "INSERT INTO org_member (id, tenant_id, subject, subject_uuid, last_token_role, "
        "last_token_role_at) VALUES (%s, %s, %s, %s, 'org_admin', now())"
    )
    command.upgrade(cfg, "head")
    try:
        command.downgrade(cfg, "0202")
        with psycopg.connect(pg_url.replace("+psycopg", ""), autocommit=True) as conn:
            assert conn.execute(_COLUMN).fetchall() == []
            assert conn.execute(_BY_PHONE).fetchall() == []
            assert conn.execute(_INDEX).fetchall() == []
            conn.execute(insert, (uuid.uuid4(), tenant, "before", uuid.uuid4()))
            command.upgrade(cfg, "0204")
            assert conn.execute(_COLUMN).fetchall() == [("YES", None)]
            assert conn.execute(_BY_PHONE).fetchall() == [("NO", "false")]
            (index,) = conn.execute(_INDEX).fetchall()
            assert "(tenant_id, seq)" in index[0] and "all_departments_granted" in index[0]
            conn.execute(insert, (uuid.uuid4(), tenant, "after", uuid.uuid4()))
            seen = "SELECT subject, last_seen_at FROM org_member WHERE tenant_id = %s ORDER BY 1"
            assert conn.execute(seen, (tenant,)).fetchall() == [("after", None), ("before", None)]
            command.downgrade(cfg, "0202")
            assert conn.execute(_COLUMN).fetchall() == []
            assert conn.execute(_BY_PHONE).fetchall() == []
            assert conn.execute(_INDEX).fetchall() == []
            conn.execute("DELETE FROM org_member WHERE tenant_id = %s", (tenant,))
    finally:
        command.upgrade(cfg, "head")

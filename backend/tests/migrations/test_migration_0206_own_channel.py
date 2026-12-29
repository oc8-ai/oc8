"""Migration 0206: the messenger and time zone a member chose, and when a link was last used.
Nothing is known of what is there already, and the version before goes on writing beside it."""

from __future__ import annotations

import uuid
from pathlib import Path

import psycopg
from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory

_INI = Path(__file__).resolve().parents[2] / "alembic.ini"
_REVISION = "0206"
_COLUMNS = (
    "SELECT table_name, column_name, data_type, is_nullable, column_default "
    "FROM information_schema.columns WHERE (table_name, column_name) IN "
    "(('copilot_profile', 'channel'), ('copilot_profile', 'timezone'), "
    "('approval_channel_binding', 'last_used_at')) ORDER BY 1, 2"
)
_ADDED = [
    ("approval_channel_binding", "last_used_at", "timestamp with time zone", "YES", None),
    ("copilot_profile", "channel", "text", "YES", None),
    ("copilot_profile", "timezone", "text", "YES", None),
]


def test_the_columns_come_empty_and_go_again(pg_url: str) -> None:
    cfg = Config(str(_INI))
    script = ScriptDirectory.from_config(cfg).get_revision(_REVISION)
    assert script is not None
    before = str(script.down_revision)
    tenant = uuid.uuid4()
    profile = "INSERT INTO copilot_profile (id, tenant_id, member_id) VALUES (%s, %s, %s)"
    link = (
        "INSERT INTO approval_channel_binding (id, tenant_id, channel, user_id, external_id) "
        "VALUES (%s, %s, 'zz_unknown', %s, %s)"
    )
    command.upgrade(cfg, "head")
    try:
        command.downgrade(cfg, before)
        with psycopg.connect(pg_url.replace("+psycopg", ""), autocommit=True) as conn:
            assert conn.execute(_COLUMNS).fetchall() == []
            for step in ("before", "after"):
                if step == "after":
                    command.upgrade(cfg, _REVISION)
                    assert conn.execute(_COLUMNS).fetchall() == _ADDED
                conn.execute(profile, (uuid.uuid4(), tenant, uuid.uuid4()))
                conn.execute(link, (uuid.uuid4(), tenant, uuid.uuid4(), step))
            stored = conn.execute(
                "SELECT channel, timezone FROM copilot_profile WHERE tenant_id = %s", (tenant,)
            ).fetchall()
            assert stored == [(None, None)] * 2
            used = conn.execute(
                "SELECT last_used_at FROM approval_channel_binding WHERE tenant_id = %s", (tenant,)
            ).fetchall()
            assert used == [(None,)] * 2
            command.downgrade(cfg, before)
            assert conn.execute(_COLUMNS).fetchall() == []
            for table in ("copilot_profile", "approval_channel_binding"):
                conn.execute(f"DELETE FROM {table} WHERE tenant_id = %s", (tenant,))
    finally:
        command.upgrade(cfg, "head")

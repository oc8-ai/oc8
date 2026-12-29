"""Migration 0202: which run wrote the words of a responsibility and of a follow-up. Of
those that are there already nobody can tell."""

from __future__ import annotations

import uuid
from pathlib import Path

import psycopg
from alembic import command
from alembic.config import Config

_INI = Path(__file__).resolve().parents[2] / "alembic.ini"
_COLUMNS = (
    "SELECT table_name, column_name, is_nullable, column_default "
    "FROM information_schema.columns "
    "WHERE column_name IN ('next_step_run_id', 'written_by_run_id') ORDER BY 1"
)


def test_rows_from_before_keep_their_words_and_name_no_writer(pg_url: str) -> None:
    cfg = Config(str(_INI))
    tenant, duty, planned = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    command.upgrade(cfg, "head")
    try:
        command.downgrade(cfg, "0201")
        with psycopg.connect(pg_url.replace("+psycopg", ""), autocommit=True) as conn:
            assert conn.execute(_COLUMNS).fetchall() == []
            conn.execute(
                "INSERT INTO responsibility "
                "(id, tenant_id, member_id, chat_session_id, title, goal, next_step) "
                "VALUES (%s, %s, %s, %s, 'Carl', 'Paid?', 'Ask him')",
                (duty, tenant, uuid.uuid4(), uuid.uuid4()),
            )
            conn.execute(
                'INSERT INTO "trigger" (id, tenant_id, agent_id, kind, task_text, enabled, '
                "next_run_at, responsibility_id) "
                "VALUES (%s, %s, %s, 'once', 'Ask again', true, now(), %s)",
                (planned, tenant, uuid.uuid4(), duty),
            )
            command.upgrade(cfg, "0202")
            assert conn.execute(_COLUMNS).fetchall() == [
                ("responsibility", "next_step_run_id", "YES", None),
                ("trigger", "written_by_run_id", "YES", None),
            ]
            of_duty = "SELECT next_step, next_step_run_id FROM responsibility WHERE id = %s"
            of_planned = 'SELECT task_text, written_by_run_id FROM "trigger" WHERE id = %s'
            assert conn.execute(of_duty, (duty,)).fetchone() == ("Ask him", None)
            assert conn.execute(of_planned, (planned,)).fetchone() == ("Ask again", None)
            command.downgrade(cfg, "0201")
            assert conn.execute(_COLUMNS).fetchall() == []
            assert conn.execute(
                "SELECT next_step FROM responsibility WHERE id = %s", (duty,)
            ).fetchone() == ("Ask him",)
            conn.execute("DELETE FROM responsibility WHERE id = %s", (duty,))
            conn.execute('DELETE FROM "trigger" WHERE id = %s', (planned,))
    finally:
        command.upgrade(cfg, "head")

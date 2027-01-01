"""Migration 0208: a notice can name the run that wrote it, and a process of the version before,
which knows no such column, still writes one beside it."""

from __future__ import annotations

import uuid
from pathlib import Path

import psycopg
from alembic import command
from alembic.config import Config

_INI = Path(__file__).resolve().parents[2] / "alembic.ini"
_AS_BEFORE = (
    "INSERT INTO member_notification "
    "(id, tenant_id, member_id, kind, subject_id, title, body, link) "
    "VALUES (%s, %s, %s, 'agent.message', gen_random_uuid(), '{}', '{}', '/')"
)


def test_up_down_and_up_again_keeps_the_notices(pg_url: str) -> None:
    cfg = Config(str(_INI))
    tenant, member, before, beside = (uuid.uuid4() for _ in range(4))
    command.upgrade(cfg, "head")
    try:
        command.downgrade(cfg, "0207")
        with psycopg.connect(pg_url.replace("+psycopg", ""), autocommit=True) as conn:
            conn.execute(
                "INSERT INTO org_member (id, tenant_id, subject, subject_uuid) "
                "VALUES (%s, %s, %s, %s)",
                (member, tenant, str(member), member),
            )
            conn.execute(_AS_BEFORE, (before, tenant, member))
        command.upgrade(cfg, "0208")
        with psycopg.connect(pg_url.replace("+psycopg", ""), autocommit=True) as conn:
            conn.execute(_AS_BEFORE, (beside, tenant, member))
            rows = conn.execute(
                "SELECT id, run_id FROM member_notification WHERE tenant_id = %s", (tenant,)
            ).fetchall()
            assert {row[0]: row[1] for row in rows} == {before: None, beside: None}
            conn.execute("DELETE FROM member_notification WHERE tenant_id = %s", (tenant,))
            conn.execute("DELETE FROM org_member WHERE tenant_id = %s", (tenant,))
    finally:
        command.upgrade(cfg, "head")

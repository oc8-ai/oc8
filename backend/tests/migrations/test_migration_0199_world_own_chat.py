"""Migration 0199: chats beside appointments and mails. Downgrading deletes the chats and
nothing else."""

from __future__ import annotations

import importlib.util
import uuid
from pathlib import Path
from typing import Any

import pytest
import sqlalchemy as sa
from alembic.operations import Operations
from alembic.runtime.migration import MigrationContext

_PATH = Path(__file__).resolve().parents[2] / "migrations" / "versions" / "0199_world_own_chat.py"


def _module() -> Any:
    spec = importlib.util.spec_from_file_location("oc8_migration_0199", _PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _kinds(conn: sa.Connection, source: uuid.UUID) -> dict[str, int]:
    """Of the entries, with how many people each has."""
    rows = conn.execute(
        sa.text(
            "SELECT e.kind, count(p.id) FROM world_own_entry e "
            "LEFT JOIN world_own_person p ON p.entry_id = e.id "
            "WHERE e.source_id = :s GROUP BY e.kind"
        ),
        {"s": source},
    )
    return {kind: people for kind, people in rows.tuples()}


def _entry(conn: sa.Connection, ids: dict[str, uuid.UUID], kind: str) -> None:
    named = {**ids, "id": uuid.uuid4(), "who": uuid.uuid4(), "kind": kind}
    conn.execute(
        sa.text(
            "INSERT INTO world_own_entry (id, tenant_id, member_id, source_id, kind, there, "
            "title, starts_at) VALUES (:id, :t, :m, :s, :kind, :kind, '', now())"
        ),
        named,
    )
    conn.execute(
        sa.text(
            "INSERT INTO world_own_person (id, tenant_id, member_id, entry_id, role) "
            "VALUES (:who, :t, :m, :id, 'with')"
        ),
        named,
    )


def test_chats_come_and_go(pg_url: str) -> None:
    engine = sa.create_engine(pg_url)
    module = _module()
    ids = {"t": uuid.uuid4(), "m": uuid.uuid4(), "c": uuid.uuid4(), "s": uuid.uuid4()}
    with engine.connect() as conn:
        # Whose rows these are is not the question here.
        conn.execute(sa.text("SET LOCAL session_replication_role = replica"))
        conn.execute(
            sa.text(
                "INSERT INTO world_own_source (id, tenant_id, member_id, oauth_connection_id, "
                "feed, account) VALUES (:s, :t, :m, :c, 'teams', 'anna')"
            ),
            ids,
        )
        for kind in ("appointment", "mail", "chat"):
            _entry(conn, ids, kind)
        conn.execute(sa.text("SET LOCAL session_replication_role = origin"))
        with Operations.context(MigrationContext.configure(conn)):
            module.downgrade()
            assert _kinds(conn, ids["s"]) == {"appointment": 1, "mail": 1}
            left = conn.execute(
                sa.text("SELECT count(*) FROM world_own_person WHERE member_id = :m"), ids
            )
            assert left.scalar() == 2
            with pytest.raises(sa.exc.IntegrityError), conn.begin_nested():
                _entry(conn, ids, "chat")
            module.upgrade()
            module.upgrade()  # may run twice
        with pytest.raises(sa.exc.IntegrityError, match="ck_world_own_entry_kind"):
            with conn.begin_nested():
                _entry(conn, ids, "note")
        conn.execute(sa.text("SET LOCAL session_replication_role = replica"))
        _entry(conn, ids, "chat")
        assert _kinds(conn, ids["s"]) == {"appointment": 1, "mail": 1, "chat": 1}
        conn.rollback()
    engine.dispose()

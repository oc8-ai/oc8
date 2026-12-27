"""Migration 0199: chats beside appointments and mails. Downgrading deletes the chats and
the Teams feeds of every member, and nothing else."""

from __future__ import annotations

import importlib.util
import uuid
from pathlib import Path
from typing import Any

import pytest
import sqlalchemy as sa
from alembic.operations import Operations
from alembic.runtime.migration import MigrationContext

from oc8 import models as m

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


def _entry(conn: sa.Connection, ids: dict[str, Any], kind: str) -> None:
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


def _login(conn: sa.Connection, ids: dict[str, Any]) -> None:
    conn.execute(
        sa.insert(m.OAuthConnection).values(
            id=ids["c"],
            tenant_id=ids["t"],
            provider=ids["provider"],
            owner_member_id=ids["m"],
            grant_type="authorization_code",
            account_label="",
            access_secret_ref="",
            client_source="tenant",
        )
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
                "feed, account) VALUES (:s, :t, :m, :c, 'calendar', 'anna')"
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


def _count(conn: sa.Connection, table: str) -> int:
    count = conn.execute(sa.text(f"SELECT count(*) FROM {table}")).scalar()
    assert isinstance(count, int)
    return count


def _sources(conn: sa.Connection) -> set[tuple[str, str]]:
    rows = conn.execute(sa.text("SELECT account, feed FROM world_own_source"))
    return {(account, feed) for account, feed in rows.tuples()}


def test_no_feed_the_older_version_does_not_know_stays(pg_url: str) -> None:
    """It would tell its member for good that an account does not answer."""
    engine = sa.create_engine(pg_url)
    module = _module()
    with engine.connect() as conn:
        for table in ("world_own_person", "world_own_entry", "world_own_source"):
            conn.execute(sa.text(f"DELETE FROM {table}"))
        conn.execute(sa.text("SET LOCAL session_replication_role = replica"))
        # Two organisations. Ben's was only offered to him and never read.
        for name, state in (("anna", "live"), ("ben", "offered")):
            who = {"t": uuid.uuid4(), "m": uuid.uuid4(), "name": name, "state": state}
            for provider, feeds in (("microsoft", ("mail", "teams")), ("another", ("teams",))):
                login = {**who, "c": uuid.uuid4(), "provider": provider}
                _login(conn, login)
                for feed in feeds:
                    ids = {**login, "s": uuid.uuid4(), "feed": feed}
                    ids["account"] = f"{name} {provider}"
                    conn.execute(
                        sa.text(
                            "INSERT INTO world_own_source (id, tenant_id, member_id, "
                            "oauth_connection_id, feed, account, state) "
                            "VALUES (:s, :t, :m, :c, :feed, :account, :state)"
                        ),
                        ids,
                    )
                    if state == "live" and provider == "microsoft":
                        _entry(conn, ids, "chat" if feed == "teams" else "mail")
        conn.execute(sa.text("SET LOCAL session_replication_role = origin"))
        kept = {(f"{name} microsoft", "mail") for name in ("anna", "ben")}
        kept |= {(f"{name} another", "teams") for name in ("anna", "ben")}
        assert len(_sources(conn)) == 6 and _count(conn, "world_own_entry") == 2

        # Nobody's rows are bound, as in a migration. The app's role then sees none of them,
        # and the migration's sees all: it owns the tables, and no policy is forced on it.
        conn.execute(sa.text("SET LOCAL ROLE oc8_app"))
        assert _sources(conn) == set()
        conn.execute(sa.text("SET LOCAL ROLE oc8_migrate"))
        rights = "SELECT rolsuper OR rolbypassrls FROM pg_roles WHERE rolname = current_user"
        assert conn.execute(sa.text(rights)).scalar() is False
        assert len(_sources(conn)) == 6
        with Operations.context(MigrationContext.configure(conn)):
            module.downgrade()
            conn.execute(sa.text("SET LOCAL ROLE NONE"))
            assert _sources(conn) == kept
            kinds = conn.execute(sa.text("SELECT kind FROM world_own_entry")).scalars().all()
            assert kinds == ["mail"] and _count(conn, "world_own_person") == 1
            conn.execute(sa.text("SET LOCAL ROLE oc8_migrate"))
            module.upgrade()
        conn.execute(sa.text("SET LOCAL ROLE NONE"))
        assert _sources(conn) == kept and _count(conn, "world_own_entry") == 1
        conn.rollback()
    engine.dispose()

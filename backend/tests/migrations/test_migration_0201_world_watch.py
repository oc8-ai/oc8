"""Migration 0201: what sharing and watching need, and a mark of the directory. The version
before goes on working with it, and the way down works with rows of every kind."""

from __future__ import annotations

import importlib.util
import json
import uuid
from pathlib import Path
from typing import Any

import pytest
import sqlalchemy as sa
from alembic.operations import Operations
from alembic.runtime.migration import MigrationContext

from oc8.db.base import Base

_PATH = Path(__file__).resolve().parents[2] / "migrations" / "versions" / "0201_world_watch.py"
_TABLES = ("world_watch", "world_watch_hit", "world_watch_cursor", "directory_changed_over")
#: Beside the member's own policy, and what it lets the matcher do.
_MATCHER = {"world_watch": {"SELECT"}, "world_watch_hit": {"SELECT", "INSERT"}}
#: Of the version before: what it writes of an event, a note, a trigger.
_EVENT = (
    "INSERT INTO world_event (id, tenant_id, ref_id, what, happened_at, params, origin) "
    "VALUES (:id, :t, :ref, 'created', '2026-01-02Z', '{}', :id)"
)
_NOTE = (
    "INSERT INTO world_note (id, tenant_id, system_key, target, entity, record_id, text, "
    "by_agent, member_id, agent_id, run_id, data_rights) "
    "VALUES (:id, :t, 'x', '0', 'partner', '7', :text, false, :m, NULL, NULL, NULL)"
)
_TRIGGER = (
    "INSERT INTO trigger (id, tenant_id, agent_id, kind, task_text, enabled, event_source, "
    "event_type, event_config) "
    "VALUES (:id, :t, :id, 'event', 'look', true, 'core', :type, CAST(:config AS jsonb))"
)
_NOTICE = (
    "INSERT INTO member_notification (id, tenant_id, member_id, kind, subject_id, title, body, "
    "link) VALUES (:id, :t, :m, :kind, :id, '{}', '{}', '/')"
)
_SETTING = (
    "INSERT INTO member_notification_setting (id, tenant_id, member_id, kind) "
    "VALUES (:id, :t, :m, :kind)"
)


def _module() -> Any:
    spec = importlib.util.spec_from_file_location("oc8_migration_0201", _PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    # It commits, and has tests of its own (`test_migration_0201_told_by_the_map`).
    module._mark_what_was_kept = lambda: None
    return module


def _one(conn: sa.Connection, query: str, **values: Any) -> Any:
    return conn.execute(sa.text(query), values).scalar()


def _columns(conn: sa.Connection, table: str) -> set[str]:
    return {column["name"] for column in sa.inspect(conn).get_columns(table)}


def test_the_tables_come_and_go(pg_url: str) -> None:
    engine = sa.create_engine(pg_url)
    module = _module()
    with engine.connect() as conn:
        with Operations.context(MigrationContext.configure(conn)):
            module.downgrade()
            for name in _TABLES:
                assert _one(conn, f"SELECT to_regclass('{name}')") is None
            assert "shared_from" not in _columns(conn, "world_note")
            assert "stored_at" not in _columns(conn, "world_event")
            module.upgrade()
            module.upgrade()  # may run twice
        for name in _TABLES:
            assert _one(conn, f"SELECT relrowsecurity FROM pg_class WHERE relname = '{name}'")
            for right in ("SELECT", "INSERT", "UPDATE", "DELETE"):
                assert _one(conn, f"SELECT has_table_privilege('oc8_app', '{name}', '{right}')")
        for name in (*_TABLES, "world_event", "world_note"):
            made, table = sa.inspect(conn), Base.metadata.tables[name]
            assert {column["name"]: column["nullable"] for column in made.get_columns(name)} == {
                column.name: column.nullable for column in table.columns
            }
            unique = {one["name"] for one in made.get_unique_constraints(name)}
            there = {one["name"] for one in made.get_indexes(name)} - unique
            assert there == {str(index.name) for index in table.indexes}
            named = {str(one.name) for one in table.constraints if one.name is not None}
            checks = {one["name"] for one in made.get_check_constraints(name)}
            assert unique | checks <= named
        conn.rollback()
    engine.dispose()


def test_the_policies(pg_url: str) -> None:
    """All are permissive, so one of them is enough: each asks for the organisation."""
    engine = sa.create_engine(pg_url)
    with engine.connect() as conn:
        rows = conn.execute(
            sa.text(
                "SELECT tablename, policyname, permissive, cmd, qual, with_check "
                "FROM pg_policies WHERE tablename = ANY(:names)"
            ),
            {"names": [*_TABLES, "world_own_source"]},
        ).all()
    engine.dispose()
    for row in rows:
        for rule in {row.qual, row.with_check} - {None}:
            assert row.permissive == "PERMISSIVE"
            assert "tenant_id = (current_setting('app.tenant_id'" in rule and " OR " not in rule
    theirs = {row.tablename: row for row in rows if row.policyname == "member_isolation"}
    # Exactly the one of the personal tables (0197).
    assert {tuple(row[2:]) for row in theirs.values()} == {tuple(theirs["world_own_source"][2:])}
    assert set(theirs) == {"world_own_source", *_MATCHER}
    others = [row for row in rows if row.policyname != "member_isolation"]
    for name, may in _MATCHER.items():
        of_it = [row for row in others if row.tablename == name]
        assert {row.cmd for row in of_it} == may
        for row in of_it:
            assert "app.world_watching" in (row.qual or row.with_check)
    shared = {row.tablename: row for row in others if row.tablename not in _MATCHER}
    assert set(shared) == {"world_watch_cursor", "directory_changed_over"}
    assert {(row.policyname, row.cmd) for row in shared.values()} == {("tenant_isolation", "ALL")}


def test_the_way_there_and_back_with_rows_of_every_kind(pg_url: str) -> None:
    engine = sa.create_engine(pg_url)
    module = _module()
    ids: dict[str, Any] = {"t": uuid.uuid4(), "m": uuid.uuid4(), "ref": uuid.uuid4()}
    watched, plain, shared, own = (uuid.uuid4() for _ in range(4))
    with engine.connect() as conn:
        # Whose rows these are is not the question here.
        conn.execute(sa.text("SET LOCAL session_replication_role = replica"))
        with Operations.context(MigrationContext.configure(conn)):
            module.downgrade()
            conn.execute(sa.text(_EVENT), {**ids, "id": uuid.uuid4()})
            conn.execute(sa.text(_NOTE), {**ids, "id": own, "text": "before"})
            file = "SELECT pg_relation_filenode('world_event')"
            before = _one(conn, file)
            module.upgrade()
            # A new file would be the whole table written again, locked for all.
            assert _one(conn, file) == before
            # What was there arrived with the migration, and the older version still writes.
            now, of_it = _one(conn, "SELECT now()"), " FROM world_event WHERE tenant_id = :t"
            assert _one(conn, f"SELECT stored_at{of_it}", **ids) == now
            conn.execute(sa.text(_EVENT), {**ids, "id": uuid.uuid4()})
            assert _one(conn, f"SELECT count(stored_at){of_it}", **ids) == 2
            # By the clock: the transaction may be old when it writes.
            assert _one(conn, f"SELECT max(stored_at) > now(){of_it}", **ids)
            conn.execute(sa.text(_NOTE), {**ids, "id": shared, "text": "after"})
            notes = "SELECT count(*) FROM world_note WHERE tenant_id = :t"
            assert _one(conn, f"{notes} AND shared_from IS NULL", **ids) == 2
            conn.execute(
                sa.text("UPDATE world_note SET shared_from = 'mail' WHERE id = :id"), {"id": shared}
            )
            for id_, type_ in ((watched, "world.changed"), (plain, "signal.received")):
                config = json.dumps({"record_id": "7"})
                conn.execute(sa.text(_TRIGGER), {**ids, "id": id_, "type": type_, "config": config})
            for kind, on, value in (
                ("thing", "system_key, target, entity, record_id", "'x', '0', 'partner', '7'"),
                ("list", "list_kind, open_only", "'ticket', true"),
            ):
                watch = uuid.uuid4()
                conn.execute(
                    sa.text(
                        f"INSERT INTO world_watch (id, tenant_id, member_id, kind, {on}, events) "
                        f"VALUES (:id, :t, :m, :kind, {value}, '{{ticket:created}}')"
                    ),
                    {**ids, "id": watch, "kind": kind},
                )
                conn.execute(
                    sa.text(
                        "INSERT INTO world_watch_hit (id, tenant_id, member_id, watch_id, event_id)"
                        " VALUES (:id, :t, :m, :id, :id)"
                    ),
                    {**ids, "id": watch},
                )
            conn.execute(
                sa.text(
                    "INSERT INTO world_watch_hit (id, tenant_id, member_id, trigger_id, event_id) "
                    "VALUES (:id, :t, :m, :id, :id)"
                ),
                {**ids, "id": watched},
            )
            conn.execute(
                sa.text(
                    "INSERT INTO world_watch_cursor (id, tenant_id, stored_at, event_id) "
                    "VALUES (:t, :t, now(), :t)"
                ),
                ids,
            )
            conn.execute(sa.text("INSERT INTO directory_changed_over (tenant_id) VALUES (:t)"), ids)
            for kind in ("world.watch", "directory.changed_over", "board.shared"):
                for insert in (_NOTICE, _SETTING):
                    conn.execute(sa.text(insert), {**ids, "id": uuid.uuid4(), "kind": kind})
            conn.execute(sa.text("SET LOCAL session_replication_role = origin"))
            # As in a deployment: the owner of the tables, whom no policy holds.
            conn.execute(sa.text("SET LOCAL ROLE oc8_migrate"))
            module.downgrade()
            conn.execute(sa.text("SET LOCAL ROLE NONE"))
            left = conn.execute(sa.text("SELECT id FROM trigger WHERE tenant_id = :t"), ids)
            assert left.scalars().all() == [plain]
            # The version before knows neither what these say nor where they lead.
            for table in ("member_notification", "member_notification_setting"):
                kinds = conn.execute(sa.text(f"SELECT kind FROM {table} WHERE tenant_id = :t"), ids)
                assert kinds.scalars().all() == ["board.shared"], table
            # A sentence somebody shared stays theirs, without where it was from.
            assert _one(conn, notes, **ids) == 2
            conn.execute(sa.text("SET LOCAL ROLE oc8_migrate"))
            module.upgrade()
            conn.execute(sa.text("SET LOCAL ROLE NONE"))
        assert _one(conn, "SELECT count(*) FROM world_watch WHERE tenant_id = :t", **ids) == 0
        conn.rollback()
    engine.dispose()


@pytest.mark.parametrize(
    ("by_agent", "shared_from", "is_fine"),
    [
        *((False, one, True) for one in ("appointment", "mail", "chat", None)),
        (False, "letter", False),
        (True, "mail", False),
        (True, None, True),
    ],
)
def test_only_a_persons_note_is_shared(
    pg_url: str, by_agent: bool, shared_from: str | None, is_fine: bool
) -> None:
    engine = sa.create_engine(pg_url)
    insert = sa.text(
        "INSERT INTO world_note (id, tenant_id, system_key, target, entity, record_id, text, "
        "by_agent, shared_from) VALUES (:id, :id, 'x', '0', 'partner', '7', 'a', :by, :of)"
    )
    values = {"id": uuid.uuid4(), "by": by_agent, "of": shared_from}
    with engine.connect() as conn:
        if is_fine:
            conn.execute(insert, values)
        else:
            with pytest.raises(sa.exc.IntegrityError, match="ck_world_note_shared_from"):
                conn.execute(insert, values)
        conn.rollback()
    engine.dispose()

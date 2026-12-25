"""0186: releases, the 14-day review of existing agents, the mark on existing
custom capas' connections, and webhooks that deliver messages."""

from __future__ import annotations

import importlib.util
import inspect
import json
import threading
import time
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import ModuleType
from typing import Any

import psycopg
import pytest
from alembic import command
from alembic.config import Config

_VERSIONS = Path(__file__).resolve().parents[2] / "migrations" / "versions"
_KEEPERS = "SELECT count(*) FROM pg_trigger WHERE tgname = 'trg_agent_run_keep_data_areas'"
_TABLES = ("data_area_release", "agent_data_release")


def _cfg() -> Config:
    return Config(str(Path(__file__).resolve().parents[2] / "alembic.ini"))


def _dsn(pg_url: str) -> str:
    return pg_url.replace("+psycopg", "")


def _module() -> ModuleType:
    spec = importlib.util.spec_from_file_location("m0186", _VERSIONS / "0186_data_rights.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _agent(conn: psycopg.Connection, *, assistant: bool) -> uuid.UUID:
    agent = uuid.uuid4()
    conn.execute(
        "INSERT INTO agent (id, tenant_id, department_id, name, role_title, mission, status, "
        "narrowing, narrowing_overridden_keys, definition, presentation, is_team_lead, "
        "is_tenant_assistant, trust_level, created_at, updated_at) "
        "VALUES (%s, %s, %s, 'A', '', '', 'running', '{}', '[]', '{}', '{}', %s, %s, "
        "'first_party', now(), now())",
        (agent, uuid.uuid4(), uuid.uuid4(), assistant, assistant),
    )
    return agent


def _capa(conn: psycopg.Connection, tenant: uuid.UUID, name: str, origin: str) -> None:
    conn.execute(
        "INSERT INTO capa (id, tenant_id, name, type, author, origin, trust_level, core_compat, "
        "created_at, updated_at) "
        "VALUES (%s, %s, %s, 'tool_pack', '', %s, 'first_party', '', now(), now())",
        (uuid.uuid4(), tenant, name, origin),
    )


def _connection(conn: psycopg.Connection, tenant: uuid.UUID, config: dict[str, Any]) -> uuid.UUID:
    row = uuid.uuid4()
    conn.execute(
        "INSERT INTO mcp_connection (id, tenant_id, server_url, transport, name, scopes, config, "
        "health, connected, created_at, updated_at) "
        "VALUES (%s, %s, '', 'http', 'x', '[]', %s, '{}', false, now(), now())",
        (row, tenant, json.dumps(config)),
    )
    return row


def _one(conn: psycopg.Connection, query: str, *params: object) -> Any:
    row = conn.execute(query, params).fetchone()
    assert row is not None
    return row[0]


def test_0186_reviews_existing_agents_and_marks_custom_capas(pg_url: str) -> None:
    dsn, cfg = _dsn(pg_url), _cfg()
    here, there = uuid.uuid4(), uuid.uuid4()
    command.downgrade(cfg, "0185")
    try:
        with psycopg.connect(dsn, autocommit=True) as conn:
            for table in _TABLES:
                assert _one(conn, "SELECT to_regclass(%s) IS NULL", table)
            columns = conn.execute(
                "SELECT table_name, column_name FROM information_schema.columns "
                "WHERE column_name IN ('data_rights_review_until', 'carries_messages', "
                "'data_rights_review_told_at', 'data_rights_review_reminded_at') "
                "OR (table_name = 'tool_invocation' AND column_name = 'account_id') "
                "OR (table_name = 'activity_event' AND column_name = 'run_id') "
                "OR (table_name IN ('file_attachment', 'data_board_batch') "
                "AND column_name = 'data_rights')"
            ).fetchall()
            assert columns == []
            assert _one(conn, _KEEPERS) == 0
            existing, oscar = _agent(conn, assistant=False), _agent(conn, assistant=True)
            _capa(conn, here, "billing", "custom")
            _capa(conn, here, "odoo_mcp", "local")
            # The other organisation's capa of that name is a shipped one.
            _capa(conn, there, "billing", "local")
            custom = _connection(conn, here, {"_plugin_name": "billing", "env": {"A": "b"}})
            unmarked = [
                _connection(conn, here, {"_plugin_name": "odoo_mcp"}),
                _connection(conn, there, {"_plugin_name": "billing"}),
                _connection(conn, here, {"command": "x"}),
            ]
            webhook = uuid.uuid4()
            conn.execute(
                "INSERT INTO trigger (id, tenant_id, agent_id, kind, task_text, enabled, "
                "webhook_token, created_at, updated_at) "
                "VALUES (%s, %s, %s, 'webhook', 'x', true, %s, now(), now())",
                (webhook, here, existing, uuid.uuid4().hex),
            )
        before = datetime.now(UTC)
        command.upgrade(cfg, "0186")
        after = datetime.now(UTC)
        with psycopg.connect(dsn, autocommit=True) as conn:
            until = "SELECT data_rights_review_until FROM agent WHERE id = %s"
            found = _one(conn, until, existing)
            slack = timedelta(minutes=1)
            assert before - slack <= found - timedelta(days=14) <= after + slack
            assert _one(conn, until, oscar) is None
            # Nothing a held proposal was made against has changed.
            revision = "SELECT config_revision FROM agent WHERE id = %s"
            assert (_one(conn, revision, existing), _one(conn, revision, oscar)) == (1, 1)
            conn.execute("UPDATE agent SET mission = 'x' WHERE id = %s", (oscar,))
            assert _one(conn, revision, oscar) == 2
            # An agent made after the upgrade has no date.
            assert _one(conn, until, _agent(conn, assistant=False)) is None

            config = "SELECT config FROM mcp_connection WHERE id = %s"
            assert _one(conn, config, custom) == {
                "_plugin_name": "billing",
                "env": {"A": "b"},
                "_custom_capa": True,
            }
            for row in unmarked:
                assert "_custom_capa" not in _one(conn, config, row)
            assert (
                _one(conn, "SELECT carries_messages FROM trigger WHERE id = %s", webhook) is False
            )
            conn.execute("UPDATE trigger SET carries_messages = true WHERE id = %s", (webhook,))
            with pytest.raises(psycopg.errors.CheckViolation):
                conn.execute(
                    "UPDATE trigger SET kind = 'cron', cron_expression = '* * * * *', "
                    "webhook_token = NULL WHERE id = %s",
                    (webhook,),
                )
    finally:
        command.upgrade(cfg, "head")


def test_0186_keeps_the_data_areas_of_a_run_through_every_write(pg_url: str) -> None:
    command.upgrade(_cfg(), "head")
    with psycopg.connect(_dsn(pg_url), autocommit=True) as conn:
        assert _one(conn, _KEEPERS) == 1
        run = uuid.uuid4()
        conn.execute(
            "INSERT INTO agent_run (id, tenant_id, agent_id, state, cursor, messages, context, "
            "source, created_at, updated_at) "
            "VALUES (%s, %s, %s, 'running', '{}', '[]', '{}', 'manual', now(), now())",
            (run, uuid.uuid4(), uuid.uuid4()),
        )

        def write(context: dict[str, Any]) -> Any:
            conn.execute(
                "UPDATE agent_run SET context = %s WHERE id = %s", (json.dumps(context), run)
            )
            return _one(conn, "SELECT context FROM agent_run WHERE id = %s", run)

        assert write({"a": 1}) == {"a": 1}
        both = {"data_areas": ["x:sales"], "data_areas_unasked": True}
        assert write(both) == both
        assert write({"a": 2}) == {"a": 2, **both}
        assert write({"data_areas": ["x:accounting", "x:sales"]}) == {
            "data_areas": ["x:accounting", "x:sales"],
            "data_areas_unasked": True,
        }
        assert write({"data_areas": "broken"})["data_areas"] == ["x:accounting", "x:sales"]
        # Who read them likewise: without it a release of one agent would open
        # what another one read.
        write({"data_areas": ["x:hr"], "data_areas_read_by": ["b x:hr"]})
        assert write({"a": 3})["data_areas_read_by"] == ["b x:hr"]
        # Noted again by another agent's read: from then on both have.
        assert write({"data_areas_read_by": ["a x:hr"]})["data_areas_read_by"] == [
            "a x:hr",
            "b x:hr",
        ]


NORA, BOB, NOBODY = (str(uuid.UUID(int=n)) for n in (1, 2, 0))


@pytest.mark.parametrize(
    ("before", "write", "readers"),
    [
        # Held, and nobody known read it: that stays said, beside the new one.
        (
            {"data_areas": ["x y:sales"]},
            {"data_areas": ["x y:sales"], "data_areas_read_by": [f"{NORA} x y:sales"]},
            [f"{NOBODY} x y:sales", f"{NORA} x y:sales"],
        ),
        (
            {"data_areas": ["x:a", "x:b"], "data_areas_read_by": [f"{NORA} x:a"]},
            {"data_areas_read_by": [f"{NORA} x:a", f"{NORA} x:b"]},
            [f"{NOBODY} x:b", f"{NORA} x:a", f"{NORA} x:b"],
        ),
        # New in the same write, beside one that was held.
        (
            {"data_areas": ["x:a"]},
            {"data_areas": ["x:a", "x:b"], "data_areas_read_by": [f"{NORA} x:b"]},
            [f"{NORA} x:b"],
        ),
        (
            {},
            {"data_areas": ["x:a"], "data_areas_read_by": [f"{NORA} x:a"]},
            [f"{NORA} x:a"],
        ),
        # Read again, by the same agent and by another one.
        (
            {"data_areas": ["x:a"], "data_areas_read_by": [f"{NORA} x:a"]},
            {"data_areas_read_by": [f"{NORA} x:a", f"{BOB} x:a"]},
            [f"{NORA} x:a", f"{BOB} x:a"],
        ),
        # A reader of what the run does not hold: it would wait for the entry.
        ({}, {"data_areas_read_by": [f"{NORA} x:a"]}, None),
        (
            {"data_areas": ["x:a"], "data_areas_read_by": [f"{NORA} x:a"]},
            {"data_areas_read_by": [f"{NORA} x:b"]},
            [f"{NORA} x:a"],
        ),
    ],
)
def test_0186_takes_a_reader_only_with_an_entry(
    pg_url: str, before: dict[str, Any], write: dict[str, Any], readers: list[str] | None
) -> None:
    """A reader opens an entry to whoever that agent is released to."""
    command.upgrade(_cfg(), "head")
    with psycopg.connect(_dsn(pg_url), autocommit=True) as conn:
        run = uuid.uuid4()
        conn.execute(
            "INSERT INTO agent_run (id, tenant_id, agent_id, state, cursor, messages, context, "
            "source, created_at, updated_at) "
            "VALUES (%s, %s, %s, 'running', '{}', '[]', %s, 'manual', now(), now())",
            (run, uuid.uuid4(), uuid.uuid4(), json.dumps(before)),
        )
        conn.execute("UPDATE agent_run SET context = %s WHERE id = %s", (json.dumps(write), run))
        stored = _one(conn, "SELECT context FROM agent_run WHERE id = %s", run)
    assert stored.get("data_areas_read_by") == readers


def test_0186_tables_are_held_to_their_organisation(pg_url: str) -> None:
    command.upgrade(_cfg(), "head")
    with psycopg.connect(_dsn(pg_url)) as conn:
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


def test_0186_rerun_extends_no_review(pg_url: str) -> None:
    dsn, cfg = _dsn(pg_url), _cfg()
    command.upgrade(cfg, "head")
    with psycopg.connect(dsn, autocommit=True) as conn:
        new = _agent(conn, assistant=False)
    command.stamp(cfg, "0185")
    command.upgrade(cfg, "head")
    with psycopg.connect(dsn) as conn:
        assert _one(conn, "SELECT data_rights_review_until FROM agent WHERE id = %s", new) is None


_INDEX = "ix_agent_run_data_areas"
_VALID = (
    "SELECT bool_and(i.indisvalid) FROM pg_index i "
    f"JOIN pg_class c ON c.oid = i.indexrelid WHERE c.relname = '{_INDEX}'"
)


def _run(conn: psycopg.Connection, tenant: uuid.UUID, agent: uuid.UUID) -> uuid.UUID:
    run = uuid.uuid4()
    conn.execute(
        "INSERT INTO agent_run (id, tenant_id, agent_id, state, cursor, messages, context, "
        "source, created_at, updated_at) VALUES (%s, %s, %s, 'done', '{}', '[]', "
        """'{"data_areas": ["x:sales"], "output": "o"}', 'manual', now(), now())""",
        (run, tenant, agent),
    )
    return run


def test_0186_goes_up_down_and_up_on_a_filled_database(pg_url: str) -> None:
    """The second time over an index a build that broke off left behind, which
    `IF NOT EXISTS` alone would keep, never used."""
    dsn, cfg = _dsn(pg_url), _cfg()
    tenant, agent = uuid.uuid4(), uuid.uuid4()
    # 0189 puts another index in this one's place.
    command.downgrade(cfg, "0186")
    with psycopg.connect(dsn, autocommit=True) as conn:
        runs = [_run(conn, tenant, agent) for _ in range(2)]
        assert _one(conn, _VALID) is True
    command.downgrade(cfg, "0185")
    try:
        with psycopg.connect(dsn, autocommit=True) as conn:
            assert _one(conn, _VALID) is None
            assert _one(conn, "SELECT count(*) FROM agent_run WHERE id = ANY(%s)", runs) == 2
            with pytest.raises(psycopg.errors.UniqueViolation):
                conn.execute(
                    f"CREATE UNIQUE INDEX CONCURRENTLY {_INDEX} ON agent_run (tenant_id, agent_id)"
                )
            assert _one(conn, _VALID) is False
        command.upgrade(cfg, "0186")
        with psycopg.connect(dsn, autocommit=True) as conn:
            assert _one(conn, _VALID) is True
            built = _one(conn, "SELECT indexdef FROM pg_indexes WHERE indexname = %s", _INDEX)
            assert "UNIQUE" not in built and "data_areas" in built
            assert _one(conn, _KEEPERS) == 1
            assert _one(conn, "SELECT count(*) FROM agent_run WHERE id = ANY(%s)", runs) == 2
    finally:
        with psycopg.connect(dsn, autocommit=True) as conn:
            if _one(conn, _VALID) is False:
                conn.execute(f"DROP INDEX {_INDEX}")
        command.upgrade(cfg, "head")


def test_0186_lets_runs_be_written_while_it_builds_its_index(pg_url: str) -> None:
    """One long transaction that wrote a run: the build waits for it, and nobody
    else waits for the build."""
    dsn, cfg = _dsn(pg_url), _cfg()
    tenant, agent = uuid.uuid4(), uuid.uuid4()
    command.downgrade(cfg, "0185")
    failed: list[BaseException] = []

    def upgrade() -> None:
        try:
            command.upgrade(cfg, "0186")
        except BaseException as exc:
            failed.append(exc)

    building = threading.Thread(target=upgrade)
    touch = "UPDATE agent_run SET cursor = '{}' WHERE id = %s"
    try:
        with psycopg.connect(dsn, autocommit=True) as conn:
            first, second = (_run(conn, tenant, agent) for _ in range(2))
            with psycopg.connect(dsn) as long:
                long.execute(touch, (first,))
                building.start()
                waiting = (
                    "SELECT count(*) FROM pg_stat_activity "
                    "WHERE query LIKE 'CREATE INDEX%%agent_run%%' AND wait_event_type = 'Lock'"
                )
                deadline = time.monotonic() + 30
                while not _one(conn, waiting) and time.monotonic() < deadline:
                    time.sleep(0.05)
                assert _one(conn, waiting) == 1
                conn.execute("SET lock_timeout = '1s'")
                conn.execute(touch, (second,))
                long.commit()
            building.join(60)
            assert not failed and not building.is_alive()
            assert _one(conn, _VALID) is True
    finally:
        if building.ident is not None:
            building.join(60)
        command.upgrade(cfg, "head")


def test_0186_follows_0185_and_bounds_its_lock_wait() -> None:
    module = _module()
    assert (module.revision, module.down_revision) == ("0186", "0185")
    for fn in (module.upgrade, module.downgrade):
        assert "SET LOCAL lock_timeout" in inspect.getsource(fn)

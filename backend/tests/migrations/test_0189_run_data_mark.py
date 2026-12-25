"""0189: the mark of the runs there are, made while others write, and made
again; the index that takes another's place."""

from __future__ import annotations

import importlib.util
import inspect
import json
import threading
import time
import uuid
from collections.abc import Iterator
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any

import psycopg
import pytest
import sqlalchemy as sa
from alembic import command
from alembic.config import Config

_MARK = "SELECT data_mark FROM agent_run WHERE id = %s"
_COLUMN = (
    "SELECT count(*) FROM information_schema.columns "
    "WHERE table_name = 'agent_run' AND column_name = 'data_mark'"
)
_INDEXES = (
    "SELECT array_agg(indexname ORDER BY indexname) FROM pg_indexes WHERE indexname = ANY(%s)"
)
_NEW = ["ix_activity_event_tenant_ts", "ix_agent_run_data_mark"]
_OLD = ["ix_agent_run_data_areas"]
_NORA = "018f0000-0000-7000-8000-000000000001"

READ = {
    "data_areas": ["x:sales"],
    "data_areas_read_by": [f"{_NORA} x:sales"],
    "data_areas_unasked": True,
    "for_member": _NORA,
}


def _cfg() -> Config:
    return Config(str(Path(__file__).resolve().parents[2] / "alembic.ini"))


def _one(conn: psycopg.Connection, query: str, *params: object) -> Any:
    row = conn.execute(query, params).fetchone()
    assert row is not None
    return row[0]


def _run(conn: psycopg.Connection, context: dict[str, Any]) -> uuid.UUID:
    run = uuid.uuid4()
    conn.execute(
        "INSERT INTO agent_run (id, tenant_id, agent_id, state, cursor, messages, context, "
        "source, created_at, updated_at) "
        "VALUES (%s, %s, %s, 'done', '{}', '[]', %s, 'manual', now(), now())",
        (run, uuid.uuid4(), uuid.uuid4(), json.dumps(context)),
    )
    return run


def test_0189_goes_down_and_up_on_a_filled_database(pg_url: str) -> None:
    dsn, cfg = pg_url.replace("+psycopg", ""), _cfg()
    command.upgrade(cfg, "head")
    command.downgrade(cfg, "0188")
    try:
        with psycopg.connect(dsn, autocommit=True) as conn:
            assert _one(conn, _COLUMN) == 0
            assert _one(conn, _INDEXES, _NEW + _OLD) == _OLD
            # More than one batch of them.
            read = [_run(conn, {**READ, "output": "o", "n": n}) for n in range(1100)]
            nothing = _run(conn, {"output": "o", "for_member": _NORA})
            before = _one(conn, "SELECT context FROM agent_run WHERE id = %s", read[0])
            # A build that broke off leaves an index nobody uses.
            conn.execute("CREATE TABLE twice AS SELECT 1 AS a FROM generate_series(1, 2)")
            with pytest.raises(psycopg.errors.UniqueViolation):
                conn.execute(f"CREATE UNIQUE INDEX CONCURRENTLY {_NEW[1]} ON twice (a)")
        command.upgrade(cfg, "0189")
        with psycopg.connect(dsn, autocommit=True) as conn:
            assert _one(conn, _INDEXES, _NEW + _OLD) == _NEW
            valid = "SELECT indisvalid FROM pg_index WHERE indexrelid = %s::regclass"
            table = "SELECT tablename FROM pg_indexes WHERE indexname = %s"
            for index in _NEW:
                assert _one(conn, valid, index) is True
            assert _one(conn, table, _NEW[1]) == "agent_run"
            alike = "SELECT count(*) FROM agent_run WHERE id = ANY(%s) AND data_mark = %s"
            assert _one(conn, alike, read, json.dumps(READ)) == len(read)
            assert _one(conn, _MARK, nothing) == {}
            assert _one(conn, "SELECT count(*) FROM agent_run WHERE data_mark IS NULL") == 0
            assert _one(conn, "SELECT context FROM agent_run WHERE id = %s", read[0]) == before
        # And again, as after an upgrade that broke off.
        command.stamp(cfg, "0188")
        command.upgrade(cfg, "0189")
    finally:
        with psycopg.connect(dsn, autocommit=True) as conn:
            conn.execute("DROP TABLE IF EXISTS twice")
        command.upgrade(cfg, "head")


def _module() -> ModuleType:
    path = Path(__file__).resolve().parents[2] / "migrations/versions/0189_run_data_mark.py"
    spec = importlib.util.spec_from_file_location("m0189", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def unmarked(
    pg_url: str, monkeypatch: pytest.MonkeyPatch
) -> Iterator[tuple[ModuleType, str, list[uuid.UUID]]]:
    """Two runs without their mark, as 0189 finds them, and its step that
    fills them, on a connection of its own."""
    dsn = pg_url.replace("+psycopg", "")
    command.upgrade(_cfg(), "head")
    trigger = "ALTER TABLE agent_run {} TRIGGER trg_agent_run_write_data_mark"
    with psycopg.connect(dsn, autocommit=True) as conn:
        conn.execute(trigger.format("DISABLE"))
        runs = [_run(conn, READ) for _ in range(2)]
        conn.execute(trigger.format("ENABLE"))
        assert [_one(conn, _MARK, run) for run in runs] == [None, None]
    module = _module()
    engine = sa.create_engine(pg_url, isolation_level="AUTOCOMMIT")
    with engine.connect() as bind:
        monkeypatch.setattr(module, "op", SimpleNamespace(get_bind=lambda: bind))
        yield module, dsn, runs
    engine.dispose()


def test_0189_waits_for_a_run_somebody_holds_and_holds_nobody(
    unmarked: tuple[ModuleType, str, list[uuid.UUID]],
) -> None:
    module, dsn, (held, other) = unmarked
    failed: list[BaseException] = []

    def fill() -> None:
        try:
            module._mark_runs()
        except BaseException as exc:
            failed.append(exc)

    filling = threading.Thread(target=fill)
    touch = "UPDATE agent_run SET cursor = '{}' WHERE id = %s"
    with psycopg.connect(dsn, autocommit=True) as conn:
        with psycopg.connect(dsn) as long:
            long.execute(touch, (held,))
            filling.start()
            deadline = time.monotonic() + 30
            while _one(conn, _MARK, other) is None and time.monotonic() < deadline:
                time.sleep(0.05)
            assert _one(conn, _MARK, other) == READ
            assert _one(conn, _MARK, held) is None and filling.is_alive()
            conn.execute("SET lock_timeout = '1s'")
            conn.execute(touch, (other,))
            # What code of before writes meanwhile has its mark at once.
            assert _one(conn, _MARK, _run(conn, READ)) == READ
            assert _one(conn, _MARK, _run(conn, {"output": "o"})) == {}
            long.commit()
        filling.join(60)
        assert not failed and not filling.is_alive()
        assert _one(conn, _MARK, held) == READ


def test_0189_leaves_a_run_that_stays_held_unmarked(
    unmarked: tuple[ModuleType, str, list[uuid.UUID]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Without a mark it goes by its context, and its next write makes one."""
    module, dsn, (held, other) = unmarked
    monkeypatch.setattr(module, "_PATIENCE", 0.0)
    with psycopg.connect(dsn) as long:
        long.execute("SELECT 1 FROM agent_run WHERE id = %s FOR UPDATE", (held,))
        module._mark_runs()
    with psycopg.connect(dsn, autocommit=True) as conn:
        assert _one(conn, _MARK, held) is None
        assert _one(conn, _MARK, other) == READ
        conn.execute(
            "UPDATE agent_run SET context = context || '{\"a\": 1}' WHERE id = %s", (held,)
        )
        assert _one(conn, _MARK, held) == READ


def test_0189_bounds_its_lock_wait() -> None:
    module = _module()
    assert (module.revision, module.down_revision) == ("0189", "0188")
    for fn in (module.upgrade, module.downgrade):
        assert "SET LOCAL lock_timeout" in inspect.getsource(fn)

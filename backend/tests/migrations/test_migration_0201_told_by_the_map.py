"""Migration 0201: what agents kept of colleagues' words before runs were marked for them."""

from __future__ import annotations

import importlib.util
import json
import logging
import uuid
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
import sqlalchemy as sa
from alembic import command
from alembic.config import Config
from alembic.operations import Operations
from alembic.runtime.migration import MigrationContext

from oc8.data_rights.touched import COLLEAGUES
from oc8.world.given import GIVEN_KEY

_ROOT = Path(__file__).resolve().parents[2]
_AREA = "odoo_mcp/primary:contacts"
_READ = f"{uuid.UUID(int=7)} {_AREA}"
_MARKS = {"agent_run": "data_mark", "memory_record": "metadata", "file_attachment": "data_rights"}

_RUN: dict[str, Any] = {"state": "done", "cursor": {}, "messages": "[]"}


def _module() -> Any:
    path = _ROOT / "migrations" / "versions" / "0201_world_watch.py"
    spec = importlib.util.spec_from_file_location("oc8_migration_0201", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class Kept:
    """Runs of one organisation and what they kept."""

    def __init__(self, conn: sa.Connection) -> None:
        self.conn, self.tenant = conn, uuid.uuid4()

    def _add(self, table: str, **values: Any) -> uuid.UUID:
        id_ = uuid.uuid4()
        values = {"id": id_, "tenant_id": self.tenant, **values}
        given = {k: json.dumps(v) if isinstance(v, dict) else v for k, v in values.items()}
        names = ", ".join(f":{k}" for k in given)
        # Whose rows these are is not the question here.
        self.conn.execute(sa.text("SET session_replication_role = replica"))
        self.conn.execute(
            sa.text(f"INSERT INTO {table} ({', '.join(given)}) VALUES ({names})"), given
        )
        self.conn.execute(sa.text("SET session_replication_role = origin"))
        return id_

    def run(self, *, source: str = "chat", read: str | None = None, **context: Any) -> uuid.UUID:
        """`read`: what the audit has of it."""
        mark = context if "data_areas" in context else {}
        values = {"source": source, "context": context, "data_mark": mark}
        id_ = self._add("agent_run", agent_id=uuid.uuid4(), **_RUN, **values)
        if read is not None:
            self._add(
                "audit_event",
                actor_type="agent",
                category="tool_action",
                action=read,
                resource={"run_id": str(id_)},
                prev_hash=b"",
                hash=b"",
            )
        return id_

    def memory(self, run: uuid.UUID | None, **metadata: Any) -> uuid.UUID:
        values = {"content": "a", "status": "approved", "metadata": metadata, "source_run_id": run}
        return self._add("memory_record", store_id=uuid.uuid4(), written_by=uuid.uuid4(), **values)

    def file(self, run: uuid.UUID, mark: Any = None, owner: str = "agent_run") -> uuid.UUID:
        values = {"bucket_key": str(uuid.uuid4()), "filename": "a", "content_type": "a"}
        of = {
            "owner_type": owner,
            "owner_id": run,
            "size_bytes": 1,
            "is_image": False,
            "data_rights": mark,
        }
        return self._add("file_attachment", **of, **values)

    def says(self, table: str, id_: uuid.UUID) -> Any:
        column = "context" if table == "agent_run" else _MARKS[table]
        query = f"SELECT {column} FROM {table} WHERE id = :id"
        return self.conn.execute(sa.text(query), {"id": id_}).scalar_one()

    def marked(self) -> set[uuid.UUID]:
        """Everything of the organisation that says it is of colleagues."""
        found: set[uuid.UUID] = set()
        values = {"t": self.tenant, "mark": json.dumps({"data_areas": [COLLEAGUES]})}
        for table, column in _MARKS.items():
            query = f"SELECT id FROM {table} WHERE tenant_id = :t AND {column} @> :mark"
            found |= set(self.conn.execute(sa.text(query), values).scalars())
        return found

    def versions(self) -> list[Any]:
        """Another one after any write."""
        return [
            self.conn.execute(
                sa.text(f"SELECT id, xmin FROM {table} WHERE tenant_id = :t ORDER BY id"),
                {"t": self.tenant},
            ).all()
            for table in _MARKS
        ]


@pytest.fixture
def kept(pg_url: str) -> Iterator[Kept]:
    """Its rows are there for every connection, until the test is over."""
    engine = sa.create_engine(pg_url, isolation_level="AUTOCOMMIT")
    with engine.connect() as conn:
        one = Kept(conn)
        yield one
        conn.execute(sa.text("SET session_replication_role = replica"))
        for table in (*_MARKS, "audit_event"):
            conn.execute(sa.text(f"DELETE FROM {table} WHERE tenant_id = :t"), {"t": one.tenant})
    engine.dispose()


def _mark(one: Kept, **patched: Any) -> None:
    module = _module()
    for name, value in patched.items():
        setattr(module, name, value)
    with Operations.context(MigrationContext.configure(one.conn)):
        module._mark_told_by_the_map()


def test_what_runs_kept_that_the_map_told_something_is_marked(kept: Kept) -> None:
    held = {"data_areas": [_AREA], "data_areas_read_by": [_READ], "data_areas_unasked": True}
    looked = kept.run(read="world.read")
    also = kept.run(read="world.read", task="x", **held)
    given = kept.run(source="manual", **{GIVEN_KEY: "given"})
    first, second = kept.memory(looked), kept.memory(also, member_id="b", **held)
    # A memory put in other words is another record, of the run that did it.
    better = kept.memory(kept.run(), previous_record_id=str(first))
    best = kept.memory(None, previous_record_id=str(better))
    bare, file = kept.file(given), kept.file(also, held)

    # What never read the map, or was told nothing by it.
    for run in (
        kept.run(),
        kept.run(read="tool.call:search_records", **held),
        kept.run(source="manual", **{GIVEN_KEY: "nothing"}),
        kept.run(source="manual", **{GIVEN_KEY: "not_read"}),
    ):
        kept.memory(run)
        kept.file(run)
    kept.memory(None)
    kept.file(looked, owner="chat_message")

    _mark(kept)
    assert kept.marked() == {looked, also, given, first, second, better, best, bare, file}
    # Beside what was there, as a run writes it.
    now = {**held, "data_areas": sorted([_AREA, COLLEAGUES])}
    assert kept.says("agent_run", also) == {"task": "x", **now}
    assert kept.says("memory_record", second) == {"member_id": "b", **now}
    assert kept.says("file_attachment", file) == now
    assert kept.says("file_attachment", bare) == {"data_areas": [COLLEAGUES]}

    before = kept.versions()
    _mark(kept)
    assert kept.versions() == before


def test_a_run_somebody_holds_is_left_and_what_it_kept_is_not(
    kept: Kept, pg_url: str, caplog: pytest.LogCaptureFixture
) -> None:
    held, free = kept.run(read="world.read"), kept.run(read="world.read")
    note = kept.memory(held)
    engine = sa.create_engine(pg_url)
    with engine.connect() as other:
        other.execute(sa.text("SELECT 1 FROM agent_run WHERE id = :id FOR UPDATE"), {"id": held})
        with caplog.at_level(logging.WARNING, logger="alembic.runtime.migration"):
            _mark(kept, _PATIENCE=0.0)
        other.rollback()
    engine.dispose()
    assert kept.marked() == {free, note}
    assert "0201: 1 " in caplog.text
    _mark(kept)
    assert kept.marked() == {held, free, note}


def test_the_upgrade_does_it_and_the_way_down_leaves_it(kept: Kept) -> None:
    run = kept.run(read="world.read")
    note, file = kept.memory(run), kept.file(run)
    cfg = Config(str(_ROOT / "alembic.ini"))
    for before in (set(), {run, note, file}):
        command.downgrade(cfg, "0200")
        try:
            assert kept.marked() == before
        finally:
            command.upgrade(cfg, "head")
        assert kept.marked() == {run, note, file}

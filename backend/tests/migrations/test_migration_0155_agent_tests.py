"""Migration 0155 on a database that ran an earlier draft of it: the case
table then lacks `input_by` and `expectation_by`, and one draft had
`content_by`. Upgrading fills both without ever crediting a writer it cannot
know (fails closed), requires them and drops `content_by`; downgrading
removes the tables. Runs inside a transaction and rolls back."""

from __future__ import annotations

import importlib.util
import uuid
from pathlib import Path
from typing import Any

import sqlalchemy as sa
from alembic.operations import Operations
from alembic.runtime.migration import MigrationContext

_PATH = Path(__file__).resolve().parents[2] / "migrations" / "versions" / "0155_agent_tests.py"


def _module() -> Any:
    spec = importlib.util.spec_from_file_location("oc8_migration_0155", _PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _columns(conn: sa.Connection) -> dict[str, str]:
    rows = conn.execute(
        sa.text(
            "SELECT column_name, is_nullable FROM information_schema.columns "
            "WHERE table_name = 'agent_test_case'"
        )
    )
    return {name: nullable for name, nullable in rows}


_NOBODY = uuid.UUID(int=0)


def _insert(conn: sa.Connection, created_by: uuid.UUID | None, **extra: Any) -> uuid.UUID:
    case_id = uuid.uuid4()
    columns = ", ".join(["id", "tenant_id", "agent_id", "title", "input", "expectation"])
    names = ["created_by", *extra]
    conn.execute(
        sa.text(
            f"INSERT INTO agent_test_case ({columns}, {', '.join(names)}) "
            f"VALUES (:id, :t, :a, 't', 'q', 'e', {', '.join(':' + n for n in names)})"
        ),
        {"id": case_id, "t": uuid.uuid4(), "a": uuid.uuid4(), "created_by": created_by, **extra},
    )
    return case_id


def _writers(conn: sa.Connection) -> dict[uuid.UUID, tuple[uuid.UUID, uuid.UUID]]:
    rows = conn.execute(sa.text("SELECT id, input_by, expectation_by FROM agent_test_case"))
    return {row.id: (row.input_by, row.expectation_by) for row in rows}


def _as_earlier_draft(conn: sa.Connection, *, content_by: bool) -> None:
    conn.execute(sa.text("DELETE FROM agent_test_case"))
    conn.execute(sa.text("ALTER TABLE agent_test_case DROP COLUMN input_by"))
    conn.execute(sa.text("ALTER TABLE agent_test_case DROP COLUMN expectation_by"))
    if content_by:
        conn.execute(sa.text("ALTER TABLE agent_test_case ADD COLUMN content_by uuid"))


def test_content_by_keeps_the_creator_only_where_it_was_the_creator(pg_url: str) -> None:
    """`content_by` could not say whether the input or the expectation was
    someone else's: a row where it is not the creator gets nobody (fails
    closed), as does a row without a creator."""
    engine = sa.create_engine(pg_url)
    module = _module()
    creator = uuid.uuid4()
    with engine.connect() as conn:
        _as_earlier_draft(conn, content_by=True)
        own = _insert(conn, creator, content_by=creator)
        edited = _insert(conn, creator, content_by=uuid.uuid4())
        anonymous = _insert(conn, None, content_by=None)
        with Operations.context(MigrationContext.configure(conn)):
            module.upgrade()
            columns = _columns(conn)
            writers = _writers(conn)
            module.downgrade()
            downgraded = _columns(conn)
        conn.rollback()
    engine.dispose()
    assert columns["input_by"] == columns["expectation_by"] == "NO"
    assert "content_by" not in columns
    assert writers == {
        own: (creator, creator),
        edited: (_NOBODY, _NOBODY),
        anonymous: (_NOBODY, _NOBODY),
    }
    assert downgraded == {}


def test_without_content_by_the_creator_wrote_both(pg_url: str) -> None:
    engine = sa.create_engine(pg_url)
    module = _module()
    creator = uuid.uuid4()
    with engine.connect() as conn:
        _as_earlier_draft(conn, content_by=False)
        case = _insert(conn, creator)
        with Operations.context(MigrationContext.configure(conn)):
            module.upgrade()
            writers = _writers(conn)
        conn.rollback()
    engine.dispose()
    assert writers == {case: (creator, creator)}

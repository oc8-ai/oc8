"""Migration 0205: a note has a kind, a title and an end, a proposal says which run it is
of, and knowledge with a label of its own is found by an index."""

from __future__ import annotations

import uuid
from pathlib import Path

import psycopg
import pytest
from alembic import command
from alembic.config import Config

_INI = Path(__file__).resolve().parents[2] / "alembic.ini"
_COLUMNS = (
    "SELECT column_name, is_nullable, column_default FROM information_schema.columns "
    "WHERE table_name = 'memory_record' AND column_name IN ('kind', 'title', 'expires_at') "
    "ORDER BY 1"
)
_RUN = (
    "SELECT is_nullable FROM information_schema.columns "
    "WHERE table_name = 'copilot_proposal' AND column_name = 'run_id'"
)
_INDEX = "ix_kb_chunk_tenant_labelled"
_VALID = (
    "SELECT i.indisvalid FROM pg_index i JOIN pg_class c ON c.oid = i.indexrelid "
    "WHERE c.relname = %s"
)
_NOTE = (
    "INSERT INTO memory_record (id, tenant_id, store_id, content, written_by, metadata, status) "
    "VALUES (%s, %s, %s, 'Likes tea', %s, %s::jsonb, 'approved')"
)


def test_a_note_from_before_is_looked_up_and_only_a_members_is_always_present(
    pg_url: str,
) -> None:
    cfg = Config(str(_INI))
    tenant, personal, shared = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    command.upgrade(cfg, "head")
    try:
        command.downgrade(cfg, "0204")
        with psycopg.connect(pg_url.replace("+psycopg", ""), autocommit=True) as conn:
            assert conn.execute(_COLUMNS).fetchall() == []
            assert conn.execute(_RUN).fetchall() == []
            assert conn.execute(_VALID, (_INDEX,)).fetchall() == []
            of = (tenant, uuid.uuid4(), uuid.uuid4())
            conn.execute(_NOTE, (personal, *of, '{"member_id": "x"}'))
            command.upgrade(cfg, "0205")
            assert conn.execute(_COLUMNS).fetchall() == [
                ("expires_at", "YES", None),
                ("kind", "NO", "'lookup'::text"),
                ("title", "YES", None),
            ]
            assert conn.execute(_RUN).fetchall() == [("YES",)]
            assert conn.execute(_VALID, (_INDEX,)).fetchall() == [(True,)]
            # As the version before writes one: it names no kind.
            conn.execute(_NOTE, (shared, *of, "{}"))
            kinds = "SELECT kind FROM memory_record WHERE id = ANY(%s)"
            assert conn.execute(kinds, ([personal, shared],)).fetchall() == [("lookup",)] * 2
            always = "UPDATE memory_record SET kind = %s WHERE id = %s"
            conn.execute(always, ("always", personal))
            for kind, note in (("always", shared), ("sometimes", personal)):
                with pytest.raises(psycopg.errors.CheckViolation):
                    conn.execute(always, (kind, note))
            command.downgrade(cfg, "0204")
            assert conn.execute(_COLUMNS).fetchall() == []
            conn.execute("DELETE FROM memory_record WHERE tenant_id = %s", (tenant,))
    finally:
        command.upgrade(cfg, "head")


def test_labelled_knowledge_is_looked_up_by_the_index(pg_url: str) -> None:
    """As the application asks: under its role and the row policy, with nothing to find."""
    from sqlalchemy import select
    from sqlalchemy.dialects import postgresql

    from oc8.knowledge.chunks import passage_labelled

    tenant = uuid.uuid4()
    asked = select(passage_labelled("restricted")).compile(
        dialect=postgresql.dialect(),  # type: ignore[no-untyped-call]
        compile_kwargs={"render_postcompile": True},
    )
    # A plan made for any label could not use an index of two of them.
    assert not asked.params
    with psycopg.connect(pg_url.replace("+psycopg", "")) as conn:
        conn.execute(
            "INSERT INTO kb_chunk "
            "(id, tenant_id, kb_id, content, source_uri, metadata, classification) "
            "SELECT gen_random_uuid(), %s, %s, 'x', 'u' || i, '{}', 'internal' "
            "FROM generate_series(1, 20000) i",
            (tenant, uuid.uuid4()),
        )
        conn.execute("ANALYZE kb_chunk")
        conn.execute("SELECT set_config('app.tenant_id', %s, true)", (str(tenant),))
        conn.execute("SET LOCAL ROLE oc8_app")
        plan = "\n".join(row[0] for row in conn.execute(f"EXPLAIN {asked}").fetchall())
        conn.rollback()
    assert _INDEX in plan, plan

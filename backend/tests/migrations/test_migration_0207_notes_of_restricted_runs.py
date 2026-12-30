"""Migration 0207: what runs with restricted content noted before is marked, by the run it names
or else by its task, and nothing else is."""

from __future__ import annotations

import uuid
from pathlib import Path
from typing import Any

import psycopg
from alembic import command
from alembic.config import Config

_INI = Path(__file__).resolve().parents[2] / "alembic.ini"
_RUN = (
    "INSERT INTO agent_run (id, tenant_id, agent_id, task_id, source, state, context, cursor, "
    "messages) VALUES (%s, %s, %s, %s, 'chat', 'done', %s::jsonb, '{}', '[]')"
)
_NOTE = (
    "INSERT INTO memory_record (id, tenant_id, store_id, content, embedding, written_by, "
    "metadata, status, origin, source_run_id) "
    "VALUES (%s, %s, %s, 'Likes tea', %s::vector, %s, %s::jsonb, 'approved', %s, %s)"
)
_VECTOR = str([1.0] * 768)


def test_notes_of_restricted_runs_get_the_mark_and_no_others(pg_url: str) -> None:
    cfg = Config(str(_INI))
    tenant, stranger, agent = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    secret, plain, secret_task, plain_task, gone_task = (uuid.uuid4() for _ in range(5))
    notes: dict[str, uuid.UUID] = {}
    command.upgrade(cfg, "head")
    try:
        command.downgrade(cfg, "0206")
        with psycopg.connect(pg_url.replace("+psycopg", ""), autocommit=True) as conn:
            marked = '{"contains_restricted": true}'
            for run, task, context in (
                (secret, secret_task, marked),
                # The task went on in a run without anything restricted.
                (uuid.uuid4(), secret_task, "{}"),
                (plain, plain_task, '{"contains_restricted": false}'),
            ):
                conn.execute(_RUN, (run, tenant, agent, task, context))
            stores = {}
            for tier in ("agent", "department", "company"):
                stores[tier] = uuid.uuid4()
                conn.execute(
                    "INSERT INTO memory_store (id, tenant_id, tier, owner_id) "
                    "VALUES (%s, %s, %s, %s)",
                    (stores[tier], tenant, tier, uuid.uuid4()),
                )

            def note(
                name: str,
                metadata: str = "{}",
                *,
                run: uuid.UUID | None = None,
                tier: str = "agent",
                origin: str = "agent",
                of: uuid.UUID = tenant,
            ) -> None:
                notes[name] = uuid.uuid4()
                conn.execute(
                    _NOTE,
                    (notes[name], of, stores[tier], _VECTOR, agent, metadata, origin, run),
                )

            def of_task(task: object) -> str:
                return f'{{"task_id": "{task}", "kept": 1}}'

            def replaces(name: str) -> str:
                return f'{{"previous_record_id": "{notes[name]}"}}'

            def stored() -> dict[str, Any]:
                rows = conn.execute(
                    "SELECT id, metadata, embedding IS NOT NULL FROM memory_record "
                    "WHERE id = ANY(%s)",
                    (list(notes.values()),),
                ).fetchall()
                assert all(row[2] for row in rows)
                by_id = {row[0]: row[1] for row in rows}
                return {name: by_id[id_] for name, id_ in notes.items()}

            note("by run", of_task(plain_task), run=secret)
            note("lesson", run=secret, origin="learned")
            note("by task", of_task(secret_task))
            note("department by task", of_task(secret_task), tier="department")
            note("company by run", run=secret, tier="company")
            note("odd metadata", "[1]", run=secret)
            for n in range(120):  # More than a batch.
                note(f"many {n}", of_task(secret_task))
            # What replaced one of them may have its words, however often it was replaced.
            note("by an ordinary run", replaces("by run"), run=plain)
            note("reworded lesson", replaces("lesson"), run=plain, origin="learned")
            note("by the person", replaces("by task"), origin="manual")
            note("replaced twice", replaces("by the person"), origin="manual")
            note("in a circle", run=secret)
            note("back to it", replaces("in a circle"))
            conn.execute(
                "UPDATE memory_record SET metadata = %s::jsonb WHERE id = %s",
                (replaces("back to it"), notes["in a circle"]),
            )
            conn.execute(
                _NOTE,
                (
                    known := uuid.uuid4(),
                    tenant,
                    stores["agent"],
                    _VECTOR,
                    agent,
                    '{"local_only": true}',
                    "agent",
                    None,
                ),
            )
            note("replaced one marked before", f'{{"previous_record_id": "{known}"}}')
            expected = set(notes)
            note("marked before", '{"local_only": true}', run=secret)
            # Its own run says what it holds, whatever another of the task does.
            note("harmless run of the task", of_task(secret_task), run=plain)
            note("harmless task", of_task(plain_task))
            note("run gone", of_task(secret_task), run=uuid.uuid4())
            note("task without a run", of_task(gone_task))
            note("odd task", of_task("no id"))
            note("by hand", origin="manual")
            note("another organisation", of_task(secret_task), of=stranger)
            note("another organisation's successor", replaces("by run"), of=stranger)
            note("replaced a harmless one", replaces("harmless task"))
            note("odd predecessor", '{"previous_record_id": "no id"}')
            before = stored()

            for _ in range(2):  # Again after going back, as the marks stay.
                command.upgrade(cfg, "0207")
                after = stored()
                assert {name for name in notes if after[name] != before[name]} == expected
                for name in expected - {"odd metadata"}:
                    assert after[name] == {**before[name], "local_only": True}
                assert after["odd metadata"] == {"was": [1], "local_only": True}
                command.downgrade(cfg, "0206")
                assert stored() == after
            for table in ("memory_record", "memory_store", "agent_run"):
                conn.execute(
                    f"DELETE FROM {table} WHERE tenant_id = ANY(%s)", ([tenant, stranger],)
                )
    finally:
        command.upgrade(cfg, "head")

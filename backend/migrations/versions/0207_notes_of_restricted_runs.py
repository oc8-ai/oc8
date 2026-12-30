"""The notes that runs with restricted content saved before such notes were marked.

A note of such a run has `local_only` in its metadata from now on: it is recalled only into
a run on a local model, and embedded only by one (`oc8.memory.router`). The notes there are
get the same mark, in whichever store they are, the lessons among them too:

- one that names its run (`source_run_id`), if that run holds restricted content;
- one that names none, as those agents noted before 0.83.0, if any run of its task does. The
  task may have had several runs, so this may mark one too many: that is not recalled where it
  could have been, while one too few would be told to a cloud model.

- one that replaced a marked note (`previous_record_id`), and what replaced that: it may have
  its words, and is the one in use.

What nobody can tell stays as it is: a note whose run or task has no run left, and one that
took the place of several at once, which does not say of which. Nothing else changes:
a vector that was made stays.

A few notes at a time, each batch in a transaction of its own, as in 0201. Notes that somebody
holds are tried again for a while; if any are left, the migration fails when all others are
done, and can be run again.

A downgrade leaves the marks: nobody could tell them from those that were there, and the
version before goes by them too.

Revision ID: 0207
Revises: 0206
"""

from __future__ import annotations

import time
import uuid
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0207"
down_revision: str | None = "0206"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_BATCH = 100
#: How long notes that somebody holds are waited for, in seconds.
_PATIENCE = 60.0

_UNMARKED = "n.metadata->>'local_only' IS DISTINCT FROM 'true'"
_RESTRICTED = "r.context->>'contains_restricted' = 'true'"
#: A task's id in the metadata may be anything, and a cast of anything else would fail.
_NOTES = sa.text(f"""
    SELECT n.id FROM memory_record n
    JOIN agent_run r ON r.id = n.source_run_id AND r.tenant_id = n.tenant_id
    WHERE {_UNMARKED} AND {_RESTRICTED}
    UNION
    SELECT n.id FROM memory_record n
    JOIN agent_run r ON r.tenant_id = n.tenant_id AND r.task_id = CASE
        WHEN n.metadata->>'task_id' ~* '^[0-9a-f]{{8}}(-[0-9a-f]{{4}}){{3}}-[0-9a-f]{{12}}$'
        THEN CAST(n.metadata->>'task_id' AS uuid) END
    WHERE n.source_run_id IS NULL AND {_UNMARKED} AND {_RESTRICTED}
""")
#: Marked before or by this migration. Only unmarked ones are found, so a circle ends too.
_SUCCESSORS = sa.text(f"""
    SELECT n.id FROM memory_record n
    JOIN memory_record p ON p.tenant_id = n.tenant_id
        AND p.id::text = lower(n.metadata->>'previous_record_id')
    WHERE {_UNMARKED} AND p.metadata->>'local_only' = 'true'
""")
#: Metadata of another shape is kept beside the mark, as in 0201.
_MARK = sa.text(f"""
    UPDATE memory_record SET metadata = CASE jsonb_typeof(metadata)
        WHEN 'object' THEN metadata ELSE jsonb_build_object('was', metadata)
        END || '{{"local_only": true}}'
    WHERE id IN (
        SELECT n.id FROM memory_record n WHERE n.id = ANY(:ids) AND {_UNMARKED}
        FOR UPDATE SKIP LOCKED)
""")
_LEFT = sa.text(f"SELECT n.id FROM memory_record n WHERE n.id = ANY(:ids) AND {_UNMARKED}")


def _mark_notes() -> None:
    bind = op.get_bind()
    _mark(list(bind.execute(_NOTES).scalars()))
    while successors := list(bind.execute(_SUCCESSORS).scalars()):
        _mark(successors)


def _mark(ids: list[uuid.UUID]) -> None:
    bind = op.get_bind()
    until = time.monotonic() + _PATIENCE
    while ids:
        for start in range(0, len(ids), _BATCH):
            bind.execute(_MARK, {"ids": ids[start : start + _BATCH]})
        ids = list(bind.execute(_LEFT, {"ids": ids}).scalars())
        if ids and time.monotonic() > until:
            raise RuntimeError(
                f"0207: {len(ids)} notes are held by work that goes on, first {ids[0]}. "
                "Wait for it or stop it, and run the migration again."
            )
        if ids:
            time.sleep(1)


def upgrade() -> None:
    # Ends the transaction: each batch is one of its own.
    with op.get_context().autocommit_block():
        op.execute("SET statement_timeout = 0")
        try:
            _mark_notes()
        finally:
            op.execute("RESET statement_timeout")


def downgrade() -> None:
    """Nothing: the marks stay."""

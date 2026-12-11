"""Tell learned lessons apart from other notes, and keep track of their use.

`memory_record` gains:

- `origin` -- 'agent' (noted with memory_write), 'learned' (a lesson an agent
  drew from a run's outcome) or 'manual' (written by a person). Every existing
  row was noted by an agent, so the default 'agent' is also the backfill.
- `source_run_id`, `reason` -- the run a lesson came from and why.
- `last_used_at`, `use_count` -- marked whenever the record is recalled.
- `archived_at` -- a retired record: kept and shown, never recalled.

Adding a column with a constant default is a catalogue-only change in
Postgres, so nothing is rewritten. No grant or policy changes: the table's
row-level security and the runtime role's grants cover the new columns.

Guarded like 0010: a database bootstrapped from 0001 (which creates tables
from the live models) already has these columns and the constraint.

Revision ID: 0171
Revises: 0170
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "0171"
down_revision: str | None = "0170"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLE = "memory_record"
_CONSTRAINT = "ck_memory_record_origin"


def upgrade() -> None:
    # Fail a blocked DDL fast instead of queueing every recall behind it.
    # Retry the deploy.
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute(
        f"ALTER TABLE {_TABLE} "
        "ADD COLUMN IF NOT EXISTS origin text NOT NULL DEFAULT 'agent', "
        "ADD COLUMN IF NOT EXISTS source_run_id uuid, "
        "ADD COLUMN IF NOT EXISTS reason text, "
        "ADD COLUMN IF NOT EXISTS last_used_at timestamptz, "
        "ADD COLUMN IF NOT EXISTS use_count integer NOT NULL DEFAULT 0, "
        "ADD COLUMN IF NOT EXISTS archived_at timestamptz"
    )
    op.execute(
        f"""
        DO $$
        BEGIN
            IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = '{_CONSTRAINT}') THEN
                ALTER TABLE {_TABLE}
                ADD CONSTRAINT {_CONSTRAINT}
                CHECK (origin IN ('agent','learned','manual'));
            END IF;
        END $$;
        """
    )


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute(f"ALTER TABLE {_TABLE} DROP CONSTRAINT IF EXISTS {_CONSTRAINT}")
    op.execute(
        f"ALTER TABLE {_TABLE} "
        "DROP COLUMN IF EXISTS archived_at, "
        "DROP COLUMN IF EXISTS use_count, "
        "DROP COLUMN IF EXISTS last_used_at, "
        "DROP COLUMN IF EXISTS reason, "
        "DROP COLUMN IF EXISTS source_run_id, "
        "DROP COLUMN IF EXISTS origin"
    )

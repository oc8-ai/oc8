"""Say what a metered model call was for: `token_usage_record.purpose`.

A call an agent's run makes needs no label -- it is the run's. A call oc8
makes about a run afterwards (an agent learning from an outcome: confirming
a correction, judging a run, reflecting on it) is booked on the same tenant,
agent and department budget, and is told apart by `purpose = 'learning'`.

Nullable, no default and no backfill, so adding it is a catalogue-only
change that rewrites nothing in a table with one row per model call. NULL
means an ordinary call: every row written before this revision and every
call without a purpose. No index, grant or policy changes: the table's
row-level security and its INSERT/SELECT-only grant to the runtime role
(migration 0001) cover the new column as they are.

Revision ID: 0170
Revises: 0169
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "0170"
down_revision: str | None = "0169"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLE = "token_usage_record"


def upgrade() -> None:
    # Fail a blocked DDL fast instead of queueing every later insert behind
    # it. Retry the deploy.
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute(f"ALTER TABLE {_TABLE} ADD COLUMN IF NOT EXISTS purpose text")


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute(f"ALTER TABLE {_TABLE} DROP COLUMN IF EXISTS purpose")

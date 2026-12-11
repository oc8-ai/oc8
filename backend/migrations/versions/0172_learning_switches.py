"""The agent's "learn from outcomes" switch, and an index for retiring lessons.

- `agent.learn_from_outcomes` -- whether the agent draws lessons from the
  outcomes of its runs. On by default (every existing agent learns, as the
  read in `oc8.learning.calls.learning_switched_on` already assumed). An
  operational setting like `test_gate`: never versioned. The tenant-wide
  switch stays a key of `organization.settings`, no column.
- `ix_memory_record_learned_unused` -- partial index on
  `memory_record (store_id, last_used_at)` for live learned lessons, which
  the nightly archive (`oc8.learning.archive`) scans for lessons unused for
  `LEARNED_ARCHIVE_DAYS`.

Adding a column with a constant default is a catalogue-only change in
Postgres. The index is small (learned, live lessons only). No grant or
policy changes: the tables' row-level security and grants cover the new
column. Guarded like 0171: a database bootstrapped from 0001 (which creates
tables from the live models) already has both.

Revision ID: 0172
Revises: 0171
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "0172"
down_revision: str | None = "0171"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_INDEX = "ix_memory_record_learned_unused"


def upgrade() -> None:
    # Fail a blocked DDL fast instead of queueing every run behind it.
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute(
        "ALTER TABLE agent ADD COLUMN IF NOT EXISTS learn_from_outcomes boolean "
        "NOT NULL DEFAULT true"
    )
    op.execute(
        f"CREATE INDEX IF NOT EXISTS {_INDEX} ON memory_record (store_id, last_used_at) "
        "WHERE origin = 'learned' AND archived_at IS NULL"
    )


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute(f"DROP INDEX IF EXISTS {_INDEX}")
    op.execute("ALTER TABLE agent DROP COLUMN IF EXISTS learn_from_outcomes")

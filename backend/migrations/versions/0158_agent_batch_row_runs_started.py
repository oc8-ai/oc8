"""agent_batch_row gains `runs_started`: how many runs the row was given, the
counter its runs' idempotency keys are built from.

`attempts` counts the runs a row used up (at most three); a row the budget
stopped goes back to the queue without using one, so `attempts` can fall
back while its next run still needs a key of its own -- else the stopped run
would be taken for the new one. Existing rows start with the runs they were
given so far, which is `attempts`.

Downgrading drops the column.

Revision ID: 0158
Revises: 0157
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "0158"
down_revision: str | None = "0157"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute(
        "ALTER TABLE agent_batch_row ADD COLUMN IF NOT EXISTS "
        "runs_started integer NOT NULL DEFAULT 0"
    )
    op.execute("UPDATE agent_batch_row SET runs_started = attempts WHERE runs_started < attempts")


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute("ALTER TABLE agent_batch_row DROP COLUMN IF EXISTS runs_started")

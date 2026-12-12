"""A forced stop: `run_cancellation.force`.

A plain stop ends a run at its next step boundary; a forced one has the
owning executor abort the call in flight, and closes a run nothing owns any
more at once (`oc8.runtime.cancellation`). The force sweep
(`oc8.runtime.reconcile.close_force_stopped_runs`) reads forced rows only,
through a partial index. `run_cancellation` is small (one row per stopped
run), so the index is built inside the transaction, under the same bounded
lock wait.

Revision ID: 0174
Revises: 0173
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "0174"
down_revision: str | None = "0173"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute(
        "ALTER TABLE run_cancellation ADD COLUMN IF NOT EXISTS force boolean NOT NULL DEFAULT false"
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_run_cancellation_forced "
        "ON run_cancellation (run_id) WHERE force"
    )


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute("DROP INDEX IF EXISTS ix_run_cancellation_forced")
    op.execute("ALTER TABLE run_cancellation DROP COLUMN IF EXISTS force")

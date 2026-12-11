"""A forced stop: `run_cancellation.force`.

A plain stop ends a run at its next step boundary; a forced one has the
owning executor abort the call in flight, and closes a run nothing owns any
more at once (`oc8.runtime.cancellation`).

Revision ID: 0173
Revises: 0172
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "0173"
down_revision: str | None = "0172"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute(
        "ALTER TABLE run_cancellation ADD COLUMN IF NOT EXISTS force boolean NOT NULL DEFAULT false"
    )


def downgrade() -> None:
    op.execute("ALTER TABLE run_cancellation DROP COLUMN IF EXISTS force")

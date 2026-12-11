"""Flow canvas layout: `flow.layout`.

Where the canvas draws each stage (`{stage_id: {x, y}}`). It belongs to the
flow, not to a version: moving a box never creates a version.

Revision ID: 0169
Revises: 0168
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "0169"
down_revision: str | None = "0168"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute("ALTER TABLE flow ADD COLUMN IF NOT EXISTS layout jsonb")


def downgrade() -> None:
    op.execute("ALTER TABLE flow DROP COLUMN IF EXISTS layout")

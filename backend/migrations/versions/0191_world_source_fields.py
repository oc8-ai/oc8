"""Remember which kinds of record a source is asked for without the fields its
version lacks (`oc8.models.world.WorldSource.without_optional`), so that not
every page is refused once first.

Revision ID: 0191
Revises: 0190
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "0191"
down_revision: str | None = "0190"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute(
        "ALTER TABLE world_source ADD COLUMN IF NOT EXISTS without_optional text[] "
        "NOT NULL DEFAULT '{}'"
    )


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute("ALTER TABLE world_source DROP COLUMN IF EXISTS without_optional")

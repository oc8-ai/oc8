"""What a source learnt of its login (`oc8.models.world.WorldSource`).

- `without_optional`: the kinds of record it is asked for without the fields its
  version lacks, and since when, so that not every page is refused once first.
- `stopped_from`: its state before it stopped, to go on from.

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
        "ALTER TABLE world_source ADD COLUMN IF NOT EXISTS without_optional jsonb "
        "NOT NULL DEFAULT '{}'"
    )
    op.execute(
        "ALTER TABLE world_source ADD COLUMN IF NOT EXISTS stopped_from text "
        "CONSTRAINT ck_world_source_stopped_from CHECK (stopped_from IN ('filling','live'))"
    )


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute("ALTER TABLE world_source DROP COLUMN IF EXISTS stopped_from")
    op.execute("ALTER TABLE world_source DROP COLUMN IF EXISTS without_optional")

"""What people said of a record is looked up from either side of the pair
(`oc8.models.world.WorldCorrection`, `oc8.world.joins`): with every page that is
stored, for each of its records. The unique constraint serves the first side only.

Revision ID: 0193
Revises: 0192
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "0193"
down_revision: str | None = "0192"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_world_correction_b ON world_correction "
        "(tenant_id, b_system_key, b_target, b_entity, b_record_id)"
    )


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute("DROP INDEX IF EXISTS ix_world_correction_b")

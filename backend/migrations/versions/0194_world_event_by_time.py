"""What happened lately to any record (`oc8.world.read.changes`) is read by time. The
index by record serves one record only.

Revision ID: 0194
Revises: 0193
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "0194"
down_revision: str | None = "0193"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_world_event_happened ON world_event "
        "(tenant_id, happened_at, id)"
    )


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute("DROP INDEX IF EXISTS ix_world_event_happened")

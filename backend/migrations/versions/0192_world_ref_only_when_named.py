"""What the nightly work on the map asks of its records (`oc8.models.world.WorldRef`).

- `only_when_named`: the record is there only while another one names it.
- `record_number`: its id as a number with an index, to compare a range of ids with
  what the system lists. A column, as row security lets no index on an expression
  like `length(record_id)` be used.

Revision ID: 0192
Revises: 0191
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "0192"
down_revision: str | None = "0191"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute(
        "ALTER TABLE world_ref ADD COLUMN IF NOT EXISTS only_when_named boolean "
        "NOT NULL DEFAULT false"
    )
    op.execute(
        "ALTER TABLE world_ref ADD COLUMN IF NOT EXISTS record_number bigint GENERATED ALWAYS "
        "AS (CASE WHEN record_id ~ '^[0-9]{1,18}$' THEN record_id::bigint END) STORED"
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_world_ref_number "
        "ON world_ref (source_id, entity, record_number)"
    )


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute("DROP INDEX IF EXISTS ix_world_ref_number")
    op.execute("ALTER TABLE world_ref DROP COLUMN IF EXISTS record_number")
    op.execute("ALTER TABLE world_ref DROP COLUMN IF EXISTS only_when_named")

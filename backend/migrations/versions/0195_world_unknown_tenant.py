"""An organisation the statistics do not know is not taken for empty.

The database counts which tenants a table had when it was last analysed. For a new one
it then expects no rows, so to read all rows of that tenant looks as good as to look up
one by its id, and a question to the map does so for each record it comes by: seconds
with some hundred records, until the table is analysed again, which in a big one takes
weeks. Without statistics on the column it expects the same share for every tenant.

The index on the target of a link gets the tenant as its second column: else it is
combined with another one that reads all links of the tenant.

Revision ID: 0195
Revises: 0194
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "0195"
down_revision: str | None = "0194"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_COLUMNS = (
    ("world_ref", "tenant_id"),
    ("world_key", "tenant_id"),
    ("world_link", "tenant_id"),
    ("world_join", "tenant_id"),
    ("world_correction", "tenant_id"),
    ("world_event", "tenant_id"),
    ("world_touch", "tenant_id"),
)


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    for table, column in _COLUMNS:
        op.execute(f"ALTER TABLE {table} ALTER COLUMN {column} SET STATISTICS 0")
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_world_link_to_ref ON world_link (to_ref_id, tenant_id)"
    )
    op.execute("DROP INDEX IF EXISTS ix_world_link_to_ref_id")


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute("CREATE INDEX IF NOT EXISTS ix_world_link_to_ref_id ON world_link (to_ref_id)")
    op.execute("DROP INDEX IF EXISTS ix_world_link_to_ref")
    for table, column in _COLUMNS:
        op.execute(f"ALTER TABLE {table} ALTER COLUMN {column} SET STATISTICS -1")

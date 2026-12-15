"""Read a source's and a base's run log without scanning `ingestion_job`.

`GET /knowledge/sources/{id}/runs` and `GET /knowledge/bases/{id}/runs` list
one tenant's jobs of one source or one base, newest first. One index for each,
in that order. Built CONCURRENTLY outside the migration transaction, without
a statement timeout, so writers are never blocked -- as in 0146.

Revision ID: 0179
Revises: 0178
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0179"
down_revision: str | None = "0178"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# Literals, never the model's names: a later rename must not change what this
# historical revision does.
_INDEXES = {
    "ix_ingestion_job_source_created": (
        "CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_ingestion_job_source_created "
        "ON ingestion_job (tenant_id, data_source_id, created_at DESC, id DESC)"
    ),
    "ix_ingestion_job_kb_created": (
        "CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_ingestion_job_kb_created "
        "ON ingestion_job (tenant_id, kb_id, created_at DESC, id DESC)"
    ),
}


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    # Same as 0146: drop an INVALID leftover of a failed earlier build, which
    # `IF NOT EXISTS` would otherwise keep for good.
    with op.get_context().autocommit_block():
        op.execute("SET statement_timeout = 0")
        try:
            for name, ddl in _INDEXES.items():
                invalid = (
                    op.get_bind()
                    .execute(
                        sa.text(
                            "SELECT 1 FROM pg_index i JOIN pg_class c ON c.oid = i.indexrelid "
                            "WHERE c.relname = :name AND NOT i.indisvalid"
                        ),
                        {"name": name},
                    )
                    .first()
                )
                if invalid is not None:
                    op.execute(f"DROP INDEX CONCURRENTLY IF EXISTS {name}")
                op.execute(ddl)
        finally:
            op.execute("RESET statement_timeout")


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    with op.get_context().autocommit_block():
        for name in _INDEXES:
            op.execute(f"DROP INDEX CONCURRENTLY IF EXISTS {name}")

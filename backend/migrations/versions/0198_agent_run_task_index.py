"""Find a task's runs without scanning `agent_run`.

Whether somebody may read a task's title is asked of its runs, for every board
and list of tasks. Built CONCURRENTLY outside the migration transaction, without
a statement timeout, so writers are never blocked -- as in 0179. The tenant comes
first, as row-level security asks for it in every query.

Revision ID: 0198
Revises: 0197
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0198"
down_revision: str | None = "0197"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# Literals, never the model's names: a later rename must not change what this
# historical revision does.
_NAME = "ix_agent_run_task"
_DDL = f"CREATE INDEX CONCURRENTLY IF NOT EXISTS {_NAME} ON agent_run (tenant_id, task_id)"


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    # Same as 0179: drop an INVALID leftover of a failed earlier build, which
    # `IF NOT EXISTS` would otherwise keep for good.
    with op.get_context().autocommit_block():
        op.execute("SET statement_timeout = 0")
        try:
            invalid = (
                op.get_bind()
                .execute(
                    sa.text(
                        "SELECT 1 FROM pg_index i JOIN pg_class c ON c.oid = i.indexrelid "
                        "WHERE c.relname = :name AND NOT i.indisvalid"
                    ),
                    {"name": _NAME},
                )
                .first()
            )
            if invalid is not None:
                op.execute(f"DROP INDEX CONCURRENTLY IF EXISTS {_NAME}")
            op.execute(_DDL)
        finally:
            op.execute("RESET statement_timeout")


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    with op.get_context().autocommit_block():
        op.execute(f"DROP INDEX CONCURRENTLY IF EXISTS {_NAME}")

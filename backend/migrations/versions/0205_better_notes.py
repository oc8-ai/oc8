"""What a note about a person is for, what it is called and until when it holds.

- `memory_record.kind`: `always` (stands whole in every turn of the member's) or `lookup`
  (by its title only). `always` only for a member's own note, which the CHECK holds.
- `memory_record.title`: NULL for its first line, so the notes that are there have theirs
  without being rewritten, and one the version before writes has too.
- `memory_record.expires_at`: from then on no model is given it.

Also `copilot_proposal.run_id`: the run of Oscar's that proposed it. Whoever reads a goal,
a dashboard title or a rule out of it later holds what that run had read
(`copilot.proposed`). NULL for the proposals that are there, which count as of unknown origin.

And `ix_kb_chunk_tenant_labelled`: whether an organisation has any passage labelled
confidential or restricted is asked for each piece of work nobody can tell the origin of
(`data_rights.touched.knowledge_there_is`), and read every passage where there is none. The
index holds the labelled ones only. Built CONCURRENTLY as in 0146, so writers are not
blocked; what comes before it is committed then, and can be run again.

The version before runs on this schema: `kind` has a default, the others are nullable.

Revision ID: 0205
Revises: 0204
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0205"
down_revision: str | None = "0204"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_CHECK = "ck_memory_record_kind"
_INDEX = "ix_kb_chunk_tenant_labelled"
_DDL = (
    f"CREATE INDEX CONCURRENTLY IF NOT EXISTS {_INDEX} "
    "ON kb_chunk (tenant_id, classification) "
    "WHERE classification IN ('confidential', 'restricted')"
)


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute(
        "ALTER TABLE memory_record "
        "ADD COLUMN IF NOT EXISTS kind text NOT NULL DEFAULT 'lookup', "
        "ADD COLUMN IF NOT EXISTS title text, "
        "ADD COLUMN IF NOT EXISTS expires_at timestamptz"
    )
    op.execute("ALTER TABLE copilot_proposal ADD COLUMN IF NOT EXISTS run_id uuid")
    op.execute(f"ALTER TABLE memory_record DROP CONSTRAINT IF EXISTS {_CHECK}")
    op.execute(
        f"ALTER TABLE memory_record ADD CONSTRAINT {_CHECK} CHECK (kind = 'lookup' "
        "OR (kind = 'always' AND (metadata ->> 'member_id') IS NOT NULL))"
    )
    # Same as 0146: drop an INVALID leftover of a failed earlier build, which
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
                    {"name": _INDEX},
                )
                .first()
            )
            if invalid is not None:
                op.execute(f"DROP INDEX CONCURRENTLY IF EXISTS {_INDEX}")
            op.execute(_DDL)
        finally:
            op.execute("RESET statement_timeout")


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute(f"DROP INDEX IF EXISTS {_INDEX}")
    op.execute("ALTER TABLE copilot_proposal DROP COLUMN IF EXISTS run_id")
    op.execute(f"ALTER TABLE memory_record DROP CONSTRAINT IF EXISTS {_CHECK}")
    op.execute(
        "ALTER TABLE memory_record "
        "DROP COLUMN IF EXISTS expires_at, "
        "DROP COLUMN IF EXISTS title, "
        "DROP COLUMN IF EXISTS kind"
    )

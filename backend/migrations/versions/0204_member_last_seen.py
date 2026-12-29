"""When a member was last here, and an index to tell who may decide everywhere through
linking a messenger.

- `org_member.last_seen_at`: written by a request with a sign-in, at most once a day. A
  role known only from sign-in counts for 30 days after it (`oc8.authz.off_request`). NULL
  for everybody at first, which counts as not recent: the next visit fills it.
- A partial index on the audit log for the two events that give and take
  `all_departments`, which `GET /members` reads. Built CONCURRENTLY outside the migration's
  transaction and without a statement timeout, as in 0146: the log is the one large table
  here, and nobody who writes to it waits.

- `run_input.from_messenger`: a run somebody wrote into from a messenger no longer uses the
  role its web turn was sent with (`oc8.runtime.person.claimed_role`).

A process of the version before leaves the columns alone.

Revision ID: 0204
Revises: 0203
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0204"
down_revision: str | None = "0203"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_INDEX = "ix_audit_event_all_departments"
_DDL = (
    f"CREATE INDEX CONCURRENTLY IF NOT EXISTS {_INDEX} ON audit_event (tenant_id, seq) "
    "WHERE action IN ('member.all_departments_granted', 'member.all_departments_revoked')"
)


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute("ALTER TABLE org_member ADD COLUMN IF NOT EXISTS last_seen_at timestamptz")
    op.execute(
        "ALTER TABLE run_input ADD COLUMN IF NOT EXISTS from_messenger boolean "
        "NOT NULL DEFAULT false"
    )
    # An INVALID leftover of a build that failed would be kept by `IF NOT EXISTS`.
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
    op.execute("ALTER TABLE run_input DROP COLUMN IF EXISTS from_messenger")
    op.execute("ALTER TABLE org_member DROP COLUMN IF EXISTS last_seen_at")

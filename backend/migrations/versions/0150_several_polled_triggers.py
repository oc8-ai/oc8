"""Several triggers of one agent on the same polled event, each with a name.

Until now an agent had at most one trigger per polled event, held by the
partial unique index `uq_trigger_polled_event`. An agent may now have several
(one per watched folder or channel, each with its own settings; the service
caps them, `oc8.triggers.service.MAX_TRIGGERS_PER_POLLED_EVENT`), so the
index goes and a plain one with the same columns and predicate takes its
place for the lookups that used it. One incoming event still starts at most
one run per agent: that is held by the run's idempotency key
(`oc8.events.sources.event_key`), not by this table.

`trigger.name` is what a person calls a trigger to tell several apart.
Nullable, no default and no backfill: a catalogue-only change. Existing
triggers keep working unnamed.

No grant or policy changes: the table's row-level security and grants cover
a new column as they are.

Downgrading drops the names and restores the unique index. The older
revision cannot hold two triggers of one agent on one polled event, so the
downgrade keeps the oldest of each and deletes the others (their cursor rows
go with them, ON DELETE CASCADE).

Revision ID: 0150
Revises: 0149
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "0150"
down_revision: str | None = "0149"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_POLLED = (
    "ON trigger (agent_id, event_source, event_type) "
    "WHERE event_target_credential_id IS NOT NULL "
    "OR event_target_oauth_connection_id IS NOT NULL"
)


def upgrade() -> None:
    # Fail a blocked DDL fast instead of queueing every later write behind
    # it. Retry the deploy.
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute("ALTER TABLE trigger ADD COLUMN IF NOT EXISTS name text")
    op.execute("DROP INDEX IF EXISTS uq_trigger_polled_event")
    op.execute(f"CREATE INDEX IF NOT EXISTS ix_trigger_polled_event {_POLLED}")


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute("DROP INDEX IF EXISTS ix_trigger_polled_event")
    op.execute("""
        DELETE FROM trigger t USING trigger older
        WHERE t.agent_id = older.agent_id
          AND t.event_source = older.event_source
          AND t.event_type = older.event_type
          AND (t.event_target_credential_id IS NOT NULL
               OR t.event_target_oauth_connection_id IS NOT NULL)
          AND (older.event_target_credential_id IS NOT NULL
               OR older.event_target_oauth_connection_id IS NOT NULL)
          AND (older.created_at, older.id) < (t.created_at, t.id)
    """)
    op.execute(f"CREATE UNIQUE INDEX IF NOT EXISTS uq_trigger_polled_event {_POLLED}")
    op.execute("ALTER TABLE trigger DROP COLUMN IF EXISTS name")

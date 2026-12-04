"""Store each knowledge document's source access list, plus a per-source opt-in.

`kb_document_access` holds, per document (kb, data source, source uri), the
opaque principals the source lets read it and whether that list is complete.
`data_source.follow_source_access` is the opt-in (existing sources stay off) and
`data_source.access_schedule_cron` schedules refreshing the lists.
`data_source.last_scheduled_sync_at` and `last_access_sweep_at` record when the
schedules last fired, so a worker back from downtime fires each once.

Downgrading drops the table and the four columns.

Revision ID: 0153
Revises: 0152
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "0153"
down_revision: str | None = "0152"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute(
        "ALTER TABLE data_source ADD COLUMN IF NOT EXISTS "
        "follow_source_access boolean NOT NULL DEFAULT false"
    )
    op.execute("ALTER TABLE data_source ADD COLUMN IF NOT EXISTS access_schedule_cron text")
    op.execute(
        "ALTER TABLE data_source ADD COLUMN IF NOT EXISTS last_scheduled_sync_at timestamptz"
    )
    op.execute("ALTER TABLE data_source ADD COLUMN IF NOT EXISTS last_access_sweep_at timestamptz")
    op.execute("""
        CREATE TABLE IF NOT EXISTS kb_document_access (
            id uuid PRIMARY KEY,
            tenant_id uuid NOT NULL,
            kb_id uuid NOT NULL,
            data_source_id uuid NOT NULL,
            source_uri text NOT NULL,
            principals text[] NOT NULL DEFAULT '{}',
            complete boolean NOT NULL DEFAULT false,
            updated_at timestamptz NOT NULL DEFAULT now(),
            CONSTRAINT uq_kb_document_access_document
                UNIQUE (kb_id, data_source_id, source_uri)
        )
    """)
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_kb_document_access_tenant_id "
        "ON kb_document_access (tenant_id)"
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_kb_document_access_principals "
        "ON kb_document_access USING gin (principals)"
    )
    op.execute("ALTER TABLE kb_document_access ENABLE ROW LEVEL SECURITY")
    op.execute("""
        DO $$ BEGIN
            CREATE POLICY tenant_isolation ON kb_document_access
                USING (tenant_id = current_setting('app.tenant_id', true)::uuid)
                WITH CHECK (tenant_id = current_setting('app.tenant_id', true)::uuid);
        EXCEPTION WHEN duplicate_object THEN NULL;
        END $$
    """)
    # A database restored from a dump has no default privileges (0113).
    op.execute("""
        DO $$ BEGIN
          IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'oc8_app') THEN
            GRANT SELECT, INSERT, UPDATE, DELETE ON kb_document_access TO oc8_app;
          END IF;
        END $$
    """)


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute("DROP TABLE IF EXISTS kb_document_access")
    op.execute("ALTER TABLE data_source DROP COLUMN IF EXISTS last_access_sweep_at")
    op.execute("ALTER TABLE data_source DROP COLUMN IF EXISTS last_scheduled_sync_at")
    op.execute("ALTER TABLE data_source DROP COLUMN IF EXISTS access_schedule_cron")
    op.execute("ALTER TABLE data_source DROP COLUMN IF EXISTS follow_source_access")

"""Batch runs: `agent_batch`, `agent_batch_row` and the `batch` run source.

A batch is a spreadsheet run row by row through an agent (`agent_batch`, the
upload and the configuration it is frozen to); each row is one
`agent_batch_row` with its agent run and result. Rehearsal rows are the trial
rows run first, so a row index is unique per `(batch_id, rehearsal)`. The rows
of a batch act as `created_by`. The run source gains `batch`.

No foreign keys, row-level security and grants as for the agent test tables
(0155). Downgrading removes batch runs so the old source check can be
restored, then drops both tables.

Revision ID: 0157
Revises: 0156
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "0157"
down_revision: str | None = "0156"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLES = ("agent_batch", "agent_batch_row")

_SOURCES = "'manual','cron','event','webhook','delegation','decision','handoff','chat'"


def upgrade() -> None:
    op.execute("""
        CREATE TABLE IF NOT EXISTS agent_batch (
            id uuid PRIMARY KEY,
            tenant_id uuid NOT NULL,
            agent_id uuid NOT NULL,
            created_by uuid NOT NULL,
            name text NOT NULL,
            status text NOT NULL DEFAULT 'draft',
            pause_reason text,
            error text,
            instruction text NOT NULL DEFAULT '',
            columns jsonb NOT NULL,
            result_columns jsonb NOT NULL DEFAULT '[]'::jsonb,
            token_cap bigint NOT NULL,
            agent_version_id uuid,
            source_key text NOT NULL,
            source_filename text NOT NULL,
            source_content_type text NOT NULL,
            row_count integer NOT NULL DEFAULT 0,
            cancelled_by uuid,
            started_at timestamptz,
            finished_at timestamptz,
            created_at timestamptz NOT NULL DEFAULT now(),
            updated_at timestamptz NOT NULL DEFAULT now(),
            CONSTRAINT ck_agent_batch_status CHECK (status IN (
                'draft','rehearsing','ready','running','paused','completed',
                'cancelled','failed')),
            CONSTRAINT ck_agent_batch_pause_reason
                CHECK (pause_reason IS NULL
                       OR pause_reason IN ('manual','token_cap','tenant_inactive',
                                           'agent_paused'))
        )
    """)
    op.execute("""
        CREATE TABLE IF NOT EXISTS agent_batch_row (
            id uuid PRIMARY KEY,
            tenant_id uuid NOT NULL,
            batch_id uuid NOT NULL,
            row_index integer NOT NULL,
            rehearsal boolean NOT NULL DEFAULT false,
            input jsonb NOT NULL,
            status text NOT NULL DEFAULT 'queued',
            result jsonb,
            error text,
            agent_run_id uuid,
            tokens bigint NOT NULL DEFAULT 0,
            attempts integer NOT NULL DEFAULT 0,
            created_at timestamptz NOT NULL DEFAULT now(),
            updated_at timestamptz NOT NULL DEFAULT now(),
            CONSTRAINT uq_agent_batch_row_index UNIQUE (batch_id, rehearsal, row_index),
            CONSTRAINT ck_agent_batch_row_status
                CHECK (status IN ('queued','running','waiting','done','failed','skipped'))
        )
    """)
    op.execute("CREATE INDEX IF NOT EXISTS ix_agent_batch_agent_id ON agent_batch (agent_id)")
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_agent_batch_row_batch_status "
        "ON agent_batch_row (batch_id, status)"
    )
    for table in _TABLES:
        op.execute(f"CREATE INDEX IF NOT EXISTS ix_{table}_tenant_id ON {table} (tenant_id)")
        op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
        op.execute(f"""
            DO $$ BEGIN
                CREATE POLICY tenant_isolation ON {table}
                    USING (tenant_id = current_setting('app.tenant_id', true)::uuid)
                    WITH CHECK (tenant_id = current_setting('app.tenant_id', true)::uuid);
            EXCEPTION WHEN duplicate_object THEN NULL;
            END $$
        """)
        # A database restored from a dump has no default privileges (0113).
        op.execute(f"""
            DO $$ BEGIN
              IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'oc8_app') THEN
                GRANT SELECT, INSERT, UPDATE, DELETE ON {table} TO oc8_app;
              END IF;
            END $$
        """)

    op.execute("ALTER TABLE agent_run DROP CONSTRAINT IF EXISTS ck_agent_run_source")
    op.execute(
        "ALTER TABLE agent_run ADD CONSTRAINT ck_agent_run_source "
        f"CHECK (source IN ({_SOURCES},'rehearsal','batch'))"
    )


def downgrade() -> None:
    op.execute("DELETE FROM agent_run WHERE source = 'batch'")
    op.execute("ALTER TABLE agent_run DROP CONSTRAINT IF EXISTS ck_agent_run_source")
    op.execute(
        "ALTER TABLE agent_run ADD CONSTRAINT ck_agent_run_source "
        f"CHECK (source IN ({_SOURCES},'rehearsal'))"
    )
    for table in reversed(_TABLES):
        op.execute(f"DROP TABLE IF EXISTS {table}")

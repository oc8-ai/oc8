"""Agents learn from outcomes: `run_outcome`.

One row per outcome signal on a run (a thumbs rating, an approval decision, a
correction, a failure the agent caused, a judge's verdict), tenant-isolated by
RLS like every tenant table. See `oc8.learning.outcomes`.

Revision ID: 0169
Revises: 0168
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "0169"
down_revision: str | None = "0168"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute("""
        CREATE TABLE IF NOT EXISTS run_outcome (
            id uuid PRIMARY KEY,
            tenant_id uuid NOT NULL,
            run_id uuid NOT NULL,
            agent_id uuid NOT NULL,
            kind text NOT NULL,
            verdict text NOT NULL,
            detail text,
            actor_member_id uuid,
            lesson_record_id uuid,
            created_at timestamptz NOT NULL DEFAULT now(),
            CONSTRAINT ck_run_outcome_kind CHECK (kind IN (
                'feedback_down','feedback_up','approval_rejected','approval_approved',
                'chat_correction','run_failed','judge'
            )),
            CONSTRAINT ck_run_outcome_verdict CHECK (verdict IN ('bad','good','neutral'))
        )
    """)
    op.execute("CREATE INDEX IF NOT EXISTS ix_run_outcome_tenant_id ON run_outcome (tenant_id)")
    op.execute("CREATE INDEX IF NOT EXISTS ix_run_outcome_run_id ON run_outcome (run_id)")
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_run_outcome_agent_id_created_at "
        "ON run_outcome (agent_id, created_at)"
    )
    op.execute("ALTER TABLE run_outcome ENABLE ROW LEVEL SECURITY")
    op.execute("""
        DO $$ BEGIN
            CREATE POLICY tenant_isolation ON run_outcome
                USING (tenant_id = current_setting('app.tenant_id', true)::uuid)
                WITH CHECK (tenant_id = current_setting('app.tenant_id', true)::uuid);
        EXCEPTION WHEN duplicate_object THEN NULL;
        END $$
    """)
    op.execute("""
        DO $$ BEGIN
          IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'oc8_app') THEN
            GRANT SELECT, INSERT, UPDATE, DELETE ON run_outcome TO oc8_app;
          END IF;
        END $$
    """)


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute("DROP TABLE IF EXISTS run_outcome")

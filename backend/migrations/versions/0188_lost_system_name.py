"""The names systems lost while rules still use them.

`lost_system_name`: a connection was renamed or deleted. While a department or
an agent still has rules under its name, no other system gets it
(`oc8.data_rights.lost_names`). What was lost before has no row, and those names
stay free. A downgrade drops the table: nothing older reads it.

Revision ID: 0188
Revises: 0187
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "0188"
down_revision: str | None = "0187"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute("""
        CREATE TABLE IF NOT EXISTS lost_system_name (
            id uuid PRIMARY KEY,
            tenant_id uuid NOT NULL,
            name text NOT NULL,
            capa text NOT NULL,
            connection_key text NOT NULL,
            shipped boolean NOT NULL,
            target jsonb NOT NULL,
            declared jsonb NOT NULL,
            confirmed_for text,
            lost_at timestamptz NOT NULL DEFAULT now()
        )
    """)
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_lost_system_name_tenant_id ON lost_system_name (tenant_id)"
    )
    op.execute("ALTER TABLE lost_system_name ENABLE ROW LEVEL SECURITY")
    op.execute("""
        DO $$ BEGIN
            CREATE POLICY tenant_isolation ON lost_system_name
                USING (tenant_id = current_setting('app.tenant_id', true)::uuid)
                WITH CHECK (tenant_id = current_setting('app.tenant_id', true)::uuid);
        EXCEPTION WHEN duplicate_object THEN NULL;
        END $$
    """)
    op.execute("""
        DO $$ BEGIN
          IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'oc8_app') THEN
            GRANT SELECT, INSERT, UPDATE, DELETE ON lost_system_name TO oc8_app;
          END IF;
        END $$
    """)


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute("DROP TABLE IF EXISTS lost_system_name")

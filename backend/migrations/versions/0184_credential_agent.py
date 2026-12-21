"""Grant an organisation login to a single agent.

`credential_agent` links one `credential` to the one agent it is granted to
("Nur dieser Agent" in a normal department): that agent's department setup
includes the login, no other agent's does. Deleting the agent or the login
drops the link.

Revision ID: 0184
Revises: 0183
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "0184"
down_revision: str | None = "0183"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute("""
        CREATE TABLE IF NOT EXISTS credential_agent (
            id uuid PRIMARY KEY,
            tenant_id uuid NOT NULL,
            credential_id uuid NOT NULL REFERENCES credential(id) ON DELETE CASCADE,
            agent_id uuid NOT NULL REFERENCES agent(id) ON DELETE CASCADE,
            CONSTRAINT uq_credential_agent UNIQUE (credential_id, agent_id)
        )
    """)
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_credential_agent_tenant_id ON credential_agent (tenant_id)"
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_credential_agent_agent_id ON credential_agent (agent_id)"
    )
    op.execute("ALTER TABLE credential_agent ENABLE ROW LEVEL SECURITY")
    op.execute("""
        DO $$ BEGIN
            CREATE POLICY tenant_isolation ON credential_agent
                USING (tenant_id = current_setting('app.tenant_id', true)::uuid)
                WITH CHECK (tenant_id = current_setting('app.tenant_id', true)::uuid);
        EXCEPTION WHEN duplicate_object THEN NULL;
        END $$
    """)
    op.execute("""
        DO $$ BEGIN
          IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'oc8_app') THEN
            GRANT SELECT, INSERT, UPDATE, DELETE ON credential_agent TO oc8_app;
          END IF;
        END $$
    """)


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute("DROP TABLE IF EXISTS credential_agent")

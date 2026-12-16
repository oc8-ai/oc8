"""The short-lived log of messenger conversations: `conversation_messages`.

One row per message a messenger capa received or sent (text only, at most
4000 characters), idempotent on the platform's message id per source and
login, deleted with its login. Tenant-isolated by RLS like
`agent_rule_signal`. Catalogue-only: one new table, no existing data
touched. See `oc8.models.conversations`.

Revision ID: 0181
Revises: 0180
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "0181"
down_revision: str | None = "0180"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLE = "conversation_messages"


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute("""
        CREATE TABLE IF NOT EXISTS conversation_messages (
            id uuid PRIMARY KEY,
            tenant_id uuid NOT NULL,
            source text NOT NULL,
            login_id uuid NOT NULL REFERENCES credential(id) ON DELETE CASCADE,
            conversation_key varchar(64) NOT NULL,
            direction text NOT NULL,
            kind varchar(16) NOT NULL,
            text text NOT NULL,
            external_id varchar(128),
            run_id uuid,
            created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
            CONSTRAINT ck_conversation_messages_direction CHECK (direction IN ('in','out')),
            CONSTRAINT ck_conversation_messages_text_length CHECK (char_length(text) <= 4000)
        )
    """)
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_conversation_messages_tenant_id "
        "ON conversation_messages (tenant_id)"
    )
    op.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS ux_conversation_messages_external_id "
        "ON conversation_messages (tenant_id, source, login_id, external_id) "
        "WHERE external_id IS NOT NULL"
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_conversation_messages_conversation "
        "ON conversation_messages (tenant_id, source, login_id, conversation_key, created_at)"
    )
    op.execute(f"ALTER TABLE {_TABLE} ENABLE ROW LEVEL SECURITY")
    op.execute(f"""
        DO $$ BEGIN
            CREATE POLICY tenant_isolation ON {_TABLE}
                USING (tenant_id = current_setting('app.tenant_id', true)::uuid)
                WITH CHECK (tenant_id = current_setting('app.tenant_id', true)::uuid);
        EXCEPTION WHEN duplicate_object THEN NULL;
        END $$
    """)
    op.execute(f"""
        DO $$ BEGIN
          IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'oc8_app') THEN
            GRANT SELECT, INSERT, UPDATE, DELETE ON {_TABLE} TO oc8_app;
          END IF;
        END $$
    """)


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute("DROP TABLE IF EXISTS conversation_messages")

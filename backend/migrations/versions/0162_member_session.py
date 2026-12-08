"""Stay signed in: remember sessions.

Adds `member_session`, one row per link of a device's rotating remember
token (only its SHA-256 is stored), tenant-isolated by RLS like
`passkey_challenge`, and `org_member.sessions_revoked_at`, the member's
revocation epoch ("sign out on every device"). See `oc8.auth.remember`.

Revision ID: 0162
Revises: 0161
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "0162"
down_revision: str | None = "0161"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute("ALTER TABLE org_member ADD COLUMN IF NOT EXISTS sessions_revoked_at timestamptz")
    op.execute("""
        CREATE TABLE IF NOT EXISTS member_session (
            id uuid PRIMARY KEY,
            tenant_id uuid NOT NULL,
            member_id uuid NOT NULL,
            family_id uuid NOT NULL,
            token_hash text NOT NULL,
            password_fp text,
            second_factor_at timestamptz,
            user_agent text NOT NULL DEFAULT '',
            expires_at timestamptz NOT NULL,
            last_used_at timestamptz,
            rotated_at timestamptz,
            replaced_by uuid,
            revoked_at timestamptz,
            created_at timestamptz NOT NULL DEFAULT now(),
            updated_at timestamptz NOT NULL DEFAULT now(),
            CONSTRAINT uq_member_session_token_hash UNIQUE (token_hash)
        )
    """)
    for column in ("tenant_id", "member_id", "family_id"):
        op.execute(
            f"CREATE INDEX IF NOT EXISTS ix_member_session_{column} ON member_session ({column})"
        )
    op.execute("ALTER TABLE member_session ENABLE ROW LEVEL SECURITY")
    op.execute("""
        DO $$ BEGIN
            CREATE POLICY tenant_isolation ON member_session
                USING (tenant_id = current_setting('app.tenant_id', true)::uuid)
                WITH CHECK (tenant_id = current_setting('app.tenant_id', true)::uuid);
        EXCEPTION WHEN duplicate_object THEN NULL;
        END $$
    """)
    op.execute("""
        DO $$ BEGIN
          IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'oc8_app') THEN
            GRANT SELECT, INSERT, UPDATE, DELETE ON member_session TO oc8_app;
          END IF;
        END $$
    """)


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute("ALTER TABLE org_member DROP COLUMN IF EXISTS sessions_revoked_at")
    op.execute("DROP TABLE IF EXISTS member_session")

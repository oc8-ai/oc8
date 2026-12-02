"""A person's own skill set for the Copilot.

The Copilot is one agent for the whole organisation; an admin chooses the
skills it offers everyone. Two tables hold what one person adds for
themselves:

- `copilot_member_skill`: a skill the person wrote. Private: read only by the
  Copilot in that person's own chats and by the person's own routes.
- `copilot_member_skill_choice`: an organisation skill the person switched on
  for themselves.

Tables of their own rather than rows in `skill`/`skill_assignment`: every
agent path reads those two, and one query that forgot to leave a personal row
out would hand a person's private text to an agent or an admin.

Row-level security and grants as for `chat_project` (0113). Downgrading drops
both tables and what people stored in them.

Revision ID: 0151
Revises: 0150
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "0151"
down_revision: str | None = "0150"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLES = ("copilot_member_skill", "copilot_member_skill_choice")


def upgrade() -> None:
    op.execute("""
        CREATE TABLE IF NOT EXISTS copilot_member_skill (
            id uuid PRIMARY KEY,
            tenant_id uuid NOT NULL,
            member_id uuid NOT NULL,
            name text NOT NULL,
            description text NOT NULL DEFAULT '',
            instructions text NOT NULL,
            enabled boolean NOT NULL DEFAULT true,
            created_at timestamptz NOT NULL DEFAULT now(),
            updated_at timestamptz NOT NULL DEFAULT now(),
            CONSTRAINT uq_copilot_member_skill_name UNIQUE (tenant_id, member_id, name),
            CONSTRAINT ck_copilot_member_skill_name CHECK (char_length(name) BETWEEN 1 AND 80),
            CONSTRAINT ck_copilot_member_skill_description
                CHECK (char_length(description) <= 300),
            CONSTRAINT ck_copilot_member_skill_instructions
                CHECK (char_length(instructions) BETWEEN 1 AND 20000)
        )
    """)
    op.execute("""
        CREATE TABLE IF NOT EXISTS copilot_member_skill_choice (
            id uuid PRIMARY KEY,
            tenant_id uuid NOT NULL,
            member_id uuid NOT NULL,
            skill_id uuid NOT NULL,
            created_at timestamptz NOT NULL DEFAULT now(),
            updated_at timestamptz NOT NULL DEFAULT now(),
            CONSTRAINT uq_copilot_member_skill_choice UNIQUE (tenant_id, member_id, skill_id)
        )
    """)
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


def downgrade() -> None:
    for table in reversed(_TABLES):
        op.execute(f"DROP TABLE IF EXISTS {table}")

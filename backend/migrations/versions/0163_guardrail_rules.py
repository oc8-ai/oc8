"""Guardrail rules: `agent.guardrails` and `agent_guardrail_rule_status`.

`agent.guardrails` holds an agent's rule set ("Was darf er?") as JSON and is
versioned with the agent; `{}` is the default set. The rules' check statuses
live beside the version, in `agent_guardrail_rule_status`, one row per rule
version (`agent_id`, `rule_id`, `rule_hash`), so a check that passes after
publishing takes effect without a republish.

No foreign keys, row-level security and grants as for the batch tables
(0157). Downgrading drops the table and the column.

Revision ID: 0163
Revises: 0162
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "0163"
down_revision: str | None = "0162"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLE = "agent_guardrail_rule_status"


def upgrade() -> None:
    op.execute(
        "ALTER TABLE agent ADD COLUMN IF NOT EXISTS guardrails jsonb NOT NULL DEFAULT '{}'::jsonb"
    )
    op.execute(f"""
        CREATE TABLE IF NOT EXISTS {_TABLE} (
            id uuid PRIMARY KEY,
            tenant_id uuid NOT NULL,
            agent_id uuid NOT NULL,
            rule_id text NOT NULL,
            rule_hash text NOT NULL,
            "check" text NOT NULL,
            interpretation jsonb,
            detail jsonb NOT NULL DEFAULT '{{}}'::jsonb,
            check_path jsonb,
            effective_since timestamptz,
            created_at timestamptz NOT NULL DEFAULT now(),
            updated_at timestamptz NOT NULL DEFAULT now(),
            CONSTRAINT uq_agent_guardrail_rule_status_rule
                UNIQUE (agent_id, rule_id, rule_hash),
            CONSTRAINT ck_agent_guardrail_rule_status_check
                CHECK ("check" IN ('pending','checkable','uncheckable'))
        )
    """)
    op.execute(f"CREATE INDEX IF NOT EXISTS ix_{_TABLE}_tenant_id ON {_TABLE} (tenant_id)")
    op.execute(f"CREATE INDEX IF NOT EXISTS ix_{_TABLE}_agent_id ON {_TABLE} (agent_id)")
    op.execute(f"ALTER TABLE {_TABLE} ENABLE ROW LEVEL SECURITY")
    op.execute(f"""
        DO $$ BEGIN
            CREATE POLICY tenant_isolation ON {_TABLE}
                USING (tenant_id = current_setting('app.tenant_id', true)::uuid)
                WITH CHECK (tenant_id = current_setting('app.tenant_id', true)::uuid);
        EXCEPTION WHEN duplicate_object THEN NULL;
        END $$
    """)
    # A database restored from a dump has no default privileges (0113).
    op.execute(f"""
        DO $$ BEGIN
          IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'oc8_app') THEN
            GRANT SELECT, INSERT, UPDATE, DELETE ON {_TABLE} TO oc8_app;
          END IF;
        END $$
    """)


def downgrade() -> None:
    op.execute(f"DROP TABLE IF EXISTS {_TABLE}")
    op.execute("ALTER TABLE agent DROP COLUMN IF EXISTS guardrails")

"""Rule suggestions learned from approvals: `agent_rule_signal` and
`agent_rule_suggestion`.

`agent_rule_signal` keeps one row per decision on an agent's held call (one per
root approval card, the one compared value only); `agent_rule_suggestion` the
rules those decisions suggest, at most one open per agent, connection, tool,
own action and tier. Both are tenant-isolated by RLS like `run_outcome`.
Catalogue-only: two new tables, no existing data touched. See
`oc8.models.learning`.

Revision ID: 0173
Revises: 0172
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "0173"
down_revision: str | None = "0172"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLES = ("agent_rule_signal", "agent_rule_suggestion")


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute("""
        CREATE TABLE IF NOT EXISTS agent_rule_signal (
            id uuid PRIMARY KEY,
            tenant_id uuid NOT NULL,
            agent_id uuid NOT NULL,
            approval_id uuid NOT NULL,
            connection text NOT NULL,
            tool text NOT NULL,
            own_action text NOT NULL DEFAULT '',
            tier text NOT NULL,
            decision text NOT NULL,
            hold text NOT NULL,
            rule_id text,
            value_field jsonb,
            value numeric,
            decided_by uuid NOT NULL,
            marker text NOT NULL,
            decided_at timestamptz NOT NULL,
            created_at timestamptz NOT NULL DEFAULT now(),
            CONSTRAINT uq_agent_rule_signal_approval UNIQUE (approval_id),
            CONSTRAINT ck_agent_rule_signal_tier CHECK (tier IN ('write','outward')),
            CONSTRAINT ck_agent_rule_signal_decision CHECK (decision IN ('approved','rejected')),
            CONSTRAINT ck_agent_rule_signal_hold CHECK (hold IN ('plain','condition'))
        )
    """)
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_agent_rule_signal_tenant_id ON agent_rule_signal (tenant_id)"
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_agent_rule_signal_action "
        "ON agent_rule_signal (agent_id, connection, tool, own_action, tier, decided_at)"
    )
    op.execute("""
        CREATE TABLE IF NOT EXISTS agent_rule_suggestion (
            id uuid PRIMARY KEY,
            tenant_id uuid NOT NULL,
            agent_id uuid NOT NULL,
            connection text NOT NULL,
            tool text NOT NULL,
            own_action text NOT NULL DEFAULT '',
            tier text NOT NULL,
            pattern text NOT NULL,
            state text NOT NULL DEFAULT 'open',
            bound numeric,
            proposal jsonb NOT NULL,
            evidence jsonb NOT NULL,
            marker text NOT NULL,
            decided_by uuid,
            decided_at timestamptz,
            rule_id text,
            rule_hash text,
            published boolean,
            created_at timestamptz NOT NULL DEFAULT now(),
            updated_at timestamptz NOT NULL DEFAULT now(),
            CONSTRAINT ck_agent_rule_suggestion_tier CHECK (tier IN ('write','outward')),
            CONSTRAINT ck_agent_rule_suggestion_pattern CHECK (pattern IN ('always','up_to')),
            CONSTRAINT ck_agent_rule_suggestion_state CHECK (state IN (
                'open','accepted','declined','superseded'
            ))
        )
    """)
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_agent_rule_suggestion_tenant_id "
        "ON agent_rule_suggestion (tenant_id)"
    )
    op.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS ux_agent_rule_suggestion_open "
        "ON agent_rule_suggestion (agent_id, connection, tool, own_action, tier) "
        "WHERE state = 'open'"
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_agent_rule_suggestion_agent_state "
        "ON agent_rule_suggestion (agent_id, state)"
    )
    for table in _TABLES:
        op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
        op.execute(f"""
            DO $$ BEGIN
                CREATE POLICY tenant_isolation ON {table}
                    USING (tenant_id = current_setting('app.tenant_id', true)::uuid)
                    WITH CHECK (tenant_id = current_setting('app.tenant_id', true)::uuid);
            EXCEPTION WHEN duplicate_object THEN NULL;
            END $$
        """)
        op.execute(f"""
            DO $$ BEGIN
              IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'oc8_app') THEN
                GRANT SELECT, INSERT, UPDATE, DELETE ON {table} TO oc8_app;
              END IF;
            END $$
        """)


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute("DROP TABLE IF EXISTS agent_rule_suggestion")
    op.execute("DROP TABLE IF EXISTS agent_rule_signal")

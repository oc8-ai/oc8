"""Always allow for one web host: `tool_allow_rule.scope`.

A rule may now be limited to what the held card was scoped to (a web host,
or the web-search constant). NULL keeps the old meaning: the whole tool.
The live-rule unique index gains `coalesce(scope, '')`, so a person may hold
one rule per host next to a rule for the whole tool.

Downgrading drops the column and the host rules, then restores the old
index.

Revision ID: 0152
Revises: 0151
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "0152"
down_revision: str | None = "0151"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_NIL = "'00000000-0000-0000-0000-000000000000'::uuid"


def upgrade() -> None:
    op.execute("ALTER TABLE tool_allow_rule ADD COLUMN IF NOT EXISTS scope text")
    op.execute("DROP INDEX IF EXISTS uq_tool_allow_rule_live")
    op.execute(f"""
        CREATE UNIQUE INDEX uq_tool_allow_rule_live
        ON tool_allow_rule (
            tenant_id, member_id, agent_id,
            coalesce(connection_id, {_NIL}),
            tool_key,
            coalesce(scope, '')
        )
        WHERE revoked_at IS NULL
    """)


def downgrade() -> None:
    op.execute("DROP INDEX IF EXISTS uq_tool_allow_rule_live")
    op.execute("DELETE FROM tool_allow_rule WHERE scope IS NOT NULL")
    op.execute("ALTER TABLE tool_allow_rule DROP COLUMN IF EXISTS scope")
    op.execute(f"""
        CREATE UNIQUE INDEX uq_tool_allow_rule_live
        ON tool_allow_rule (
            tenant_id, member_id, agent_id,
            coalesce(connection_id, {_NIL}),
            tool_key
        )
        WHERE revoked_at IS NULL
    """)

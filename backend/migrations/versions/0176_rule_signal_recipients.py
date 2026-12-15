"""Recipient domains on rule signals and the `domains` suggestion pattern.

`agent_rule_signal.recipient_domains` keeps the lowercased domains of a held
call's recipients (`{"domains": [...]}` or `{"unclear": true}`, NULL when the
card carried none): domains only, never an address. `agent_rule_suggestion`
now accepts the pattern `domains`. Catalogue-only: a nullable column without a
default and a wider CHECK; no table rewrite. The CHECK is added NOT VALID and
then validated (a scan, no rewrite).

Revision ID: 0176
Revises: 0175
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "0176"
down_revision: str | None = "0175"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_CK = "ck_agent_rule_suggestion_pattern"


def _set_pattern_check(patterns: str) -> None:
    op.execute(
        f"ALTER TABLE agent_rule_suggestion DROP CONSTRAINT IF EXISTS {_CK}, "
        f"ADD CONSTRAINT {_CK} CHECK (pattern IN ({patterns})) NOT VALID"
    )
    op.execute(f"ALTER TABLE agent_rule_suggestion VALIDATE CONSTRAINT {_CK}")


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute("ALTER TABLE agent_rule_signal ADD COLUMN IF NOT EXISTS recipient_domains jsonb")
    _set_pattern_check("'always','up_to','domains'")


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute("DELETE FROM agent_rule_suggestion WHERE pattern = 'domains'")
    _set_pattern_check("'always','up_to'")
    op.execute("ALTER TABLE agent_rule_signal DROP COLUMN IF EXISTS recipient_domains")

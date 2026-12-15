"""Copilot solution proposals: `copilot_proposal.kind = 'solution'`.

A solution groups new departments, new agents, changes to existing agents and
a flow draft in one proposal (`oc8.copilot.solutions`). It reuses the
proposal row, its steps and its JSONB `result`; only the kind's CHECK grows.
The table is small, so the re-check is cheap, under a bounded lock wait.

Downgrade LOSES DATA: every solution proposal and its steps are deleted. A
solution row cannot survive the old CHECK, and kept as any other kind its
steps would be applied by a path that does not know its parts. What an
applied solution created (departments, agents, changes) stays; only the
proposal record and its stored flow draft go.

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


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute("ALTER TABLE copilot_proposal DROP CONSTRAINT IF EXISTS ck_copilot_proposal_kind")
    op.execute(
        "ALTER TABLE copilot_proposal ADD CONSTRAINT ck_copilot_proposal_kind "
        "CHECK (kind IN ('operations','agent_builder','solution'))"
    )


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    # Data loss, by design: see the module docstring.
    op.execute(
        "DELETE FROM copilot_operation WHERE proposal_id IN "
        "(SELECT id FROM copilot_proposal WHERE kind = 'solution')"
    )
    op.execute("DELETE FROM copilot_proposal WHERE kind = 'solution'")
    op.execute("ALTER TABLE copilot_proposal DROP CONSTRAINT IF EXISTS ck_copilot_proposal_kind")
    op.execute(
        "ALTER TABLE copilot_proposal ADD CONSTRAINT ck_copilot_proposal_kind "
        "CHECK (kind IN ('operations','agent_builder'))"
    )

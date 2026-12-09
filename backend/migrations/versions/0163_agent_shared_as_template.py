"""Agents as templates: `agent.shared_as_template`.

An owner may share an agent as an organisation-wide template. The flag is an
operational setting like `test_gate`: it is not part of an agent version.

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


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute(
        "ALTER TABLE agent ADD COLUMN IF NOT EXISTS shared_as_template boolean "
        "NOT NULL DEFAULT false"
    )


def downgrade() -> None:
    op.execute("ALTER TABLE agent DROP COLUMN IF EXISTS shared_as_template")

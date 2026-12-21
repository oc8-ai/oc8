"""Record who installed a capa while connecting a system.

`capa_installation.installed_on_connect_by` names the member who installed or
enabled a shipped capa as a side effect of "System verbinden"
(`POST /systems/connect`), so administrators can see it on the Capas page.
Null for every install made the usual way.

Revision ID: 0185
Revises: 0184
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "0185"
down_revision: str | None = "0184"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute(
        "ALTER TABLE capa_installation ADD COLUMN IF NOT EXISTS installed_on_connect_by uuid"
    )


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute("ALTER TABLE capa_installation DROP COLUMN IF EXISTS installed_on_connect_by")

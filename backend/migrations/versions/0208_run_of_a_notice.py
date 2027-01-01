"""Which run wrote the words of a notice.

`member_notification.run_id`: while an administrator blocks a system, the bell leaves out
what a run said that read it. A question names its run already, and so do a card and a flow;
an agent's own message does not. NULL for the messages there are: nobody can tell their run,
so they are left out while anything is blocked.

A process of the version before leaves the column alone.

Revision ID: 0208
Revises: 0207
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "0208"
down_revision: str | None = "0207"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute("ALTER TABLE member_notification ADD COLUMN IF NOT EXISTS run_id uuid")


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute("ALTER TABLE member_notification DROP COLUMN IF EXISTS run_id")

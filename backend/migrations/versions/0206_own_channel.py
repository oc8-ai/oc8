"""One messenger per member for notices and approvals, and their own time zone.

- `copilot_profile.channel`: the messenger they chose. NULL: the one they used last.
- `copilot_profile.timezone`: an IANA name their browser sent. NULL: the organisation's.
- `approval_channel_binding.last_used_at`: the last message or tap accepted from the account.
  NULL for the links there are: until one is used, the one linked last counts.

A process of the version before leaves the columns alone.

Revision ID: 0206
Revises: 0204
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "0206"
down_revision: str | None = "0204"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute("ALTER TABLE copilot_profile ADD COLUMN IF NOT EXISTS channel text")
    op.execute("ALTER TABLE copilot_profile ADD COLUMN IF NOT EXISTS timezone text")
    op.execute(
        "ALTER TABLE approval_channel_binding ADD COLUMN IF NOT EXISTS last_used_at timestamptz"
    )


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute("ALTER TABLE approval_channel_binding DROP COLUMN IF EXISTS last_used_at")
    op.execute("ALTER TABLE copilot_profile DROP COLUMN IF EXISTS timezone")
    op.execute("ALTER TABLE copilot_profile DROP COLUMN IF EXISTS channel")

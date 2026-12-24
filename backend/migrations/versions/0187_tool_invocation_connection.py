"""Stored tool results say which connection they ran on.

`tool_invocation.connection_id`: the same write on a second system was answered
from the first one's result and never ran (`oc8.agent.tool_idempotency`).

- The rows there are stay without. They stand for every connection of their
  task: a refused write can be asked for again, a second one cannot be undone.
- The unique key stays on its four columns. Processes of the version before
  keep running until the update is through, and name exactly those columns when
  they record a write that is already done; without that key the record would be
  lost, and the write made again. A second connection's row carries its
  connection in `args_hash` instead.
- A downgrade keeps all rows: the version before finds the call under its plain
  hash, whichever system it ran on, and refuses a repeat.

Revision ID: 0187
Revises: 0186
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "0187"
down_revision: str | None = "0186"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute("ALTER TABLE tool_invocation ADD COLUMN IF NOT EXISTS connection_id uuid")


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute("ALTER TABLE tool_invocation DROP COLUMN IF EXISTS connection_id")

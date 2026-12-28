"""The main conversation with Oscar (`oc8.chat.main`), and grants with an end.

- `chat_session.main`: the one lasting conversation of a member. At most one, by the index; an
  ordinary chat that is kept, by the check. No existing chat becomes it.
- `direct_access_grant.expires_at`: when a grant ends by itself. Empty for one that lasts as
  long as its chat, as all do that exist.

A downgrade revokes the grants that have an end: the version before knows none and would let
them count for as long as the conversation is there. A main conversation stays, as an
ordinary chat. The tables' owner runs this, whom their row-level security does not hold, so it
is every organisation's.

Revision ID: 0202
Revises: 0201
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "0202"
down_revision: str | None = "0201"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute(
        "ALTER TABLE chat_session ADD COLUMN IF NOT EXISTS main boolean NOT NULL DEFAULT false"
    )
    op.execute("ALTER TABLE chat_session DROP CONSTRAINT IF EXISTS ck_chat_session_main")
    op.execute(
        "ALTER TABLE chat_session ADD CONSTRAINT ck_chat_session_main "
        "CHECK (NOT main OR (kind = 'chat' AND NOT temporary))"
    )
    op.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS uq_chat_session_main "
        "ON chat_session (tenant_id, member_id) WHERE main"
    )
    op.execute("ALTER TABLE direct_access_grant ADD COLUMN IF NOT EXISTS expires_at timestamptz")


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute(
        "UPDATE direct_access_grant SET revoked_at = LEAST(expires_at, now()) "
        "WHERE expires_at IS NOT NULL AND revoked_at IS NULL"
    )
    op.execute("ALTER TABLE direct_access_grant DROP COLUMN IF EXISTS expires_at")
    op.execute("DROP INDEX IF EXISTS uq_chat_session_main")
    op.execute("ALTER TABLE chat_session DROP CONSTRAINT IF EXISTS ck_chat_session_main")
    op.execute("ALTER TABLE chat_session DROP COLUMN IF EXISTS main")

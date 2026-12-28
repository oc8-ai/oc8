"""Chats beside a member's own appointments and mails (`oc8.world.own`).

Only the check on the kind of an entry changes. Who sees a row stays as in 0197.

A downgrade deletes the chats with the people they name: they are fetched again, and the
older check would refuse them. The feeds of Teams go as well: the version before has none,
and would tell their members for good that an account does not answer. The tables' owner
runs this, whom their row-level security does not hold (0197), so it is every member's.

Revision ID: 0199
Revises: 0198
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "0199"
down_revision: str | None = "0198"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def _allow(kinds: str) -> None:
    op.execute("ALTER TABLE world_own_entry DROP CONSTRAINT IF EXISTS ck_world_own_entry_kind")
    op.execute(
        "ALTER TABLE world_own_entry ADD CONSTRAINT ck_world_own_entry_kind "
        f"CHECK (kind IN ({kinds}))"
    )


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    _allow("'appointment','mail','chat'")


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    # By its name (of the capa microsoft365): one that was only offered, or has no chats, is
    # told by nothing else in its row.
    op.execute(
        "DELETE FROM world_own_source s USING oauth_connection o "
        "WHERE o.id = s.oauth_connection_id AND o.provider = 'microsoft' AND s.feed = 'teams'"
    )
    op.execute("DELETE FROM world_own_entry WHERE kind = 'chat'")
    _allow("'appointment','mail'")

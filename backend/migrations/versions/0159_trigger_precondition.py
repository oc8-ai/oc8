"""trigger gains `precondition`: an event trigger's "Only start if ..." text,
judged by `oc8.decide` on each event's summary before the run starts
(`oc8.events.sources.precondition_holds`). NULL is no condition.

event_source_cursor gains `skipped_event_keys`: the idempotency keys of the
latest events the precondition skipped, so a source that hands one back is
not asked about or fired again -- a skip starts no run whose key would say so.

Revision ID: 0159
Revises: 0158
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "0159"
down_revision: str | None = "0158"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute("ALTER TABLE trigger ADD COLUMN IF NOT EXISTS precondition text")
    op.execute(
        "ALTER TABLE event_source_cursor ADD COLUMN IF NOT EXISTS "
        "skipped_event_keys jsonb NOT NULL DEFAULT '[]'::jsonb"
    )


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute("ALTER TABLE event_source_cursor DROP COLUMN IF EXISTS skipped_event_keys")
    op.execute("ALTER TABLE trigger DROP COLUMN IF EXISTS precondition")

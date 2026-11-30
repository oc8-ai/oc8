"""Keep the provider's token counts beside the counted ones (token weights).

A deployment may register a weight per model (`oc8.metering.weights`), and a
call that model answered is then booked with `ceil(tokens * weight)` in
`token_usage_record.tokens_in` / `tokens_out` -- the columns every limit
sums. Cost is price x tokens actually sent, so a weighted row also needs what
the provider counted: `raw_tokens_in` / `raw_tokens_out`.

Nullable, no default and no backfill, so adding them is a catalogue-only
change that rewrites nothing in a table with one row per model call. NULL
means "the same as the counted column": every row written before this
revision, and every later call at weight 1. Readers that need the provider's
counts use `coalesce(raw_tokens_in, tokens_in)`.

No index, grant or policy changes: the columns are read only next to
`tokens_in`/`tokens_out` in queries that already filter by tenant and time,
and the table's row-level security and its INSERT/SELECT-only grant to the
runtime role (migration 0001) cover new columns as they are.

Downgrading drops the columns and with them the provider's counts of every
weighted call; cost for those rows would then be computed from the weighted
numbers.

Revision ID: 0149
Revises: 0148
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "0149"
down_revision: str | None = "0148"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# Literals, never the model's names: a later rename must not change what this
# historical revision does.
_TABLE = "token_usage_record"
_COLUMNS = ("raw_tokens_in", "raw_tokens_out")


def upgrade() -> None:
    # Fail a blocked DDL fast instead of queueing every later insert behind
    # it. Retry the deploy.
    op.execute("SET LOCAL lock_timeout = '5s'")
    for column in _COLUMNS:
        op.execute(f"ALTER TABLE {_TABLE} ADD COLUMN IF NOT EXISTS {column} bigint")


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    for column in _COLUMNS:
        op.execute(f"ALTER TABLE {_TABLE} DROP COLUMN IF EXISTS {column}")

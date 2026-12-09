"""agent_batch can belong to a flow: a for-each stage runs its items as a
batch. `flow_run_id` (indexed: the flow finds its stage's batch, and a batch
ending finds its flow) and `flow_stage_id` say which run and stage; a flow
batch has no uploaded file, so `source_key`, `source_filename` and
`source_content_type` become nullable.

Downgrading deletes the flow batches and their rows first (they cannot exist
without a flow, nor without a file once the columns are required again), then
drops the flow columns and makes the source columns required.

Revision ID: 0167
Revises: 0166
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "0167"
down_revision: str | None = "0166"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_SOURCE_COLUMNS = ("source_key", "source_filename", "source_content_type")


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute("ALTER TABLE agent_batch ADD COLUMN IF NOT EXISTS flow_run_id uuid")
    op.execute("ALTER TABLE agent_batch ADD COLUMN IF NOT EXISTS flow_stage_id text")
    op.execute("CREATE INDEX IF NOT EXISTS ix_agent_batch_flow_run_id ON agent_batch (flow_run_id)")
    for column in _SOURCE_COLUMNS:
        op.execute(f"ALTER TABLE agent_batch ALTER COLUMN {column} DROP NOT NULL")


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    # A batch without a file (a flow's) cannot stay once the file is required.
    no_file = " OR ".join(f"{column} IS NULL" for column in _SOURCE_COLUMNS)
    flow = (
        "DO $$ BEGIN "
        "IF EXISTS (SELECT 1 FROM information_schema.columns "
        "WHERE table_schema = current_schema() AND table_name = 'agent_batch' "
        "AND column_name = 'flow_run_id') THEN "
        "EXECUTE 'DELETE FROM agent_batch_row WHERE batch_id IN "
        "(SELECT id FROM agent_batch WHERE flow_run_id IS NOT NULL)'; "
        "EXECUTE 'DELETE FROM agent_batch WHERE flow_run_id IS NOT NULL'; "
        "END IF; END $$"
    )
    op.execute(flow)
    op.execute(
        "DELETE FROM agent_batch_row WHERE batch_id IN "
        f"(SELECT id FROM agent_batch WHERE {no_file})"
    )
    op.execute(f"DELETE FROM agent_batch WHERE {no_file}")
    op.execute("DROP INDEX IF EXISTS ix_agent_batch_flow_run_id")
    op.execute("ALTER TABLE agent_batch DROP COLUMN IF EXISTS flow_stage_id")
    op.execute("ALTER TABLE agent_batch DROP COLUMN IF EXISTS flow_run_id")
    for column in _SOURCE_COLUMNS:
        op.execute(f"ALTER TABLE agent_batch ALTER COLUMN {column} SET NOT NULL")

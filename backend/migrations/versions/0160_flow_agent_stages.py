"""Flows run agent and approval stages.

- `flow_run.started_by` (the member who started the run; agent stages are
  re-checked against their reach) and the status `rejected` (an approval or
  handoff stage the flow does not continue past).
- `agent_run.source` gains `flow`.
- `approval_request.agent_id` becomes nullable: an approval card raised by a
  flow stage has no agent. The new CHECK `ck_approval_request_agent` allows
  that for `flow_approval` only, so every other approval still names its agent.

No new table, so no new row-level security. Downgrading removes the flow runs
and agentless approvals the old schema cannot hold and maps `rejected` flow
runs to `completed`.

Revision ID: 0160
Revises: 0159
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "0160"
down_revision: str | None = "0159"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_SOURCES = (
    "'manual','cron','event','webhook','delegation','decision','handoff','chat','rehearsal','batch'"
)
_FLOW_STATUSES = "'running','completed','failed','suspended','cancelled'"


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute("ALTER TABLE flow_run ADD COLUMN IF NOT EXISTS started_by uuid")
    op.execute("ALTER TABLE flow_run DROP CONSTRAINT IF EXISTS ck_flow_run_status")
    op.execute(
        "ALTER TABLE flow_run ADD CONSTRAINT ck_flow_run_status "
        f"CHECK (status IN ({_FLOW_STATUSES},'rejected'))"
    )
    op.execute("ALTER TABLE agent_run DROP CONSTRAINT IF EXISTS ck_agent_run_source")
    op.execute(
        "ALTER TABLE agent_run ADD CONSTRAINT ck_agent_run_source "
        f"CHECK (source IN ({_SOURCES},'flow'))"
    )
    op.execute("ALTER TABLE approval_request ALTER COLUMN agent_id DROP NOT NULL")
    op.execute("ALTER TABLE approval_request DROP CONSTRAINT IF EXISTS ck_approval_request_agent")
    op.execute(
        "ALTER TABLE approval_request ADD CONSTRAINT ck_approval_request_agent "
        "CHECK (agent_id IS NOT NULL OR action_type = 'flow_approval')"
    )


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute("DELETE FROM approval_request WHERE agent_id IS NULL")
    op.execute("ALTER TABLE approval_request DROP CONSTRAINT IF EXISTS ck_approval_request_agent")
    op.execute("ALTER TABLE approval_request ALTER COLUMN agent_id SET NOT NULL")
    op.execute("DELETE FROM agent_run WHERE source = 'flow'")
    op.execute("ALTER TABLE agent_run DROP CONSTRAINT IF EXISTS ck_agent_run_source")
    op.execute(
        f"ALTER TABLE agent_run ADD CONSTRAINT ck_agent_run_source CHECK (source IN ({_SOURCES}))"
    )
    op.execute("UPDATE flow_run SET status = 'completed' WHERE status = 'rejected'")
    op.execute("ALTER TABLE flow_run DROP CONSTRAINT IF EXISTS ck_flow_run_status")
    op.execute(
        "ALTER TABLE flow_run ADD CONSTRAINT ck_flow_run_status "
        f"CHECK (status IN ({_FLOW_STATUSES}))"
    )
    op.execute("ALTER TABLE flow_run DROP COLUMN IF EXISTS started_by")

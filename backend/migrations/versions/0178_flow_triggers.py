"""Flow triggers: a trigger may start a flow, and a flow run knows its trigger.

`trigger`:
* `flow_id` -- the flow a trigger starts (`oc8.collab.flow_triggers`). No
  foreign key, like `agent_id`: archiving a flow switches its triggers off.
* `agent_id` becomes nullable: a schedule or webhook names exactly one of
  `agent_id` / `flow_id`. A capa event trigger always names an agent -- for a
  flow target, the flow's agent that listens on the capa (its login, its
  owner confirmation, its fingerprint) -- so pollers and push handlers keep
  working on it unchanged. A flow's core finished-event
  (`event_source = 'core'`) has no listening agent and never a login. A
  follow-up (`chat_session_id`) never targets a flow.
* `task_text` becomes nullable: a flow target has start data instead. An
  agent target still needs one.
* Partial indexes: the triggers of a flow, and the core finished-events
  (`agent_run.finished` / `flow_run.finished`) by the agent or flow they
  listen to (`event_config->>'source_agent_id'` / `'source_flow_id'`).

`flow_run`:
* `trigger_key` -- what makes a trigger's start exactly-once, unique per
  tenant (`flow_triggers.start_flow_from_trigger`); NULL never dedupes.
* `started_by_trigger_id` -- the trigger that started the run; counts a
  trigger's open runs for its flood cap.
* `finished_at` -- when the run ended (`flow_engine.end_run`, a cancel),
  never moved by a later write to the row: the stable time the
  finished-event sweep reads (`collab.flow_finished`), with a partial index.

Downgrade LOSES DATA: every trigger with a `flow_id` is deleted (it cannot
satisfy NOT NULL `agent_id` / `task_text`, and kept as an agent trigger it
would start the listening agent with no task). Their poll cursors go with
them (ON DELETE CASCADE). The runs they started stay; only the two columns
recording how go.

Re-runnable: every step is guarded (IF NOT EXISTS / DROP IF EXISTS), so an
upgrade over a database stamped below 0178 converges.

Revision ID: 0178
Revises: 0177
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "0178"
down_revision: str | None = "0177"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


_TARGET_CHECK = (
    "(flow_id IS NULL AND agent_id IS NOT NULL AND task_text IS NOT NULL) "
    "OR (flow_id IS NOT NULL AND chat_session_id IS NULL AND ("
    "(kind IN ('cron','webhook') AND agent_id IS NULL) "
    "OR (kind = 'event' AND agent_id IS NOT NULL) "
    "OR (kind = 'event' AND event_source = 'core' AND agent_id IS NULL "
    "AND event_target_credential_id IS NULL AND event_target_oauth_connection_id IS NULL)))"
)


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute("ALTER TABLE trigger ADD COLUMN IF NOT EXISTS flow_id uuid")
    op.execute("ALTER TABLE trigger ALTER COLUMN agent_id DROP NOT NULL")
    op.execute("ALTER TABLE trigger ALTER COLUMN task_text DROP NOT NULL")
    op.execute("ALTER TABLE trigger DROP CONSTRAINT IF EXISTS ck_trigger_target")
    op.execute(f"ALTER TABLE trigger ADD CONSTRAINT ck_trigger_target CHECK ({_TARGET_CHECK})")
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_trigger_flow_id ON trigger (flow_id) "
        "WHERE flow_id IS NOT NULL"
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_trigger_core_source_agent ON trigger "
        "((event_config->>'source_agent_id')) "
        "WHERE event_source = 'core' AND event_type = 'agent_run.finished'"
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_trigger_core_source_flow ON trigger "
        "((event_config->>'source_flow_id')) "
        "WHERE event_source = 'core' AND event_type = 'flow_run.finished'"
    )

    op.execute("ALTER TABLE flow_run ADD COLUMN IF NOT EXISTS trigger_key text")
    op.execute("ALTER TABLE flow_run ADD COLUMN IF NOT EXISTS started_by_trigger_id uuid")
    op.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS uq_flow_run_trigger_key "
        "ON flow_run (tenant_id, trigger_key) "
        "WHERE trigger_key IS NOT NULL"
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_flow_run_started_by_trigger_id "
        "ON flow_run (started_by_trigger_id) "
        "WHERE started_by_trigger_id IS NOT NULL"
    )
    op.execute("ALTER TABLE flow_run ADD COLUMN IF NOT EXISTS finished_at timestamptz")
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_flow_run_finished_at "
        "ON flow_run (finished_at, id) "
        "WHERE finished_at IS NOT NULL"
    )


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute("DROP INDEX IF EXISTS ix_flow_run_finished_at")
    op.execute("ALTER TABLE flow_run DROP COLUMN IF EXISTS finished_at")
    op.execute("DROP INDEX IF EXISTS ix_flow_run_started_by_trigger_id")
    op.execute("DROP INDEX IF EXISTS uq_flow_run_trigger_key")
    op.execute("ALTER TABLE flow_run DROP COLUMN IF EXISTS started_by_trigger_id")
    op.execute("ALTER TABLE flow_run DROP COLUMN IF EXISTS trigger_key")

    # Data loss, by design: see the module docstring.
    op.execute("DELETE FROM trigger WHERE flow_id IS NOT NULL")
    op.execute("DROP INDEX IF EXISTS ix_trigger_core_source_flow")
    op.execute("DROP INDEX IF EXISTS ix_trigger_core_source_agent")
    op.execute("DROP INDEX IF EXISTS ix_trigger_flow_id")
    op.execute("ALTER TABLE trigger DROP CONSTRAINT IF EXISTS ck_trigger_target")
    op.execute("ALTER TABLE trigger ALTER COLUMN task_text SET NOT NULL")
    op.execute("ALTER TABLE trigger ALTER COLUMN agent_id SET NOT NULL")
    op.execute("ALTER TABLE trigger DROP COLUMN IF EXISTS flow_id")

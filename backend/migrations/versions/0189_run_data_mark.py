"""What the rights checks read of a run, beside its context.

`agent_run.context` also holds the run's transcript, and PostgreSQL unpacks all
of it to read one key. Every list over runs that read something did that for
every such run (`oc8.data_rights.results`).

- `agent_run.data_mark`: the few keys those checks read, as they stand in
  `context`, `{}` for a run that read nothing. A trigger writes it in the
  statement that writes `context`, whoever sends that, and overwrites whatever
  else is put there, so the two cannot disagree. It runs after 0186's
  (triggers of a row run by name), which may add entries to `context`.
- NULL is a run this has not come to, never one that read nothing: processes of
  the new version run before this is through, and after it broke off. They go by
  the context then (`oc8.data_rights.touched.run_mark`), right but slow.
- The runs there are get theirs a few at a time, each batch in a transaction of
  its own. Broken off, it goes on where it stopped when run again. A run that
  somebody holds is tried again for a while and then left: the next write of its
  context makes its mark.
- `ix_agent_run_data_mark` takes the place of `ix_agent_run_data_areas`, whose
  condition unpacked the context at every write of a run.
- `ix_activity_event_tenant_ts`: the activity feed reads the newest lines first.
- Indexes are built and dropped CONCURRENTLY.

Revision ID: 0189
Revises: 0188
"""

from __future__ import annotations

import logging
import time
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0189"
down_revision: str | None = "0188"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_INDEX = "ix_agent_run_data_mark"
_NEW_INDEX = (
    f"{_INDEX} ON agent_run (tenant_id, agent_id) WHERE data_mark IS DISTINCT FROM '{{}}'::jsonb"
)
_OLD_INDEX = "ix_agent_run_data_areas"
_OLD_INDEX_ON = f"{_OLD_INDEX} ON agent_run (tenant_id, agent_id) WHERE context ? 'data_areas'"
_FEED_INDEX = "ix_activity_event_tenant_ts"
_FEED_INDEX_ON = f"{_FEED_INDEX} ON activity_event (tenant_id, ts DESC, id DESC)"
_BATCH = 100
#: How long runs that somebody holds are waited for, in seconds.
_PATIENCE = 60.0

log = logging.getLogger("alembic.runtime.migration")


def _build(name: str, definition: str) -> None:
    """An INVALID leftover of a build that failed is dropped first: `IF NOT
    EXISTS` would keep it for good. Outside a transaction."""
    invalid = (
        op.get_bind()
        .execute(
            sa.text(
                "SELECT 1 FROM pg_index i JOIN pg_class c ON c.oid = i.indexrelid "
                "WHERE c.relname = :name AND NOT i.indisvalid"
            ),
            {"name": name},
        )
        .first()
    )
    if invalid is not None:
        op.execute(f"DROP INDEX CONCURRENTLY IF EXISTS {name}")
    op.execute(f"CREATE INDEX CONCURRENTLY IF NOT EXISTS {definition}")


def _mark_runs() -> None:
    """The trigger writes the mark: whatever this puts there is replaced."""
    bind = op.get_bind()
    without = sa.text("SELECT id FROM agent_run WHERE data_mark IS NULL")
    mark = sa.text(
        "UPDATE agent_run SET data_mark = '{}' WHERE id IN ("
        "SELECT id FROM agent_run WHERE id = ANY(:ids) AND data_mark IS NULL "
        "FOR UPDATE SKIP LOCKED)"
    )
    until = time.monotonic() + _PATIENCE
    while ids := list(bind.execute(without).scalars()):
        done = 0
        for start in range(0, len(ids), _BATCH):
            done += bind.execute(mark, {"ids": ids[start : start + _BATCH]}).rowcount
        if done < len(ids):
            if time.monotonic() > until:
                log.warning("0189: %s runs are held and keep no mark for now", len(ids) - done)
                return
            time.sleep(1)


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute("ALTER TABLE agent_run ADD COLUMN IF NOT EXISTS data_mark jsonb")
    op.execute("""
        CREATE OR REPLACE FUNCTION oc8_run_data_mark()
        RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
          IF NOT NEW.context ? 'data_areas' THEN
            NEW.data_mark := '{}';
            RETURN NEW;
          END IF;
          NEW.data_mark := (
            SELECT jsonb_object_agg(kept.key, NEW.context->kept.key)
            FROM unnest(ARRAY[
              'data_areas', 'data_areas_read_by', 'data_areas_unasked',
              'originating_operator', 'for_person', 'for_member', 'on_behalf_of',
              'acting_person_withheld', 'chat_session_id', 'trigger_id'
            ]) AS kept(key)
            WHERE NEW.context ? kept.key);
          RETURN NEW;
        END;
        $$
    """)
    op.execute("DROP TRIGGER IF EXISTS trg_agent_run_write_data_mark ON agent_run")
    op.execute(
        "CREATE TRIGGER trg_agent_run_write_data_mark "
        "BEFORE INSERT OR UPDATE OF context, data_mark ON agent_run FOR EACH ROW "
        "WHEN (NEW.data_mark IS DISTINCT FROM '{}'::jsonb OR NEW.context ? 'data_areas') "
        "EXECUTE FUNCTION oc8_run_data_mark()"
    )
    # Ends the transaction: from here on the trigger holds for everybody.
    with op.get_context().autocommit_block():
        op.execute("SET statement_timeout = 0")
        try:
            _mark_runs()
            _build(_INDEX, _NEW_INDEX)
            op.execute(f"DROP INDEX CONCURRENTLY IF EXISTS {_OLD_INDEX}")
            _build(_FEED_INDEX, _FEED_INDEX_ON)
        finally:
            op.execute("RESET statement_timeout")


def downgrade() -> None:
    with op.get_context().autocommit_block():
        op.execute("SET statement_timeout = 0")
        try:
            _build(_OLD_INDEX, _OLD_INDEX_ON)
            op.execute(f"DROP INDEX CONCURRENTLY IF EXISTS {_INDEX}")
            op.execute(f"DROP INDEX CONCURRENTLY IF EXISTS {_FEED_INDEX}")
        finally:
            op.execute("RESET statement_timeout")
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute("DROP TRIGGER IF EXISTS trg_agent_run_write_data_mark ON agent_run")
    op.execute("DROP FUNCTION IF EXISTS oc8_run_data_mark()")
    op.execute("ALTER TABLE agent_run DROP COLUMN IF EXISTS data_mark")

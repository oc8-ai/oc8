"""Data rights: releases, the review of existing agents, message webhooks.

- `data_area_release` and `agent_data_release`: what administrators released
  to a department, and through an agent (`oc8.models.data_rights`).
- `agent.data_rights_review_until`: every agent there is now keeps answering
  as before for 14 days, so that an administrator can decide. Oscar does not,
  and an agent made later has no date.
- `organization.data_rights_review_told_at` and `_reminded_at`: when the
  administrators were told of that review, and reminded, once each.
  `org_member.` the same two: when the person was, about agents of their own.
- `trigger.carries_messages`: a webhook that delivers what people wrote.
- `tool_invocation.account_id`: the login a stored result was made with. The
  ones there are stay without.
- `ix_agent_run_data_areas` is built CONCURRENTLY, in a step of its own before
  everything else, so nobody who writes a run waits for it -- as in 0179.
- `agent_run.context.data_areas` and `data_areas_read_by` are only ever added
  to: a trigger keeps the entries a write of the whole context leaves out
  (`oc8.data_rights.touched`). It takes a reader only for an entry the run
  holds, and lets an entry held without one stay read by nobody known: a
  reader alone would open the entry to whoever that agent is released to.
- `activity_event.run_id`: the run a feed line is about. Older lines have none.
- `file_attachment.data_rights`: what a run had read when it kept the file.
  Older files have none: their run says it.
- `data_board_batch.data_rights`: the same for the rows a run wrote to a
  dashboard. Older rows have none and stay visible.
- The connections of custom capas get the mark new ones are created with
  (`_custom_capa`); without it their system belongs to no data area. A
  downgrade leaves it: nothing older reads it.

Revision ID: 0186
Revises: 0185
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0186"
down_revision: str | None = "0185"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLES = ("data_area_release", "agent_data_release")
_TOLD = ("data_rights_review_told_at", "data_rights_review_reminded_at")
_TOLD_TABLES = ("organization", "org_member")


_INDEX = "ix_agent_run_data_areas"


def _build_index() -> None:
    """Outside the transaction, which this ends. An INVALID leftover of a build
    that failed is dropped: `IF NOT EXISTS` would keep it for good."""
    with op.get_context().autocommit_block():
        op.execute("SET statement_timeout = 0")
        try:
            invalid = (
                op.get_bind()
                .execute(
                    sa.text(
                        "SELECT 1 FROM pg_index i JOIN pg_class c ON c.oid = i.indexrelid "
                        "WHERE c.relname = :name AND NOT i.indisvalid"
                    ),
                    {"name": _INDEX},
                )
                .first()
            )
            if invalid is not None:
                op.execute(f"DROP INDEX CONCURRENTLY IF EXISTS {_INDEX}")
            op.execute(
                f"CREATE INDEX CONCURRENTLY IF NOT EXISTS {_INDEX} "
                "ON agent_run (tenant_id, agent_id) WHERE context ? 'data_areas'"
            )
        finally:
            op.execute("RESET statement_timeout")


def upgrade() -> None:
    _build_index()
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute("""
        CREATE TABLE IF NOT EXISTS data_area_release (
            id uuid PRIMARY KEY,
            tenant_id uuid NOT NULL,
            department_id uuid NOT NULL REFERENCES department(id) ON DELETE CASCADE,
            tool_key text NOT NULL,
            area text NOT NULL,
            released_by uuid,
            created_at timestamptz NOT NULL DEFAULT now(),
            CONSTRAINT uq_data_area_release UNIQUE (tenant_id, department_id, tool_key, area)
        )
    """)
    op.execute("""
        CREATE TABLE IF NOT EXISTS agent_data_release (
            id uuid PRIMARY KEY,
            tenant_id uuid NOT NULL,
            agent_id uuid NOT NULL REFERENCES agent(id) ON DELETE CASCADE,
            tool_key text NOT NULL,
            area text NOT NULL,
            department_id uuid REFERENCES department(id) ON DELETE CASCADE,
            audience text NOT NULL,
            released_by uuid,
            created_at timestamptz NOT NULL DEFAULT now(),
            CONSTRAINT ck_agent_data_release_audience CHECK (
                (audience = 'department' AND department_id IS NOT NULL)
                OR (audience = 'conversation' AND department_id IS NULL)
            ),
            CONSTRAINT uq_agent_data_release
                UNIQUE NULLS NOT DISTINCT (tenant_id, agent_id, tool_key, area, department_id)
        )
    """)
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_data_area_release_department_id "
        "ON data_area_release (department_id)"
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_agent_data_release_agent_id ON agent_data_release (agent_id)"
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_agent_data_release_department_id "
        "ON agent_data_release (department_id)"
    )
    for table in _TABLES:
        op.execute(f"CREATE INDEX IF NOT EXISTS ix_{table}_tenant_id ON {table} (tenant_id)")
        op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
        op.execute(f"""
            DO $$ BEGIN
                CREATE POLICY tenant_isolation ON {table}
                    USING (tenant_id = current_setting('app.tenant_id', true)::uuid)
                    WITH CHECK (tenant_id = current_setting('app.tenant_id', true)::uuid);
            EXCEPTION WHEN duplicate_object THEN NULL;
            END $$
        """)
        op.execute(f"""
            DO $$ BEGIN
              IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'oc8_app') THEN
                GRANT SELECT, INSERT, UPDATE, DELETE ON {table} TO oc8_app;
              END IF;
            END $$
        """)

    # Filled by the column's default as it is added, not by an update, which
    # would move every agent's `config_revision` and refuse the proposals held
    # for it. A second run fills nothing.
    op.execute(
        "ALTER TABLE agent ADD COLUMN IF NOT EXISTS data_rights_review_until timestamptz "
        "DEFAULT now() + interval '14 days'"
    )
    op.execute("ALTER TABLE agent ALTER COLUMN data_rights_review_until DROP DEFAULT")
    # The table is locked already, so nobody else writes past the trigger.
    op.execute("ALTER TABLE agent DISABLE TRIGGER trg_agent_copilot_config_revision")
    op.execute(
        "UPDATE agent SET data_rights_review_until = NULL "
        "WHERE is_tenant_assistant AND data_rights_review_until IS NOT NULL"
    )
    op.execute("ALTER TABLE agent ENABLE TRIGGER trg_agent_copilot_config_revision")

    for table in _TOLD_TABLES:
        for column in _TOLD:
            op.execute(f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS {column} timestamptz")

    op.execute(
        "ALTER TABLE trigger ADD COLUMN IF NOT EXISTS carries_messages boolean "
        "NOT NULL DEFAULT false"
    )
    op.execute("ALTER TABLE trigger DROP CONSTRAINT IF EXISTS ck_trigger_carries_messages")
    op.execute(
        "ALTER TABLE trigger ADD CONSTRAINT ck_trigger_carries_messages "
        "CHECK (NOT carries_messages OR kind = 'webhook')"
    )

    op.execute("ALTER TABLE tool_invocation ADD COLUMN IF NOT EXISTS account_id uuid")

    op.execute("""
        CREATE OR REPLACE FUNCTION oc8_keep_data_areas()
        RETURNS trigger LANGUAGE plpgsql AS $$
        DECLARE
          kept jsonb;
          list text;
          held jsonb;
          said jsonb;
          had jsonb;
        BEGIN
          FOREACH list IN ARRAY ARRAY['data_areas', 'data_areas_read_by'] LOOP
            IF jsonb_typeof(OLD.context->list) = 'array'
               AND NEW.context->list IS DISTINCT FROM OLD.context->list THEN
              kept := CASE WHEN jsonb_typeof(NEW.context->list) = 'array'
                      THEN NEW.context->list ELSE '[]'::jsonb END;
              NEW.context := NEW.context || jsonb_build_object(list, (
                SELECT jsonb_agg(DISTINCT e COLLATE "C" ORDER BY e COLLATE "C")
                FROM jsonb_array_elements_text((OLD.context->list) || kept) AS e));
            END IF;
          END LOOP;
          said := NEW.context->'data_areas_read_by';
          IF jsonb_typeof(said) = 'array'
             AND said IS DISTINCT FROM OLD.context->'data_areas_read_by' THEN
            held := CASE WHEN jsonb_typeof(OLD.context->'data_areas') = 'array'
                    THEN OLD.context->'data_areas' ELSE '[]'::jsonb END;
            had := CASE WHEN jsonb_typeof(OLD.context->'data_areas_read_by') = 'array'
                   THEN OLD.context->'data_areas_read_by' ELSE '[]'::jsonb END;
            -- `r` is "<agent id> <entry>"; the nil id is no known agent.
            SELECT jsonb_agg(DISTINCT r COLLATE "C" ORDER BY r COLLATE "C") INTO said FROM (
              SELECT r FROM jsonb_array_elements_text(said) AS r
              WHERE had ? r OR NEW.context->'data_areas' ? substr(r, strpos(r, ' ') + 1)
              UNION ALL
              SELECT '00000000-0000-0000-0000-000000000000 ' || e
              FROM (SELECT substr(r, strpos(r, ' ') + 1) AS e
                    FROM jsonb_array_elements_text(said) AS r) AS named
              WHERE held ? e AND NOT EXISTS (
                SELECT 1 FROM jsonb_array_elements_text(had) AS h
                WHERE substr(h, strpos(h, ' ') + 1) = e)
            ) AS allowed(r);
            NEW.context := CASE WHEN said IS NULL THEN NEW.context - 'data_areas_read_by'
              ELSE NEW.context || jsonb_build_object('data_areas_read_by', said) END;
          END IF;
          IF OLD.context ? 'data_areas_unasked' AND NOT NEW.context ? 'data_areas_unasked' THEN
            NEW.context := NEW.context || '{"data_areas_unasked": true}'::jsonb;
          END IF;
          RETURN NEW;
        END;
        $$
    """)
    op.execute("DROP TRIGGER IF EXISTS trg_agent_run_keep_data_areas ON agent_run")
    op.execute(
        "CREATE TRIGGER trg_agent_run_keep_data_areas BEFORE UPDATE OF context ON agent_run "
        "FOR EACH ROW WHEN (OLD.context ? 'data_areas' OR NEW.context ? 'data_areas_read_by') "
        "EXECUTE FUNCTION oc8_keep_data_areas()"
    )
    op.execute("ALTER TABLE activity_event ADD COLUMN IF NOT EXISTS run_id uuid")
    op.execute("ALTER TABLE file_attachment ADD COLUMN IF NOT EXISTS data_rights jsonb")
    op.execute("ALTER TABLE data_board_batch ADD COLUMN IF NOT EXISTS data_rights jsonb")

    op.execute("""
        UPDATE mcp_connection c
        SET config = c.config || '{"_custom_capa": true}'
        FROM capa p
        WHERE p.tenant_id = c.tenant_id
          AND p.name = c.config->>'_plugin_name'
          AND p.origin = 'custom'
    """)


def downgrade() -> None:
    with op.get_context().autocommit_block():
        op.execute(f"DROP INDEX CONCURRENTLY IF EXISTS {_INDEX}")
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute("ALTER TABLE data_board_batch DROP COLUMN IF EXISTS data_rights")
    op.execute("ALTER TABLE file_attachment DROP COLUMN IF EXISTS data_rights")
    op.execute("ALTER TABLE activity_event DROP COLUMN IF EXISTS run_id")
    op.execute("DROP TRIGGER IF EXISTS trg_agent_run_keep_data_areas ON agent_run")
    op.execute("DROP FUNCTION IF EXISTS oc8_keep_data_areas()")
    op.execute("ALTER TABLE tool_invocation DROP COLUMN IF EXISTS account_id")
    op.execute("ALTER TABLE trigger DROP CONSTRAINT IF EXISTS ck_trigger_carries_messages")
    op.execute("ALTER TABLE trigger DROP COLUMN IF EXISTS carries_messages")
    for table in _TOLD_TABLES:
        for column in _TOLD:
            op.execute(f"ALTER TABLE {table} DROP COLUMN IF EXISTS {column}")
    op.execute("ALTER TABLE agent DROP COLUMN IF EXISTS data_rights_review_until")
    for table in reversed(_TABLES):
        op.execute(f"DROP TABLE IF EXISTS {table}")

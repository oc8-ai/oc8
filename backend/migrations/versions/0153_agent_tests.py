"""Agent tests: cases, suite runs and results, `agent.test_gate`, and the
`rehearsal` run source.

An owner keeps test cases for an agent (`agent_test_case`, with who last
wrote its input and its expectation in `input_by` / `expectation_by`); a
suite run
(`agent_test_suite_run`) replays them against one agent configuration and
holds one verdict per case (`agent_test_result`). `agent.test_gate` says what
a failing suite does at publish ("warn" or "block"). A rehearsal run, the
run behind one case, gets its own `agent_run.source`.

Row-level security and grants as for the Copilot skill tables (0151).
Downgrading drops the three tables and the column, and removes rehearsal
runs so the old source check can be restored.

Revision ID: 0153
Revises: 0152
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0153"
down_revision: str | None = "0152"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLES = ("agent_test_case", "agent_test_suite_run", "agent_test_result")

#: Never a member's id: a writer nobody can be, so a rehearsal lends no
#: personal account to a case whose writer is unknown (fails closed).
_NOBODY = "00000000-0000-0000-0000-000000000000"

_SOURCES = "'manual','cron','event','webhook','delegation','decision','handoff','chat'"


def upgrade() -> None:
    op.execute("""
        CREATE TABLE IF NOT EXISTS agent_test_case (
            id uuid PRIMARY KEY,
            tenant_id uuid NOT NULL,
            agent_id uuid NOT NULL,
            title text NOT NULL,
            input text NOT NULL,
            expectation text NOT NULL,
            source text NOT NULL DEFAULT 'manual',
            source_message_id uuid,
            created_by uuid,
            input_by uuid,
            expectation_by uuid,
            archived_at timestamptz,
            created_at timestamptz NOT NULL DEFAULT now(),
            updated_at timestamptz NOT NULL DEFAULT now(),
            CONSTRAINT ck_agent_test_case_source CHECK (source IN ('manual','feedback'))
        )
    """)
    op.execute("""
        CREATE TABLE IF NOT EXISTS agent_test_suite_run (
            id uuid PRIMARY KEY,
            tenant_id uuid NOT NULL,
            agent_id uuid NOT NULL,
            agent_version_id uuid,
            payload jsonb NOT NULL DEFAULT '{}'::jsonb,
            payload_hash bytea NOT NULL,
            trigger text NOT NULL DEFAULT 'manual',
            state text NOT NULL DEFAULT 'queued',
            passed integer NOT NULL DEFAULT 0,
            failed integer NOT NULL DEFAULT 0,
            errored integer NOT NULL DEFAULT 0,
            tokens_in integer NOT NULL DEFAULT 0,
            tokens_out integer NOT NULL DEFAULT 0,
            started_by uuid,
            started_at timestamptz NOT NULL DEFAULT now(),
            finished_at timestamptz,
            CONSTRAINT ck_agent_test_suite_run_trigger CHECK (trigger IN ('manual','publish')),
            CONSTRAINT ck_agent_test_suite_run_state
                CHECK (state IN ('queued','running','done','failed'))
        )
    """)
    op.execute("""
        CREATE TABLE IF NOT EXISTS agent_test_result (
            id uuid PRIMARY KEY,
            tenant_id uuid NOT NULL,
            suite_run_id uuid NOT NULL,
            case_id uuid NOT NULL,
            agent_run_id uuid,
            verdict text NOT NULL DEFAULT 'pending',
            reason text,
            created_at timestamptz NOT NULL DEFAULT now(),
            updated_at timestamptz NOT NULL DEFAULT now(),
            CONSTRAINT uq_agent_test_result_suite_case UNIQUE (suite_run_id, case_id),
            CONSTRAINT ck_agent_test_result_verdict
                CHECK (verdict IN ('pending','pass','fail','error'))
        )
    """)
    _writers()
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_agent_test_case_agent_id ON agent_test_case (agent_id)"
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_agent_test_suite_run_agent_id "
        "ON agent_test_suite_run (agent_id)"
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_agent_test_result_suite_run_id "
        "ON agent_test_result (suite_run_id)"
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
        # A database restored from a dump has no default privileges (0113).
        op.execute(f"""
            DO $$ BEGIN
              IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'oc8_app') THEN
                GRANT SELECT, INSERT, UPDATE, DELETE ON {table} TO oc8_app;
              END IF;
            END $$
        """)

    op.execute("ALTER TABLE agent ADD COLUMN IF NOT EXISTS test_gate text NOT NULL DEFAULT 'warn'")
    op.execute("ALTER TABLE agent DROP CONSTRAINT IF EXISTS ck_agent_test_gate")
    op.execute(
        "ALTER TABLE agent ADD CONSTRAINT ck_agent_test_gate CHECK (test_gate IN ('warn','block'))"
    )

    op.execute("ALTER TABLE agent_run DROP CONSTRAINT IF EXISTS ck_agent_run_source")
    op.execute(
        "ALTER TABLE agent_run ADD CONSTRAINT ck_agent_run_source "
        f"CHECK (source IN ({_SOURCES},'rehearsal'))"
    )


def _writers() -> None:
    """Who last wrote each case's input and expectation: a rehearsal lends the
    suite starter's personal accounts only to a case whose input and
    expectation are both theirs.

    A table made by an earlier draft of this revision lacks the columns. One
    draft kept `content_by` (who last wrote the input OR the expectation),
    which cannot say who wrote which: a row keeps its creator only where
    that was the creator anyway, and gets nobody otherwise (fails closed).
    Without it, the creator -- a fresh table has no rows."""
    for column in ("input_by", "expectation_by"):
        op.execute(f"ALTER TABLE agent_test_case ADD COLUMN IF NOT EXISTS {column} uuid")
    had_content_by = op.get_bind().scalar(
        sa.text(
            "SELECT EXISTS (SELECT 1 FROM information_schema.columns "
            "WHERE table_schema = current_schema() AND table_name = 'agent_test_case' "
            "AND column_name = 'content_by')"
        )
    )
    for column in ("input_by", "expectation_by"):
        if had_content_by:
            op.execute(
                f"UPDATE agent_test_case SET {column} = CASE "
                f"WHEN content_by = created_by THEN created_by ELSE '{_NOBODY}'::uuid END "
                f"WHERE {column} IS NULL"
            )
        else:
            op.execute(f"UPDATE agent_test_case SET {column} = created_by WHERE {column} IS NULL")
        op.execute(
            f"UPDATE agent_test_case SET {column} = '{_NOBODY}'::uuid WHERE {column} IS NULL"
        )
        op.execute(f"ALTER TABLE agent_test_case ALTER COLUMN {column} SET NOT NULL")
    op.execute("ALTER TABLE agent_test_case DROP COLUMN IF EXISTS content_by")


def downgrade() -> None:
    op.execute("DELETE FROM agent_run WHERE source = 'rehearsal'")
    op.execute("ALTER TABLE agent_run DROP CONSTRAINT IF EXISTS ck_agent_run_source")
    op.execute(
        f"ALTER TABLE agent_run ADD CONSTRAINT ck_agent_run_source CHECK (source IN ({_SOURCES}))"
    )
    op.execute("ALTER TABLE agent DROP CONSTRAINT IF EXISTS ck_agent_test_gate")
    op.execute("ALTER TABLE agent DROP COLUMN IF EXISTS test_gate")
    # Dropped with their table below; named so a partial downgrade leaves none.
    for column in ("input_by", "expectation_by", "content_by"):
        op.execute(f"ALTER TABLE IF EXISTS agent_test_case DROP COLUMN IF EXISTS {column}")
    for table in reversed(_TABLES):
        op.execute(f"DROP TABLE IF EXISTS {table}")

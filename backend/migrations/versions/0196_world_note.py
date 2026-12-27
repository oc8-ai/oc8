"""Notes that people and agents write at a record of the map (`oc8.world.notes`).

A note names its record as a correction does (`world_correction`): it stays when the
system is switched off, and is there again with the record. It is of a person or of an
agent. When these are deleted, or the run it was written in, the note stays and the
column that named them is empty; `by_agent` still says which of the two it was, and
`data_rights` what the run had read. The partial indexes are what those deletes read.

No statistics on the tenant, as for the other tables of the map (0195).

`agent_run.says_private_words`: whether the entries of what a run read would say that it
holds words out of a private conversation. The runs there are, and those a process of the
version before still makes, have NULL: nothing is noted out of them.

The table is new and empty; a downgrade drops it with its notes.

Revision ID: 0196
Revises: 0195
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "0196"
down_revision: str | None = "0195"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_INDEXES = {
    "ix_world_note_tenant_id": "(tenant_id)",
    "ix_world_note_record": (
        "(tenant_id, system_key, target, entity, record_id, created_at DESC, id DESC)"
    ),
    "ix_world_note_member_id": "(member_id) WHERE member_id IS NOT NULL",
    "ix_world_note_agent_id": "(agent_id) WHERE agent_id IS NOT NULL",
    "ix_world_note_run_id": "(run_id) WHERE run_id IS NOT NULL",
}


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute("ALTER TABLE agent_run ADD COLUMN IF NOT EXISTS says_private_words boolean")
    op.execute("""
        CREATE TABLE IF NOT EXISTS world_note (
            id uuid PRIMARY KEY,
            tenant_id uuid NOT NULL,
            system_key text NOT NULL,
            target text NOT NULL,
            entity text NOT NULL,
            record_id text NOT NULL,
            text text NOT NULL,
            by_agent boolean NOT NULL,
            member_id uuid REFERENCES org_member(id) ON DELETE SET NULL,
            agent_id uuid REFERENCES agent(id) ON DELETE SET NULL,
            run_id uuid REFERENCES agent_run(id) ON DELETE SET NULL,
            data_rights jsonb,
            created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
            CONSTRAINT ck_world_note_text CHECK (char_length(text) BETWEEN 1 AND 1000),
            CONSTRAINT ck_world_note_author CHECK (
                CASE WHEN by_agent THEN member_id IS NULL
                ELSE agent_id IS NULL AND run_id IS NULL AND data_rights IS NULL END
            )
        )
    """)
    for name, on in _INDEXES.items():
        op.execute(f"CREATE INDEX IF NOT EXISTS {name} ON world_note {on}")
    op.execute("ALTER TABLE world_note ALTER COLUMN tenant_id SET STATISTICS 0")
    op.execute("ALTER TABLE world_note ENABLE ROW LEVEL SECURITY")
    op.execute("""
        DO $$ BEGIN
            CREATE POLICY tenant_isolation ON world_note
                USING (tenant_id = current_setting('app.tenant_id', true)::uuid)
                WITH CHECK (tenant_id = current_setting('app.tenant_id', true)::uuid);
        EXCEPTION WHEN duplicate_object THEN NULL;
        END $$
    """)
    op.execute("""
        DO $$ BEGIN
          IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'oc8_app') THEN
            GRANT SELECT, INSERT, UPDATE, DELETE ON world_note TO oc8_app;
          END IF;
        END $$
    """)


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute("DROP TABLE IF EXISTS world_note")
    op.execute("ALTER TABLE agent_run DROP COLUMN IF EXISTS says_private_words")

"""Who's who: the people of the company directory (`oc8.directory`).

A row of `directory_person` is typed by an administrator (`hand`) or fetched from the
directory of the company; `there` is its id there. `directory_hidden` has the ids of
hidden persons, until an administrator shows them again (`oc8.directory.hiding`).
`directory_source` is how far fetching is, one row of an organisation
(`oc8.directory.source`).

No statistics on the tenant, as for the tables of the map (0195): one that has just
filled its directory would be taken for one with no people.

The tables are new and empty; a downgrade drops them with their people. It also switches
the directory off: who was hidden is not known any more.

Revision ID: 0200
Revises: 0198
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Final

from alembic import op

revision: str = "0200"
down_revision: str | None = "0198"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLES: Final = ("directory_person", "directory_hidden", "directory_source")


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute("""
        CREATE TABLE IF NOT EXISTS directory_person (
            id uuid PRIMARY KEY,
            tenant_id uuid NOT NULL,
            source text NOT NULL,
            there text NOT NULL,
            name text NOT NULL,
            department text,
            job_title text,
            member_id uuid REFERENCES org_member(id) ON DELETE SET NULL,
            CONSTRAINT uq_directory_person_there UNIQUE (tenant_id, source, there),
            CONSTRAINT ck_directory_person_source CHECK (source IN ('hand','microsoft')),
            CONSTRAINT ck_directory_person_name CHECK (char_length(name) BETWEEN 1 AND 200),
            CONSTRAINT ck_directory_person_department CHECK (
                char_length(department) BETWEEN 1 AND 200
            ),
            CONSTRAINT ck_directory_person_job_title CHECK (
                char_length(job_title) BETWEEN 1 AND 200
            )
        )
    """)
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_directory_person_member_id "
        "ON directory_person (member_id) WHERE member_id IS NOT NULL"
    )
    op.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS uq_directory_person_typed_member "
        "ON directory_person (tenant_id, member_id) "
        "WHERE source = 'hand' AND member_id IS NOT NULL"
    )
    op.execute("""
        CREATE TABLE IF NOT EXISTS directory_hidden (
            id uuid PRIMARY KEY,
            tenant_id uuid NOT NULL,
            key text NOT NULL,
            member_id uuid,
            CONSTRAINT uq_directory_hidden_key UNIQUE (tenant_id, key)
        )
    """)
    op.execute("""
        CREATE TABLE IF NOT EXISTS directory_source (
            id uuid PRIMARY KEY,
            tenant_id uuid NOT NULL,
            login_id uuid NOT NULL,
            place text NOT NULL,
            state text NOT NULL,
            read_at timestamptz,
            next_at timestamptz,
            claim uuid,
            claimed_until timestamptz,
            failures integer NOT NULL DEFAULT 0,
            found integer,
            accepted integer,
            CONSTRAINT uq_directory_source_tenant UNIQUE (tenant_id),
            CONSTRAINT ck_directory_source_state CHECK (
                state IN ('waiting','ready','needs_consent','asks','failed')
            )
        )
    """)
    for table in _TABLES:
        op.execute(f"CREATE INDEX IF NOT EXISTS ix_{table}_tenant_id ON {table} (tenant_id)")
        op.execute(f"ALTER TABLE {table} ALTER COLUMN tenant_id SET STATISTICS 0")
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


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute(
        "UPDATE organization SET settings = settings - 'directory' WHERE settings ? 'directory'"
    )
    for table in _TABLES:
        op.execute(f"DROP TABLE IF EXISTS {table}")

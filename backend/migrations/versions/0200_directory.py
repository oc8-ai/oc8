"""Who is who: the people of the company directory (`oc8.directory`).

A row is typed by an administrator (`hand`) or fetched from the directory of the
company; `there` is its id there. A fetched one that is hidden may have lost its name:
it only says that this person is not to be shown (`oc8.directory.store`), with every
address and member it was known by since.

No statistics on the tenant, as for the tables of the map (0195): one that has just
filled its directory would be taken for one with no people.

The table is new and empty; a downgrade drops it with its people.

Revision ID: 0200
Revises: 0199
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "0200"
down_revision: str | None = "0199"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute("""
        CREATE TABLE IF NOT EXISTS directory_person (
            id uuid PRIMARY KEY,
            tenant_id uuid NOT NULL,
            source text NOT NULL,
            there text NOT NULL,
            name text,
            department text,
            job_title text,
            member_id uuid REFERENCES org_member(id) ON DELETE SET NULL,
            mail text,
            hidden boolean NOT NULL DEFAULT false,
            former_mails text[] NOT NULL DEFAULT '{}',
            former_member_ids uuid[] NOT NULL DEFAULT '{}',
            CONSTRAINT uq_directory_person_there UNIQUE (tenant_id, source, there),
            CONSTRAINT ck_directory_person_source CHECK (source IN ('hand','microsoft')),
            CONSTRAINT ck_directory_person_name CHECK (
                char_length(name) BETWEEN 1 AND 200
                AND (name IS NOT NULL OR (source <> 'hand' AND hidden))
            ),
            CONSTRAINT ck_directory_person_department CHECK (
                char_length(department) BETWEEN 1 AND 200
            ),
            CONSTRAINT ck_directory_person_job_title CHECK (
                char_length(job_title) BETWEEN 1 AND 200
            )
        )
    """)
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_directory_person_tenant_id ON directory_person (tenant_id)"
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_directory_person_member_id "
        "ON directory_person (member_id) WHERE member_id IS NOT NULL"
    )
    op.execute("ALTER TABLE directory_person ALTER COLUMN tenant_id SET STATISTICS 0")
    op.execute("ALTER TABLE directory_person ENABLE ROW LEVEL SECURITY")
    op.execute("""
        DO $$ BEGIN
            CREATE POLICY tenant_isolation ON directory_person
                USING (tenant_id = current_setting('app.tenant_id', true)::uuid)
                WITH CHECK (tenant_id = current_setting('app.tenant_id', true)::uuid);
        EXCEPTION WHEN duplicate_object THEN NULL;
        END $$
    """)
    op.execute("""
        DO $$ BEGIN
          IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'oc8_app') THEN
            GRANT SELECT, INSERT, UPDATE, DELETE ON directory_person TO oc8_app;
          END IF;
        END $$
    """)


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute("DROP TABLE IF EXISTS directory_person")

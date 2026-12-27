"""Who is who: the people of the company directory (`oc8.directory`).

A row of `directory_person` is typed by an administrator (`hand`) or fetched from the
directory of the company; `there` is its id there. `directory_hidden` has every key a
hidden person was ever known by, until an administrator shows them again
(`oc8.directory.hiding`).

A member's address is written in many places, so a trigger keeps the old and the new one
of who is hidden, by either or by themselves. It costs one look at an index, and only when
the address changes.

No statistics on the tenant, as for the tables of the map (0195): one that has just
filled its directory would be taken for one with no people.

The tables are new and empty; a downgrade drops them with their people.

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

_TABLES: Final = ("directory_person", "directory_hidden")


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
            mail text,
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
    op.execute("""
        CREATE TABLE IF NOT EXISTS directory_hidden (
            id uuid PRIMARY KEY,
            tenant_id uuid NOT NULL,
            person uuid NOT NULL,
            key text NOT NULL,
            CONSTRAINT uq_directory_hidden_key UNIQUE (tenant_id, key)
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

    op.execute("""
        CREATE OR REPLACE FUNCTION oc8_keep_member_hidden()
        RETURNS trigger LANGUAGE plpgsql AS $$
        DECLARE
          theirs text[] := ARRAY[
            'member:' || NEW.id,
            'mail:' || nullif(lower(btrim(OLD.email)), ''),
            'mail:' || nullif(lower(btrim(NEW.email)), '')
          ];
          who uuid;
        BEGIN
          SELECT h.person INTO who FROM directory_hidden h
            WHERE h.tenant_id = NEW.tenant_id AND h.key = ANY(theirs)
            ORDER BY h.person LIMIT 1;
          IF who IS NOT NULL THEN
            INSERT INTO directory_hidden (id, tenant_id, person, key)
              SELECT gen_random_uuid(), NEW.tenant_id, who, one
              FROM unnest(theirs) one WHERE one IS NOT NULL
              ON CONFLICT ON CONSTRAINT uq_directory_hidden_key DO NOTHING;
          END IF;
          RETURN NULL;
        END $$
    """)
    op.execute("DROP TRIGGER IF EXISTS trg_org_member_keep_hidden ON org_member")
    op.execute(
        "CREATE TRIGGER trg_org_member_keep_hidden AFTER UPDATE OF email ON org_member "
        "FOR EACH ROW WHEN (OLD.email IS DISTINCT FROM NEW.email) "
        "EXECUTE FUNCTION oc8_keep_member_hidden()"
    )


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute("DROP TRIGGER IF EXISTS trg_org_member_keep_hidden ON org_member")
    op.execute("DROP FUNCTION IF EXISTS oc8_keep_member_hidden()")
    for table in _TABLES:
        op.execute(f"DROP TABLE IF EXISTS {table}")

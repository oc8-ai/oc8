"""Members' own appointments and mails (`oc8.world.own`).

Three tables of their own beside the map: whose feed it is, the entries, and the people
these name. Everything goes with the member and with the login it was read with. What is
below another row has the same member, by the foreign key: a row below somebody else's is
refused as one below none.

The first policies that ask for the member too. `app.member_id` is set for one transaction
(`db.session.bind_member`). It is missing in a session that never had it and empty after
the transaction that did, and `nullif` makes no member of either: no row is seen or
written then. As everywhere no FORCE, so the cascades and the removal of an organisation,
which run as the owner of the tables, reach every row.

No statistics on the tenant, as for the tables of the map (0195).

The tables are new and empty; a downgrade drops them with what was fetched.

Revision ID: 0197
Revises: 0196
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "0197"
down_revision: str | None = "0196"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

#: Parents first.
_TABLES = {
    "world_own_source": """
        id uuid PRIMARY KEY,
        tenant_id uuid NOT NULL,
        member_id uuid NOT NULL REFERENCES org_member(id) ON DELETE CASCADE,
        oauth_connection_id uuid REFERENCES oauth_connection(id) ON DELETE CASCADE,
        credential_id uuid REFERENCES credential(id) ON DELETE CASCADE,
        feed text NOT NULL,
        account text NOT NULL,
        state text NOT NULL DEFAULT 'offered',
        problem text,
        token jsonb,
        next_at timestamptz,
        claimed_until timestamptz,
        read_at timestamptz,
        CONSTRAINT uq_world_own_source_member UNIQUE (id, member_id),
        CONSTRAINT uq_world_own_source_oauth UNIQUE (oauth_connection_id, member_id, feed),
        CONSTRAINT uq_world_own_source_credential UNIQUE (credential_id, member_id, feed),
        CONSTRAINT ck_world_own_source_one_login CHECK (
            num_nonnulls(oauth_connection_id, credential_id) = 1
        ),
        CONSTRAINT ck_world_own_source_state CHECK (
            state IN ('offered','filling','live','paused','off')
        )
    """,
    "world_own_entry": """
        id uuid PRIMARY KEY,
        tenant_id uuid NOT NULL,
        member_id uuid NOT NULL REFERENCES org_member(id) ON DELETE CASCADE,
        source_id uuid NOT NULL,
        kind text NOT NULL,
        there text NOT NULL,
        title text NOT NULL,
        starts_at timestamptz NOT NULL,
        ends_at timestamptz,
        all_day boolean NOT NULL DEFAULT false,
        place text,
        outgoing boolean NOT NULL DEFAULT false,
        thread text,
        url text,
        cancelled boolean NOT NULL DEFAULT false,
        reading integer NOT NULL DEFAULT 0,
        CONSTRAINT fk_world_own_entry_source FOREIGN KEY (source_id, member_id)
            REFERENCES world_own_source (id, member_id) ON DELETE CASCADE,
        CONSTRAINT uq_world_own_entry_member UNIQUE (id, member_id),
        CONSTRAINT uq_world_own_entry_there UNIQUE (source_id, member_id, there),
        CONSTRAINT ck_world_own_entry_kind CHECK (kind IN ('appointment','mail')),
        CONSTRAINT ck_world_own_entry_title CHECK (char_length(title) <= 500)
    """,
    "world_own_person": """
        id uuid PRIMARY KEY,
        tenant_id uuid NOT NULL,
        member_id uuid NOT NULL REFERENCES org_member(id) ON DELETE CASCADE,
        entry_id uuid NOT NULL,
        mail text,
        domain text,
        name text,
        role text NOT NULL,
        CONSTRAINT fk_world_own_person_entry FOREIGN KEY (entry_id, member_id)
            REFERENCES world_own_entry (id, member_id) ON DELETE CASCADE,
        CONSTRAINT ck_world_own_person_role CHECK (role IN ('from','to','with'))
    """,
}
_INDEXES = {
    "ix_world_own_source_tenant_id": "world_own_source (tenant_id)",
    "ix_world_own_source_member_id": "world_own_source (member_id)",
    "ix_world_own_entry_tenant_id": "world_own_entry (tenant_id)",
    "ix_world_own_entry_member_starts": "world_own_entry (member_id, starts_at DESC, id DESC)",
    "ix_world_own_person_tenant_id": "world_own_person (tenant_id)",
    "ix_world_own_person_entry_id": "world_own_person (entry_id)",
    "ix_world_own_person_mail": "world_own_person (member_id, mail)",
    "ix_world_own_person_domain": "world_own_person (member_id, domain)",
}
_THEIRS = """(
    tenant_id = current_setting('app.tenant_id', true)::uuid
    AND member_id = nullif(current_setting('app.member_id', true), '')::uuid
)"""


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    for name, columns in _TABLES.items():
        op.execute(f"CREATE TABLE IF NOT EXISTS {name} ({columns})")
        op.execute(f"ALTER TABLE {name} ALTER COLUMN tenant_id SET STATISTICS 0")
        op.execute(f"ALTER TABLE {name} ENABLE ROW LEVEL SECURITY")
        op.execute(f"""
            DO $$ BEGIN
                CREATE POLICY member_isolation ON {name}
                    USING {_THEIRS} WITH CHECK {_THEIRS};
            EXCEPTION WHEN duplicate_object THEN NULL;
            END $$
        """)
        op.execute(f"""
            DO $$ BEGIN
              IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'oc8_app') THEN
                GRANT SELECT, INSERT, UPDATE, DELETE ON {name} TO oc8_app;
              END IF;
            END $$
        """)
    for name, on in _INDEXES.items():
        op.execute(f"CREATE INDEX IF NOT EXISTS {name} ON {on}")


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    for name in reversed(_TABLES):
        op.execute(f"DROP TABLE IF EXISTS {name}")

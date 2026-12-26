"""The map of the records in connected systems (`oc8.models.world`).

- `world_source`, `world_cursor`: a system taken into the map, and how far
  fetching it came.
- `world_ref`, `world_key`, `world_link`, `world_join`: its records, what they
  have in common, name of each other, and which are the same thing.
- `world_correction`: what people said of two records; it names them as their
  systems do and outlives the rows.
- `world_event`, `world_touch`: what happened, and what runs read or changed.

A `target` says which place (server, database) a record id belongs to: the same
id at another one is another record.

Deleting a connection takes its map along. Deleting a run, an approval, a member
or a login empties the column that named it: the history of a record is the
organisation's, not theirs. The partial indexes are what those deletes read.

All tables are new and empty; a downgrade drops them, corrections included.

Revision ID: 0190
Revises: 0189
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "0190"
down_revision: str | None = "0189"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

#: Parents first.
_TABLES = {
    "world_source": """
        connection_id uuid NOT NULL REFERENCES mcp_connection(id) ON DELETE CASCADE,
        system_key text NOT NULL,
        target text NOT NULL,
        credential_id uuid REFERENCES credential(id) ON DELETE SET NULL,
        oauth_connection_id uuid REFERENCES oauth_connection(id) ON DELETE SET NULL,
        state text NOT NULL DEFAULT 'filling',
        problem text,
        switched_on_by uuid REFERENCES org_member(id) ON DELETE SET NULL,
        CONSTRAINT uq_world_source_connection UNIQUE (connection_id),
        CONSTRAINT ck_world_source_state
            CHECK (state IN ('filling','live','paused','failed')),
        CONSTRAINT ck_world_source_one_login
            CHECK (credential_id IS NULL OR oauth_connection_id IS NULL)
    """,
    "world_cursor": """
        source_id uuid NOT NULL REFERENCES world_source(id) ON DELETE CASCADE,
        entity text NOT NULL,
        phase text NOT NULL DEFAULT 'recent',
        token jsonb,
        next_at timestamptz,
        failures integer NOT NULL DEFAULT 0,
        last_ok_at timestamptz,
        listed_at timestamptz,
        done integer NOT NULL DEFAULT 0,
        total integer,
        CONSTRAINT uq_world_cursor_entity UNIQUE (source_id, entity),
        CONSTRAINT ck_world_cursor_phase CHECK (phase IN ('recent','older','live'))
    """,
    "world_ref": """
        source_id uuid NOT NULL REFERENCES world_source(id) ON DELETE CASCADE,
        entity text NOT NULL,
        record_id text NOT NULL,
        kind text NOT NULL,
        entry text NOT NULL,
        name text NOT NULL,
        status text,
        facts jsonb NOT NULL DEFAULT '{}',
        roles text[] NOT NULL DEFAULT '{}',
        is_open boolean,
        archived boolean NOT NULL DEFAULT false,
        created_there timestamptz,
        changed_there timestamptz NOT NULL,
        due_on date,
        group_id uuid,
        seen_at timestamptz NOT NULL DEFAULT now(),
        CONSTRAINT uq_world_ref_record UNIQUE (source_id, entity, record_id),
        CONSTRAINT ck_world_ref_name CHECK (char_length(name) <= 500)
    """,
    "world_key": """
        ref_id uuid NOT NULL REFERENCES world_ref(id) ON DELETE CASCADE,
        rule text NOT NULL,
        value text NOT NULL,
        CONSTRAINT uq_world_key UNIQUE (ref_id, rule, value),
        CONSTRAINT ck_world_key_rule CHECK (rule IN ('vat','mail','domain'))
    """,
    "world_link": """
        from_ref_id uuid NOT NULL REFERENCES world_ref(id) ON DELETE CASCADE,
        kind text NOT NULL,
        to_entity text NOT NULL,
        to_record_id text NOT NULL,
        to_ref_id uuid REFERENCES world_ref(id) ON DELETE SET NULL,
        CONSTRAINT uq_world_link UNIQUE (from_ref_id, kind, to_entity, to_record_id)
    """,
    "world_join": """
        ref_a_id uuid NOT NULL REFERENCES world_ref(id) ON DELETE CASCADE,
        ref_b_id uuid NOT NULL REFERENCES world_ref(id) ON DELETE CASCADE,
        rule text NOT NULL,
        certainty text NOT NULL,
        CONSTRAINT uq_world_join_pair UNIQUE (ref_a_id, ref_b_id),
        CONSTRAINT ck_world_join_order CHECK (ref_a_id < ref_b_id),
        CONSTRAINT ck_world_join_certainty CHECK (certainty IN ('sure','likely','confirmed'))
    """,
    "world_correction": """
        a_system_key text NOT NULL,
        a_target text NOT NULL,
        a_entity text NOT NULL,
        a_record_id text NOT NULL,
        b_system_key text NOT NULL,
        b_target text NOT NULL,
        b_entity text NOT NULL,
        b_record_id text NOT NULL,
        verdict text NOT NULL,
        member_id uuid REFERENCES org_member(id) ON DELETE SET NULL,
        made_at timestamptz NOT NULL DEFAULT now(),
        CONSTRAINT uq_world_correction_pair UNIQUE (
            tenant_id, a_system_key, a_target, a_entity, a_record_id,
            b_system_key, b_target, b_entity, b_record_id
        ),
        CONSTRAINT ck_world_correction_verdict CHECK (verdict IN ('same','different')),
        CONSTRAINT ck_world_correction_order CHECK (
            (a_system_key COLLATE "C", a_target COLLATE "C",
             a_entity COLLATE "C", a_record_id COLLATE "C")
            < (b_system_key COLLATE "C", b_target COLLATE "C",
               b_entity COLLATE "C", b_record_id COLLATE "C")
        )
    """,
    "world_event": """
        ref_id uuid NOT NULL REFERENCES world_ref(id) ON DELETE CASCADE,
        what text NOT NULL,
        happened_at timestamptz NOT NULL,
        params jsonb NOT NULL DEFAULT '{}',
        data_rights jsonb,
        run_id uuid REFERENCES agent_run(id) ON DELETE SET NULL,
        approval_id uuid REFERENCES approval_request(id) ON DELETE SET NULL,
        member_id uuid REFERENCES org_member(id) ON DELETE SET NULL,
        origin text NOT NULL,
        CONSTRAINT uq_world_event_origin UNIQUE (tenant_id, origin)
    """,
    "world_touch": """
        run_id uuid REFERENCES agent_run(id) ON DELETE SET NULL,
        connection_id uuid NOT NULL REFERENCES mcp_connection(id) ON DELETE CASCADE,
        login_key uuid NOT NULL,
        target text NOT NULL,
        entity text NOT NULL,
        record_id text NOT NULL,
        action text NOT NULL,
        at timestamptz NOT NULL DEFAULT now(),
        CONSTRAINT ck_world_touch_action CHECK (action IN ('read','changed','created'))
    """,
}

_INDEXES = {
    "ix_world_ref_entry_kind_changed": "world_ref (tenant_id, entry, kind, changed_there)",
    "ix_world_ref_lower_name": "world_ref (tenant_id, lower(name) text_pattern_ops)",
    "ix_world_ref_group": "world_ref (tenant_id, group_id) WHERE group_id IS NOT NULL",
    "ix_world_key_rule_value": "world_key (tenant_id, rule, value)",
    "ix_world_link_to_ref_id": "world_link (to_ref_id)",
    "ix_world_link_to_record": "world_link (tenant_id, to_entity, to_record_id)",
    "ix_world_join_ref_b_id": "world_join (ref_b_id)",
    "ix_world_event_ref_id": "world_event (ref_id)",
    "ix_world_event_ref_happened": "world_event (tenant_id, ref_id, happened_at)",
    "ix_world_event_run_id": "world_event (run_id) WHERE run_id IS NOT NULL",
    "ix_world_event_approval_id": "world_event (approval_id) WHERE approval_id IS NOT NULL",
    "ix_world_event_member_id": "world_event (member_id) WHERE member_id IS NOT NULL",
    "ix_world_touch_record": "world_touch (connection_id, target, entity, record_id)",
    "ix_world_touch_run_id": "world_touch (run_id) WHERE run_id IS NOT NULL",
}


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    for table, columns in _TABLES.items():
        op.execute(
            f"CREATE TABLE IF NOT EXISTS {table} "
            f"(id uuid PRIMARY KEY, tenant_id uuid NOT NULL, {columns})"
        )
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
    for name, on in _INDEXES.items():
        op.execute(f"CREATE INDEX IF NOT EXISTS {name} ON {on}")


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    for table in reversed(_TABLES):
        op.execute(f"DROP TABLE IF EXISTS {table}")

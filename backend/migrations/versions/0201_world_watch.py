"""What sharing a sentence and watching need (`oc8.world.notes`, `oc8.world.watch`), and a
mark of the directory.

- `world_note.shared_from`: a person's note that is out of their own layer says from what
  kind of entry, and nothing else of it.
- `world_event.stored_at`: when an event arrived here. `happened_at` is the system's time,
  which may be days old then. What is there already arrived with this migration. A new one
  has the clock's time, not that of its transaction, which may have begun long before it
  wrote anything: `flow_finished._open_since` does not see it until then.
- `world_watch`: what a member watches. Theirs alone, by the policy of 0197. `events` has
  texts like "ticket:created": the kind of record and what happens to it.
- `world_watch_hit`: what happened at a watch, or at a trigger that is one, to be told and
  told. Ids and times only. It is of the member whose watch it is or who made the trigger,
  by the foreign keys (for the trigger `uq_trigger_creator`): nobody else can add one, and
  is refused alike whether there is one or not.
- `world_watch_cursor`: up to where the events of an organisation were matched.
- `directory_changed_over`: the company's directory became another list and its
  administrators are still to be told (`oc8.directory`). At most one row of an organisation.

Beside the member's policy there is one for the matcher, which reads across the members of
one organisation: it sees watches, and sees and adds hits. `app.world_watching` is set for
one transaction (`db.session.bind_watch_matcher`). It is missing or empty otherwise, which
is not 'on'. Either policy is enough, and each asks for the organisation.

Of the changes to tables, `world_event` comes last: adding the column locks it for all, until
the index is built.

After them, in transactions of their own: what an agent kept of a colleague's words the map
told it, before runs were marked for that (`oc8.data_rights.touched.COLLEAGUES`). It must not
be told to strangers either. Which runs looked at the map is known, by the audit or by what a
run was started from, but not what they were told: all of them get the entry, and so do the
memories, lessons and files made in them. A few rows at a time, as in 0189, and what has the
entry already is not written again. A run that somebody holds is tried again for a while and
then left; what it kept is marked all the same.

No statistics on the tenant, as for the tables of the map (0195).

A downgrade drops the tables, and deletes the triggers on `core/world.changed`: the version
before would list them, and with them what somebody watches, and never start them. Shared
notes stay, and so do the entries: without one, a stranger could be told.

Revision ID: 0201
Revises: 0200
"""

from __future__ import annotations

import json
import logging
import time
import uuid
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0201"
down_revision: str | None = "0200"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_COLLEAGUES = "oc8/directory:people"
_BATCH = 100
#: How long rows that somebody holds are waited for, in seconds.
_PATIENCE = 60.0

log = logging.getLogger("alembic.runtime.migration")

#: Parents first.
_TABLES = {
    "world_watch": """
        id uuid PRIMARY KEY,
        tenant_id uuid NOT NULL,
        member_id uuid NOT NULL REFERENCES org_member(id) ON DELETE CASCADE,
        kind text NOT NULL,
        system_key text,
        target text,
        entity text,
        record_id text,
        list_kind text,
        open_only boolean NOT NULL DEFAULT false,
        events text[] NOT NULL,
        link_kind text,
        link_open boolean,
        name text,
        own_login boolean NOT NULL DEFAULT false,
        since timestamptz NOT NULL DEFAULT now(),
        ended_at timestamptz,
        created_at timestamptz NOT NULL DEFAULT now(),
        CONSTRAINT uq_world_watch_member UNIQUE (id, member_id),
        CONSTRAINT ck_world_watch_kind CHECK (kind IN ('thing','list')),
        CONSTRAINT ck_world_watch_on CHECK (
            CASE kind WHEN 'thing' THEN
                num_nonnulls(system_key, target, entity, record_id) = 4
                AND list_kind IS NULL AND NOT open_only
            ELSE
                num_nonnulls(system_key, target, entity, record_id) = 0
                AND list_kind IS NOT NULL
            END
        ),
        CONSTRAINT ck_world_watch_events CHECK (
            cardinality(events) > 0 AND array_position(events, NULL) IS NULL
        ),
        CONSTRAINT ck_world_watch_link CHECK ((link_kind IS NULL) = (link_open IS NULL)),
        CONSTRAINT ck_world_watch_name CHECK (char_length(name) BETWEEN 1 AND 200)
    """,
    "world_watch_hit": """
        id uuid PRIMARY KEY,
        tenant_id uuid NOT NULL,
        member_id uuid NOT NULL REFERENCES org_member(id) ON DELETE CASCADE,
        watch_id uuid,
        trigger_id uuid,
        event_id uuid NOT NULL REFERENCES world_event(id) ON DELETE CASCADE,
        created_at timestamptz NOT NULL DEFAULT now(),
        tried_at timestamptz,
        told_at timestamptz,
        CONSTRAINT fk_world_watch_hit_watch FOREIGN KEY (watch_id, member_id)
            REFERENCES world_watch (id, member_id) ON DELETE CASCADE,
        CONSTRAINT fk_world_watch_hit_trigger FOREIGN KEY (trigger_id, member_id)
            REFERENCES trigger (id, created_by_member_id) ON DELETE CASCADE,
        CONSTRAINT uq_world_watch_hit_watch UNIQUE (watch_id, member_id, event_id),
        CONSTRAINT uq_world_watch_hit_trigger UNIQUE (trigger_id, member_id, event_id),
        CONSTRAINT ck_world_watch_hit_one CHECK (num_nonnulls(watch_id, trigger_id) = 1)
    """,
    "world_watch_cursor": """
        id uuid PRIMARY KEY,
        tenant_id uuid NOT NULL,
        stored_at timestamptz NOT NULL,
        event_id uuid NOT NULL,
        CONSTRAINT uq_world_watch_cursor_tenant UNIQUE (tenant_id)
    """,
    "directory_changed_over": """
        tenant_id uuid PRIMARY KEY,
        changed_at timestamptz NOT NULL DEFAULT now()
    """,
}
_INDEXES = {
    "ix_world_watch_tenant_id": "world_watch (tenant_id)",
    "ix_world_watch_member_id": "world_watch (member_id)",
    "ix_world_watch_record": "world_watch (tenant_id, system_key, target, entity, record_id) "
    "WHERE kind = 'thing' AND ended_at IS NULL",
    "ix_world_watch_list": "world_watch (tenant_id, list_kind) "
    "WHERE kind = 'list' AND ended_at IS NULL",
    "ix_world_watch_hit_tenant_id": "world_watch_hit (tenant_id)",
    "ix_world_watch_hit_member_id": "world_watch_hit (member_id, told_at)",
    "ix_world_watch_hit_untold": "world_watch_hit "
    "(tenant_id, tried_at NULLS FIRST, created_at) WHERE told_at IS NULL",
    "ix_world_watch_hit_event_id": "world_watch_hit (event_id)",
    "ix_world_watch_cursor_tenant_id": "world_watch_cursor (tenant_id)",
}
_TENANT = "tenant_id = current_setting('app.tenant_id', true)::uuid"
_THEIRS = f"""(
    {_TENANT}
    AND member_id = nullif(current_setting('app.member_id', true), '')::uuid
)"""
_MATCHING = f"({_TENANT} AND current_setting('app.world_watching', true) = 'on')"
_TENANTS = {"tenant_isolation": f"USING ({_TENANT}) WITH CHECK ({_TENANT})"}
_POLICIES = {
    "world_watch": {
        "member_isolation": f"USING {_THEIRS} WITH CHECK {_THEIRS}",
        "matcher_reads": f"FOR SELECT USING {_MATCHING}",
    },
    "world_watch_hit": {
        "member_isolation": f"USING {_THEIRS} WITH CHECK {_THEIRS}",
        "matcher_reads": f"FOR SELECT USING {_MATCHING}",
        "matcher_adds": f"FOR INSERT WITH CHECK {_MATCHING}",
    },
    "world_watch_cursor": _TENANTS,
    "directory_changed_over": _TENANTS,
}


#: Only a run a person starts can be started from a thing (`oc8.world.given`).
_TOLD_BY_THE_MAP = """
    SELECT r.id FROM agent_run r
    JOIN (SELECT DISTINCT resource->>'run_id' AS run_id FROM audit_event
          WHERE category = 'tool_action' AND action = 'world.read') a ON a.run_id = r.id::text
    UNION
    SELECT id FROM agent_run WHERE source = 'manual' AND context->>'thing_given' = 'given'
"""
#: One put in other words says which it was before (`oc8.learning.proposals`).
_MEMORIES = """
    WITH RECURSIVE kept AS (
        SELECT id FROM memory_record WHERE source_run_id = ANY(:runs)
        UNION
        SELECT n.id FROM memory_record n
        JOIN kept ON n.metadata->>'previous_record_id' = kept.id::text
    ) SELECT id FROM kept
"""
_FILES = "SELECT id FROM file_attachment WHERE owner_type = 'agent_run' AND owner_id = ANY(:runs)"


def _mark_what_was_kept() -> None:
    """Ends the transaction: a run may be held for long, and nobody waits for the tables."""
    with op.get_context().autocommit_block():
        op.execute("SET statement_timeout = 0")
        try:
            _mark_told_by_the_map()
        finally:
            op.execute("RESET statement_timeout")


def _mark_told_by_the_map() -> None:
    bind = op.get_bind()
    runs = list(bind.execute(sa.text(_TOLD_BY_THE_MAP)).scalars())
    # The runs first: what one keeps from then on has the entry of itself.
    _add_entry("agent_run", "context", runs, seen="coalesce(data_mark, context)")
    for table, column, query in (
        ("memory_record", "metadata", _MEMORIES),
        ("file_attachment", "data_rights", _FILES),
    ):
        made = list(bind.execute(sa.text(query), {"runs": runs}).scalars())
        _add_entry(table, column, made, seen=column)


def _add_entry(table: str, column: str, ids: list[uuid.UUID], *, seen: str) -> None:
    """`seen`: where a row is asked whether it has the entry."""
    bind = op.get_bind()
    mark = json.dumps({"data_areas": [_COLLEAGUES]})
    lacks = f"id = ANY(:ids) AND NOT coalesce({seen}, '{{}}') @> :mark"
    without = sa.text(f"SELECT id FROM {table} WHERE {lacks}")
    add = sa.text(f"""
        UPDATE {table} SET {column} = coalesce({column}, '{{}}') || jsonb_build_object(
            'data_areas', (
                SELECT jsonb_agg(DISTINCT e COLLATE "C" ORDER BY e COLLATE "C")
                FROM jsonb_array_elements_text(
                    CASE WHEN jsonb_typeof({column}->'data_areas') = 'array'
                    THEN {column}->'data_areas' ELSE '[]' END || to_jsonb(CAST(:entry AS text))
                ) AS e))
        WHERE id IN (SELECT id FROM {table} WHERE {lacks} FOR UPDATE SKIP LOCKED)
    """)
    until = time.monotonic() + _PATIENCE
    while ids := list(bind.execute(without, {"ids": ids, "mark": mark}).scalars()):
        done = 0
        for start in range(0, len(ids), _BATCH):
            some = {"ids": ids[start : start + _BATCH], "mark": mark, "entry": _COLLEAGUES}
            done += bind.execute(add, some).rowcount
        if done < len(ids):
            if time.monotonic() > until:
                held = len(ids) - done
                log.warning("0201: %s rows of %s are held and get no mark", held, table)
                return
            time.sleep(1)


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute("ALTER TABLE world_note ADD COLUMN IF NOT EXISTS shared_from text")
    op.execute("ALTER TABLE world_note DROP CONSTRAINT IF EXISTS ck_world_note_shared_from")
    op.execute(
        "ALTER TABLE world_note ADD CONSTRAINT ck_world_note_shared_from CHECK ("
        "shared_from IS NULL "
        "OR (NOT by_agent AND shared_from IN ('appointment','mail','chat')))"
    )
    # For the foreign key of a hit.
    op.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS uq_trigger_creator ON trigger (id, created_by_member_id)"
    )
    for name, columns in _TABLES.items():
        op.execute(f"CREATE TABLE IF NOT EXISTS {name} ({columns})")
        op.execute(f"ALTER TABLE {name} ALTER COLUMN tenant_id SET STATISTICS 0")
        op.execute(f"ALTER TABLE {name} ENABLE ROW LEVEL SECURITY")
        for policy, rule in _POLICIES[name].items():
            op.execute(f"""
                DO $$ BEGIN
                    CREATE POLICY {policy} ON {name} {rule};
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
    # The default is the same for all rows that are there, so none is written again.
    op.execute(
        "ALTER TABLE world_event "
        "ADD COLUMN IF NOT EXISTS stored_at timestamptz NOT NULL DEFAULT now()"
    )
    op.execute("ALTER TABLE world_event ALTER COLUMN stored_at SET DEFAULT clock_timestamp()")
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_world_event_stored ON world_event (tenant_id, stored_at, id)"
    )
    _mark_what_was_kept()


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    for name in reversed(_TABLES):
        op.execute(f"DROP TABLE IF EXISTS {name}")
    op.execute("DROP INDEX IF EXISTS uq_trigger_creator")
    op.execute(
        "DELETE FROM trigger "
        "WHERE kind = 'event' AND event_source = 'core' AND event_type = 'world.changed'"
    )
    op.execute("ALTER TABLE world_note DROP CONSTRAINT IF EXISTS ck_world_note_shared_from")
    op.execute("ALTER TABLE world_note DROP COLUMN IF EXISTS shared_from")
    op.execute("DROP INDEX IF EXISTS ix_world_event_stored")
    op.execute("ALTER TABLE world_event DROP COLUMN IF EXISTS stored_at")

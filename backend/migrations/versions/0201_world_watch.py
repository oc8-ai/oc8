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

After them, in transactions of their own: what an agent kept of a colleague's words, before
runs were marked for that (`oc8.data_rights.touched.COLLEAGUES`). It must not be told to
strangers either. Which runs looked at the map is known, by the audit or by what a run was
started from, but not what they were told: all of them get the entry. So do the runs that were
told directly why somebody decided so, whoever heard it from one of them along a link that is
stored (`_told`), the flows any of them is of, as what comes next in a flow asks the flow, and
the memories, lessons, files and board rows made in any of them, and lessons worded from a
colleague's note on an answer or reason for a refusal. A few rows at a time, as in 0189, and
what has the entry already is not written again. Rows that somebody holds are tried again for
a while. If any are left, the migration fails when all others are done, as a stranger could
be told what they hold. It can be run again.

No statistics on the tenant, as for the tables of the map (0195).

A downgrade drops the tables, and deletes the triggers on `core/world.changed`: the version
before would list them, and with them what somebody watches, and never start them. Shared
notes stay, and so do the entries: without one, a stranger could be told.

Revision ID: 0201
Revises: 0200
"""

from __future__ import annotations

import datetime as dt
import json
import logging
import time
import uuid
from collections import defaultdict, deque
from collections.abc import Sequence
from typing import Any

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


#: What each run says of itself. The context is unpacked once, not for each key. An id a call
#: names is of anything, and of any organisation: a model wrote it.
_RUNS = r"""
    SELECT r.id::text AS id, r.tenant_id, r.created_at, r.source, r.task_id,
        CASE WHEN r.idempotency_key LIKE 'batch:%'
            THEN split_part(r.idempotency_key, ':', 2) END AS batch,
        c->>'parent_run_id' AS parent, c->>'wake_of_run_id' AS wake_of,
        CASE r.source WHEN 'decision' THEN c->>'decision_of_run_id' END AS decision_of,
        c->>'chat_session_id' AS chat, c->>'__flow_run_root' AS flow,
        CASE jsonb_typeof(c->'conversation') WHEN 'object' THEN c->>'conversation' END AS talk,
        ARRAY(SELECT jsonb_path_query(c, '$.context_manifest[*].id') #>> '{}'
              UNION SELECT jsonb_path_query(c, '$.toolCalls[*].arguments.** ? (
                  @.type() == "string" && @ like_regex "^[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}$"
              )') #>> '{}') AS named,
        -- Only a run a person starts can be started from a thing (`oc8.world.given`).
        (r.source = 'manual' AND c->>'thing_given' = 'given') IS TRUE
        -- `oc8.runtime.approval_resume.rejection_text`.
        OR (c @? '$.resolved_tool_approvals[*] ? (
            @.decision == "reject" && (exists(@.edited_to) || @.reason like_regex "[^ ]"))') IS TRUE
            AS told
    FROM agent_run r CROSS JOIN LATERAL (SELECT r.context || '{}' AS c OFFSET 0) AS unpacked
"""
#: Runs of a flow that do not say so, as those from before they did (`__flow_run_root`): the
#: stages it names (`oc8.data_rights.touched.named_runs`), and its items, by the batch.
_OF_FLOWS = """
    SELECT tenant_id, id::text AS flow, named #>> '{}' AS run, NULL AS batch FROM flow_run
    CROSS JOIN LATERAL jsonb_path_query(context, '$.**.run_id') AS named
    UNION
    SELECT tenant_id, flow_run_id::text, NULL, id::text FROM agent_batch
    WHERE flow_run_id IS NOT NULL
"""
#: Beside those that say so themselves: by the audit, and what a decision's run was made of.
_TOLD_THEMSELVES = """
    SELECT resource->>'run_id' FROM audit_event
    WHERE category = 'tool_action' AND action = 'world.read' AND resource ? 'run_id'
    UNION
    SELECT r.id::text FROM agent_run r
    JOIN approval_request a ON r.idempotency_key = 'decision:' || a.id
    WHERE r.source = 'decision' AND a.reason ~ '[^[:space:]]'
"""
#: The flows sent back with a person's words, and when that was.
_SENT_BACK = """
    SELECT f.tenant_id, f.id::text AS flow, a.decided_at FROM flow_run f
    CROSS JOIN LATERAL jsonb_path_query(f.context, '$.__history.*[*] ? (
        @.reason_source == "approval" && @.reason like_regex "[^ ]")') AS round
    LEFT JOIN approval_request a ON a.id::text = round->>'approval_id'
"""
_NAMED = """
    SELECT id::text, tenant_id, owner_id::text AS run, NULL AS flow FROM file_attachment
    WHERE owner_type = 'agent_run' AND id::text = ANY(:named)
    UNION ALL
    SELECT id::text, tenant_id, payload->>'run_id', payload->>'flow_run_id' FROM approval_request
    WHERE id::text = ANY(:named)
"""
#: And lessons worded from a colleague's note or reason, whatever their run was told
#: (`oc8.learning.outcomes.say_colleagues_words`). One put in other words says which it was
#: before (`oc8.learning.proposals`).
_MEMORIES = """
    WITH RECURSIVE kept AS (
        SELECT id FROM memory_record
        WHERE source_run_id = ANY(:runs)
           OR metadata->>'refined_by_run_id' = ANY(CAST(:runs AS text[]))
           OR id IN (SELECT lesson_record_id FROM run_outcome WHERE run_id = ANY(:runs)
               OR kind IN ('feedback_down', 'approval_rejected')
                  AND detail ~ '[^[:space:]]')
        UNION
        SELECT n.id FROM memory_record n
        JOIN kept ON n.metadata->>'previous_record_id' = kept.id::text
    ) SELECT id FROM kept
"""
_FILES = "SELECT id FROM file_attachment WHERE owner_type = 'agent_run' AND owner_id = ANY(:runs)"
#: Of the places those that are a flow: what comes next in it asks the flow itself
#: (`oc8.data_rights.touched.flow_mark`).
_FLOWS = """
    SELECT f.id FROM flow_run f
    JOIN unnest(CAST(:tenants AS uuid[]), CAST(:ids AS text[])) AS place (tenant_id, id)
      ON f.tenant_id = place.tenant_id AND f.id::text = place.id
"""
_BOARD_ROWS = "SELECT id FROM data_board_batch WHERE run_id = ANY(:runs)"
_EVER = dt.datetime.min.replace(tzinfo=dt.UTC)


def _told() -> tuple[list[uuid.UUID], list[uuid.UUID]]:
    """The runs that were told a colleague's words, or may have been, and whoever heard it from
    one of them: as `oc8.data_rights.touched.inherit_areas` and `hand_up` pass on an entry. And
    the flows that were, or that such a run is of. Of a
    chat, a messenger conversation or a flow (a place) that is every run begun later. Rather one
    too many: a run may have read the map after it handed something on."""
    bind = op.get_bind()
    runs = {row.id: row for row in bind.execute(sa.text(_RUNS))}
    #: By run or place: the runs it told, and the places all of whose runs it told.
    tells: defaultdict[Any, set[str]] = defaultdict(set)
    begins: defaultdict[Any, set[Any]] = defaultdict(set)
    #: The runs of a place, and the places of a run.
    of_place: defaultdict[Any, set[str]] = defaultdict(set)
    places: defaultdict[str, set[Any]] = defaultdict(set)

    def goes_to(teller: str | None, run: Any) -> None:
        if teller in runs and runs[teller].tenant_id == run.tenant_id:
            tells[teller].add(run.id)

    named_by: defaultdict[tuple[uuid.UUID, str], list[Any]] = defaultdict(list)
    by_task: defaultdict[Any, list[Any]] = defaultdict(list)
    for run in runs.values():
        for link in (run.parent, run.wake_of, run.decision_of):
            goes_to(link, run)
        if run.parent in runs:
            goes_to(run.id, runs[run.parent])
        for place in (run.chat, run.flow, run.talk):
            if place:
                of_place[run.tenant_id, place].add(run.id)
                places[run.id].add((run.tenant_id, place))
        for named in run.named:
            goes_to(named, run)
            of_place[run.tenant_id, named].add(run.id)
            named_by[run.tenant_id, named].append(run)
        by_task[run.tenant_id, run.task_id].append(run)

    by_batch: defaultdict[Any, list[Any]] = defaultdict(list)
    for run in runs.values():
        by_batch[run.tenant_id, run.batch].append(run)
    for tenant, flow, named, batch in bind.execute(sa.text(_OF_FLOWS)):
        one = runs.get(named)
        for run in by_batch.get((tenant, batch), ()) if batch else (one,):
            if run is not None and run.tenant_id == tenant:
                of_place[tenant, flow].add(run.id)
                places[run.id].add((tenant, flow))

    ids = list({named for _tenant, named in named_by})
    for one in bind.execute(sa.text(_NAMED), {"named": ids}):
        for run in named_by.get((one.tenant_id, one.id), ()):
            goes_to(one.run, run)
            if one.flow:
                of_place[one.tenant_id, one.flow].add(run.id)
    handed = "SELECT tenant_id, source_task_id, target_task_id, flow_run_id::text FROM handoff"
    for tenant, source, target, flow in bind.execute(sa.text(handed)):
        for run in by_task.get((tenant, target), ()) if target is not None else ():
            if run.source != "handoff":
                continue
            for teller in by_task.get((tenant, source), ()) if source is not None else ():
                if teller.created_at <= run.created_at:
                    goes_to(teller.id, run)
            if flow:
                of_place[tenant, flow].add(run.id)
    # `oc8.collab.flow_finished`: what an ending started says so by its key.
    started = "SELECT tenant_id, id::text, trigger_key FROM flow_run WHERE trigger_key IS NOT NULL"
    for tenant, flow, key in bind.execute(sa.text(started)):
        kind, _, rest = key.partition(":")
        by = rest.partition(":")[0]
        if kind == "agent_run" and by in runs and runs[by].tenant_id == tenant:
            begins[by].add((tenant, flow))
        elif kind == "flow_run":
            begins[tenant, by].add((tenant, flow))

    #: Since when each has it. A place that turns out to have it earlier is looked at again.
    since: dict[Any, dt.datetime] = {}
    waiting: deque[Any] = deque()

    def hears(who: Any, when: dt.datetime) -> None:
        if who not in since or when < since[who]:
            since[who] = when
            waiting.append(who)

    for (told,) in bind.execute(sa.text(_TOLD_THEMSELVES)):
        if told in runs:
            hears(told, runs[told].created_at)
    for run in runs.values():
        if run.told:
            hears(run.id, run.created_at)
    for row in bind.execute(sa.text(_SENT_BACK)):
        hears((row.tenant_id, row.flow), row.decided_at or _EVER)
    while waiting:
        who = waiting.popleft()
        for run_id in tells[who]:
            hears(run_id, runs[run_id].created_at)
        for place in places[who] if who in runs else ():
            hears(place, runs[who].created_at)
        for place in begins[who]:
            hears(place, _EVER)
        for run_id in of_place[who]:
            if runs[run_id].created_at >= since[who]:
                hears(run_id, runs[run_id].created_at)
    marked = [who for who in since if who not in runs]
    flows = bind.execute(
        sa.text(_FLOWS),
        {"tenants": [tenant for tenant, _place in marked], "ids": [place for _t, place in marked]},
    )
    return [uuid.UUID(who) for who in since if who in runs], list(flows.scalars())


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
    runs, flows = _told()
    # The runs first: what one keeps from then on has the entry of itself.
    held = _add_entry("agent_run", "context", runs, seen="coalesce(data_mark, context)")
    held += _add_entry(
        "flow_run", "context", flows, seen="context->'__data_areas'", at="__data_areas"
    )
    for table, column, query in (
        ("memory_record", "metadata", _MEMORIES),
        ("file_attachment", "data_rights", _FILES),
        ("data_board_batch", "data_rights", _BOARD_ROWS),
    ):
        made = list(bind.execute(sa.text(query), {"runs": runs}).scalars())
        held += _add_entry(table, column, made, seen=column)
    if held:
        for row in held:
            log.warning("0201: somebody holds %s, it has no mark", row)
        raise RuntimeError(
            f"0201: {len(held)} rows are held by work that goes on, first {held[0]}. "
            "Wait for it or stop it, and run the migration again."
        )


def _add_entry(
    table: str, column: str, ids: list[uuid.UUID], *, seen: str, at: str = ""
) -> list[str]:
    """`seen`: where a row is asked whether it has the entry. `at`: the key of the column that
    holds the mark, if not the column itself. Those somebody holds are left."""
    bind = op.get_bind()
    mark = json.dumps({"data_areas": [_COLLEAGUES]})
    lacks = f"id = ANY(:ids) AND NOT coalesce({seen}, '{{}}') @> :mark"
    without = sa.text(f"SELECT id FROM {table} WHERE {lacks}")
    old = f"coalesce({column}->'{at}', '{{}}')" if at else f"coalesce({column}, '{{}}')"
    new = f"""{old} || jsonb_build_object(
            'data_areas', (
                SELECT jsonb_agg(DISTINCT e COLLATE "C" ORDER BY e COLLATE "C")
                FROM jsonb_array_elements_text(
                    CASE WHEN jsonb_typeof({old}->'data_areas') = 'array'
                    THEN {old}->'data_areas' ELSE '[]' END || to_jsonb(CAST(:entry AS text))
                ) AS e))"""
    if at:
        new = f"{column} || jsonb_build_object('{at}', {new})"
    add = sa.text(f"""
        UPDATE {table} SET {column} = {new}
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
                left = bind.execute(without, {"ids": ids, "mark": mark}).scalars()
                return [f"{table} {id_}" for id_ in left]
            time.sleep(1)
    return []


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

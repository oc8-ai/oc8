"""Guardrail rules: take the old guardrail settings out of the narrowing.

Both runtimes decide by the rules now (0162 wrote them), so the old
settings stop being a second place that seems to decide:

1. For every agent that is not deleted and not the tenant Assistant, and
   has rules: its narrowing's tool entries become assignment only and its
   definition loses `autonomy` and `b5_grants`
   (`oc8.guardrails.legacy_strip.strip`) -- on the agent row, on every
   version payload with rules and on every test suite payload with rules.
   A payload without rules (none should be left after 0162) is left alone:
   its old settings are what its rules are converted from.
2. Version and suite `payload_hash` are recomputed over the payload without
   `_meta`. A suite that carried a version's hash gets that version's new
   hash, any other the hash of its new payload, as in 0162 -- so an agent
   tested before is tested after, and a working copy that matched its
   version still does.
3. Every confirmation stamp with a split (`agent_tool_access.binding_split`,
   `trigger.access_split`) gets the grant's `rules` part
   (`guardrails.tightening`): the rules of the agent's published version
   and which are in effect, as the runtime loads them. The person
   confirmed under the old settings, and 0162's rules are never looser.

Every changed row's old narrowing, definition and hash go into
`agent_guardrail_legacy` first. Confirmation fingerprints read the rows as
they were from it (`oc8.guardrails.legacy_view`), so no fingerprint changes
and every confirmation that held keeps holding.

Downgrade puts every version and suite payload and hash back exactly, the
agent rows back by `legacy_strip.restore` (exactly, where nobody changed
them since), takes the `rules` part out of every stamp (the old code would
read it as a loosening), and drops the table. A version published since has
no backup and stays as it is: the old runtime would read it without its
rules.

The migration role owns the tables and bypasses row-level security; the
writes still set `app.tenant_id` per tenant.

Revision ID: 0163
Revises: 0162
"""

from __future__ import annotations

import json
import logging
import uuid
from collections.abc import Mapping, Sequence
from typing import Any

import sqlalchemy as sa
from alembic import op

from oc8.agents.versioning import payload_hash
from oc8.guardrails.legacy import guardrails_of
from oc8.guardrails.legacy_strip import restore, strip
from oc8.guardrails.model import rule_hash

revision: str = "0163"
down_revision: str | None = "0162"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

logger = logging.getLogger("alembic.runtime.migration")

_TABLE = "agent_guardrail_legacy"
_META_KEY = "_meta"

_TENANTS = sa.text("SELECT DISTINCT tenant_id FROM agent ORDER BY tenant_id")
_AGENTS = sa.text("""
    SELECT a.id, a.narrowing, a.definition, a.presentation, a.guardrails,
           a.current_version_id, d.frame
    FROM agent a LEFT JOIN department d ON d.id = a.department_id
    WHERE a.tenant_id = :t AND a.deleted_at IS NULL AND NOT a.is_tenant_assistant
    ORDER BY a.id
""")
_ROWS = {
    "agent_version": sa.text(
        "SELECT id, payload, payload_hash FROM agent_version "
        "WHERE tenant_id = :t AND agent_id = :a ORDER BY id"
    ),
    "agent_test_suite_run": sa.text(
        "SELECT id, payload, payload_hash FROM agent_test_suite_run "
        "WHERE tenant_id = :t AND agent_id = :a ORDER BY id"
    ),
}
_UPDATE = {
    "agent_version": sa.text(
        "UPDATE agent_version SET payload = CAST(:p AS jsonb), payload_hash = :h WHERE id = :i"
    ),
    "agent_test_suite_run": sa.text(
        "UPDATE agent_test_suite_run SET payload = CAST(:p AS jsonb), payload_hash = :h "
        "WHERE id = :i"
    ),
}
_BACKUP = sa.text(f"""
    INSERT INTO {_TABLE} (id, tenant_id, agent_id, source, row_id, narrowing, definition,
                          stripped_narrowing, stripped_definition, payload_hash)
    VALUES (:id, :t, :a, :s, :r, CAST(:n AS jsonb), CAST(:d AS jsonb),
            CAST(:sn AS jsonb), CAST(:sd AS jsonb), :h)
    ON CONFLICT (source, row_id) DO NOTHING
""")
_STAMPS = {
    "agent_tool_access": ("binding_split", "agent_id"),
    "trigger": ("access_split", "agent_id"),
}


def _mapping(raw: Any) -> Mapping[str, Any]:
    return raw if isinstance(raw, Mapping) else {}


def _set_tenant(conn: sa.Connection, tenant: uuid.UUID) -> None:
    conn.execute(sa.text("SELECT set_config('app.tenant_id', :t, true)"), {"t": str(tenant)})


def _hash_of(payload: Mapping[str, Any]) -> bytes:
    return payload_hash({k: v for k, v in payload.items() if k != _META_KEY})


def _create_table() -> None:
    op.execute(f"""
        CREATE TABLE IF NOT EXISTS {_TABLE} (
            id uuid PRIMARY KEY,
            tenant_id uuid NOT NULL,
            agent_id uuid NOT NULL,
            source text NOT NULL,
            row_id uuid NOT NULL,
            narrowing jsonb NOT NULL,
            definition jsonb NOT NULL,
            stripped_narrowing jsonb NOT NULL,
            stripped_definition jsonb NOT NULL,
            payload_hash bytea,
            created_at timestamptz NOT NULL DEFAULT now(),
            updated_at timestamptz NOT NULL DEFAULT now(),
            CONSTRAINT uq_agent_guardrail_legacy_row UNIQUE (source, row_id)
        )
    """)
    op.execute(f"CREATE INDEX IF NOT EXISTS ix_{_TABLE}_tenant_id ON {_TABLE} (tenant_id)")
    op.execute(f"CREATE INDEX IF NOT EXISTS ix_{_TABLE}_agent_id ON {_TABLE} (agent_id)")
    op.execute(f"ALTER TABLE {_TABLE} ENABLE ROW LEVEL SECURITY")
    op.execute(f"""
        DO $$ BEGIN
            CREATE POLICY tenant_isolation ON {_TABLE}
                USING (tenant_id = current_setting('app.tenant_id', true)::uuid)
                WITH CHECK (tenant_id = current_setting('app.tenant_id', true)::uuid);
        EXCEPTION WHEN duplicate_object THEN NULL;
        END $$
    """)
    op.execute(f"""
        DO $$ BEGIN
          IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'oc8_app') THEN
            GRANT SELECT, INSERT, UPDATE, DELETE ON {_TABLE} TO oc8_app;
          END IF;
        END $$
    """)


def _backup(
    conn: sa.Connection,
    tenant: uuid.UUID,
    agent_id: uuid.UUID,
    source: str,
    row_id: uuid.UUID,
    before: tuple[Any, Any],
    after: tuple[Any, Any],
    old_hash: bytes | None,
) -> None:
    conn.execute(
        _BACKUP,
        {
            "id": uuid.uuid4(),
            "t": tenant,
            "a": agent_id,
            "s": source,
            "r": row_id,
            "n": json.dumps(before[0]),
            "d": json.dumps(before[1]),
            "sn": json.dumps(after[0]),
            "sd": json.dumps(after[1]),
            "h": old_hash,
        },
    )


def _strip_payload(
    conn: sa.Connection,
    tenant: uuid.UUID,
    table: str,
    agent_id: uuid.UUID,
    frame: Mapping[str, Any],
    row: Any,
    rehashed: dict[bytes, bytes],
) -> None:
    payload = dict(_mapping(row.payload))
    if not payload.get("guardrails"):
        return
    before = (payload.get("narrowing"), payload.get("definition"))
    narrowing, definition = strip(_mapping(before[0]), _mapping(before[1]), frame)
    new = dict(payload)
    if "narrowing" in payload and isinstance(before[0], Mapping):
        new["narrowing"] = narrowing
    if "definition" in payload and isinstance(before[1], Mapping):
        new["definition"] = definition
    if new == payload:
        return
    old_hash = bytes(row.payload_hash)
    _backup(
        conn,
        tenant,
        agent_id,
        table,
        row.id,
        (before[0] or {}, before[1] or {}),
        (new.get("narrowing") or {}, new.get("definition") or {}),
        old_hash,
    )
    new_hash = rehashed.get(old_hash) or _hash_of(new)
    conn.execute(_UPDATE[table], {"p": json.dumps(new), "h": new_hash, "i": row.id})
    if table == "agent_version":
        rehashed[old_hash] = new_hash


def _rules_part(conn: sa.Connection, agent: Any) -> dict[str, Any]:
    """The grant's `rules` part for the agent's published version (its
    working copy without one), as `guardrails.tightening.snapshot` builds
    it from `runtime.load_guardrail_context`."""
    payload: Mapping[str, Any] = {}
    if agent.current_version_id is not None:
        found = conn.execute(
            sa.text("SELECT payload FROM agent_version WHERE id = :i"),
            {"i": agent.current_version_id},
        ).scalar_one_or_none()
        payload = _mapping(found)
    if not payload:
        payload = {
            "guardrails": agent.guardrails,
            "narrowing": agent.narrowing,
            "definition": agent.definition,
        }
    payload = {
        "guardrails": payload.get("guardrails", agent.guardrails),
        "narrowing": payload.get("narrowing", agent.narrowing),
        "definition": payload.get("definition", agent.definition),
    }
    frame = _mapping(agent.frame)
    closed = bool(frame) and frame.get("closed") is True
    raw_threshold = _mapping(agent.presentation).get("approval_value_eur")
    try:
        threshold = (
            None
            if raw_threshold is None or isinstance(raw_threshold, bool)
            else float(raw_threshold)
        )
    except (TypeError, ValueError):
        threshold = None
    gs = guardrails_of(payload, frame, admin_frame=closed, agent_threshold_eur=threshold)
    if payload.get("guardrails"):
        rows = conn.execute(
            sa.text(
                'SELECT rule_id, rule_hash, "check" FROM agent_guardrail_rule_status '
                "WHERE agent_id = :a"
            ),
            {"a": agent.id},
        ).all()
        checkable = {(r.rule_id, r.rule_hash) for r in rows if r.check == "checkable"}
        in_effect = [r.id for r in gs.rules if r.accepted and (r.id, rule_hash(r)) in checkable]
    else:
        in_effect = [r.id for r in gs.rules if r.accepted]
    stored = gs.model_dump(mode="json", exclude={"broken"})
    if gs.broken:
        stored["broken"] = True
    return {"set": stored, "in_effect": sorted(in_effect)}


def _add_rules_to_stamps(conn: sa.Connection, tenant: uuid.UUID, agent: Any) -> None:
    part: dict[str, Any] | None = None
    for table, (column, key) in _STAMPS.items():
        rows = conn.execute(
            sa.text(
                f"SELECT id, {column} AS split FROM {table} "
                f"WHERE tenant_id = :t AND {key} = :a AND {column} IS NOT NULL"
            ),
            {"t": tenant, "a": agent.id},
        ).all()
        for row in rows:
            split = dict(_mapping(row.split))
            grant = _mapping(split.get("grant"))
            if split.get("v") != 1 or not grant or "rules" in grant:
                continue
            if part is None:
                part = _rules_part(conn, agent)
            split["grant"] = {**grant, "rules": part}
            conn.execute(
                sa.text(f"UPDATE {table} SET {column} = CAST(:s AS jsonb) WHERE id = :i"),
                {"s": json.dumps(split), "i": row.id},
            )


def _strip_agent(conn: sa.Connection, tenant: uuid.UUID, agent: Any) -> None:
    frame = _mapping(agent.frame)
    # The stamps first, from the rules as they are.
    _add_rules_to_stamps(conn, tenant, agent)
    if not agent.guardrails:
        return
    narrowing, definition = strip(_mapping(agent.narrowing), _mapping(agent.definition), frame)
    if (narrowing, definition) != (
        dict(_mapping(agent.narrowing)),
        dict(_mapping(agent.definition)),
    ):
        _backup(
            conn,
            tenant,
            agent.id,
            "agent",
            agent.id,
            (agent.narrowing or {}, agent.definition or {}),
            (narrowing, definition),
            None,
        )
        conn.execute(
            sa.text(
                "UPDATE agent SET narrowing = CAST(:n AS jsonb), definition = CAST(:d AS jsonb) "
                "WHERE id = :i"
            ),
            {"n": json.dumps(narrowing), "d": json.dumps(definition), "i": agent.id},
        )
    # Versions first: a suite of a version takes that version's new hash.
    rehashed: dict[bytes, bytes] = {}
    for table in ("agent_version", "agent_test_suite_run"):
        for row in conn.execute(_ROWS[table], {"t": tenant, "a": agent.id}).all():
            _strip_payload(conn, tenant, table, agent.id, frame, row, rehashed)


def upgrade() -> None:
    _create_table()
    conn = op.get_bind()
    for tenant in conn.execute(_TENANTS).scalars().all():
        _set_tenant(conn, tenant)
        for row in conn.execute(_AGENTS, {"t": tenant}).all():
            _strip_agent(conn, tenant, row)
        # Stamps of agents the strip skips (the Assistant) get their part too.
        for row in conn.execute(
            sa.text("""
                SELECT a.id, a.narrowing, a.definition, a.presentation, a.guardrails,
                       a.current_version_id, d.frame
                FROM agent a LEFT JOIN department d ON d.id = a.department_id
                WHERE a.tenant_id = :t AND (a.deleted_at IS NOT NULL OR a.is_tenant_assistant)
            """),
            {"t": tenant},
        ).all():
            _add_rules_to_stamps(conn, tenant, row)


def _restore_rows(conn: sa.Connection, tenant: uuid.UUID) -> None:
    backups = conn.execute(
        sa.text(
            f"SELECT source, row_id, narrowing, definition, stripped_narrowing, payload_hash "
            f"FROM {_TABLE} WHERE tenant_id = :t ORDER BY source, row_id"
        ),
        {"t": tenant},
    ).all()
    for b in backups:
        if b.source == "agent":
            row = conn.execute(
                sa.text("SELECT narrowing, definition FROM agent WHERE id = :i"), {"i": b.row_id}
            ).one_or_none()
            if row is None:
                continue
            narrowing, definition = restore(
                _mapping(row.narrowing),
                _mapping(row.definition),
                {
                    "narrowing": b.narrowing,
                    "definition": b.definition,
                    "stripped_narrowing": b.stripped_narrowing,
                },
            )
            conn.execute(
                sa.text(
                    "UPDATE agent SET narrowing = CAST(:n AS jsonb), "
                    "definition = CAST(:d AS jsonb) WHERE id = :i"
                ),
                {"n": json.dumps(narrowing), "d": json.dumps(definition), "i": b.row_id},
            )
            continue
        found = conn.execute(
            sa.text(f"SELECT payload FROM {b.source} WHERE id = :i"), {"i": b.row_id}
        ).scalar_one_or_none()
        if found is None:
            continue
        payload = dict(_mapping(found))
        if "narrowing" in payload:
            payload["narrowing"] = b.narrowing
        if "definition" in payload:
            payload["definition"] = b.definition
        conn.execute(
            _UPDATE[b.source],
            {"p": json.dumps(payload), "h": bytes(b.payload_hash), "i": b.row_id},
        )


def downgrade() -> None:
    conn = op.get_bind()
    has_table = conn.execute(sa.text(f"SELECT to_regclass('{_TABLE}') IS NOT NULL")).scalar()
    for tenant in conn.execute(_TENANTS).scalars().all():
        _set_tenant(conn, tenant)
        if has_table:
            _restore_rows(conn, tenant)
        for table, (column, _key) in _STAMPS.items():
            conn.execute(
                sa.text(
                    f"UPDATE {table} SET {column} = jsonb_set({column}, '{{grant}}', "
                    f"({column} -> 'grant') - 'rules') "
                    f"WHERE tenant_id = :t AND {column} IS NOT NULL "
                    f"AND ({column} -> 'grant') ? 'rules'"
                ),
                {"t": tenant},
            )
    op.execute(f"DROP TABLE IF EXISTS {_TABLE}")
    logger.info("0163 downgrade: old guardrail settings restored from %s", _TABLE)

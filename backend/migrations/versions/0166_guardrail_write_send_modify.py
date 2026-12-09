"""Guardrail rules: old template `write`/`send` become `modify`, and the
`never` change rules they caused are lifted.

Migration 0087 merged `write`/`send` into `modify` on every stored frame
and narrowing. Departments instantiated later from the shipped
`crm_vertrieb_agent` and `helpdesk_support_agent` templates stored the
template's `write = true` / `send = true` untyped again, which
`ToolPolicy.from_json` and the legacy conversion never read: those
departments have had "modify off", and 0164 copied that into their agents'
rules as a migrated `never` on change actions. The owner decided
(2026-12-09) that these departments get their change rights back:

1. Every tool entry with `write` or `send` -- in a department's `frame`
   and `frame_capa_defaults`, an agent's narrowing, and the narrowing of
   every version and test-suite payload -- gets `modify = write or send`
   (each read as set only when it is `true`) where it has no `modify`; an
   explicit `modify` (`false` included) stays. The two keys are dropped.
2. In every non-deleted agent's rules (not the tenant Assistant's, which
   0164 left without rules) -- the working copy, every version payload and
   every test-suite payload -- the migrated `never` rules that the old
   reading alone caused are lifted: a rule the 0164 conversion
   (`oc8.guardrails.legacy.rules_from_legacy`) writes under the stored
   frame and narrowing but not once they are typed, that is still exactly
   what 0164 wrote (same id, `origin` `migrated`, accepted, same
   `rule_hash`). A rule somebody edited, un-accepted or wrote stays. Those
   agents then follow their basic setting for changes: Ausgewogen still
   asks before outward, delete and irreversible actions.
3. Version and suite `payload_hash` are recomputed over the payload without
   `_meta`; a suite that carried a version's hash gets that version's new
   hash, any other the hash of its new payload, as in 0164/0165 -- so an
   agent tested before is tested after.

Confirmations: a person's connection confirmation is not re-fingerprinted
here. Its `core` and the binding digest read the department's frame and
`frame_capa_defaults`, and the narrowing, as they were
(`oc8.guardrails.legacy_view`, against the backup below), and so do the
grant's `tools` and `frame` for a shared department, whose rights the
runtime no longer reads. The grant's `rules` part is read as the agent
runs: where step 2 lifted a `never`, that is a loosening, and the
confirmation stops holding until the person confirms again. That is
intended -- the owner asked for the loosening, and a person who confirmed
an agent that could not change data should confirm one that can. Where
nothing was lifted (a rule a person edited, a department whose only
change was `frame_capa_defaults`), every confirmation keeps holding. A
personal department's closed frame is the runtime floor, so its frame is
read as it is now: a loosening there breaks the confirmation too.

Every changed row's old values go into `guardrail_modify_legacy` first
(`before`: the changed keys as they were; `after`: as written; the old
`payload_hash`). DO NOT PRUNE that table: confirmation fingerprints read it
for as long as a confirmation stamped before this revision exists, and the
downgrade needs it. Downgrade puts every version and suite payload and hash
back exactly, a department's or agent's column back where nobody changed
it since, makes sure each restored migrated rule has its 0164 status row,
and drops the table. Running the upgrade twice changes nothing more.

The migration role owns the tables and bypasses row-level security; the
writes still set `app.tenant_id` per tenant.

Revision ID: 0166
Revises: 0165
"""

from __future__ import annotations

import copy
import json
import logging
import uuid
from collections.abc import Mapping, Sequence
from typing import Any

import sqlalchemy as sa
from alembic import op

from oc8.agents.versioning import payload_hash
from oc8.guardrails.legacy import rules_from_legacy
from oc8.guardrails.model import GuardrailRule, rule_hash

revision: str = "0166"
down_revision: str | None = "0165"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

logger = logging.getLogger("alembic.runtime.migration")

_TABLE = "guardrail_modify_legacy"
_STRIP_TABLE = "agent_guardrail_legacy"
_META_KEY = "_meta"
_LEGACY_RIGHTS = ("write", "send")
#: As 0164 marks the status rows of the rules it wrote.
_STATUS_DETAIL = {"backfill": "0164"}

_TENANTS = sa.text(
    "SELECT tenant_id FROM department UNION SELECT tenant_id FROM agent ORDER BY tenant_id"
)
_DEPARTMENTS = sa.text(
    "SELECT id, frame, frame_capa_defaults, kind FROM department WHERE tenant_id = :t ORDER BY id"
)
_AGENTS = sa.text("""
    SELECT a.id, a.department_id, a.narrowing, a.definition, a.presentation, a.guardrails,
           (a.deleted_at IS NULL AND NOT a.is_tenant_assistant) AS ruled
    FROM agent a WHERE a.tenant_id = :t ORDER BY a.id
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
    INSERT INTO {_TABLE} (id, tenant_id, agent_id, source, row_id, before, after, payload_hash)
    VALUES (:id, :t, :a, :s, :r, CAST(:b AS jsonb), CAST(:af AS jsonb), :h)
    ON CONFLICT (source, row_id) DO NOTHING
""")
_INSERT_STATUS = sa.text("""
    INSERT INTO agent_guardrail_rule_status
        (id, tenant_id, agent_id, rule_id, rule_hash, "check", detail, effective_since)
    VALUES (:id, :t, :a, :r, :h, 'checkable', CAST(:d AS jsonb), now())
    ON CONFLICT (agent_id, rule_id, rule_hash) DO NOTHING
""")


def _mapping(raw: Any) -> Mapping[str, Any]:
    return raw if isinstance(raw, Mapping) else {}


def _set_tenant(conn: sa.Connection, tenant: uuid.UUID) -> None:
    conn.execute(sa.text("SELECT set_config('app.tenant_id', :t, true)"), {"t": str(tenant)})


def _column(value: Any) -> str | None:
    """A JSONB column value as a bind parameter: SQL NULL stays NULL."""
    return None if value is None else json.dumps(value)


def _hash_of(payload: Mapping[str, Any]) -> bytes:
    return payload_hash({k: v for k, v in payload.items() if k != _META_KEY})


# -- typing write/send (a frozen copy, not `departments.frames.typed_tool_entry`) --


def _typed_entry(raw: Any) -> Any:
    if not isinstance(raw, Mapping) or not any(k in raw for k in _LEGACY_RIGHTS):
        return raw
    entry = {k: copy.deepcopy(v) for k, v in raw.items() if k not in _LEGACY_RIGHTS}
    if "modify" not in raw:
        entry["modify"] = any(raw.get(k) is True for k in _LEGACY_RIGHTS)
    return entry


def typed(container: Any) -> Any:
    """A frame or narrowing with every tool entry typed; anything else, or
    one without `write`/`send`, unchanged (the same object)."""
    if not isinstance(container, Mapping):
        return container
    tools = container.get("tools")
    if not isinstance(tools, Mapping) or not any(
        isinstance(v, Mapping) and any(k in v for k in _LEGACY_RIGHTS) for v in tools.values()
    ):
        return container
    return {**container, "tools": {k: _typed_entry(v) for k, v in tools.items()}}


# -- lifting the rules the old reading caused --------------------------------------


class _Context:
    """What the 0164 conversion of one payload reads: the frame before and
    after typing, the narrowing and definition as 0164 saw them, the
    agent's threshold and whether the department is personal."""

    def __init__(
        self,
        frame: Mapping[str, Any],
        typed_frame: Mapping[str, Any],
        narrowing: Mapping[str, Any],
        definition: Mapping[str, Any],
        threshold: Any,
        admin_frame: bool,
    ) -> None:
        self.frame = frame
        self.typed_frame = typed_frame
        self.narrowing = narrowing
        self.definition = definition
        self.threshold = threshold
        self.admin_frame = admin_frame

    def lifted(self) -> dict[str, GuardrailRule]:
        """The migrated `never` rules (by id) the conversion writes under the
        stored settings and not under the typed ones."""
        typed_narrowing = typed(self.narrowing)
        if self.typed_frame is self.frame and typed_narrowing is self.narrowing:
            return {}

        def convert(frame: Mapping[str, Any], narrowing: Mapping[str, Any]) -> list[GuardrailRule]:
            return rules_from_legacy(
                frame=frame,
                narrowing=narrowing,
                definition=self.definition,
                agent_threshold_eur=self.threshold,
                admin_frame=self.admin_frame,
            ).rules

        after = {r.id: rule_hash(r) for r in convert(self.typed_frame, _mapping(typed_narrowing))}
        return {
            r.id: r
            for r in convert(self.frame, self.narrowing)
            if r.state == "never" and after.get(r.id) != rule_hash(r)
        }


def _unchanged_migrated(raw: Any, wanted: Mapping[str, GuardrailRule]) -> bool:
    """Whether a stored rule is one of `wanted`, exactly as 0164 wrote it:
    same id, `origin` `migrated`, accepted, same `rule_hash` -- and nothing
    else of it (its text) changed either."""
    if not isinstance(raw, Mapping):
        return False
    expected = wanted.get(str(raw.get("id")))
    if expected is None or raw.get("origin") != "migrated" or raw.get("accepted") is not True:
        return False
    try:
        rule = GuardrailRule.model_validate(raw)
    except ValueError:
        return False
    return rule_hash(rule) == rule_hash(expected) and rule.model_dump(
        mode="json"
    ) == expected.model_dump(mode="json")


def _lift(guardrails: Any, wanted: Mapping[str, GuardrailRule]) -> Any:
    """`guardrails` without the unchanged migrated rules in `wanted`; the
    same object when there are none."""
    if not wanted or not isinstance(guardrails, Mapping):
        return guardrails
    rules = guardrails.get("rules")
    if not isinstance(rules, list):
        return guardrails
    kept = [r for r in rules if not _unchanged_migrated(r, wanted)]
    if len(kept) == len(rules):
        return guardrails
    return {**guardrails, "rules": kept}


# -- the backup table --------------------------------------------------------------


def _create_table() -> None:
    op.execute(f"""
        CREATE TABLE IF NOT EXISTS {_TABLE} (
            id uuid PRIMARY KEY,
            tenant_id uuid NOT NULL,
            agent_id uuid,
            source text NOT NULL,
            row_id uuid NOT NULL,
            before jsonb NOT NULL,
            after jsonb NOT NULL,
            payload_hash bytea,
            created_at timestamptz NOT NULL DEFAULT now(),
            updated_at timestamptz NOT NULL DEFAULT now(),
            CONSTRAINT uq_guardrail_modify_legacy_row UNIQUE (source, row_id)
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
    agent_id: uuid.UUID | None,
    source: str,
    row_id: uuid.UUID,
    before: Mapping[str, Any],
    after: Mapping[str, Any],
    old_hash: bytes | None = None,
) -> None:
    conn.execute(
        _BACKUP,
        {
            "id": uuid.uuid4(),
            "t": tenant,
            "a": agent_id,
            "s": source,
            "r": row_id,
            "b": json.dumps(before),
            "af": json.dumps(after),
            "h": old_hash,
        },
    )


# -- the upgrade -------------------------------------------------------------------


class _Department:
    def __init__(self, row: Any) -> None:
        self.frame = _mapping(row.frame)
        self.typed_frame = typed(self.frame)
        self.admin_frame = row.kind == "personal"


def _type_departments(conn: sa.Connection, tenant: uuid.UUID) -> dict[uuid.UUID, _Department]:
    out: dict[uuid.UUID, _Department] = {}
    for row in conn.execute(_DEPARTMENTS, {"t": tenant}).all():
        dept = _Department(row)
        out[row.id] = dept
        before = {"frame": row.frame, "frame_capa_defaults": row.frame_capa_defaults}
        after = {"frame": typed(row.frame), "frame_capa_defaults": typed(row.frame_capa_defaults)}
        if after == before:
            continue
        _backup(conn, tenant, None, "department", row.id, before, after)
        conn.execute(
            sa.text(
                "UPDATE department SET frame = CAST(:f AS jsonb), "
                "frame_capa_defaults = CAST(:c AS jsonb) WHERE id = :i"
            ),
            {
                "f": _column(after["frame"]),
                "c": _column(after["frame_capa_defaults"]),
                "i": row.id,
            },
        )
    return out


def _strip_backups(
    conn: sa.Connection, agent_id: uuid.UUID
) -> dict[tuple[str, uuid.UUID], tuple[Any, Any]]:
    """0165's backups of the agent: (source, row_id) -> (narrowing,
    definition) as 0164 converted them."""
    rows = conn.execute(
        sa.text(
            f"SELECT source, row_id, narrowing, definition FROM {_STRIP_TABLE} WHERE agent_id = :a"
        ),
        {"a": agent_id},
    ).all()
    return {(r.source, r.row_id): (r.narrowing, r.definition) for r in rows}


def _process_payload(
    conn: sa.Connection,
    tenant: uuid.UUID,
    table: str,
    agent: Any,
    dept: _Department | None,
    backups: Mapping[tuple[str, uuid.UUID], tuple[Any, Any]],
    row: Any,
    rehashed: dict[bytes, bytes],
) -> None:
    payload = dict(_mapping(row.payload))
    new = dict(payload)
    if "narrowing" in payload:
        new["narrowing"] = typed(payload["narrowing"])
    if agent.ruled and dept is not None and payload.get("guardrails"):
        # As 0164 converted this payload: its own narrowing and definition
        # before 0165 stripped them (or the agent's, as `legacy_view` reads).
        seen = backups.get((table, row.id)) or backups.get(("agent", agent.id))
        narrowing = seen[0] if seen else payload.get("narrowing", agent.narrowing)
        definition = seen[1] if seen else payload.get("definition", agent.definition)
        context = _Context(
            dept.frame,
            dept.typed_frame,
            _mapping(narrowing),
            _mapping(definition),
            _mapping(agent.presentation).get("approval_value_eur"),
            dept.admin_frame,
        )
        new["guardrails"] = _lift(payload["guardrails"], context.lifted())
    if new == payload:
        return
    old_hash = bytes(row.payload_hash)
    keys = [k for k in ("narrowing", "guardrails") if new.get(k) != payload.get(k)]
    _backup(
        conn,
        tenant,
        agent.id,
        table,
        row.id,
        {k: payload[k] for k in keys},
        {k: new[k] for k in keys},
        old_hash,
    )
    new_hash = rehashed.get(old_hash) or _hash_of(new)
    conn.execute(_UPDATE[table], {"p": json.dumps(new), "h": new_hash, "i": row.id})
    if table == "agent_version":
        rehashed[old_hash] = new_hash


def _process_agent(
    conn: sa.Connection,
    tenant: uuid.UUID,
    agent: Any,
    departments: Mapping[uuid.UUID, _Department],
) -> None:
    dept = departments.get(agent.department_id)
    backups = _strip_backups(conn, agent.id)
    narrowing = typed(agent.narrowing)
    guardrails = agent.guardrails
    if agent.ruled and dept is not None:
        seen = backups.get(("agent", agent.id))
        context = _Context(
            dept.frame,
            dept.typed_frame,
            _mapping(seen[0] if seen else agent.narrowing),
            _mapping(seen[1] if seen else agent.definition),
            _mapping(agent.presentation).get("approval_value_eur"),
            dept.admin_frame,
        )
        guardrails = _lift(agent.guardrails, context.lifted())
    if narrowing is not agent.narrowing or guardrails is not agent.guardrails:
        before = {"narrowing": agent.narrowing, "guardrails": agent.guardrails}
        after = {"narrowing": narrowing, "guardrails": guardrails}
        _backup(conn, tenant, agent.id, "agent", agent.id, before, after)
        conn.execute(
            sa.text(
                "UPDATE agent SET narrowing = CAST(:n AS jsonb), guardrails = CAST(:g AS jsonb) "
                "WHERE id = :i"
            ),
            {"n": _column(narrowing), "g": _column(guardrails), "i": agent.id},
        )
    # Versions first: a suite of a version takes that version's new hash.
    rehashed: dict[bytes, bytes] = {}
    for table in ("agent_version", "agent_test_suite_run"):
        for row in conn.execute(_ROWS[table], {"t": tenant, "a": agent.id}).all():
            _process_payload(conn, tenant, table, agent, dept, backups, row, rehashed)


def upgrade() -> None:
    _create_table()
    conn = op.get_bind()
    for tenant in conn.execute(_TENANTS).scalars().all():
        _set_tenant(conn, tenant)
        departments = _type_departments(conn, tenant)
        for row in conn.execute(_AGENTS, {"t": tenant}).all():
            _process_agent(conn, tenant, row, departments)


# -- the downgrade -----------------------------------------------------------------


def _restored_rules(before: Any, after: Any) -> list[GuardrailRule]:
    """The rules the upgrade lifted: in `before`, not in `after`."""
    kept = {
        json.dumps(r, sort_keys=True) for r in (_mapping(after).get("rules") or []) if r is not None
    }
    out: list[GuardrailRule] = []
    for raw in _mapping(before).get("rules") or []:
        if json.dumps(raw, sort_keys=True) in kept:
            continue
        try:
            out.append(GuardrailRule.model_validate(raw))
        except ValueError:
            continue
    return out


def _ensure_statuses(
    conn: sa.Connection, tenant: uuid.UUID, agent_id: uuid.UUID, rules: list[GuardrailRule]
) -> None:
    for rule in rules:
        conn.execute(
            _INSERT_STATUS,
            {
                "id": uuid.uuid4(),
                "t": tenant,
                "a": agent_id,
                "r": rule.id,
                "h": rule_hash(rule),
                "d": json.dumps(_STATUS_DETAIL),
            },
        )


def _restore_columns(
    conn: sa.Connection, table: str, row_id: uuid.UUID, before: Any, after: Any
) -> list[str]:
    """Each column back where it is still what the upgrade wrote; the
    columns restored."""
    columns = list(_mapping(before))
    current = (
        conn.execute(
            sa.text(f"SELECT {', '.join(columns)} FROM {table} WHERE id = :i"), {"i": row_id}
        )
        .mappings()
        .one_or_none()
    )
    if current is None:
        return []
    restored: list[str] = []
    for column in columns:
        if current[column] != after.get(column):
            continue
        conn.execute(
            sa.text(f"UPDATE {table} SET {column} = CAST(:v AS jsonb) WHERE id = :i"),
            {"v": _column(before[column]), "i": row_id},
        )
        restored.append(column)
    return restored


def _restore(conn: sa.Connection, tenant: uuid.UUID) -> None:
    backups = conn.execute(
        sa.text(
            f"SELECT source, row_id, agent_id, before, after, payload_hash FROM {_TABLE} "
            "WHERE tenant_id = :t ORDER BY source, row_id"
        ),
        {"t": tenant},
    ).all()
    for b in backups:
        before, after = _mapping(b.before), _mapping(b.after)
        if b.source in ("department", "agent"):
            restored = _restore_columns(conn, b.source, b.row_id, before, after)
            if "guardrails" in restored:
                rules = _restored_rules(before.get("guardrails"), after.get("guardrails"))
                _ensure_statuses(conn, tenant, b.agent_id, rules)
            continue
        found = conn.execute(
            sa.text(f"SELECT payload FROM {b.source} WHERE id = :i"), {"i": b.row_id}
        ).scalar_one_or_none()
        if found is None:
            continue
        payload = dict(_mapping(found))
        payload.update(before)
        conn.execute(
            _UPDATE[b.source],
            {"p": json.dumps(payload), "h": bytes(b.payload_hash), "i": b.row_id},
        )
        if "guardrails" in before:
            rules = _restored_rules(before["guardrails"], after.get("guardrails"))
            _ensure_statuses(conn, tenant, b.agent_id, rules)


def downgrade() -> None:
    conn = op.get_bind()
    has_table = conn.execute(sa.text(f"SELECT to_regclass('{_TABLE}') IS NOT NULL")).scalar()
    if has_table:
        for tenant in conn.execute(_TENANTS).scalars().all():
            _set_tenant(conn, tenant)
            _restore(conn, tenant)
    op.execute(f"DROP TABLE IF EXISTS {_TABLE}")
    logger.info("0166 downgrade: write/send and migrated never rules restored from %s", _TABLE)

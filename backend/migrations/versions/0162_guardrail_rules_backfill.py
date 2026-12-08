"""Guardrail rules: every agent's old guardrail settings become rules.

For every agent that is not deleted and not the tenant Assistant (whose
connection calls go through Copilot direct access, which is unchanged):

1. `agent.guardrails` is set from its department frame, its narrowing, its
   autonomy and its own `approval_value_eur`
   (`oc8.guardrails.legacy.rules_from_legacy`; a personal department's
   closed frame stays the admin floor). Never looser than before.
2. Every `agent_version` payload without rules -- the versions runs are
   pinned to -- gets the rules its OWN narrowing and definition convert to
   under the current frame; `payload_hash` is recomputed
   (`oc8.agents.versioning.payload_hash`, over the payload without `_meta`).
3. Every `agent_test_suite_run` payload without rules gets them the same
   way. A suite is matched to a configuration by `payload_hash`
   (`agent_tests.gate._draft_suite`, `suites.draft_suite`): a suite that
   carried a version's hash gets that version's new hash, any other the
   hash of its new payload -- so an agent tested before is tested after.
4. Every migrated rule gets a `checkable` status row.

Nothing is taken away: the narrowing's guardrail fields, `definition.
autonomy` and `b5_grants` stay where they are, read by the runtimes until
they read rules. Removing them is a later revision. So the working copy and
its current version still agree, and no agent shows an unpublished change.

What a payload was before is kept in its `_meta` (`guardrails_backfill`:
whether `guardrails` was absent or `{}`, the old hash, the old `_meta`),
which no hash covers. Downgrade puts every payload and hash back exactly,
resets the rules of agents whose rules are all migrated to `{}`, and drops
the migrated status rows (`rule_id` `m-...`). An agent or payload that
already has rules is left alone, so the upgrade can run twice.

The migration role owns the tables and bypasses row-level security; the
writes still set `app.tenant_id` per tenant.

Revision ID: 0162
Revises: 0161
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
from oc8.guardrails.legacy import guardrails_json, rules_from_legacy
from oc8.guardrails.model import GuardrailSet, rule_hash

revision: str = "0162"
down_revision: str | None = "0161"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

logger = logging.getLogger("alembic.runtime.migration")

_META_KEY = "_meta"
_MARKER = "guardrails_backfill"

_TENANTS = sa.text("SELECT DISTINCT tenant_id FROM agent ORDER BY tenant_id")
_AGENTS = sa.text("""
    SELECT a.id, a.narrowing, a.definition, a.presentation, a.guardrails,
           d.frame, d.kind
    FROM agent a LEFT JOIN department d ON d.id = a.department_id
    WHERE a.tenant_id = :t AND a.deleted_at IS NULL AND NOT a.is_tenant_assistant
    ORDER BY a.id
""")
_VERSIONS = sa.text(
    "SELECT id, payload, payload_hash FROM agent_version "
    "WHERE tenant_id = :t AND agent_id = :a ORDER BY id"
)
_SUITES = sa.text(
    "SELECT id, payload, payload_hash FROM agent_test_suite_run "
    "WHERE tenant_id = :t AND agent_id = :a ORDER BY id"
)
_UPDATE = {
    "agent_version": sa.text(
        "UPDATE agent_version SET payload = CAST(:p AS jsonb), payload_hash = :h WHERE id = :i"
    ),
    "agent_test_suite_run": sa.text(
        "UPDATE agent_test_suite_run SET payload = CAST(:p AS jsonb), payload_hash = :h "
        "WHERE id = :i"
    ),
}
_INSERT_STATUS = sa.text("""
    INSERT INTO agent_guardrail_rule_status
        (id, tenant_id, agent_id, rule_id, rule_hash, "check", detail, effective_since)
    VALUES (:id, :t, :a, :r, :h, 'checkable', '{}'::jsonb, now())
    ON CONFLICT (agent_id, rule_id, rule_hash) DO NOTHING
""")


def _mapping(raw: Any) -> Mapping[str, Any]:
    return raw if isinstance(raw, Mapping) else {}


def _set_tenant(conn: sa.Connection, tenant: uuid.UUID) -> None:
    conn.execute(sa.text("SELECT set_config('app.tenant_id', :t, true)"), {"t": str(tenant)})


def _hash_of(payload: Mapping[str, Any]) -> bytes:
    return payload_hash({k: v for k, v in payload.items() if k != _META_KEY})


class _Agent:
    def __init__(self, row: Any) -> None:
        self.id: uuid.UUID = row.id
        self.frame = _mapping(row.frame)
        self.admin_frame = row.kind == "personal"
        self.threshold = _mapping(row.presentation).get("approval_value_eur")
        self.narrowing = _mapping(row.narrowing)
        self.definition = _mapping(row.definition)
        self.guardrails = row.guardrails

    def rules(self, narrowing: Any, definition: Any) -> GuardrailSet:
        return rules_from_legacy(
            frame=self.frame,
            narrowing=_mapping(narrowing),
            definition=_mapping(definition),
            agent_threshold_eur=self.threshold,
            admin_frame=self.admin_frame,
        )


def _backfill_payload(
    conn: sa.Connection,
    table: str,
    agent: _Agent,
    row: Any,
    rehashed: dict[bytes, bytes],
) -> GuardrailSet | None:
    payload = dict(_mapping(row.payload))
    if payload.get("guardrails"):
        return None
    marker: dict[str, Any] = {
        "was": "empty" if "guardrails" in payload else "absent",
        "hash": bytes(row.payload_hash).hex(),
    }
    if _META_KEY in payload:
        marker["meta"] = payload[_META_KEY]
    # A payload from before a field was versioned ran with the row's value
    # (`versioning.resolved_payload`).
    gs = agent.rules(
        payload.get("narrowing", agent.narrowing), payload.get("definition", agent.definition)
    )
    payload["guardrails"] = guardrails_json(gs)
    old_meta = payload.get(_META_KEY)
    payload[_META_KEY] = {**(old_meta if isinstance(old_meta, dict) else {}), _MARKER: marker}
    new_hash = rehashed.get(bytes(row.payload_hash)) or _hash_of(payload)
    conn.execute(_UPDATE[table], {"p": json.dumps(payload), "h": new_hash, "i": row.id})
    if table == "agent_version":
        rehashed[bytes(row.payload_hash)] = new_hash
    return gs


def _backfill_agent(conn: sa.Connection, tenant: uuid.UUID, agent: _Agent) -> None:
    migrated: dict[tuple[str, str], None] = {}

    def keep(gs: GuardrailSet | None) -> None:
        if gs is not None:
            migrated.update(((r.id, rule_hash(r)), None) for r in gs.rules)

    if not agent.guardrails:
        gs = agent.rules(agent.narrowing, agent.definition)
        conn.execute(
            sa.text("UPDATE agent SET guardrails = CAST(:g AS jsonb) WHERE id = :i"),
            {"g": json.dumps(guardrails_json(gs)), "i": agent.id},
        )
        keep(gs)
    # Versions first: a suite of a version takes that version's new hash.
    rehashed: dict[bytes, bytes] = {}
    for row in conn.execute(_VERSIONS, {"t": tenant, "a": agent.id}).all():
        keep(_backfill_payload(conn, "agent_version", agent, row, rehashed))
    for row in conn.execute(_SUITES, {"t": tenant, "a": agent.id}).all():
        keep(_backfill_payload(conn, "agent_test_suite_run", agent, row, rehashed))
    for rule_id, hashed_rule in migrated:
        conn.execute(
            _INSERT_STATUS,
            {"id": uuid.uuid4(), "t": tenant, "a": agent.id, "r": rule_id, "h": hashed_rule},
        )


def upgrade() -> None:
    conn = op.get_bind()
    for tenant in conn.execute(_TENANTS).scalars().all():
        _set_tenant(conn, tenant)
        for row in conn.execute(_AGENTS, {"t": tenant}).all():
            _backfill_agent(conn, tenant, _Agent(row))


def _restore(conn: sa.Connection, table: str, tenant: uuid.UUID) -> None:
    rows = conn.execute(
        sa.text(
            f"SELECT id, payload FROM {table} WHERE tenant_id = :t "
            f"AND (payload -> '{_META_KEY}') ? '{_MARKER}'"
        ),
        {"t": tenant},
    ).all()
    for row in rows:
        payload = dict(row.payload)
        marker = payload[_META_KEY][_MARKER]
        if marker.get("was") == "empty":
            payload["guardrails"] = {}
        else:
            payload.pop("guardrails", None)
        if "meta" in marker:
            payload[_META_KEY] = marker["meta"]
        else:
            payload.pop(_META_KEY, None)
        conn.execute(
            _UPDATE[table],
            {"p": json.dumps(payload), "h": bytes.fromhex(marker["hash"]), "i": row.id},
        )


def _only_migrated(guardrails: Any) -> bool:
    rules = _mapping(guardrails).get("rules")
    return isinstance(rules, list) and all(
        isinstance(r, Mapping) and r.get("origin") == "migrated" for r in rules
    )


def downgrade() -> None:
    conn = op.get_bind()
    for tenant in conn.execute(_TENANTS).scalars().all():
        _set_tenant(conn, tenant)
        _restore(conn, "agent_version", tenant)
        _restore(conn, "agent_test_suite_run", tenant)
        agents = conn.execute(
            sa.text("SELECT id, guardrails FROM agent WHERE tenant_id = :t AND guardrails <> '{}'"),
            {"t": tenant},
        ).all()
        for row in agents:
            if _only_migrated(row.guardrails):
                conn.execute(
                    sa.text("UPDATE agent SET guardrails = '{}'::jsonb WHERE id = :i"),
                    {"i": row.id},
                )
        conn.execute(
            sa.text(
                "DELETE FROM agent_guardrail_rule_status "
                "WHERE tenant_id = :t AND rule_id LIKE 'm-%'"
            ),
            {"t": tenant},
        )
    logger.info("0162 downgrade: migrated guardrail rules removed, payloads restored")

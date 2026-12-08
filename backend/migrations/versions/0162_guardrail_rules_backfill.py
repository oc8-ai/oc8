"""Guardrail rules: every agent's old guardrail settings become rules.

For every agent that is not deleted and not the tenant Assistant (whose
connection calls go through Copilot direct access, which is unchanged):

1. `agent.guardrails` is set from its department frame, its narrowing, its
   autonomy and its own `approval_value_eur`
   (`oc8.guardrails.legacy.rules_from_legacy`; a personal department's
   closed frame stays the admin floor). Never looser than before.
2. `agent.narrowing` keeps only which connections the agent has
   (`assignment_only`).
3. Every migrated rule gets a `checkable` status row.
4. Every `agent_version` payload without rules -- the versions runs are
   pinned to -- gets the rules its OWN narrowing and definition convert to
   under the current frame, and the reduced narrowing; `payload_hash` is
   recomputed (`oc8.agents.versioning.payload_hash`, `_meta` left out and
   kept). So the working copy and its current version still agree, and no
   agent shows an unpublished change.

`definition.autonomy` and `b5_grants` stay where they are, dormant. An agent
or version that already has rules is left alone, so the upgrade can run
twice. Writes are made per tenant with `app.tenant_id` set, so row-level
security passes for a role that does not bypass it.

Downgrade is a no-op: the legacy columns were never dropped, so there is
nothing to restore them into -- but the guardrail fields the upgrade removed
from each narrowing and version payload (`approval_eur`, `approval_actions`,
`conditions`, `only`, `limits`, the `read`/`modify` switches) are NOT
restored. Code from before this revision reading a migrated narrowing sees
every assigned connection fully open. Downgrade past 0161 then also drops
the rules themselves.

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
from oc8.guardrails.legacy import (
    assignment_only,
    guardrails_json,
    rules_from_legacy,
)
from oc8.guardrails.model import GuardrailSet, rule_hash

revision: str = "0162"
down_revision: str | None = "0161"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

logger = logging.getLogger("alembic.runtime.migration")

_META_KEY = "_meta"

_TENANTS = sa.text(
    "SELECT DISTINCT tenant_id FROM agent "
    "WHERE deleted_at IS NULL AND NOT is_tenant_assistant ORDER BY tenant_id"
)
_AGENTS = sa.text("""
    SELECT a.id, a.narrowing, a.definition, a.presentation, a.guardrails,
           d.frame, d.kind
    FROM agent a LEFT JOIN department d ON d.id = a.department_id
    WHERE a.tenant_id = :t AND a.deleted_at IS NULL AND NOT a.is_tenant_assistant
    ORDER BY a.id
""")
_VERSIONS = sa.text(
    "SELECT id, payload FROM agent_version WHERE tenant_id = :t AND agent_id = :a ORDER BY id"
)
_UPDATE_AGENT = sa.text(
    "UPDATE agent SET guardrails = CAST(:g AS jsonb), narrowing = CAST(:n AS jsonb) WHERE id = :i"
)
_UPDATE_VERSION = sa.text(
    "UPDATE agent_version SET payload = CAST(:p AS jsonb), payload_hash = :h WHERE id = :i"
)
_INSERT_STATUS = sa.text("""
    INSERT INTO agent_guardrail_rule_status
        (id, tenant_id, agent_id, rule_id, rule_hash, "check", detail, effective_since)
    VALUES (:id, :t, :a, :r, :h, 'checkable', '{}'::jsonb, now())
    ON CONFLICT (agent_id, rule_id, rule_hash) DO NOTHING
""")


def _mapping(raw: Any) -> Mapping[str, Any]:
    return raw if isinstance(raw, Mapping) else {}


def _threshold(presentation: Any) -> Any:
    return _mapping(presentation).get("approval_value_eur")


def _convert(
    narrowing: Mapping[str, Any],
    definition: Mapping[str, Any],
    *,
    frame: Mapping[str, Any],
    admin_frame: bool,
    threshold: Any,
) -> tuple[GuardrailSet, dict[str, Any]]:
    gs = rules_from_legacy(
        frame=frame,
        narrowing=narrowing,
        definition=definition,
        agent_threshold_eur=threshold,
        admin_frame=admin_frame,
    )
    return gs, assignment_only(frame, narrowing, admin_frame=admin_frame)


def _backfill_agent(conn: sa.Connection, tenant: uuid.UUID, row: Any) -> None:
    frame = _mapping(row.frame)
    admin_frame = row.kind == "personal"
    threshold = _threshold(row.presentation)
    narrowing = _mapping(row.narrowing)
    definition = _mapping(row.definition)
    migrated: dict[tuple[str, str], None] = {}

    if not row.guardrails:
        gs, reduced = _convert(
            narrowing, definition, frame=frame, admin_frame=admin_frame, threshold=threshold
        )
        conn.execute(
            _UPDATE_AGENT,
            {"g": json.dumps(guardrails_json(gs)), "n": json.dumps(reduced), "i": row.id},
        )
        migrated.update(((r.id, rule_hash(r)), None) for r in gs.rules)

    for version in conn.execute(_VERSIONS, {"t": tenant, "a": row.id}).all():
        payload = dict(_mapping(version.payload))
        if payload.get("guardrails"):
            continue
        # A version from before a field was versioned ran with the row's
        # value (`versioning.resolved_payload`): the row as it was.
        gs, reduced = _convert(
            _mapping(payload.get("narrowing", narrowing)),
            _mapping(payload.get("definition", definition)),
            frame=frame,
            admin_frame=admin_frame,
            threshold=threshold,
        )
        payload["guardrails"] = guardrails_json(gs)
        payload["narrowing"] = reduced
        hashed = {k: v for k, v in payload.items() if k != _META_KEY}
        conn.execute(
            _UPDATE_VERSION,
            {"p": json.dumps(payload), "h": payload_hash(hashed), "i": version.id},
        )
        migrated.update(((r.id, rule_hash(r)), None) for r in gs.rules)

    for rule_id, hashed_rule in migrated:
        conn.execute(
            _INSERT_STATUS,
            {"id": uuid.uuid4(), "t": tenant, "a": row.id, "r": rule_id, "h": hashed_rule},
        )


def upgrade() -> None:
    conn = op.get_bind()
    for tenant in conn.execute(_TENANTS).scalars().all():
        conn.execute(sa.text("SELECT set_config('app.tenant_id', :t, true)"), {"t": str(tenant)})
        for row in conn.execute(_AGENTS, {"t": tenant}).all():
            _backfill_agent(conn, tenant, row)


def downgrade() -> None:
    logger.warning(
        "0162 downgrade: agent rules stay and the legacy guardrail fields of each "
        "narrowing are not restored (see the revision docstring)"
    )

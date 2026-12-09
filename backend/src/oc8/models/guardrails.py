"""Guardrail rule check statuses: `agent_guardrail_rule_status` (migration 0163).

The rules themselves live versioned on the agent (`agent.guardrails`). Their
check status lives here, beside the version rather than inside it, so a check
that passes after publishing takes effect without a republish. One row per
rule version: `(agent_id, rule_id, rule_hash)`, where `rule_hash` is
`oc8.guardrails.model.rule_hash`, so editing what a rule does starts a fresh
row and never inherits the old rule's verdict."""

from __future__ import annotations

import datetime as dt
import uuid
from typing import Any

from sqlalchemy import CheckConstraint, DateTime, LargeBinary, Text, UniqueConstraint, Uuid
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from oc8.db.base import Base, TimestampMixin
from oc8.models._mixins import PkMixin, TenantMixin


class AgentGuardrailRuleStatus(Base, PkMixin, TenantMixin, TimestampMixin):
    __tablename__ = "agent_guardrail_rule_status"

    agent_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False, index=True)
    rule_id: Mapped[str] = mapped_column(Text, nullable=False)
    rule_hash: Mapped[str] = mapped_column(Text, nullable=False)
    check: Mapped[str] = mapped_column(Text, nullable=False)
    #: The interpreter's proposal for a text-only rule.
    interpretation: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    detail: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, default=dict, server_default="{}"
    )
    #: Stage 2: how a record-backed condition is looked up.
    check_path: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    #: When the rule took effect in the published version; NULL until then.
    effective_since: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True))

    __table_args__ = (
        CheckConstraint(
            "\"check\" IN ('pending','checkable','uncheckable')",
            name="ck_agent_guardrail_rule_status_check",
        ),
        UniqueConstraint(
            "agent_id", "rule_id", "rule_hash", name="uq_agent_guardrail_rule_status_rule"
        ),
    )


class AgentGuardrailLegacy(Base, PkMixin, TenantMixin, TimestampMixin):
    """What migration 0165 took out of an agent's narrowing and definition
    once the runtimes read rules (`read`, `modify`, `only`, thresholds,
    conditions, limits; `autonomy`, `b5_grants`), per row it changed: the
    agent's working copy (`source` `agent`), a version (`agent_version`) or
    a test suite's payload (`agent_test_suite_run`).

    Kept so the downgrade restores every row byte for byte (its old
    `payload_hash` included), and so a person's confirmation stamped before
    the strip keeps holding: its fingerprint is taken over the row as it
    was (`guardrails.legacy_view`). Nothing enforces these values. A null
    narrowing or definition is kept as JSON null. Never prune this table:
    a confirmation stamped before 0165 reads it for as long as it exists."""

    __tablename__ = "agent_guardrail_legacy"

    agent_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False, index=True)
    source: Mapped[str] = mapped_column(Text, nullable=False)
    row_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    narrowing: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    definition: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    stripped_narrowing: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    stripped_definition: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    #: The row's `payload_hash` before the strip (versions and suites).
    payload_hash: Mapped[bytes | None] = mapped_column(LargeBinary)

    __table_args__ = (UniqueConstraint("source", "row_id", name="uq_agent_guardrail_legacy_row"),)


class GuardrailModifyLegacy(Base, PkMixin, TenantMixin, TimestampMixin):
    """What migration 0166 changed when it turned old template `write`/
    `send` into `modify` and lifted the migrated `never` rules they caused,
    per row: a department (`source` `department`: `frame`,
    `frame_capa_defaults`), an agent's working copy (`agent`: `narrowing`,
    `guardrails`), a version (`agent_version`) or a test suite's payload
    (`agent_test_suite_run`). `before` holds the changed keys as they were,
    `after` as the migration wrote them.

    Kept so the downgrade restores every row (a payload's old
    `payload_hash` included), and so a person's confirmation stamped before
    0166 is fingerprinted over the department frame and narrowing as they
    were (`guardrails.legacy_view`). Never prune this table."""

    __tablename__ = "guardrail_modify_legacy"

    agent_id: Mapped[uuid.UUID | None] = mapped_column(Uuid, index=True)
    source: Mapped[str] = mapped_column(Text, nullable=False)
    row_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    before: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    after: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    payload_hash: Mapped[bytes | None] = mapped_column(LargeBinary)

    __table_args__ = (UniqueConstraint("source", "row_id", name="uq_guardrail_modify_legacy_row"),)

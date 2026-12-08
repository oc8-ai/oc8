"""Guardrail rule check statuses: `agent_guardrail_rule_status` (migration 0161).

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

from sqlalchemy import CheckConstraint, DateTime, Text, UniqueConstraint, Uuid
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

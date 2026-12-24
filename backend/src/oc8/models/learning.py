"""What agents learn from: the outcome signals on their runs, and the
decisions on their held calls.

`RunOutcome` is one signal about one run's quality -- a thumbs rating, an
approval decision, a correction, a failure the agent caused, a judge's
verdict. Written by `oc8.learning.outcomes`; a bad outcome is what a later
reflection turns into a lesson (`lesson_record_id` names it once it did).

`RuleSignal` is one decision on one held call of an agent (one row per root
approval card), and `RuleSuggestion` a rule those decisions suggest for one
action and tier. A suggestion is never applied by itself: a person accepts or
declines it.
"""

from __future__ import annotations

import datetime as dt
import uuid
from decimal import Decimal
from typing import Any

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    DateTime,
    Index,
    Numeric,
    Text,
    UniqueConstraint,
    Uuid,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from oc8.db.base import Base
from oc8.models._mixins import PkMixin, TenantMixin

OUTCOME_KINDS = (
    "feedback_down",
    "feedback_up",
    "approval_rejected",
    "approval_approved",
    "chat_correction",
    "run_failed",
    "judge",
)
OUTCOME_VERDICTS = ("bad", "good", "neutral")

#: The tiers a rule suggestion learns for; delete and irreversible never.
RULE_TIERS = ("write", "outward")
RULE_DECISIONS = ("approved", "rejected")
#: Why the call was held: a plain hold, or a condition on the compared value.
RULE_HOLDS = ("plain", "condition")
#: "always approved" (pattern 1) and "up to X" (pattern 2).
SUGGESTION_PATTERNS = ("always", "up_to", "domains")
SUGGESTION_STATES = ("open", "accepted", "declined", "superseded")


def _in(column: str, values: tuple[str, ...]) -> str:
    return f"{column} IN ({','.join(repr(v) for v in values)})"


class RunOutcome(Base, PkMixin, TenantMixin):
    """One outcome signal on a run (one row per signal, never updated but for
    `lesson_record_id`)."""

    __tablename__ = "run_outcome"

    run_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    agent_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    kind: Mapped[str] = mapped_column(Text, nullable=False)
    verdict: Mapped[str] = mapped_column(Text, nullable=False)
    #: The note, the reason or the correction, trimmed; None without one.
    detail: Mapped[str | None] = mapped_column(Text)
    #: Who gave the signal; None for the run's own failure and a judge.
    actor_member_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    #: The memory record a reflection on this outcome wrote, once it did.
    lesson_record_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    created_at: Mapped[dt.datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )

    __table_args__ = (
        CheckConstraint(_in("kind", OUTCOME_KINDS), name="ck_run_outcome_kind"),
        CheckConstraint(_in("verdict", OUTCOME_VERDICTS), name="ck_run_outcome_verdict"),
        Index("ix_run_outcome_run_id", "run_id"),
        Index("ix_run_outcome_agent_id_created_at", "agent_id", "created_at"),
    )


class RuleSignal(Base, PkMixin, TenantMixin):
    """One decision on one held call of an agent: one row per root approval
    card (never updated). Stores the one compared value only."""

    __tablename__ = "agent_rule_signal"

    agent_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    #: The root approval card the decision was made on.
    approval_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    connection: Mapped[str] = mapped_column(Text, nullable=False)
    tool: Mapped[str] = mapped_column(Text, nullable=False)
    #: The own action the call matched; '' for none.
    own_action: Mapped[str] = mapped_column(Text, nullable=False, default="", server_default="")
    tier: Mapped[str] = mapped_column(Text, nullable=False)
    decision: Mapped[str] = mapped_column(Text, nullable=False)
    hold: Mapped[str] = mapped_column(Text, nullable=False)
    #: The rule whose condition held the call; None for a plain hold.
    rule_id: Mapped[str | None] = mapped_column(Text)
    #: Where the compared value came from (a `FieldRef` dump); None without one.
    value_field: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    #: The one compared value; None without one.
    value: Mapped[Decimal | None] = mapped_column(Numeric)
    #: Lowercased recipient domains of the call, never an address:
    #: {"domains": [...]} or {"unclear": true}; None when the card had no recipients.
    recipient_domains: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    decided_by: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    #: The marker of the published rules for the action when it was decided.
    marker: Mapped[str] = mapped_column(Text, nullable=False)
    decided_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    created_at: Mapped[dt.datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )

    __table_args__ = (
        UniqueConstraint("approval_id", name="uq_agent_rule_signal_approval"),
        CheckConstraint(_in("tier", RULE_TIERS), name="ck_agent_rule_signal_tier"),
        CheckConstraint(_in("decision", RULE_DECISIONS), name="ck_agent_rule_signal_decision"),
        CheckConstraint(_in("hold", RULE_HOLDS), name="ck_agent_rule_signal_hold"),
        Index(
            "ix_agent_rule_signal_action",
            "agent_id",
            "connection",
            "tool",
            "own_action",
            "tier",
            "decided_at",
        ),
    )


class RuleSuggestion(Base, PkMixin, TenantMixin):
    """A rule an agent's decisions suggest for one action and tier: at most
    one `open` per (agent, connection, tool, own action, tier)."""

    __tablename__ = "agent_rule_suggestion"

    agent_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    connection: Mapped[str] = mapped_column(Text, nullable=False)
    tool: Mapped[str] = mapped_column(Text, nullable=False)
    own_action: Mapped[str] = mapped_column(Text, nullable=False, default="", server_default="")
    tier: Mapped[str] = mapped_column(Text, nullable=False)
    pattern: Mapped[str] = mapped_column(Text, nullable=False)
    state: Mapped[str] = mapped_column(Text, nullable=False, default="open", server_default="open")
    #: The suggested bound ("up to X"); None for "always".
    bound: Mapped[Decimal | None] = mapped_column(Numeric)
    #: {"change": "new_rule"|"raise_bound", "field": ...|None,
    #: "target": {"rule_id", "rule_hash", "condition", "old_bound"}|None}
    proposal: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    #: {"approved", "rejected", "highest_approved", "lowest_rejected",
    #: "approvers": {member_id: n}, "approvals": [ids of the decided cards]}
    evidence: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    marker: Mapped[str] = mapped_column(Text, nullable=False)
    decided_by: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    decided_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True))
    #: The rule an accept wrote, and its hash.
    rule_id: Mapped[str | None] = mapped_column(Text)
    rule_hash: Mapped[str | None] = mapped_column(Text)
    #: Whether an accepted rule is published; None until accepted.
    published: Mapped[bool | None] = mapped_column(Boolean)
    created_at: Mapped[dt.datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    updated_at: Mapped[dt.datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )

    __table_args__ = (
        CheckConstraint(_in("tier", RULE_TIERS), name="ck_agent_rule_suggestion_tier"),
        CheckConstraint(
            _in("pattern", SUGGESTION_PATTERNS), name="ck_agent_rule_suggestion_pattern"
        ),
        CheckConstraint(_in("state", SUGGESTION_STATES), name="ck_agent_rule_suggestion_state"),
        Index(
            "ux_agent_rule_suggestion_open",
            "agent_id",
            "connection",
            "tool",
            "own_action",
            "tier",
            unique=True,
            postgresql_where=text("state = 'open'"),
        ),
        Index("ix_agent_rule_suggestion_agent_state", "agent_id", "state"),
    )

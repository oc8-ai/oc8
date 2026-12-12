"""What agents learn from: the outcome signals on their runs.

`RunOutcome` is one signal about one run's quality -- a thumbs rating, an
approval decision, a correction, a failure the agent caused, a judge's
verdict. Written by `oc8.learning.outcomes`; a bad outcome is what a later
reflection turns into a lesson (`lesson_record_id` names it once it did).
"""

from __future__ import annotations

import datetime as dt
import uuid

from sqlalchemy import CheckConstraint, DateTime, Index, Text, Uuid, func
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

"""Batch runs: a spreadsheet run row by row through an agent (migration 0157).

`agent_batch` is one upload and the frozen configuration it runs with;
`agent_batch_row` is one spreadsheet row, its agent run and its result.
Rehearsal rows (`rehearsal=True`) are the trial rows run before the real ones,
so a row index is unique per kind, not per batch."""

from __future__ import annotations

import datetime as dt
import uuid
from typing import Any

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    DateTime,
    Index,
    Integer,
    Text,
    UniqueConstraint,
    Uuid,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from oc8.db.base import Base, TimestampMixin
from oc8.models._mixins import PkMixin, TenantMixin


class AgentBatch(Base, PkMixin, TenantMixin, TimestampMixin):
    __tablename__ = "agent_batch"

    agent_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False, index=True)
    #: The member every row acts as.
    created_by: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    name: Mapped[str] = mapped_column(Text, nullable=False)
    status: Mapped[str] = mapped_column(Text, nullable=False, server_default="draft")
    pause_reason: Mapped[str | None] = mapped_column(Text)
    error: Mapped[str | None] = mapped_column(Text)
    instruction: Mapped[str] = mapped_column(Text, nullable=False, server_default="")
    columns: Mapped[list[str]] = mapped_column(JSONB, nullable=False)
    result_columns: Mapped[list[dict[str, Any]]] = mapped_column(
        JSONB, nullable=False, server_default="[]"
    )
    token_cap: Mapped[int] = mapped_column(BigInteger, nullable=False)
    #: The published version the batch is frozen to.
    agent_version_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    #: The uploaded file; None for a flow's batch, which has none (0167).
    source_key: Mapped[str | None] = mapped_column(Text)
    source_filename: Mapped[str | None] = mapped_column(Text)
    source_content_type: Mapped[str | None] = mapped_column(Text)
    #: The flow run and for-each stage the batch runs for (0167); None for
    #: an uploaded batch.
    flow_run_id: Mapped[uuid.UUID | None] = mapped_column(Uuid, index=True)
    flow_stage_id: Mapped[str | None] = mapped_column(Text)
    row_count: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    cancelled_by: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    started_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True))
    finished_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True))

    __table_args__ = (
        CheckConstraint(
            "status IN ('draft','rehearsing','ready','running','paused','completed',"
            "'cancelled','failed')",
            name="ck_agent_batch_status",
        ),
        CheckConstraint(
            "pause_reason IS NULL OR pause_reason IN "
            "('manual','token_cap','tenant_inactive','agent_paused')",
            name="ck_agent_batch_pause_reason",
        ),
    )


class AgentBatchRow(Base, PkMixin, TenantMixin, TimestampMixin):
    __tablename__ = "agent_batch_row"

    batch_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    #: 0-based position in the spreadsheet.
    row_index: Mapped[int] = mapped_column(Integer, nullable=False)
    rehearsal: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default="false")
    input: Mapped[dict[str, str]] = mapped_column(JSONB, nullable=False)
    status: Mapped[str] = mapped_column(Text, nullable=False, server_default="queued")
    result: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    error: Mapped[str | None] = mapped_column(Text)
    agent_run_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    tokens: Mapped[int] = mapped_column(BigInteger, nullable=False, server_default="0")
    #: Runs the row used up, at most `MAX_ATTEMPTS`; a budget stop gives its
    #: run back.
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    #: Runs the row was given (migration 0158): its runs' idempotency keys
    #: count these, so a run given back never shares its key with the next.
    runs_started: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")

    __table_args__ = (
        UniqueConstraint("batch_id", "rehearsal", "row_index", name="uq_agent_batch_row_index"),
        CheckConstraint(
            "status IN ('queued','running','waiting','done','failed','skipped')",
            name="ck_agent_batch_row_status",
        ),
        Index("ix_agent_batch_row_batch_status", "batch_id", "status"),
    )

"""Cross-department flows: declarative orchestration artifacts + runs (§14a.4)."""

from __future__ import annotations

import datetime as dt
import uuid
from typing import Any

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    LargeBinary,
    Text,
    UniqueConstraint,
    Uuid,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from oc8.db.base import Base, TimestampMixin
from oc8.models._mixins import PkMixin, TenantMixin


class Flow(Base, PkMixin, TenantMixin, TimestampMixin):
    __tablename__ = "flow"

    name: Mapped[str] = mapped_column(Text, nullable=False, index=True)
    current_version_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    # Archived flows are hidden from the list and start no new runs; their
    # runs keep their history.
    archived_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True))
    # Where the canvas draws each stage: `{stage_id: {x, y}}`. A property of
    # the flow, not of a version: moving a box never makes a version.
    layout: Mapped[dict[str, Any] | None] = mapped_column(JSONB)

    __table_args__ = (UniqueConstraint("tenant_id", "name", name="uq_flow_tenant_name"),)


class FlowVersion(Base, PkMixin, TenantMixin, TimestampMixin):
    __tablename__ = "flow_version"

    flow_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False, index=True)
    semver: Mapped[str] = mapped_column(Text, nullable=False)
    spec: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    artifact_hash: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)
    #: The owning department: `spec.trigger.from_department_id` when it names a
    #: live, non-personal department of this tenant, set once at insert (publish
    #: validates it; `oc8.authz.flow_access.flow_department` reads it) and
    #: never moved -- a version
    #: is immutable. NULL means no usable owner: only tenant-wide holders may
    #: see or manage it. A flow's owner is its CURRENT version's; a run's is
    #: its own version's.
    department_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid,
        ForeignKey("department.id", ondelete="SET NULL", name="fk_flow_version_department_id"),
        index=True,
    )

    __table_args__ = (UniqueConstraint("flow_id", "semver", name="uq_flow_version"),)


class FlowRun(Base, PkMixin, TenantMixin, TimestampMixin):
    __tablename__ = "flow_run"

    flow_version_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False, index=True)
    status: Mapped[str] = mapped_column(Text, nullable=False, default="running")
    current_stages: Mapped[list[Any]] = mapped_column(JSONB, nullable=False, default=list)
    context: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False, default=dict)
    trigger_event: Mapped[str | None] = mapped_column(Text)
    #: The member who started the run; agent stages re-check their reach.
    started_by: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    #: What makes a trigger's start exactly-once (`oc8.collab.flow_triggers`),
    #: unique per tenant; NULL (a start by hand) is never deduped.
    trigger_key: Mapped[str | None] = mapped_column(Text)
    #: The trigger that started the run; NULL for a start by hand.
    started_by_trigger_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    #: When the run ended (`flow_engine.end_run`, a cancel); never moved by a
    #: later write, so the finished-event sweep reads it (`collab.flow_finished`).
    finished_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True))

    __table_args__ = (
        CheckConstraint(
            "status IN ('running','completed','failed','suspended','cancelled','rejected')",
            name="ck_flow_run_status",
        ),
        Index(
            "uq_flow_run_trigger_key",
            "tenant_id",
            "trigger_key",
            unique=True,
            postgresql_where=text("trigger_key IS NOT NULL"),
        ),
        Index(
            "ix_flow_run_started_by_trigger_id",
            "started_by_trigger_id",
            postgresql_where=text("started_by_trigger_id IS NOT NULL"),
        ),
        Index(
            "ix_flow_run_finished_at",
            "finished_at",
            "id",
            postgresql_where=text("finished_at IS NOT NULL"),
        ),
    )

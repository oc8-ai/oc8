"""What administrators released to people without a login of their own in a
system (`oc8.data_rights`). Every row widens what somebody sees; none exists
until an administrator writes it (`oc8.data_rights.releases`)."""

from __future__ import annotations

import datetime as dt
import uuid

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    ForeignKey,
    Text,
    UniqueConstraint,
    Uuid,
    func,
)
from sqlalchemy.orm import Mapped, mapped_column

from oc8.db.base import Base
from oc8.models._mixins import PkMixin, TenantMixin


class DataAreaRelease(Base, PkMixin, TenantMixin):
    """Everybody in a department sees every record of one area of a system."""

    __tablename__ = "data_area_release"

    department_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("department.id", ondelete="CASCADE"), nullable=False, index=True
    )
    #: The system: `mcp_connection.name`, as in a frame's `tools`.
    tool_key: Mapped[str] = mapped_column(Text, nullable=False)
    #: One of `oc8.data_rights.areas.Area`.
    area: Mapped[str] = mapped_column(Text, nullable=False)
    #: `org_member.id` of the administrator.
    released_by: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    created_at: Mapped[dt.datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

    __table_args__ = (
        UniqueConstraint(
            "tenant_id", "department_id", "tool_key", "area", name="uq_data_area_release"
        ),
    )


class AgentDataRelease(Base, PkMixin, TenantMixin):
    """One agent answers an audience with one area of a system, whatever the
    audience may see otherwise. The area `all` is everything it can reach."""

    __tablename__ = "agent_data_release"

    agent_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("agent.id", ondelete="CASCADE"), nullable=False, index=True
    )
    tool_key: Mapped[str] = mapped_column(Text, nullable=False)
    area: Mapped[str] = mapped_column(Text, nullable=False)
    #: The audience `department`; NULL for `conversation`, the people outside
    #: the organisation the agent answers.
    department_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("department.id", ondelete="CASCADE"), index=True
    )
    audience: Mapped[str] = mapped_column(Text, nullable=False)
    released_by: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    created_at: Mapped[dt.datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

    __table_args__ = (
        CheckConstraint(
            "(audience = 'department' AND department_id IS NOT NULL) "
            "OR (audience = 'conversation' AND department_id IS NULL)",
            name="ck_agent_data_release_audience",
        ),
        UniqueConstraint(
            "tenant_id",
            "agent_id",
            "tool_key",
            "area",
            "department_id",
            name="uq_agent_data_release",
            postgresql_nulls_not_distinct=True,
        ),
    )

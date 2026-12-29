"""A conversation's permission for the Copilot to act through one connection
(copilot direct access design §5). Reads only: every write still asks."""

from __future__ import annotations

import datetime as dt
import uuid

from sqlalchemy import (
    CheckConstraint,
    ColumnElement,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    Text,
    Uuid,
    and_,
    func,
    or_,
    select,
    text,
)
from sqlalchemy.orm import Mapped, aliased, mapped_column

from oc8.db.base import Base
from oc8.models._mixins import PkMixin, TenantMixin
from oc8.models.chat import ChatSession


class DirectAccessGrant(Base, PkMixin, TenantMixin):
    __tablename__ = "direct_access_grant"

    chat_session_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("chat_session.id", ondelete="CASCADE"), nullable=False
    )
    #: The person who approved it -- always the conversation's own member.
    member_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    tool_key: Mapped[str] = mapped_column(Text, nullable=False)
    approval_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("approval_request.id", ondelete="CASCADE"), nullable=False
    )
    granted_at: Mapped[dt.datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    revoked_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True))
    #: When it ends by itself; NULL for as long as the chat is there. Set in
    #: the main conversation, which is never deleted (`oc8.chat.main`).
    expires_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True))
    #: Calls executed through this grant (spec §11: the agent suggestion
    #: after the second direct action).
    actions: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    #: Set on the grant whose call crossed the threshold: the suggestion is
    #: made once per conversation.
    agent_suggested_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True))

    __table_args__ = (
        Index(
            "uq_direct_access_grant_active",
            "tenant_id",
            "chat_session_id",
            "tool_key",
            unique=True,
            postgresql_where=text("revoked_at IS NULL"),
        ),
        Index("ix_direct_access_grant_tenant_member", "tenant_id", "member_id"),
        CheckConstraint(
            "char_length(tool_key) BETWEEN 1 AND 200", name="ck_direct_access_grant_tool_key"
        ),
    )


def grant_counts() -> ColumnElement[bool]:
    """Whether a grant counts at this moment: the one condition of every
    reader. Not `now()`, which is when the transaction began: a turn may work
    in one for longer than the grant has left. One without an end never counts
    in the main conversation, whoever wrote it (a version that knows no end,
    during an update): that chat is never deleted, so it would be for good."""
    main = aliased(ChatSession)
    return and_(
        DirectAccessGrant.revoked_at.is_(None),
        or_(
            DirectAccessGrant.expires_at > func.clock_timestamp(),
            and_(
                DirectAccessGrant.expires_at.is_(None),
                ~select(main.id)
                .where(main.id == DirectAccessGrant.chat_session_id, main.main.is_(True))
                .correlate(DirectAccessGrant)
                .exists(),
            ),
        ),
    )

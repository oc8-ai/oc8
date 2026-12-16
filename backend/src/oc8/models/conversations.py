"""The short-lived log of messenger conversations (`conversation_messages`).

One row per message a messenger capa received from, or sent to, a person
outside the organisation: the text only (media bytes are never stored),
keyed by the capa (`source`), the login it came through and the platform's
conversation key. Kept for `conversation_log_retention_days`, then pruned
(`oc8.conversations.log`). Deleting the login deletes its log.
"""

from __future__ import annotations

import datetime as dt
import uuid

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    String,
    Text,
    Uuid,
    func,
)
from sqlalchemy import text as sql_text
from sqlalchemy.orm import Mapped, mapped_column

from oc8.db.base import Base
from oc8.models._mixins import PkMixin, TenantMixin

CONVERSATION_DIRECTIONS = ("in", "out")
#: The longest text kept per message; longer text is cut.
CONVERSATION_TEXT_MAX = 4000


class ConversationMessage(Base, PkMixin, TenantMixin):
    """One message of one conversation (never updated)."""

    __tablename__ = "conversation_messages"

    #: The capa the conversation runs through (e.g. "whatsapp").
    source: Mapped[str] = mapped_column(Text, nullable=False)
    login_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("credential.id", ondelete="CASCADE"), nullable=False
    )
    #: The platform's conversation key (e.g. the customer's number).
    conversation_key: Mapped[str] = mapped_column(String(64), nullable=False)
    #: "in": from the person; "out": from the agent.
    direction: Mapped[str] = mapped_column(Text, nullable=False)
    kind: Mapped[str] = mapped_column(String(16), nullable=False)
    text: Mapped[str] = mapped_column(Text, nullable=False)
    #: The platform's message id; None when it gave none.
    external_id: Mapped[str | None] = mapped_column(String(128))
    run_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    created_at: Mapped[dt.datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.clock_timestamp(), nullable=False
    )

    __table_args__ = (
        CheckConstraint("direction IN ('in','out')", name="ck_conversation_messages_direction"),
        CheckConstraint(
            f"char_length(text) <= {CONVERSATION_TEXT_MAX}",
            name="ck_conversation_messages_text_length",
        ),
        Index(
            "ux_conversation_messages_external_id",
            "tenant_id",
            "source",
            "login_id",
            "external_id",
            unique=True,
            postgresql_where=sql_text("external_id IS NOT NULL"),
        ),
        Index(
            "ix_conversation_messages_conversation",
            "tenant_id",
            "source",
            "login_id",
            "conversation_key",
            "created_at",
        ),
    )

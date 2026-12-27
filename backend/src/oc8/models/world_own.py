"""Members' own appointments, mails and chats (`oc8.world.own`): of each only its headers,
never a text of it or an attachment.

Every row is one member's and nobody else's. Row-level security asks for the member
too (`db.session.bind_member`) and shows nothing while none is bound. Tables of their
own, so that no reader of the shared map (`models.world`) can come upon them. In no
backup: everything here is fetched again."""

from __future__ import annotations

import datetime as dt
import uuid
from typing import Any

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Integer,
    Text,
    UniqueConstraint,
    Uuid,
)
from sqlalchemy import (
    text as sql_text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from oc8.db.base import Base
from oc8.models._mixins import PkMixin, TenantMixin


class WorldOwnSource(Base, PkMixin, TenantMixin):
    """One feed (a calendar, a mailbox) of one login of a member."""

    __tablename__ = "world_own_source"

    member_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("org_member.id", ondelete="CASCADE"), nullable=False, index=True
    )
    oauth_connection_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("oauth_connection.id", ondelete="CASCADE")
    )
    credential_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("credential.id", ondelete="CASCADE")
    )
    feed: Mapped[str] = mapped_column(Text, nullable=False)
    #: Whose the entries are there (`world.own.store.account_of`). Another one behind the
    #: same login empties the source.
    account: Mapped[str] = mapped_column(Text, nullable=False)
    state: Mapped[str] = mapped_column(
        Text, nullable=False, default="offered", server_default="offered"
    )
    #: A code, never a text of the system: it may quote an entry.
    problem: Mapped[str | None] = mapped_column(Text)
    #: Where fetching left off, and of some feeds how often they were read (`own.daily`).
    #: NULL: nothing was fetched yet.
    token: Mapped[dict[str, Any] | None] = mapped_column(JSONB(none_as_null=True))
    #: NULL: due at once.
    next_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True))
    claimed_until: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True))
    #: When a pass over it last ended well. NULL: none has.
    read_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True))

    __table_args__ = (
        # For what is below it: that has the same member. All keys have it in them: one
        # without would tell somebody else that there is a row.
        UniqueConstraint("id", "member_id", name="uq_world_own_source_member"),
        UniqueConstraint(
            "oauth_connection_id", "member_id", "feed", name="uq_world_own_source_oauth"
        ),
        UniqueConstraint(
            "credential_id", "member_id", "feed", name="uq_world_own_source_credential"
        ),
        CheckConstraint(
            "num_nonnulls(oauth_connection_id, credential_id) = 1",
            name="ck_world_own_source_one_login",
        ),
        CheckConstraint(
            "state IN ('offered','filling','live','paused','off')",
            name="ck_world_own_source_state",
        ),
    )


class WorldOwnEntry(Base, PkMixin, TenantMixin):
    """An appointment, a mail or a chat."""

    __tablename__ = "world_own_entry"

    member_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("org_member.id", ondelete="CASCADE"), nullable=False
    )
    source_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    kind: Mapped[str] = mapped_column(Text, nullable=False)
    #: Its id there.
    there: Mapped[str] = mapped_column(Text, nullable=False)
    title: Mapped[str] = mapped_column(Text, nullable=False)
    #: Of a mail its time, of a chat that of its last message. Of an all-day appointment
    #: midnight UTC of its first day and of the day after its last, wherever its owner is: a
    #: day, not a moment.
    starts_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    ends_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True))
    all_day: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default="false"
    )
    place: Mapped[str | None] = mapped_column(Text)
    #: Of a mail: the member sent it.
    outgoing: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default="false"
    )
    thread: Mapped[str | None] = mapped_column(Text)
    url: Mapped[str | None] = mapped_column(Text)
    cancelled: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default="false"
    )

    #: The last reading of its feed that brought it (`world.own.sync`).
    reading: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")

    __table_args__ = (
        ForeignKeyConstraint(
            ["source_id", "member_id"],
            ["world_own_source.id", "world_own_source.member_id"],
            ondelete="CASCADE",
            name="fk_world_own_entry_source",
        ),
        UniqueConstraint("id", "member_id", name="uq_world_own_entry_member"),
        UniqueConstraint("source_id", "member_id", "there", name="uq_world_own_entry_there"),
        CheckConstraint("kind IN ('appointment','mail','chat')", name="ck_world_own_entry_kind"),
        CheckConstraint("char_length(title) <= 500", name="ck_world_own_entry_title"),
        Index(
            "ix_world_own_entry_member_starts",
            "member_id",
            sql_text("starts_at DESC"),
            sql_text("id DESC"),
        ),
    )


class WorldOwnPerson(Base, PkMixin, TenantMixin):
    """Somebody an entry names."""

    __tablename__ = "world_own_person"

    member_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("org_member.id", ondelete="CASCADE"), nullable=False
    )
    entry_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False, index=True)
    #: In the one spelling of `world.keys`. NULL: no address that can be compared.
    mail: Mapped[str | None] = mapped_column(Text)
    #: NULL also where it is nobody's own, as with free mail.
    domain: Mapped[str | None] = mapped_column(Text)
    name: Mapped[str | None] = mapped_column(Text)
    role: Mapped[str] = mapped_column(Text, nullable=False)

    __table_args__ = (
        ForeignKeyConstraint(
            ["entry_id", "member_id"],
            ["world_own_entry.id", "world_own_entry.member_id"],
            ondelete="CASCADE",
            name="fk_world_own_person_entry",
        ),
        CheckConstraint("role IN ('from','to','with')", name="ck_world_own_person_role"),
        Index("ix_world_own_person_mail", "member_id", "mail"),
        Index("ix_world_own_person_domain", "member_id", "domain"),
    )

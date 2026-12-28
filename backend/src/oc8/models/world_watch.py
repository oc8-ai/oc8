"""What members watch in the map (`oc8.world.watch`).

A watch is one member's and nobody else's: that somebody watches a customer or a case is
personal. Row-level security asks for the member too, as for `models.world_own`. Only the
matcher in `world.watch` reads across members, with a binding of its own. A watch that
starts an agent is a `Trigger` on `core/world.changed` instead. In no backup."""

from __future__ import annotations

import datetime as dt
import uuid

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Text,
    UniqueConstraint,
    Uuid,
    func,
)
from sqlalchemy import (
    text as sql_text,
)
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.orm import Mapped, mapped_column

from oc8.db.base import Base
from oc8.models._mixins import PkMixin, TenantMixin


class WorldWatch(Base, PkMixin, TenantMixin):
    """Tell the member when something happens at a record or in a list. What the columns
    from `kind` to `since` mean says `world.watch.contract.WatchOn`."""

    __tablename__ = "world_watch"

    member_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("org_member.id", ondelete="CASCADE"), nullable=False, index=True
    )
    kind: Mapped[str] = mapped_column(Text, nullable=False)
    #: Of a thing the record it was opened by, named as a note names it (`WorldNote`).
    system_key: Mapped[str | None] = mapped_column(Text)
    target: Mapped[str | None] = mapped_column(Text)
    entity: Mapped[str | None] = mapped_column(Text)
    record_id: Mapped[str | None] = mapped_column(Text)
    list_kind: Mapped[str | None] = mapped_column(Text)
    open_only: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default="false"
    )
    #: Each a kind of record and what happens to it: "ticket:created".
    events: Mapped[list[str]] = mapped_column(ARRAY(Text), nullable=False)
    link_kind: Mapped[str | None] = mapped_column(Text)
    link_open: Mapped[bool | None] = mapped_column(Boolean)
    #: The member's own words, which may name the record: for their own page only.
    name: Mapped[str | None] = mapped_column(Text)
    #: The member said that their own login may be asked while they are away.
    own_login: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default="false"
    )
    since: Mapped[dt.datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    ended_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[dt.datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

    __table_args__ = (
        # For its hits: they have the same member.
        UniqueConstraint("id", "member_id", name="uq_world_watch_member"),
        CheckConstraint("kind IN ('thing','list')", name="ck_world_watch_kind"),
        CheckConstraint(
            "CASE kind WHEN 'thing' THEN "
            "num_nonnulls(system_key, target, entity, record_id) = 4 "
            "AND list_kind IS NULL AND NOT open_only "
            "ELSE num_nonnulls(system_key, target, entity, record_id) = 0 "
            "AND list_kind IS NOT NULL END",
            name="ck_world_watch_on",
        ),
        CheckConstraint(
            "cardinality(events) > 0 AND array_position(events, NULL) IS NULL",
            name="ck_world_watch_events",
        ),
        CheckConstraint("(link_kind IS NULL) = (link_open IS NULL)", name="ck_world_watch_link"),
        CheckConstraint("char_length(name) BETWEEN 1 AND 200", name="ck_world_watch_name"),
        # The watches on what an event is of.
        Index(
            "ix_world_watch_record",
            "tenant_id",
            "system_key",
            "target",
            "entity",
            "record_id",
            postgresql_where=sql_text("kind = 'thing' AND ended_at IS NULL"),
        ),
        Index(
            "ix_world_watch_list",
            "tenant_id",
            "list_kind",
            postgresql_where=sql_text("kind = 'list' AND ended_at IS NULL"),
        ),
    )


class WorldWatchHit(Base, PkMixin, TenantMixin):
    """An event that fits a watch: to be judged and told, then told. It says of neither
    what it is, and whoever shows it asks again whether the member may see it."""

    __tablename__ = "world_watch_hit"

    #: Whose watch it is, or who made the trigger.
    member_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("org_member.id", ondelete="CASCADE"), nullable=False
    )
    #: One of the two.
    watch_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    trigger_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    event_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("world_event.id", ondelete="CASCADE"), nullable=False, index=True
    )
    created_at: Mapped[dt.datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    #: When it was last asked whether they may know of it, without an answer.
    tried_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True))
    #: NULL: still to be told.
    told_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True))

    __table_args__ = (
        # With the member in all keys: nobody adds a hit to what somebody else watches, nor
        # learns by trying that there is one.
        ForeignKeyConstraint(
            ["watch_id", "member_id"],
            ["world_watch.id", "world_watch.member_id"],
            ondelete="CASCADE",
            name="fk_world_watch_hit_watch",
        ),
        ForeignKeyConstraint(
            ["trigger_id", "member_id"],
            ["trigger.id", "trigger.created_by_member_id"],
            ondelete="CASCADE",
            name="fk_world_watch_hit_trigger",
        ),
        # Also the indexes on these ends.
        UniqueConstraint("watch_id", "member_id", "event_id", name="uq_world_watch_hit_watch"),
        UniqueConstraint("trigger_id", "member_id", "event_id", name="uq_world_watch_hit_trigger"),
        CheckConstraint("num_nonnulls(watch_id, trigger_id) = 1", name="ck_world_watch_hit_one"),
        # What a member was told lately.
        Index("ix_world_watch_hit_member_id", "member_id", "told_at"),
        # What is still to be told, the longest untried first.
        Index(
            "ix_world_watch_hit_untold",
            "tenant_id",
            sql_text("tried_at NULLS FIRST"),
            "created_at",
            postgresql_where=sql_text("told_at IS NULL"),
        ),
    )


class WorldWatchCursor(Base, PkMixin, TenantMixin):
    """The last event that was matched, one row of an organisation: its `stored_at` and id.
    No foreign key: the event may be gone."""

    __tablename__ = "world_watch_cursor"

    stored_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    event_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)

    __table_args__ = (UniqueConstraint("tenant_id", name="uq_world_watch_cursor_tenant"),)

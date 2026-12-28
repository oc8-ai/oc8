"""The map of the records in connected systems (`oc8.world`): one row per record
(a reference), joined where two are the same thing.

The systems stay the systems of record: kept are names, states, times, a few
listed facts, keys and links, never a text. Who may see what hangs on the single
reference, by its `entry`, never on the thing it belongs to.

Everything here can be fetched again and goes with its connection, except what
people decided and what they and agents noted (`WorldCorrection`, `WorldNote`): only
that is in the backup. What members watch (`models.world_watch`) is not here."""

from __future__ import annotations

import datetime as dt
import uuid
from typing import Any, Final

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    Computed,
    Date,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    Text,
    UniqueConstraint,
    Uuid,
    func,
    text,
)
from sqlalchemy import (
    text as sql_text,
)
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.orm import Mapped, mapped_column

from oc8.db.base import Base
from oc8.models._mixins import PkMixin, TenantMixin

#: The longest name of a record. More would be a text, which the map does not
#: keep, and would not fit into the index the search reads.
NAME_CHARS: Final = 500


class WorldSource(Base, PkMixin, TenantMixin):
    """A connected system an administrator took into the map."""

    __tablename__ = "world_source"

    connection_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("mcp_connection.id", ondelete="CASCADE"), nullable=False
    )
    #: `data_rights.touched.system_key` when it was switched on.
    system_key: Mapped[str] = mapped_column(Text, nullable=False)
    #: SHA-256 of the place the records come from: where the connection leads and
    #: the address and database its login names. Another one is another system,
    #: whose equal record ids mean other records.
    target: Mapped[str] = mapped_column(Text, nullable=False)
    #: The organisation's login the records are fetched with, one of the two.
    #: Neither once it was removed: nothing is fetched then.
    credential_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("credential.id", ondelete="SET NULL")
    )
    oauth_connection_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("oauth_connection.id", ondelete="SET NULL")
    )
    state: Mapped[str] = mapped_column(
        Text, nullable=False, default="filling", server_default="filling"
    )
    #: One of `world.problems`, never a text of the system: it may quote a record.
    problem: Mapped[str | None] = mapped_column(Text)
    #: The kinds of record whose `optional` fields this login was refused, and
    #: when: for a while they are asked for without them (`world.fetch`).
    without_optional: Mapped[dict[str, str]] = mapped_column(
        JSONB, nullable=False, default=dict, server_default="{}"
    )
    #: The state before it stopped, to go on from (`world.sources.stop`).
    stopped_from: Mapped[str | None] = mapped_column(Text)
    switched_on_by: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("org_member.id", ondelete="SET NULL")
    )

    __table_args__ = (
        UniqueConstraint("connection_id", name="uq_world_source_connection"),
        CheckConstraint(
            "state IN ('filling','live','paused','failed')", name="ck_world_source_state"
        ),
        CheckConstraint("stopped_from IN ('filling','live')", name="ck_world_source_stopped_from"),
        CheckConstraint(
            "credential_id IS NULL OR oauth_connection_id IS NULL",
            name="ck_world_source_one_login",
        ),
    )


class WorldCursor(Base, PkMixin, TenantMixin):
    """Where fetching one kind of record of a source left off."""

    __tablename__ = "world_cursor"

    source_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("world_source.id", ondelete="CASCADE"), nullable=False
    )
    #: The system's own name for this kind of record.
    entity: Mapped[str] = mapped_column(Text, nullable=False)
    phase: Mapped[str] = mapped_column(
        Text, nullable=False, default="recent", server_default="recent"
    )
    #: NULL: nothing was fetched yet.
    token: Mapped[dict[str, Any] | None] = mapped_column(JSONB(none_as_null=True))
    #: NULL: due at once.
    next_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True))
    failures: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    last_ok_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True))
    #: When all ids were last listed, to find what was deleted.
    listed_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True))
    #: The progress of the first fill; `total` is NULL while not known.
    done: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    total: Mapped[int | None] = mapped_column(Integer)

    __table_args__ = (
        UniqueConstraint("source_id", "entity", name="uq_world_cursor_entity"),
        CheckConstraint("phase IN ('recent','older','live')", name="ck_world_cursor_phase"),
    )


class WorldRef(Base, PkMixin, TenantMixin):
    """One record of one system."""

    __tablename__ = "world_ref"

    source_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("world_source.id", ondelete="CASCADE"), nullable=False
    )
    entity: Mapped[str] = mapped_column(Text, nullable=False)
    record_id: Mapped[str] = mapped_column(Text, nullable=False)
    #: The id as the number it is, to compare a range of them; NULL if it is none.
    record_number: Mapped[int | None] = mapped_column(
        BigInteger,
        Computed(
            "CASE WHEN record_id ~ '^[0-9]{1,18}$' THEN record_id::bigint END", persisted=True
        ),
    )
    #: What it is to oc8: company, person, order ...
    kind: Mapped[str] = mapped_column(Text, nullable=False)
    #: `<system_key>:<area>`, as in `data_rights.touched`: who may see the row.
    entry: Mapped[str] = mapped_column(Text, nullable=False)
    #: It is there only while another record names it (`only_when_linked`).
    only_when_named: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default="false"
    )
    #: At most `NAME_CHARS`.
    name: Mapped[str] = mapped_column(Text, nullable=False)
    status: Mapped[str | None] = mapped_column(Text)
    facts: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, default=dict, server_default="{}"
    )
    roles: Mapped[list[str]] = mapped_column(
        ARRAY(Text), nullable=False, default=list, server_default="{}"
    )
    #: NULL: this kind of record is neither open nor closed.
    is_open: Mapped[bool | None] = mapped_column(Boolean)
    archived: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default="false"
    )
    #: The times of the system, not of oc8.
    created_there: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True))
    changed_there: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    due_on: Mapped[dt.date | None] = mapped_column(Date)
    #: References that are one thing, hidden ones included: never in an answer,
    #: it would tell of them. NULL: joined with none.
    group_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    seen_at: Mapped[dt.datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

    __table_args__ = (
        UniqueConstraint("source_id", "entity", "record_id", name="uq_world_ref_record"),
        CheckConstraint(f"char_length(name) <= {NAME_CHARS}", name="ck_world_ref_name"),
        Index("ix_world_ref_entry_kind_changed", "tenant_id", "entry", "kind", "changed_there"),
        # A range of the nightly list.
        Index("ix_world_ref_number", "source_id", "entity", "record_number"),
        # For `lower(name) LIKE 'abc%'`.
        Index("ix_world_ref_lower_name", "tenant_id", text("lower(name) text_pattern_ops")),
        Index(
            "ix_world_ref_group",
            "tenant_id",
            "group_id",
            postgresql_where=text("group_id IS NOT NULL"),
        ),
    )


class WorldKey(Base, PkMixin, TenantMixin):
    """What two records of the same thing have in common, normalised."""

    __tablename__ = "world_key"

    ref_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("world_ref.id", ondelete="CASCADE"), nullable=False
    )
    rule: Mapped[str] = mapped_column(Text, nullable=False)
    value: Mapped[str] = mapped_column(Text, nullable=False)

    __table_args__ = (
        UniqueConstraint("ref_id", "rule", "value", name="uq_world_key"),
        CheckConstraint("rule IN ('vat','mail','domain')", name="ck_world_key_rule"),
        Index("ix_world_key_rule_value", "tenant_id", "rule", "value"),
    )


class WorldLink(Base, PkMixin, TenantMixin):
    """A record names another one of its own system. The target may not be there
    yet, or not any more: `to_ref_id` is NULL then and the name stays."""

    __tablename__ = "world_link"

    from_ref_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("world_ref.id", ondelete="CASCADE"), nullable=False
    )
    kind: Mapped[str] = mapped_column(Text, nullable=False)
    to_entity: Mapped[str] = mapped_column(Text, nullable=False)
    to_record_id: Mapped[str] = mapped_column(Text, nullable=False)
    to_ref_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("world_ref.id", ondelete="SET NULL")
    )

    __table_args__ = (
        # Also the index on this end.
        UniqueConstraint("from_ref_id", "kind", "to_entity", "to_record_id", name="uq_world_link"),
        # With the tenant: see migration 0195.
        Index("ix_world_link_to_ref", "to_ref_id", "tenant_id"),
        Index("ix_world_link_to_record", "tenant_id", "to_entity", "to_record_id"),
    )


class WorldJoin(Base, PkMixin, TenantMixin):
    """Two references that are the same thing, or may be, and why."""

    __tablename__ = "world_join"

    ref_a_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("world_ref.id", ondelete="CASCADE"), nullable=False
    )
    ref_b_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("world_ref.id", ondelete="CASCADE"), nullable=False, index=True
    )
    rule: Mapped[str] = mapped_column(Text, nullable=False)
    certainty: Mapped[str] = mapped_column(Text, nullable=False)

    __table_args__ = (
        UniqueConstraint("ref_a_id", "ref_b_id", name="uq_world_join_pair"),
        CheckConstraint("ref_a_id < ref_b_id", name="ck_world_join_order"),
        CheckConstraint(
            "certainty IN ('sure','likely','confirmed')", name="ck_world_join_certainty"
        ),
    )


class WorldCorrection(Base, PkMixin, TenantMixin):
    """What a person said of two records: the same thing, or not. It names them
    as their systems do, so it holds after the map was filled again, and only for
    records of the same place (`WorldSource.target`)."""

    __tablename__ = "world_correction"

    #: The side whose four parts sort first (as Python compares tuples) is `a`:
    #: one row per pair, so two verdicts cannot stand beside each other.
    a_system_key: Mapped[str] = mapped_column(Text, nullable=False)
    a_target: Mapped[str] = mapped_column(Text, nullable=False)
    a_entity: Mapped[str] = mapped_column(Text, nullable=False)
    a_record_id: Mapped[str] = mapped_column(Text, nullable=False)
    b_system_key: Mapped[str] = mapped_column(Text, nullable=False)
    b_target: Mapped[str] = mapped_column(Text, nullable=False)
    b_entity: Mapped[str] = mapped_column(Text, nullable=False)
    b_record_id: Mapped[str] = mapped_column(Text, nullable=False)
    verdict: Mapped[str] = mapped_column(Text, nullable=False)
    member_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("org_member.id", ondelete="SET NULL")
    )
    made_at: Mapped[dt.datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

    __table_args__ = (
        UniqueConstraint(
            "tenant_id",
            "a_system_key",
            "a_target",
            "a_entity",
            "a_record_id",
            "b_system_key",
            "b_target",
            "b_entity",
            "b_record_id",
            name="uq_world_correction_pair",
        ),
        CheckConstraint("verdict IN ('same','different')", name="ck_world_correction_verdict"),
        CheckConstraint(
            '(a_system_key COLLATE "C", a_target COLLATE "C", '
            'a_entity COLLATE "C", a_record_id COLLATE "C") '
            '< (b_system_key COLLATE "C", b_target COLLATE "C", '
            'b_entity COLLATE "C", b_record_id COLLATE "C")',
            name="ck_world_correction_order",
        ),
        # The other side; the unique constraint begins with `a`.
        Index(
            "ix_world_correction_b",
            "tenant_id",
            "b_system_key",
            "b_target",
            "b_entity",
            "b_record_id",
        ),
    )


class WorldNote(Base, PkMixin, TenantMixin):
    """What a person or an agent of a department wrote at a record, which it names as
    a correction does (`world.notes`)."""

    __tablename__ = "world_note"

    system_key: Mapped[str] = mapped_column(Text, nullable=False)
    target: Mapped[str] = mapped_column(Text, nullable=False)
    entity: Mapped[str] = mapped_column(Text, nullable=False)
    record_id: Mapped[str] = mapped_column(Text, nullable=False)
    text: Mapped[str] = mapped_column(Text, nullable=False)
    #: Still known when whoever wrote it is gone.
    by_agent: Mapped[bool] = mapped_column(Boolean, nullable=False)
    member_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("org_member.id", ondelete="SET NULL")
    )
    agent_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("agent.id", ondelete="SET NULL")
    )
    run_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("agent_run.id", ondelete="SET NULL")
    )
    #: What the run had read, as in `WorldEvent`. None for a person's.
    data_rights: Mapped[dict[str, Any] | None] = mapped_column(JSONB(none_as_null=True))
    created_at: Mapped[dt.datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.clock_timestamp()
    )
    #: A person shared it out of their own layer (`world.own`), from an entry of this kind.
    #: Nothing else of the entry is kept: others read the note.
    shared_from: Mapped[str | None] = mapped_column(Text)

    __table_args__ = (
        CheckConstraint("char_length(text) BETWEEN 1 AND 1000", name="ck_world_note_text"),
        CheckConstraint(
            "CASE WHEN by_agent THEN member_id IS NULL "
            "ELSE agent_id IS NULL AND run_id IS NULL AND data_rights IS NULL END",
            name="ck_world_note_author",
        ),
        CheckConstraint(
            "shared_from IS NULL "
            "OR (NOT by_agent AND shared_from IN ('appointment','mail','chat'))",
            name="ck_world_note_shared_from",
        ),
        Index(
            "ix_world_note_record",
            "tenant_id",
            "system_key",
            "target",
            "entity",
            "record_id",
            sql_text("created_at DESC"),
            sql_text("id DESC"),
        ),
        # Read when whoever or whatever it names is deleted.
        Index(
            "ix_world_note_member_id",
            "member_id",
            postgresql_where=sql_text("member_id IS NOT NULL"),
        ),
        Index(
            "ix_world_note_agent_id", "agent_id", postgresql_where=sql_text("agent_id IS NOT NULL")
        ),
        Index("ix_world_note_run_id", "run_id", postgresql_where=sql_text("run_id IS NOT NULL")),
    )


class WorldEvent(Base, PkMixin, TenantMixin):
    """Something that happened to a record: whoever may not see the record does
    not see the event, and it goes with the record."""

    __tablename__ = "world_event"

    #: What happened to a record the map does not know is a `WorldTouch` only.
    ref_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("world_ref.id", ondelete="CASCADE"), nullable=False, index=True
    )
    #: A code of oc8's own; `params` fill its text.
    what: Mapped[str] = mapped_column(Text, nullable=False)
    happened_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    params: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, default=dict, server_default="{}"
    )
    #: What the run behind it had read (`data_rights.touched.stored_mark`), kept
    #: here because the run may be gone. None: no run, or it had read nothing.
    data_rights: Mapped[dict[str, Any] | None] = mapped_column(JSONB(none_as_null=True))
    run_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("agent_run.id", ondelete="SET NULL")
    )
    approval_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("approval_request.id", ondelete="SET NULL")
    )
    member_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("org_member.id", ondelete="SET NULL")
    )
    #: What it comes from, spelled so that the same again is the same text.
    origin: Mapped[str] = mapped_column(Text, nullable=False)
    #: When it arrived, by the clock as it is written. Not the time of the transaction: that
    #: is unknown to `collab.flow_finished._open_since` until it writes, and then too old.
    stored_at: Mapped[dt.datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.clock_timestamp()
    )

    __table_args__ = (
        UniqueConstraint("tenant_id", "origin", name="uq_world_event_origin"),
        # In the order of arrival, for the watches.
        Index("ix_world_event_stored", "tenant_id", "stored_at", "id"),
        Index("ix_world_event_ref_happened", "tenant_id", "ref_id", "happened_at"),
        # What is new, of all records.
        Index("ix_world_event_happened", "tenant_id", "happened_at", "id"),
        # Read when a run, an approval or a member is deleted.
        Index("ix_world_event_run_id", "run_id", postgresql_where=text("run_id IS NOT NULL")),
        Index(
            "ix_world_event_approval_id",
            "approval_id",
            postgresql_where=text("approval_id IS NOT NULL"),
        ),
        Index(
            "ix_world_event_member_id", "member_id", postgresql_where=text("member_id IS NOT NULL")
        ),
    )


class WorldTouch(Base, PkMixin, TenantMixin):
    """A run read or changed a record, known to the map or not."""

    __tablename__ = "world_touch"

    run_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("agent_run.id", ondelete="SET NULL")
    )
    connection_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("mcp_connection.id", ondelete="CASCADE"), nullable=False
    )
    #: `data_rights.decide.login_key`. No foreign key: it names a login of either
    #: kind or the connection, and is only compared.
    login_key: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    #: The place of that login, as in `WorldSource.target`: the touch is of the
    #: source's record only where the two are equal.
    target: Mapped[str] = mapped_column(Text, nullable=False)
    entity: Mapped[str] = mapped_column(Text, nullable=False)
    record_id: Mapped[str] = mapped_column(Text, nullable=False)
    action: Mapped[str] = mapped_column(Text, nullable=False)
    at: Mapped[dt.datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

    __table_args__ = (
        CheckConstraint("action IN ('read','changed','created')", name="ck_world_touch_action"),
        Index("ix_world_touch_record", "connection_id", "target", "entity", "record_id"),
        Index("ix_world_touch_run_id", "run_id", postgresql_where=text("run_id IS NOT NULL")),
    )

"""The company directory (`oc8.directory`): who works here, in which department, as what.

Nobody's right is derived from it. `member_id` only says which rows are one person, and
like `source` and `there` is never given out: `directory.read.people` is the one place that
tells members of anybody. No e-mail address is kept: people give themselves theirs."""

from __future__ import annotations

import datetime as dt
import uuid
from typing import Final

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    Text,
    UniqueConstraint,
    Uuid,
    func,
)
from sqlalchemy import text as sql_text
from sqlalchemy.orm import Mapped, mapped_column

from oc8.db.base import Base
from oc8.models._mixins import PkMixin, TenantMixin

#: The longest name, department and job title.
DIRECTORY_CHARS: Final = 200


class DirectoryPerson(Base, PkMixin, TenantMixin):
    __tablename__ = "directory_person"

    #: `hand`: typed by an administrator. Else the directory it was fetched from.
    source: Mapped[str] = mapped_column(Text, nullable=False)
    #: The person's id there; of one typed by hand, one of its own.
    there: Mapped[str] = mapped_column(Text, nullable=False)
    name: Mapped[str] = mapped_column(Text, nullable=False)
    #: As it is written there, never a department of oc8.
    department: Mapped[str | None] = mapped_column(Text)
    job_title: Mapped[str | None] = mapped_column(Text)
    #: By the login of that person, or as an administrator chose. A member has one entry of
    #: a source at most.
    member_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("org_member.id", ondelete="SET NULL")
    )

    __table_args__ = (
        UniqueConstraint("tenant_id", "source", "there", name="uq_directory_person_there"),
        CheckConstraint("source IN ('hand','microsoft')", name="ck_directory_person_source"),
        CheckConstraint("char_length(name) BETWEEN 1 AND 200", name="ck_directory_person_name"),
        CheckConstraint(
            "char_length(department) BETWEEN 1 AND 200", name="ck_directory_person_department"
        ),
        CheckConstraint(
            "char_length(job_title) BETWEEN 1 AND 200", name="ck_directory_person_job_title"
        ),
        Index(
            "ix_directory_person_member_id",
            "member_id",
            postgresql_where=sql_text("member_id IS NOT NULL"),
        ),
        Index(
            "uq_directory_person_member",
            "tenant_id",
            "source",
            "member_id",
            unique=True,
            postgresql_where=sql_text("member_id IS NOT NULL"),
        ),
    )


class DirectoryHidden(Base, PkMixin, TenantMixin):
    """One id of somebody who is told to nobody (`directory.hiding`). It stays when what it
    is of goes."""

    __tablename__ = "directory_hidden"

    #: `hand:` or `microsoft:` and the entry's `there`, or `member:` and an id.
    key: Mapped[str] = mapped_column(Text, nullable=False)
    #: Whose it is, or was when it went: they are shown again together. No foreign key, as
    #: it outlasts a restore.
    member_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)

    __table_args__ = (UniqueConstraint("tenant_id", "key", name="uq_directory_hidden_key"),)


class DirectorySource(Base, PkMixin, TenantMixin):
    """How far fetching is, one row of an organisation (`directory.source`). It is not in
    the backup: after a restore everybody is fetched again."""

    __tablename__ = "directory_source"

    #: What it was read with last. No foreign key: a reading must not wait for whoever
    #: deletes the login, who waits for the reading.
    login_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    #: The company that login leads to.
    place: Mapped[str] = mapped_column(Text, nullable=False)
    #: How the last reading ended, or that one was asked for since.
    state: Mapped[str] = mapped_column(Text, nullable=False)
    #: The last one that was taken over.
    read_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True))
    #: NULL: now.
    next_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True))
    #: The reading under way.
    claim: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    claimed_until: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True))
    #: In a row.
    failures: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=sql_text("0")
    )
    #: How many the last reading had, while it asks whether that can be.
    found: Mapped[int | None] = mapped_column(Integer)
    #: From how many people on the next reading is taken over, however few they are.
    accepted: Mapped[int | None] = mapped_column(Integer)

    __table_args__ = (
        UniqueConstraint("tenant_id", name="uq_directory_source_tenant"),
        CheckConstraint(
            "state IN ('waiting','ready','needs_consent','asks','failed')",
            name="ck_directory_source_state",
        ),
    )


class DirectoryChangedOver(Base, TenantMixin):
    """The directory became another list, and those who look after it are still to be told.
    Not in the backup."""

    __tablename__ = "directory_changed_over"

    tenant_id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True)
    changed_at: Mapped[dt.datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

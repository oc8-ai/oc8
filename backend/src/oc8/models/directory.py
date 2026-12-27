"""The company directory (`oc8.directory`): who works here, in which department, as what.

Nobody's right is derived from it. `member_id` only says which rows are one person, and
like `source` and `there` is never given out: `directory.read.people` is the one place that
tells members of anybody. No e-mail address is kept: people give themselves theirs."""

from __future__ import annotations

import uuid
from typing import Final

from sqlalchemy import CheckConstraint, ForeignKey, Index, Text, UniqueConstraint, Uuid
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
    #: By the login of that person, or as an administrator chose.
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
            "uq_directory_person_typed_member",
            "tenant_id",
            "member_id",
            unique=True,
            postgresql_where=sql_text("source = 'hand' AND member_id IS NOT NULL"),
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

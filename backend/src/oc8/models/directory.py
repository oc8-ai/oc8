"""The company directory (`oc8.directory`): who works here, in which department, as what.

Nobody's right is derived from it. `mail` and `member_id` only say which rows are one
person, and like `source` and `there` are never given out: `directory.read.people` is the
one place that tells members of anybody."""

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
    member_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("org_member.id", ondelete="SET NULL")
    )
    #: In lower case.
    mail: Mapped[str | None] = mapped_column(Text)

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
    )


class DirectoryHidden(Base, PkMixin, TenantMixin):
    """One key of somebody who is told to nobody (`directory.hiding`): an entry of theirs, a
    member or an address. It stays when what it is of changes or goes."""

    __tablename__ = "directory_hidden"

    #: The same for all keys of one person, who are shown again together.
    person: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    #: `hand:` or `microsoft:` and the entry's `there`, `member:` and an id, or `mail:` and
    #: an address in lower case.
    key: Mapped[str] = mapped_column(Text, nullable=False)

    __table_args__ = (UniqueConstraint("tenant_id", "key", name="uq_directory_hidden_key"),)

"""Agent tests: the cases an owner keeps for an agent, the suite runs that
replay them against a pinned version, and one result per case and run
(migration 0153). Read and written only through `oc8.agent_tests`."""

from __future__ import annotations

import datetime as dt
import uuid
from typing import Any

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    LargeBinary,
    Text,
    UniqueConstraint,
    Uuid,
    func,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from oc8.db.base import Base, TimestampMixin
from oc8.models._mixins import PkMixin, TenantMixin


class AgentTestCase(Base, PkMixin, TenantMixin, TimestampMixin):
    __tablename__ = "agent_test_case"

    agent_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False, index=True)
    title: Mapped[str] = mapped_column(Text, nullable=False)
    input: Mapped[str] = mapped_column(Text, nullable=False)
    expectation: Mapped[str] = mapped_column(Text, nullable=False)
    source: Mapped[str] = mapped_column(Text, nullable=False, server_default="manual")
    #: The chat message a case was made from, for a case born of feedback.
    source_message_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    created_by: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    #: Who last wrote `input` and who last wrote `expectation`. A rehearsal
    #: lends the suite starter's personal accounts only to a case whose input
    #: AND expectation are both theirs
    #: (`agent.rehearsal.withholds_personal_accounts`): the input decides
    #: what the agent does, and the expectation decides a verdict others can
    #: read. Each changes only with its own field; a title edit keeps both.
    input_by: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    expectation_by: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    archived_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True))

    __table_args__ = (
        CheckConstraint("source IN ('manual','feedback')", name="ck_agent_test_case_source"),
    )


class AgentTestSuiteRun(Base, PkMixin, TenantMixin):
    __tablename__ = "agent_test_suite_run"

    agent_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False, index=True)
    agent_version_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    #: The agent configuration the suite ran against, and its hash.
    payload: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False, default=dict)
    payload_hash: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)
    trigger: Mapped[str] = mapped_column(Text, nullable=False, server_default="manual")
    state: Mapped[str] = mapped_column(Text, nullable=False, server_default="queued")
    passed: Mapped[int] = mapped_column(nullable=False, server_default="0")
    failed: Mapped[int] = mapped_column(nullable=False, server_default="0")
    errored: Mapped[int] = mapped_column(nullable=False, server_default="0")
    tokens_in: Mapped[int] = mapped_column(nullable=False, server_default="0")
    tokens_out: Mapped[int] = mapped_column(nullable=False, server_default="0")
    started_by: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    started_at: Mapped[dt.datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    finished_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True))

    __table_args__ = (
        CheckConstraint("trigger IN ('manual','publish')", name="ck_agent_test_suite_run_trigger"),
        CheckConstraint(
            "state IN ('queued','running','done','failed')",
            name="ck_agent_test_suite_run_state",
        ),
    )


class AgentTestResult(Base, PkMixin, TenantMixin, TimestampMixin):
    __tablename__ = "agent_test_result"

    suite_run_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False, index=True)
    case_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    #: The rehearsal run that answered the case, once there is one.
    agent_run_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    verdict: Mapped[str] = mapped_column(Text, nullable=False, server_default="pending")
    reason: Mapped[str | None] = mapped_column(Text)

    __table_args__ = (
        UniqueConstraint("suite_run_id", "case_id", name="uq_agent_test_result_suite_case"),
        CheckConstraint(
            "verdict IN ('pending','pass','fail','error')", name="ck_agent_test_result_verdict"
        ),
    )
